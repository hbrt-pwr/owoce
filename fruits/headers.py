"""Nagłówki bezpieczeństwa i kontrola cache dla każdej odpowiedzi (także 403/429 z zapory i limitów).

Część nagłówków ustawia samo Django (SecurityMiddleware, XFrameOptionsMiddleware) – konfiguracja w settings.py:
Strict-Transport-Security, X-Content-Type-Options, X-Frame-Options, Referrer-Policy, Cross-Origin-Opener-Policy.
Tu dokładamy resztę:
- Content-Security-Policy – skąd przeglądarka może ładować skrypty, style, obrazki; brak skryptów wbudowanych w HTML
  (onclick przeniesione do static/confirm.js), więc wstrzyknięty <script> się nie wykona;
- Permissions-Policy – strona nie potrzebuje kamery, mikrofonu, lokalizacji, płatności…;
- Cross-Origin-Resource-Policy – inne strony nie osadzą naszych odpowiedzi;
- X-Permitted-Cross-Domain-Policies – zakaz dla starych wtyczek (Flash/PDF);
- Cache-Control – strony z danymi zalogowanego użytkownika, formularze kont, panel admina i błędy: no-store
  (nie zostają w cache przeglądarki ani pośredników, np. na wspólnym komputerze w bibliotece); publiczne strony
  dla niezalogowanych: private, no-cache (przeglądarka musi zapytać serwer o aktualną wersję). Pliki statyczne
  mają własne nagłówki z WhiteNoise (rok + immutable dla plików z hashem w nazwie) – tych nie ruszamy.
"""
from django.conf import settings
from django.utils.cache import add_never_cache_headers, patch_cache_control

SENSITIVE_PREFIXES = ("/konto/", "/admin/", "/rejestracja/", "/bezpieczenstwo/")


def _is_sensitive(request, response):
    if response.status_code >= 400 or request.method not in ("GET", "HEAD"):
        return True
    if request.path.startswith(SENSITIVE_PREFIXES) or response.cookies:
        return True
    user = getattr(request, "user", None)
    return user is not None and user.is_authenticated


class SecurityHeadersMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.headers = {
            "Content-Security-Policy": settings.CONTENT_SECURITY_POLICY,
            "Permissions-Policy": settings.PERMISSIONS_POLICY,
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Permitted-Cross-Domain-Policies": "none",
        }

    def __call__(self, request):
        response = self.get_response(request)
        for name, value in self.headers.items():
            if value and name not in response:
                response[name] = value
        if "Cache-Control" not in response:
            if _is_sensitive(request, response):
                add_never_cache_headers(response)
            else:
                patch_cache_control(response, private=True, no_cache=True)
        return response
