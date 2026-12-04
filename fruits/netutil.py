"""Odczyt danych klienta z żądania – wspólny dla limitów, WAF, dziennika zdarzeń i sesji."""
import ipaddress

from django.conf import settings


def client_ip(request):
    """Adres klienta. Za ingressem Container Apps prawdziwy adres to OSTATNI wpis X-Forwarded-For
    (dopisuje go ingress) – wcześniejsze wpisy może podać sam klient, więc są ignorowane."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if getattr(settings, "RATELIMIT_USE_X_FORWARDED_FOR", False) and forwarded.strip():
        return forwarded.split(",")[-1].strip()
    return request.META.get("REMOTE_ADDR", "")


def valid_ip(value):
    """Adres w postaci do zapisu w bazie (GenericIPAddressField) albo None, jeśli to nie jest adres IP."""
    try:
        return str(ipaddress.ip_address(value.strip()))
    except (ValueError, AttributeError):
        return None


def user_agent(request, limit=300):
    return request.META.get("HTTP_USER_AGENT", "")[:limit]
