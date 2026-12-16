"""Ustawienia projektu Owocownik.

Lokalnie (DEV) wszystko działa bez zmiennych środowiskowych: SQLite, DEBUG, zdjęcia w media/.
W chmurze (L3/L4) konfiguracja przychodzi ze zmiennych środowiskowych – patrz docs/L3-architektura.md:
  DJANGO_DEBUG=0, DJANGO_SECRET_KEY, DJANGO_ALLOWED_HOSTS, DJANGO_CSRF_TRUSTED_ORIGINS,
  DATABASE_URL (PostgreSQL), AZURE_ACCOUNT_NAME / AZURE_ACCOUNT_KEY / AZURE_CONTAINER (zdjęcia).
"""
import os
import sys
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env_list(name, default=""):
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured("Ustaw DJANGO_SECRET_KEY (produkcja nie może używać klucza deweloperskiego).")
    SECRET_KEY = "django-insecure-local-dev-only-change-me-7f3k2l9q"  # nosec B105

# Domena publiczna, np. owoce.example.pl (lista po przecinku).
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]")
# Formularze wysyłane z HTTPS na domenie publicznej, np. https://owoce.example.pl
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "fruits",
]

MIDDLEWARE = [
    # Nagłówki bezpieczeństwa i Cache-Control dla KAŻDEJ odpowiedzi – także 403/429 z zapory i limitów (fruits/headers.py).
    "fruits.headers.SecurityHeadersMiddleware",
    # Odpowiada sondzie load balancera przed sprawdzaniem nagłówka Host i przed zaporą.
    "fruits.health.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Zapora aplikacji: blokady IP + WAF (fruits/firewall.py) – zanim żądanie dotknie sesji i bazy.
    "fruits.firewall.FirewallMiddleware",
    # Limity żądań na IP i automatyczne blokady (fruits/ratelimit.py). Za WhiteNoise – pliki statyczne się nie liczą.
    "fruits.ratelimit.RateLimitMiddleware",
    # PostgreSQL nie przyjmuje bajtu NUL – bez tego ?q=%00 kończyło się błędem 500 (wykryte przez DAST).
    "fruits.nul_bytes.RejectNulBytesMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Monitoring sesji: wygaszanie po bezczynności, wykrywanie przejętego ciasteczka (fruits/sessions.py).
    "fruits.sessions.SessionMonitorMiddleware",
    # Logowanie dwuetapowe: sesja bez kodu z aplikacji widzi tylko drugi krok logowania (fruits/twofactor.py).
    "fruits.twofactor.TwoFactorMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

if not DEBUG:
    # Pliki statyczne serwuje sama aplikacja (każda instancja ma je w obrazie) – bez współdzielonego dysku.
    # Lokalnie robi to runserver. Stoi za zaporą (zablokowany adres nie dostaje nic), ale przed limitem żądań.
    MIDDLEWARE.insert(MIDDLEWARE.index("fruits.ratelimit.RateLimitMiddleware"), "whitenoise.middleware.WhiteNoiseMiddleware")

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "fruits.context_processors.nav",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Baza: bez DATABASE_URL lokalny SQLite, w chmurze współdzielony PostgreSQL
# (np. postgres://user:haslo@host:5432/owoce?sslmode=require). Wszystkie instancje aplikacji
# łączą się z tą samą bazą, więc można je dowolnie dokładać i usuwać.
DATABASES = {
    "default": dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=int(os.environ.get("DB_CONN_MAX_AGE", "60")),
        conn_health_checks=True,
    )
}

# Cache w pamięci procesu: przepustnica dziennika zdarzeń (fruits/audit.py). Wspólne liczniki limitów żądań
# są w bazie (model RateCounter), więc obowiązują łącznie na wszystkich instancjach za load balancerem.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
RATELIMIT_ENABLED = os.environ.get("DJANGO_RATELIMIT", "1") == "1"
# Automatyczna blokada IP po wielokrotnym przekroczeniu limitu żądań (s).
RATELIMIT_BAN_SECONDS = int(os.environ.get("DJANGO_RATELIMIT_BAN_SECONDS", "900"))


def _rate_env(name, default):
    """Limit „liczba/sekundy” ze zmiennej środowiskowej, np. DJANGO_RATELIMIT_GLOBAL=600/60 → (600, 60)."""
    raw = os.environ.get(name, "").strip() or default
    try:
        count, seconds = (int(part) for part in raw.split("/"))
    except ValueError:
        raise ImproperlyConfigured(f"{name} musi mieć postać liczba/sekundy, np. {default} (jest: {raw!r}).") from None
    if count < 1 or seconds < 1:
        raise ImproperlyConfigured(f"{name}: liczba i sekundy muszą być większe od zera (jest: {raw!r}).")
    return count, seconds


# Limity żądań (fruits/ratelimit.py) – można je zmienić w Azure bez nowego wydania: zmiana zmiennej środowiskowej
# tworzy nową rewizję kontenera, a wdrożenie z CI/CD podmienia tylko obraz i zmiennych nie rusza.
RATELIMIT_GLOBAL = _rate_env("DJANGO_RATELIMIT_GLOBAL", "600/60")  # wszystkie żądania z jednego IP
RATELIMIT_LOGIN_IP = _rate_env("DJANGO_RATELIMIT_LOGIN_IP", "50/300")  # próby logowania z jednego IP
RATELIMIT_LOGIN_USER = _rate_env("DJANGO_RATELIMIT_LOGIN_USER", "10/300")  # …z jednego IP na jedną nazwę konta
RATELIMIT_SIGNUP = _rate_env("DJANGO_RATELIMIT_SIGNUP", "20/3600")  # rejestracje z jednego IP
RATELIMIT_RESET_IP = _rate_env("DJANGO_RATELIMIT_RESET_IP", "10/3600")  # reset hasła / ponowny mail z jednego IP
RATELIMIT_RESET_EMAIL = _rate_env("DJANGO_RATELIMIT_RESET_EMAIL", "3/3600")  # …na jeden adres e-mail
RATELIMIT_POST = _rate_env("DJANGO_RATELIMIT_POST", "60/60")  # pozostałe formularze: oceny, komentarze…
# Tyle okien z przekroczonym ogólnym limitem w ciągu 10 min → automatyczna blokada IP.
RATELIMIT_BAN_AFTER = int(os.environ.get("DJANGO_RATELIMIT_BAN_AFTER", "3"))
if RATELIMIT_BAN_AFTER < 1:
    raise ImproperlyConfigured("DJANGO_RATELIMIT_BAN_AFTER musi być większe od zera.")

# Zapora aplikacji (WAF): block = blokuje, detect = tylko zapisuje w dzienniku, off = wyłączona.
WAF_MODE = os.environ.get("DJANGO_WAF", "block")
if WAF_MODE not in ("block", "detect", "off"):
    raise ImproperlyConfigured("DJANGO_WAF musi mieć wartość block, detect albo off.")
WAF_BAN_THRESHOLD = int(os.environ.get("DJANGO_WAF_BAN_THRESHOLD", "20"))  # zablokowanych żądań w 10 min…
WAF_BAN_SECONDS = int(os.environ.get("DJANGO_WAF_BAN_SECONDS", "3600"))  # …i adres jest blokowany na godzinę

# Dziennik zdarzeń bezpieczeństwa: ile dni trzymamy wpisy (czyści `manage.py security_cleanup`, uruchamiane przy wdrożeniu).
SECURITY_LOG_RETENTION_DAYS = int(os.environ.get("DJANGO_SECURITY_LOG_DAYS", "90"))

# Polityka haseł: min. 10 znaków + wielka litera, mała litera, cyfra i znak specjalny.
# Kolejność = kolejność punktów na liście wymogów przy rejestracji / resecie hasła.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "fruits.validators.CharacterClassValidator", "OPTIONS": {"kind": "upper"}},
    {"NAME": "fruits.validators.CharacterClassValidator", "OPTIONS": {"kind": "lower"}},
    {"NAME": "fruits.validators.CharacterClassValidator", "OPTIONS": {"kind": "digit"}},
    {"NAME": "fruits.validators.CharacterClassValidator", "OPTIONS": {"kind": "symbol"}},
    # ASVS 5.0 6.2.4: lista 20 000 najpopularniejszych haseł wbudowana w Django – działa też bez internetu,
    # gdy Have I Been Pwned (niżej) nie odpowiada.
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]

# Hasła z wycieków: przy rejestracji / zmianie / resecie hasła pytamy Have I Been Pwned metodą k-anonimowości
# (wysyłamy tylko 5 pierwszych znaków skrótu SHA-1 – samo hasło ani pełny skrót nie opuszczają serwera).
# Przy `manage.py test` domyślnie wyłączone – testy nie korzystają z sieci.
PWNED_PASSWORDS_CHECK = os.environ.get("DJANGO_PWNED_CHECK", "0" if sys.argv[1:2] == ["test"] else "1") == "1"
PWNED_PASSWORDS_TIMEOUT = float(os.environ.get("DJANGO_PWNED_TIMEOUT", "3"))
AUTH_PASSWORD_VALIDATORS.append({"NAME": "fruits.validators.PwnedPasswordValidator"})

# Logowanie dwuetapowe (TOTP) – obowiązkowe dla kont z dostępem do panelu admina (fruits/twofactor.py).
TWO_FACTOR_REQUIRED_FOR_STAFF = os.environ.get("DJANGO_2FA_STAFF", "1") == "1"
TWO_FACTOR_ISSUER = os.environ.get("DJANGO_2FA_ISSUER", "Owocownik")

# Kontakt do zgłaszania podatności (/.well-known/security.txt, RFC 9116).
SECURITY_CONTACT = os.environ.get("DJANGO_SECURITY_CONTACT", "https://github.com/hbrt-pwr/owoce/security/advisories/new")

# Sesje trzymane w bazie danych, ważne 2 tygodnie. Baza jest wspólna dla wszystkich instancji,
# więc load balancer nie potrzebuje „sticky sessions” – każde zapytanie może trafić gdziekolwiek.
SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
# Monitoring sesji (fruits/sessions.py): wylogowanie po bezczynności – admin po 30 min, reszta po 3 dniach.
SESSION_IDLE_TIMEOUT = int(os.environ.get("DJANGO_SESSION_IDLE", str(60 * 60 * 24 * 3)))
SESSION_IDLE_TIMEOUT_STAFF = int(os.environ.get("DJANGO_SESSION_IDLE_STAFF", str(60 * 30)))
# Sesja przypięta do przeglądarki (User-Agent z chwili logowania) – inne UA = podejrzenie kradzieży ciasteczka.
SESSION_BIND_USER_AGENT = os.environ.get("DJANGO_SESSION_BIND_UA", "1") == "1"
# Token CSRF czyta tylko serwer (skrypty biorą go z ukrytego pola formularza), więc JS nie musi mieć dostępu do ciasteczka.
CSRF_COOKIE_HTTPONLY = True
CSRF_FAILURE_VIEW = "fruits.security_views.csrf_failure"

# Nagłówki bezpieczeństwa (Django + fruits/headers.py).
X_FRAME_OPTIONS = "DENY"  # strony nie da się osadzić w ramce (clickjacking); CSP frame-ancestors robi to samo
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"  # adres naszej strony nie wycieka do innych serwisów
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
PERMISSIONS_POLICY = ", ".join(f"{feature}=()" for feature in (
    "accelerometer", "browsing-topics", "camera", "display-capture", "geolocation", "gyroscope",
    "magnetometer", "microphone", "payment", "usb",
))
# Maksymalna liczba pól w formularzu (domyślnie 1000) – mniej pracy przy złośliwie rozdmuchanych formularzach.
DATA_UPLOAD_MAX_NUMBER_FIELDS = 500

# E-maile (link „Nie pamiętasz hasła?”). Serwer SMTP ze zmiennych środowiskowych; hasło SMTP trzymamy
# w sekrecie Container Apps. Bez EMAIL_HOST wiadomości trafiają na standardowe wyjście – lokalnie link
# do resetu widać w terminalu runserver, w Azure w logach aplikacji (nikt go nie dostanie mailem).
if os.environ.get("EMAIL_HOST"):
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = os.environ["EMAIL_HOST"]
    EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
    EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
    EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
    EMAIL_USE_SSL = EMAIL_PORT == 465  # 465 = SSL od początku, 587 = STARTTLS
    EMAIL_USE_TLS = not EMAIL_USE_SSL
    EMAIL_TIMEOUT = 15
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = os.environ.get("DJANGO_DEFAULT_FROM_EMAIL", "Owocownik <kontakt@owocownik.pl>")
# Link „Nie pamiętasz hasła?” jest ważny godzinę (domyślnie w Django 3 dni).
PASSWORD_RESET_TIMEOUT = 60 * 60
# Link potwierdzający adres e-mail po rejestracji – ważny dobę, potem niepotwierdzone konto jest usuwane.
ACCOUNT_CONFIRMATION_TIMEOUT = 60 * 60 * 24

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "home"

LANGUAGE_CODE = "pl"
TIME_ZONE = "Europe/Warsaw"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"  # wynik collectstatic (budowany w obrazie Dockera)

# Zdjęcia owoców wgrywane przez panel admina. Lokalnie folder media/, w chmurze Azure Blob Storage –
# instancje za load balancerem nie mają wspólnego dysku, a zdjęcie wgrane na jednej musi być widoczne na wszystkich.
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# WhiteNoise domyślnie dodaje do plików statycznych Access-Control-Allow-Origin: * (dla CDN) – nie używamy go.
WHITENOISE_ALLOW_ALL_ORIGINS = False

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if DEBUG
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}
if os.environ.get("AZURE_ACCOUNT_NAME"):
    azure_options = {
        "account_name": os.environ["AZURE_ACCOUNT_NAME"],
        "azure_container": os.environ.get("AZURE_CONTAINER", "media"),
        "overwrite_files": False,
        # Pliki mają unikalne nazwy i nie są nadpisywane, więc przeglądarka może je trzymać tydzień.
        "cache_control": "public, max-age=604800",
    }
    if os.environ.get("AZURE_ACCOUNT_KEY"):
        azure_options["account_key"] = os.environ["AZURE_ACCOUNT_KEY"]
    else:
        # Bez klucza: aplikacja loguje się do Storage swoją tożsamością zarządzaną (Managed Identity)
        # z rolą „Storage Blob Data Contributor” – w Azure nie ma żadnego klucza do przechowywania.
        from azure.identity import DefaultAzureCredential

        azure_options["token_credential"] = DefaultAzureCredential()
    STORAGES["default"] = {"BACKEND": "storages.backends.azure_storage.AzureStorage", "OPTIONS": azure_options}

# Content-Security-Policy: wszystko tylko z naszej domeny, zdjęcia też z Azure Blob Storage.
# Bez 'unsafe-inline' – w szablonach nie ma wbudowanych skryptów ani stylów.
CSP_IMG_SOURCES = ["'self'", "data:"]
if os.environ.get("AZURE_ACCOUNT_NAME"):
    CSP_IMG_SOURCES.append(f"https://{os.environ['AZURE_ACCOUNT_NAME']}.blob.core.windows.net")
CSP_IMG_SOURCES += env_list("DJANGO_CSP_IMG_EXTRA")
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    f"img-src {' '.join(CSP_IMG_SOURCES)}",
    "font-src 'self'",
    "connect-src 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
    "report-uri /bezpieczenstwo/csp-raport/",
] + ([] if DEBUG else ["upgrade-insecure-requests"]))

# --- Aplikacja za load balancerem, który kończy TLS ---
# Certyfikat jest na load balancerze (nie na serwerze aplikacji). Do aplikacji ruch idzie już po HTTP
# w sieci prywatnej, a load balancer dopisuje X-Forwarded-Proto: https i X-Forwarded-Host.
# Ufamy tym nagłówkom tylko dlatego, że aplikacja nie jest wystawiona do internetu bezpośrednio.
if os.environ.get("DJANGO_BEHIND_PROXY", "0" if DEBUG else "1") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True
    # Adres klienta dla limitu żądań: ostatni wpis X-Forwarded-For (dopisany przez ingress).
    RATELIMIT_USE_X_FORWARDED_FOR = True

if not DEBUG:
    # Przeglądarka zawsze rozmawia z nami po HTTPS (przekierowanie HTTP -> HTTPS robi load balancer).
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    # Prefiks __Host-: przeglądarka przyjmie ciasteczko tylko z HTTPS, bez atrybutu Domain i dla całej strony –
    # subdomena (np. przejęta) nie podrzuci nam własnej sesji ani tokenu CSRF.
    SESSION_COOKIE_NAME = "__Host-sessionid"
    CSRF_COOKIE_NAME = "__Host-csrftoken"
    # HSTS: przeglądarka przez rok sama zamienia http:// na https:// (w Azure też ustawione zmienną środowiskową).
    SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", str(60 * 60 * 24 * 365)))
    SECURE_CONTENT_TYPE_NOSNIFF = True
    # CI uruchamia `check --deploy` i traktuje ostrzeżenia jak błędy. Te trzy pomijamy świadomie: W005 i W021 to HSTS
    # dla subdomen i preload (wymuszałyby HTTPS na każdej przyszłej subdomenie), a W008 to przekierowanie
    # HTTP -> HTTPS, które robi load balancer.
    SILENCED_SYSTEM_CHECKS = ["security.W005", "security.W008", "security.W021"]

# Logi na standardowe wyjście – zbiera je platforma (Azure Monitor / Log Analytics), a nie plik na instancji.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"simple": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "simple"}},
    "root": {"handlers": ["console"], "level": os.environ.get("DJANGO_LOG_LEVEL", "INFO")},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
