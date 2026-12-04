"""Monitoring sesji zalogowanych użytkowników.

- Każde logowanie zakłada wpis UserSession (IP, przeglądarka, czas) – admin widzi aktywne sesje i może je zakończyć,
  a użytkownik widzi swoje na stronie „Bezpieczeństwo konta” i może wylogować pozostałe urządzenia.
- Wygaszanie po bezczynności: admini po SESSION_IDLE_TIMEOUT_STAFF (domyślnie 30 min), pozostali po SESSION_IDLE_TIMEOUT.
- Powiązanie sesji z przeglądarką: jeśli ciasteczko sesji przyjdzie z innym User-Agentem niż przy logowaniu
  (typowy objaw skradzionego ciasteczka), sesja jest natychmiast kończona i trafia do dziennika jako podejrzana.
  Adresu IP celowo nie wiążemy – zmienia się np. w telefonie przy przejściu z Wi-Fi na LTE.
- Ostatnią aktywność zapisujemy najwyżej raz na minutę, żeby nie dokładać zapisu do bazy przy każdym żądaniu.
"""
import hashlib
import time
from datetime import UTC, datetime

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.sessions.models import Session
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from . import audit
from .models import UserSession
from .netutil import client_ip, user_agent, valid_ip

SEEN_KEY = "_sec_seen"  # znacznik czasu ostatniej aktywności (w danych sesji)
UA_KEY = "_sec_ua"  # skrót User-Agenta z chwili logowania
TOUCH_EVERY = 60  # co ile sekund odświeżamy last_seen w bazie


def ua_fingerprint(request):
    return hashlib.sha256(request.META.get("HTTP_USER_AGENT", "").encode()).hexdigest()[:16]


def _session_expiry(request):
    try:
        return request.session.get_expiry_date()
    except Exception:  # pragma: no cover - zależne od silnika sesji
        return None


def start_tracking(request, user):
    """Wywoływane po zalogowaniu (sygnał user_logged_in)."""
    if not request.session.session_key:
        request.session.save()
    now = timezone.now()
    UserSession.objects.update_or_create(session_key=request.session.session_key, defaults={
        "user": user, "ip": valid_ip(client_ip(request)), "user_agent": user_agent(request),
        "last_seen": now, "expires_at": _session_expiry(request), "ended_at": None, "end_reason": "",
    })
    request.session[UA_KEY] = ua_fingerprint(request)
    request.session[SEEN_KEY] = time.time()


def end_tracking(session_keys, reason):
    """Oznacza sesje jako zakończone (tylko te, które jeszcze nie mają powodu zakończenia)."""
    keys = [k for k in session_keys if k]
    if keys:
        UserSession.objects.filter(session_key__in=keys, ended_at__isnull=True).update(
            ended_at=timezone.now(), end_reason=reason[:60])


def _user_session_keys(user):
    """Klucze wszystkich niewygasłych sesji użytkownika – także tych sprzed włączenia monitoringu."""
    keys = set(UserSession.objects.filter(user=user, ended_at__isnull=True).values_list("session_key", flat=True))
    for session in Session.objects.filter(expire_date__gt=timezone.now()).iterator():
        # get_decoded() zwraca {} dla uszkodzonej sesji
        if session.get_decoded().get("_auth_user_id") == str(user.pk):
            keys.add(session.session_key)
    return keys


def terminate_sessions(user=None, session_keys=(), reason="zakończona przez administratora", exclude=None):
    """Kończy sesje: usuwa je z bazy (ciasteczko przestaje działać od następnego żądania). Zwraca liczbę sesji."""
    keys = set(session_keys)
    if user is not None:
        keys |= _user_session_keys(user)
    keys.discard(exclude)
    keys.discard(None)
    if not keys:
        return 0
    Session.objects.filter(session_key__in=keys).delete()
    end_tracking(keys, reason)
    return len(keys)


def _force_logout(request, reason, kind, message, **details):
    key = request.session.session_key
    audit.log_event(kind, request, **details)
    end_tracking([key], reason)
    request._security_logout = True  # sygnał wylogowania nie zapisze zwykłego „wylogowania”
    logout(request)
    messages.warning(request, message)
    login_url = reverse("login")
    if request.method == "GET":
        login_url += "?" + urlencode({"next": request.get_full_path()})
    return redirect(login_url)


class SessionMonitorMiddleware:
    """Stoi po AuthenticationMiddleware i MessageMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            response = self._check(request, user)
            if response is not None:
                return response
        return self.get_response(request)

    def _check(self, request, user):
        session = request.session
        now = time.time()

        fingerprint = ua_fingerprint(request)
        stored = session.get(UA_KEY)
        if stored is None:
            session[UA_KEY] = fingerprint  # sesja sprzed włączenia monitoringu – wiążemy od teraz
        elif stored != fingerprint and getattr(settings, "SESSION_BIND_USER_AGENT", True):
            return _force_logout(request, "podejrzana – inna przeglądarka", audit.Kind.SESSION_SUSPICIOUS,
                                 "Sesja została zakończona ze względów bezpieczeństwa. Zaloguj się ponownie.",
                                 powod="User-Agent inny niż przy logowaniu")

        last = session.get(SEEN_KEY)
        timeout = settings.SESSION_IDLE_TIMEOUT_STAFF if user.is_staff else settings.SESSION_IDLE_TIMEOUT
        if last is not None and timeout and now - last > timeout:
            return _force_logout(request, "bezczynność", audit.Kind.SESSION_IDLE,
                                 "Sesja wygasła z powodu bezczynności. Zaloguj się ponownie.",
                                 bezczynnosc_min=round((now - last) / 60), limit_min=round(timeout / 60))

        if last is None or now - last >= TOUCH_EVERY:
            session[SEEN_KEY] = now
            seen = datetime.fromtimestamp(now, tz=UTC)
            updated = UserSession.objects.filter(session_key=session.session_key, ended_at__isnull=True).update(
                last_seen=seen, ip=valid_ip(client_ip(request)), expires_at=_session_expiry(request))
            if not updated and session.session_key:
                # sesja sprzed włączenia monitoringu – od teraz też jest widoczna w panelu
                UserSession.objects.update_or_create(session_key=session.session_key, defaults={
                    "user": user, "ip": valid_ip(client_ip(request)), "user_agent": user_agent(request),
                    "last_seen": seen, "expires_at": _session_expiry(request), "ended_at": None, "end_reason": ""})
        return None
