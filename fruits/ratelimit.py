"""Ograniczanie liczby żądań (rate limiting) i automatyczne blokady – warstwa anty-DDoS aplikacji (L7).

Dlaczego przebudowane: poprzednia wersja liczyła ogólny limit w pamięci KAŻDEGO procesu osobno. Przy 3 procesach
gunicorna i do 4 instancjach limit „600/min” wynosił w praktyce ~7200/min, a autoskalowanie podnosiło go jeszcze
w trakcie ataku. Do tego przekroczenie limitu nie miało żadnych skutków poza odpowiedzią 429.

Teraz:
- wszystkie liczniki są WSPÓLNE dla wszystkich procesów i instancji (tabela RateCounter, atomowe UPDATE count = count + n);
- ogólny limit na IP dla każdego żądania dynamicznego (pliki statyczne obsługuje wcześniej WhiteNoise). Żeby nie pisać
  do bazy przy każdym żądaniu, proces dosyła swój licznik paczkami co SYNC_EVERY żądań (i zawsze tuż przed
  przekroczeniem limitu), więc decyzja jest dokładna, a baza dostaje ~10× mniej zapisów;
- osobne, ostrzejsze limity na wysyłanie wrażliwych formularzy (logowanie, rejestracja, reset hasła…);
- eskalacja: adres, który przekroczy ogólny limit w BAN_AFTER oknach w ciągu 10 min albo dwukrotnie w jednym oknie,
  dostaje automatyczną blokadę IP (fruits/firewall.py) na RATELIMIT_BAN_SECONDS – kolejne żądania są odrzucane
  od razu, bez liczenia i bez renderowania strony.

Limity są celowo luźne: z jednego IP (np. sieć uczelni za NAT) może korzystać wiele osób naraz.
Gdy baza liczników nie działa, żądanie przechodzi – limit nie może zablokować całej strony.
"""
import hashlib
import logging
import threading
import time
from datetime import UTC, datetime

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import HttpResponse, JsonResponse
from django.template.loader import render_to_string

from .netutil import client_ip  # noqa: F401 – dawny import z tego modułu

log = logging.getLogger(__name__)

# Limity ustawia się zmiennymi środowiskowymi DJANGO_RATELIMIT_* (config/settings.py, docs/L7-bezpieczenstwo.md);
# proces czyta je raz przy starcie. Zmiana w Azure tworzy nową rewizję kontenera, bez zmiany kodu i bez PR.

# (limit, okno w sekundach) dla wszystkich żądań z jednego IP
GLOBAL_LIMIT = settings.RATELIMIT_GLOBAL
SYNC_EVERY = 10  # co ile żądań proces dosyła swój licznik do wspólnej bazy
BAN_AFTER = settings.RATELIMIT_BAN_AFTER  # tyle okien z przekroczonym limitem w ciągu STRIKE_WINDOW → blokada IP
STRIKE_WINDOW = 600

_LOGIN = [(*settings.RATELIMIT_LOGIN_IP, "ip"), (*settings.RATELIMIT_LOGIN_USER, "ip+username")]
_RESET = [(*settings.RATELIMIT_RESET_IP, "ip"), (*settings.RATELIMIT_RESET_EMAIL, "email")]

# Wysyłanie formularzy (POST), wg nazwy widoku: lista (limit, okno w s, z czego klucz)
POST_LIMITS = {
    "login": _LOGIN,
    "admin:login": _LOGIN,
    "signup": [(*settings.RATELIMIT_SIGNUP, "ip")],
    "resend_confirmation": _RESET,  # jak reset hasła
    "confirm_email": [(30, 300, "ip")],
    "password_reset": _RESET,  # bez zasypywania czyjejś skrzynki mailami
    "password_reset_confirm": [(30, 300, "ip")],
    "password_check": [(300, 60, "ip")],  # lista wymogów hasła sprawdza się w trakcie pisania
    "csp_report": [(30, 60, "ip")],
    # kod 2FA: 6 cyfr to milion możliwości – 10 prób na 5 min na konto (sesja i tak wylogowuje po 5 błędach z rzędu)
    "two_factor_verify": [(10, 300, "ip+user")],
    "two_factor_setup": [(10, 300, "ip+user")],
    "two_factor_manage": [(10, 300, "ip+user")],
}
DEFAULT_POST_LIMIT = [(*settings.RATELIMIT_POST, "ip+user")]  # oceny, komentarze, usuwanie itd.

_last_cleanup = [0.0]


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:40]  # w bazie nie trzymamy adresów IP ani e-maili


def shared_add(name, amount, ttl):
    """Dodaje `amount` do wspólnego licznika `name` (ważnego `ttl` s) i zwraca jego nową wartość."""
    from .models import RateCounter

    key = _digest(name)
    expires = datetime.fromtimestamp(time.time() + ttl + 5, tz=UTC)
    if not RateCounter.objects.filter(key=key).update(count=F("count") + amount):
        try:
            with transaction.atomic():
                RateCounter.objects.create(key=key, count=amount, expires_at=expires)
            _cleanup()
            return amount
        except IntegrityError:  # inny proces właśnie założył ten licznik
            RateCounter.objects.filter(key=key).update(count=F("count") + amount)
    return RateCounter.objects.values_list("count", flat=True).get(key=key)


def _cleanup():
    """Usuwa wygasłe liczniki – najwyżej raz na minutę w danym procesie."""
    from .models import RateCounter

    now = time.time()
    if now - _last_cleanup[0] > 60:
        _last_cleanup[0] = now
        RateCounter.objects.filter(expires_at__lt=datetime.fromtimestamp(now, tz=UTC)).delete()


def _seconds_left(window):
    return max(1, int(window - time.time() % window))


# --- ogólny limit: lokalne zliczanie + wysyłanie paczkami ---
class _GlobalCounter:
    def __init__(self):
        self.lock = threading.Lock()
        self.window = None
        self.entries = {}  # ip -> [lokalnie, już wysłane, ostatnio znana suma wspólna]

    def hit(self, ip, limit, window):
        """Zwraca (szacowana liczba żądań w oknie, wspólna suma po wysyłce albo None)."""
        current = int(time.time() // window)
        with self.lock:
            if current != self.window:
                self.window, self.entries = current, {}
            entry = self.entries.setdefault(ip, [0, 0, 0])
            entry[0] += 1
            pending = entry[0] - entry[1]
            # pierwsze żądanie z tego IP w tym procesie też jest wysyłane – proces poznaje sumę z innych instancji
            sync = entry[1] == 0 or pending >= SYNC_EVERY or entry[2] + pending >= limit
            if not sync:
                return entry[2] + pending, None
            entry[1] = entry[0]
        try:
            total = shared_add(f"all:{ip}:{current}", pending, window)
        except Exception:
            with self.lock:  # nie udało się wysłać – spróbujemy z następnym żądaniem
                entry[1] -= pending
            raise
        with self.lock:
            entry[2] = total
            return total + entry[0] - entry[1], total


_global = _GlobalCounter()


def _escalate(ip, request, total, limit, window):
    """Pierwsze przekroczenie limitu w oknie: wpis w dzienniku i ewentualna automatyczna blokada IP."""
    from . import audit, firewall

    current = int(time.time() // window)
    if total > 2 * limit:
        strikes, why = BAN_AFTER, f"ponad {2 * limit} żądań w {window} s"
    else:
        if shared_add(f"over:{ip}:{current}", 1, window) != 1:
            return  # to okno już policzone (np. przez inną instancję)
        audit.log_event(audit.Kind.RATE_LIMITED, request, throttle=ip, limit=f"{limit}/{window}s")
        strikes = shared_add(f"strikes:{ip}:{int(time.time() // STRIKE_WINDOW)}", 1, STRIKE_WINDOW)
        why = f"limit {limit}/{window}s przekroczony {strikes}× w {STRIKE_WINDOW // 60} min"
    if strikes >= BAN_AFTER:
        seconds = getattr(settings, "RATELIMIT_BAN_SECONDS", 900)
        if firewall.ban_ip(ip, f"Limit żądań: {why}", seconds):
            audit.log_event(audit.Kind.AUTO_BAN, request, ip_adres=ip, powod=why, na_minut=seconds // 60)
            log.error("Automatyczna blokada IP %s: %s", ip, why)


def _key_value(request, ip, kind):
    if kind == "ip":
        return ip
    if kind == "ip+username":
        return f"{ip}|{request.POST.get('username', '').strip().lower()}"
    if kind == "email":
        email = request.POST.get("email", "").strip().lower()
        return email or None  # pusty formularz liczy się tylko w limicie na IP
    if kind == "ip+user":
        user = getattr(request, "user", None)
        return f"user:{user.pk}" if user is not None and user.is_authenticated else ip
    raise ValueError(kind)


def _too_many(request, retry_after):
    if request.path.startswith("/rejestracja/sprawdz-haslo"):
        response = JsonResponse({"error": "too_many_requests"}, status=429)
    else:
        # bez szablonu bazowego i context processorów – odpowiedź ma być tania także pod obciążeniem
        response = HttpResponse(render_to_string("429.html", {"retry_after": retry_after}), status=429)
    response["Retry-After"] = str(retry_after)
    return response


class RateLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(settings, "RATELIMIT_ENABLED", True):
            ip = client_ip(request)
            limit, window = GLOBAL_LIMIT
            try:
                estimate, total = _global.hit(ip, limit, window)
                if total is not None and total > limit:
                    _escalate(ip, request, total, limit, window)
            except Exception:
                log.exception("Rate limit (ogólny) nie zadziałał – przepuszczam żądanie")
                estimate = 0
            if estimate > limit:
                return _too_many(request, _seconds_left(window))
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method != "POST" or not getattr(settings, "RATELIMIT_ENABLED", True):
            return None
        view_name = request.resolver_match.view_name if request.resolver_match else ""
        rules = POST_LIMITS.get(view_name, DEFAULT_POST_LIMIT)
        ip = client_ip(request)
        try:
            for limit, window, kind in rules:
                value = _key_value(request, ip, kind)
                if value is None:
                    continue
                name = f"{view_name or 'post'}:{kind}"
                count = shared_add(f"{name}:{value}:{int(time.time() // window)}", 1, window)
                if count > limit:
                    if count == limit + 1:  # tylko pierwsze przekroczenie w oknie – zalew nie zaleje logów
                        from . import audit

                        log.warning("Rate limit %s przekroczony (%s żądań / %s s)", name, limit, window)
                        audit.log_event(audit.Kind.RATE_LIMITED, request, limit=f"{name} {limit}/{window}s")
                    return _too_many(request, _seconds_left(window))
        except Exception:
            log.exception("Rate limit (formularze) nie zadziałał – przepuszczam żądanie")
        return None


def reset_counters():
    """Czyści liczniki lokalne procesu (testy)."""
    global _global
    _global = _GlobalCounter()
