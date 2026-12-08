"""Widoki bezpieczeństwa: strona „Bezpieczeństwo konta”, panel bezpieczeństwa admina, podgląd żądania,
raporty CSP z przeglądarek, odrzucone formularze (CSRF) i widoki konta z zapisem w dzienniku zdarzeń."""
import json
from datetime import timedelta

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.csrf import csrf_failure as default_csrf_failure
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import audit, firewall, ratelimit, sessions
from .models import IPBlock, SecurityEvent, UserSession
from .netutil import client_ip, valid_ip

Kind = SecurityEvent.Kind

# Zdarzenia świadczące o ataku – do zestawienia „najaktywniejsze adresy”.
ATTACK_KINDS = [Kind.LOGIN_FAILED, Kind.WAF_BLOCK, Kind.WAF_DETECT, Kind.RATE_LIMITED, Kind.CSRF_FAILURE,
                Kind.BLOCKED_IP_REQUEST, Kind.SESSION_SUSPICIOUS]
REDACTED_HEADERS = {"HTTP_COOKIE", "HTTP_AUTHORIZATION", "HTTP_X_CSRFTOKEN"}


# --- konto użytkownika ---
@login_required
def account_security(request):
    """Twoje aktywne sesje i ostatnie zdarzenia na koncie; wylogowanie pozostałych urządzeń."""
    if request.method == "POST":
        count = sessions.terminate_sessions(user=request.user, reason="wylogowanie innych urządzeń",
                                            exclude=request.session.session_key)
        audit.log_event(Kind.SESSION_TERMINATED, request, liczba_sesji=count, przez="użytkownika")
        messages.success(request, f"Wylogowano pozostałe urządzenia (sesji: {count}).")
        return redirect("account_security")
    active = [s for s in UserSession.objects.filter(user=request.user, ended_at__isnull=True) if s.is_active]
    events = SecurityEvent.objects.filter(user=request.user)[:30]
    return render(request, "fruits/account_security.html", {
        "active_sessions": active,
        "current_key": request.session.session_key,
        "events": events,
        "failed_logins": SecurityEvent.objects.filter(
            user=request.user, kind=Kind.LOGIN_FAILED, created_at__gte=timezone.now() - timedelta(days=30)).count(),
    })


class AuditedPasswordResetView(auth_views.PasswordResetView):
    def form_valid(self, form):
        audit.log_event(Kind.PW_RESET_REQUEST, self.request, email=form.cleaned_data.get("email", "")[:254])
        return super().form_valid(form)


class AuditedPasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    def form_valid(self, form):
        response = super().form_valid(form)
        # nowe hasło unieważnia wszystkie stare sesje (Django) – zapisujemy to też w monitoringu sesji
        sessions.terminate_sessions(user=form.user, reason="reset hasła")
        audit.log_event(Kind.PW_RESET_DONE, self.request, user=form.user)
        return response


class AuditedPasswordChangeView(auth_views.PasswordChangeView):
    def form_valid(self, form):
        response = super().form_valid(form)  # obecna sesja zostaje (update_session_auth_hash), inne tracą ważność
        sessions.terminate_sessions(user=form.user, reason="zmiana hasła", exclude=self.request.session.session_key)
        audit.log_event(Kind.PW_CHANGED, self.request, user=form.user)
        return response


# --- zdarzenia z przeglądarki ---
def csrf_failure(request, reason=""):
    audit.log_event(Kind.CSRF_FAILURE, request, throttle=client_ip(request), powod=reason[:200])
    return default_csrf_failure(request, reason=reason)


@csrf_exempt  # raport wysyła przeglądarka sama, bez formularza i tokenu; limit: ratelimit.POST_LIMITS["csp_report"]
@require_POST
def csp_report(request):
    try:
        report = json.loads(request.body[:10000] or b"{}").get("csp-report", {})
    except (ValueError, AttributeError):
        return HttpResponse(status=400)
    if isinstance(report, dict):
        audit.log_event(Kind.CSP_VIOLATION, request, throttle=client_ip(request),
                        dyrektywa=str(report.get("violated-directive", ""))[:100],
                        zablokowano=str(report.get("blocked-uri", ""))[:200],
                        strona=str(report.get("document-uri", ""))[:200])
    return HttpResponse(status=204)


# --- panel admina ---
def _admin_context(request, title):
    return {**admin.site.each_context(request), "title": title}


def dashboard(request):
    """Zestawienie dla admina: zdarzenia z 24 h, najaktywniejsze adresy, blokady, sesje, konfiguracja ochrony."""
    if request.method == "POST":
        ip = valid_ip(request.POST.get("ip", ""))
        if ip is None:
            messages.error(request, "Niepoprawny adres IP.")
        elif ip == valid_ip(client_ip(request)):
            messages.error(request, "Nie możesz zablokować własnego adresu IP.")
        elif firewall.ban_ip(ip, "zablokowany z panelu bezpieczeństwa", 24 * 3600, automatic=False, user=request.user):
            audit.log_event(Kind.IP_BLOCKED, request, ip_adres=ip, na_godzin=24)
            messages.success(request, f"Zablokowano {ip} na 24 h.")
        else:
            messages.info(request, f"{ip} jest już zablokowany.")
        return redirect("security_dashboard")

    now = timezone.now()
    since = now - timedelta(hours=24)
    recent = SecurityEvent.objects.filter(created_at__gte=since)
    by_kind = {row["kind"]: row["n"] for row in recent.values("kind").annotate(n=Count("id"))}
    kinds = [{"label": label, "value": value, "n": by_kind.get(value, 0), "severity": audit.severity(value)}
             for value, label in Kind.choices if by_kind.get(value)]
    blocked_networks = {b.network for b in IPBlock.objects.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))}
    top_ips = list(recent.filter(kind__in=ATTACK_KINDS, ip__isnull=False).values("ip")
                   .annotate(n=Count("id"), failed=Count("id", filter=Q(kind=Kind.LOGIN_FAILED)),
                             waf=Count("id", filter=Q(kind__in=[Kind.WAF_BLOCK, Kind.WAF_DETECT])))
                   .order_by("-n")[:10])
    for row in top_ips:
        row["blocked"] = firewall.find_block(row["ip"]) is not None or f"{row['ip']}/32" in blocked_networks
    return render(request, "admin/security_dashboard.html", {
        **_admin_context(request, "Bezpieczeństwo – podsumowanie"),
        "kinds": kinds,
        "total_24h": sum(by_kind.values()),
        "top_ips": top_ips,
        "blocks": IPBlock.objects.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))[:20],
        "active_sessions": UserSession.objects.filter(ended_at__isnull=True, expires_at__gt=now).count(),
        "warnings": SecurityEvent.objects.exclude(kind__in=[k for k, _ in Kind.choices
                                                            if audit.severity(k) == "info"])[:15],
        "config": [
            ("Tryb WAF", settings.WAF_MODE),
            ("Reguły WAF", f"{len(firewall.RULES)} (SQLi, XSS, path traversal, wstrzykiwanie poleceń, Log4Shell, skanery)"),
            ("Blokada po atakach WAF", f"{settings.WAF_BAN_THRESHOLD} zablokowanych żądań / 10 min → {settings.WAF_BAN_SECONDS // 60} min"),
            ("Limit żądań na IP", f"{ratelimit.GLOBAL_LIMIT[0]} / {ratelimit.GLOBAL_LIMIT[1]} s (wspólny dla wszystkich instancji)"
             if settings.RATELIMIT_ENABLED else "wyłączony"),
            ("Blokada po przekroczeniach limitu", f"{ratelimit.BAN_AFTER}× w 10 min albo 2× limit → {settings.RATELIMIT_BAN_SECONDS // 60} min"),
            ("Logowanie", "{} prób / {} s na IP, {} / {} s na IP + nazwę konta".format(
                *settings.RATELIMIT_LOGIN_IP, *settings.RATELIMIT_LOGIN_USER)),
            ("Rejestracja i reset hasła", "rejestracja {} / {} s na IP; reset {} / {} s na IP, {} / {} s na e-mail".format(
                *settings.RATELIMIT_SIGNUP, *settings.RATELIMIT_RESET_IP, *settings.RATELIMIT_RESET_EMAIL)),
            ("Pozostałe formularze", "{} / {} s na konto (niezalogowany: na IP)".format(*settings.RATELIMIT_POST)),
            ("Bezczynność sesji", f"admin {settings.SESSION_IDLE_TIMEOUT_STAFF // 60} min, użytkownik "
                                  f"{settings.SESSION_IDLE_TIMEOUT // 3600} h"),
            ("Sesja przypięta do przeglądarki", "tak" if settings.SESSION_BIND_USER_AGENT else "nie"),
            ("Content-Security-Policy", settings.CONTENT_SECURITY_POLICY),
            ("Przechowywanie dziennika", f"{settings.SECURITY_LOG_RETENTION_DAYS} dni"),
        ],
    })


def request_inspector(request):
    """„Odczyt requesta”: żądanie tak, jak widzi je aplikacja za load balancerem (do prezentacji i diagnostyki)."""
    headers = []
    for key in sorted(request.META):
        if key.startswith("HTTP_") or key in ("CONTENT_TYPE", "CONTENT_LENGTH", "REMOTE_ADDR"):
            value = str(request.META[key])
            if key in REDACTED_HEADERS:
                if key == "HTTP_COOKIE":
                    value = "; ".join(f"{part.split('=', 1)[0].strip()}=•••" for part in value.split(";") if part.strip())
                else:
                    value = "•••"
            name = key[5:].replace("_", "-").title() if key.startswith("HTTP_") else key
            headers.append((name, value))
    verdict = firewall.inspect(request)
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return render(request, "admin/request_inspector.html", {
        **_admin_context(request, "Bezpieczeństwo – podgląd żądania"),
        "summary": [
            ("Metoda i adres", f"{request.method} {request.get_full_path()}"),
            ("Host", request.get_host()),
            ("Schemat (po stronie przeglądarki)", "https" if request.is_secure() else "http"),
            ("Adres klienta (użyty przez limity i WAF)", client_ip(request)),
            ("REMOTE_ADDR (ostatni serwer pośredniczący)", request.META.get("REMOTE_ADDR", "")),
            ("Łańcuch X-Forwarded-For", forwarded or "—"),
            ("Zalogowany jako", request.user.get_username()),
            ("Sesja", f"aktywna, wygasa {request.session.get_expiry_date():%Y-%m-%d %H:%M}"),
            ("Werdykt WAF", f"{verdict[0].id} – {verdict[0].description} ({verdict[1]})" if verdict else "czyste – przepuszczone"),
            ("Blokada IP", "tak" if firewall.find_block(client_ip(request)) else "nie"),
        ],
        "headers": headers,
        "response_headers": [
            ("Content-Security-Policy", settings.CONTENT_SECURITY_POLICY),
            ("Permissions-Policy", settings.PERMISSIONS_POLICY),
            ("X-Frame-Options", settings.X_FRAME_OPTIONS),
            ("Strict-Transport-Security", f"max-age={settings.SECURE_HSTS_SECONDS}" if settings.SECURE_HSTS_SECONDS else "— (tylko na produkcji)"),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", settings.SECURE_REFERRER_POLICY),
            ("Cross-Origin-Opener-Policy", settings.SECURE_CROSS_ORIGIN_OPENER_POLICY),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Cache-Control (ta strona)", "max-age=0, no-cache, no-store, must-revalidate, private"),
        ],
    })


dashboard = admin.site.admin_view(dashboard)
request_inspector = admin.site.admin_view(request_inspector)
