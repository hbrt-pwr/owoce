"""Dziennik zdarzeń bezpieczeństwa i czynności użytkowników.

Każde zdarzenie trafia w dwa miejsca:
- do tabeli SecurityEvent – wgląd w panelu admina (filtry, wyszukiwanie, blokowanie z poziomu zdarzenia),
- do logów aplikacji (stdout) z prefiksem AUDIT – w Azure zbiera je Log Analytics, więc ślad zostaje,
  nawet gdyby ktoś usunął wpisy z bazy.

Zdarzenia generowane masowo przez atakującego (WAF, limity, zablokowane IP) zapisujemy z „przepustnicą”:
najwyżej jedno na minutę dla danego adresu i powodu – inaczej zalew żądań zalewałby też bazę danych.
Hasła nigdy nie trafiają do dziennika.
"""
import logging

from django.core.cache import caches

from .models import SecurityEvent
from .netutil import client_ip, user_agent, valid_ip

log = logging.getLogger("fruits.audit")

Kind = SecurityEvent.Kind

# Waga zdarzenia – kolor w panelu i poziom w logach.
WARNING_KINDS = {
    Kind.LOGIN_FAILED, Kind.LOGIN_BLOCKED, Kind.SESSION_IDLE, Kind.RATE_LIMITED, Kind.CSRF_FAILURE,
    Kind.CSP_VIOLATION, Kind.WAF_DETECT, Kind.BLOCKED_IP_REQUEST, Kind.USER_BLOCKED, Kind.IP_BLOCKED,
    Kind.TWO_FA_FAILED, Kind.TWO_FA_RECOVERY, Kind.TWO_FA_DISABLED, Kind.TWO_FA_RESET,
}
CRITICAL_KINDS = {Kind.WAF_BLOCK, Kind.AUTO_BAN, Kind.SESSION_SUSPICIOUS, Kind.TWO_FA_LOCKOUT}


def severity(kind):
    if kind in CRITICAL_KINDS:
        return "krytyczne"
    if kind in WARNING_KINDS:
        return "ostrzeżenie"
    return "info"


def _level(kind):
    return {"krytyczne": logging.ERROR, "ostrzeżenie": logging.WARNING}.get(severity(kind), logging.INFO)


def log_event(kind, request=None, user=None, username="", throttle=None, **details):
    """Zapisuje zdarzenie. `throttle` = klucz przepustnicy (np. adres IP) – wtedy najwyżej 1 wpis/min.

    Błąd zapisu nigdy nie przerywa obsługi żądania – zostaje w logach.
    """
    try:
        ip = client_ip(request) if request is not None else ""
        if throttle is not None and not caches["default"].add(f"audit:{kind}:{throttle}", 1, 60):
            return None
        if user is None and request is not None:
            req_user = getattr(request, "user", None)
            if req_user is not None and req_user.is_authenticated:
                user = req_user
        if user is not None and not getattr(user, "pk", None):
            user = None
        username = (username or (user.get_username() if user is not None else ""))[:150]
        event = SecurityEvent.objects.create(
            kind=kind,
            user=user,
            username=username,
            ip=valid_ip(ip),
            user_agent=user_agent(request) if request is not None else "",
            method=(request.method or "")[:10] if request is not None else "",
            path=request.get_full_path()[:300] if request is not None else "",
            details=details,
        )
        # jedna linia logu na zdarzenie – znaki nowej linii z danych klienta nie podrobią kolejnego wpisu (log injection)
        line = " ".join(str(part) for part in (kind, f"user={username or '-'}", f"ip={event.ip or '-'}",
                                               event.method or "-", event.path or "-", details or ""))
        log.log(_level(kind), "AUDIT %s", _one_line(line))
        return event
    except Exception:
        log.exception("Nie udało się zapisać zdarzenia %s w dzienniku", _one_line(kind))
        return None


def _one_line(value):
    return str(value).replace("\r", " ").replace("\n", " ")
