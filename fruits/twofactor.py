"""Logowanie dwuetapowe (2FA) kodem z aplikacji uwierzytelniającej – TOTP (RFC 6238).

- Konta z dostępem do panelu (is_staff) MUSZĄ mieć 2FA (TWO_FACTOR_REQUIRED_FOR_STAFF). Po poprawnym haśle
  sesja jest „zalogowana do połowy”: middleware przepuszcza tylko stronę z kodem (albo konfigurację 2FA przy
  pierwszym logowaniu) i wylogowanie. Panel admina, panel bezpieczeństwa i cała reszta serwisu czekają na kod.
- Zwykli użytkownicy mogą włączyć 2FA sami na stronie „Bezpieczeństwo konta”.
- Kod jest ważny 30 s (± jedno okno na rozjechany zegar telefonu) i działa tylko raz (last_step).
- 10 kodów zapasowych na wypadek utraty telefonu – w bazie tylko ich skróty, każdy działa raz.
- Błędne kody: wpis w dzienniku, limit prób w ratelimit.POST_LIMITS, a po MAX_FAILURES z rzędu w jednej sesji
  wylogowanie – przy kolejnej próbie trzeba znowu podać hasło.

Algorytm TOTP to kilkanaście linii z biblioteki standardowej (hmac + SHA-1, jak w Google / Microsoft Authenticator),
więc nie dokładamy zależności. Kod QR rysuje biblioteka segno (czysty Python, wynik jako SVG – zgodny z CSP).
"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from . import audit

OK_KEY = "_2fa_ok"  # w sesji: id użytkownika, który podał w niej poprawny kod
NEED_KEY = "_2fa_need"  # w sesji: czy konto (nie-admin) ma włączone 2FA – liczone raz przy logowaniu
FAIL_KEY = "_2fa_fail"  # w sesji: błędne kody z rzędu

STEP = 30  # sekund na jeden kod
DIGITS = 6
DRIFT = 1  # akceptujemy też kod z poprzedniego i następnego okna (zegar telefonu)
MAX_FAILURES = 5
RECOVERY_COUNT = 10


# --- TOTP ---
def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()  # 160 bitów, jak zaleca RFC 4226


def code_at(secret, step):
    key = base64.b32decode(secret)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 10 ** DIGITS:0{DIGITS}d}"


def matching_step(secret, code, now=None):
    """Numer okna, w którym `code` jest poprawny (z tolerancją DRIFT), albo None. Porównanie w stałym czasie."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != DIGITS:
        return None
    current = int((time.time() if now is None else now) // STEP)
    found = None
    for step in range(current - DRIFT, current + DRIFT + 1):
        if hmac.compare_digest(code_at(secret, step), code):
            found = step
    return found


def provisioning_uri(user, secret):
    issuer = settings.TWO_FACTOR_ISSUER
    label = quote(f"{issuer}:{user.get_username()}")
    return f"otpauth://totp/{label}?" + urlencode({"secret": secret, "issuer": issuer, "digits": DIGITS, "period": STEP})


def qr_svg(uri):
    import segno

    return segno.make(uri, error="m").svg_inline(scale=5, border=2, dark="#1f2937", light="#ffffff")


def grouped(secret):
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# --- kody zapasowe ---
# ASVS 5.0 6.5.2: kod zapasowy ma mniej niż 112 bitów entropii (40), więc przechowujemy go jak hasło – PBKDF2-SHA256
# z osobną losową solą. Mniej iteracji niż przy hasłach (10 kodów sprawdzanych naraz), ale nadal tysiące razy wolniej
# niż zwykły skrót – a przy 40 bitach i soli łamanie całej puli kodów jest nieopłacalne.
RECOVERY_ITERATIONS = 120_000


def _normalize(code):
    return code.replace("-", "").replace(" ", "").strip().lower()


def _digest(code):
    from django.contrib.auth.hashers import PBKDF2PasswordHasher

    return PBKDF2PasswordHasher().encode(_normalize(code), secrets.token_hex(12), iterations=RECOVERY_ITERATIONS)


def _matches(code, stored):
    from django.contrib.auth.hashers import PBKDF2PasswordHasher

    if "$" not in stored:
        # Kody wygenerowane przed tą zmianą (zwykły SHA-256) nadal działają, aż ich właściciel wygeneruje nowe.
        legacy = hashlib.sha256(_normalize(code).encode()).hexdigest()
        return hmac.compare_digest(legacy, stored)
    try:
        return PBKDF2PasswordHasher().verify(_normalize(code), stored)
    except ValueError:
        return False


def new_recovery_codes(device):
    """Losuje nowe kody (stare przestają działać); zwraca je jawnie – pokazujemy je użytkownikowi tylko raz."""
    codes = []
    for _ in range(RECOVERY_COUNT):
        raw = base64.b32encode(secrets.token_bytes(5)).decode().lower()  # 40 bitów, 8 znaków
        codes.append(f"{raw[:4]}-{raw[4:]}")
    device.recovery_codes = [_digest(c) for c in codes]
    device.save(update_fields=["recovery_codes"])
    return codes


def use_recovery_code(device, code):
    """Zużywa kod zapasowy (atomowo – ten sam kod nie zadziała w dwóch równoległych żądaniach)."""
    from .models import TwoFactorDevice

    if len(_normalize(code)) != 8:
        return False
    with transaction.atomic():
        locked = TwoFactorDevice.objects.select_for_update().get(pk=device.pk)
        used = next((stored for stored in locked.recovery_codes if _matches(code, stored)), None)
        if used is None:
            return False
        locked.recovery_codes = [c for c in locked.recovery_codes if c != used]
        locked.save(update_fields=["recovery_codes"])
        device.recovery_codes = locked.recovery_codes
    return True


def use_code(device, code):
    """Sprawdza kod z aplikacji; każdy kod (okno 30 s) przyjmujemy tylko raz."""
    from .models import TwoFactorDevice

    step = matching_step(device.secret, code)
    if step is None:
        return False
    # Warunek last_step < step w samym UPDATE: przy dwóch równoległych żądaniach z tym samym kodem wygra jedno.
    if not TwoFactorDevice.objects.filter(pk=device.pk, last_step__lt=step).update(last_step=step):
        return False
    device.last_step = step
    return True


def confirmed_device(user):
    from .models import TwoFactorDevice

    return TwoFactorDevice.objects.filter(user=user, confirmed=True).first()


def required_for(user):
    return bool(user.is_staff and settings.TWO_FACTOR_REQUIRED_FOR_STAFF)


# --- sesja ---
def on_login(request, user):
    """Po poprawnym haśle: sesja wymaga kodu (także przy ponownym logowaniu na to samo konto)."""
    request.session.pop(OK_KEY, None)
    request.session.pop(FAIL_KEY, None)
    request.session[NEED_KEY] = confirmed_device(user) is not None


def mark_verified(request, user):
    request.session[OK_KEY] = user.pk
    request.session[NEED_KEY] = True
    request.session.pop(FAIL_KEY, None)


def is_verified(request):
    return request.session.get(OK_KEY) == request.user.pk


def register_failure(request):
    """Liczy błędny kod; po MAX_FAILURES z rzędu wylogowuje. Zwraca odpowiedź (przekierowanie) albo None."""
    failures = request.session.get(FAIL_KEY, 0) + 1
    request.session[FAIL_KEY] = failures
    audit.log_event(audit.Kind.TWO_FA_FAILED, request, proba=failures, limit=MAX_FAILURES)
    if failures < MAX_FAILURES:
        return None
    from . import sessions

    audit.log_event(audit.Kind.TWO_FA_LOCKOUT, request, bledne_kody=failures)
    sessions.end_tracking([request.session.session_key], "błędne kody 2FA")
    request._security_logout = True
    logout(request)
    messages.error(request, f"{MAX_FAILURES} błędnych kodów z rzędu – zaloguj się ponownie.")
    return redirect("login")


def enable(request, device):
    device.confirmed = True
    device.confirmed_at = timezone.now()
    device.save(update_fields=["confirmed", "confirmed_at"])
    mark_verified(request, request.user)
    audit.log_event(audit.Kind.TWO_FA_ENABLED, request)


class TwoFactorMiddleware:
    """Stoi po SessionMonitorMiddleware. Sesja bez podanego kodu widzi tylko drugi krok logowania i wylogowanie."""

    ALLOWED = ("two_factor_verify", "two_factor_setup", "logout", "csp_report")

    def __init__(self, get_response):
        self.get_response = get_response
        self._allowed = None

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and not is_verified(request):
            if required_for(user) or request.session.get(NEED_KEY):
                if self._allowed is None:
                    self._allowed = {reverse(name) for name in self.ALLOWED}
                if request.path not in self._allowed and not request.path.startswith(f"/{settings.STATIC_URL}"):
                    device = confirmed_device(user)
                    if device is None and not required_for(user):
                        request.session[NEED_KEY] = False  # 2FA wyłączone w międzyczasie (np. reset przez admina)
                        return self.get_response(request)
                    url = reverse("two_factor_verify" if device else "two_factor_setup")
                    if request.method == "GET":
                        url += "?" + urlencode({"next": request.get_full_path()})
                    return redirect(url)
        return self.get_response(request)
