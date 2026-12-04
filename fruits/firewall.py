"""Zapora aplikacji: blokady adresów IP + WAF (Web Application Firewall) oparty na regułach.

Kolejność sprawdzania każdego żądania (zanim dotknie sesji, bazy i widoków):
1. Czy adres IP jest na liście blokad (IPBlock – ręczne z panelu admina albo automatyczne)?  → 403
2. Protokół: metoda HTTP, długość adresu, rozmiar treści.                                   → 405 / 414 / 413
3. Reguły WAF (sygnatury ataków) na ścieżce, parametrach, polach formularza i nagłówkach:
   SQL injection, XSS, path traversal, wstrzykiwanie poleceń, Log4Shell, skanowanie podatności, znane skanery.
                                                                                            → 403
Tryby (zmienna DJANGO_WAF): "block" – blokuje (domyślnie), "detect" – tylko zapisuje w dzienniku
(jak DetectionOnly w ModSecurity; używa go skan DAST, żeby sprawdzał samą aplikację), "off" – wyłączony.

Adres, z którego przyszło WAF_BAN_THRESHOLD zablokowanych żądań w ciągu 10 minut, dostaje automatyczną
blokadę na WAF_BAN_SECONDS. Lista blokad jest trzymana w pamięci procesu i odświeżana co BLOCKLIST_TTL sekund,
więc sprawdzenie nie kosztuje zapytania do bazy przy każdym żądaniu.

Hasła i token CSRF nie są sprawdzane (hasło może legalnie zawierać np. ' -- ).
"""
import html
import ipaddress
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import unquote, unquote_plus

from django.conf import settings
from django.core.exceptions import RequestDataTooBig, TooManyFieldsSent
from django.http import HttpResponse
from django.utils import timezone

from .netutil import client_ip

log = logging.getLogger(__name__)

BLOCKLIST_TTL = 30  # s
ALLOWED_METHODS = {"GET", "HEAD", "POST", "OPTIONS"}
MAX_URL_LENGTH = 2048
MAX_BODY = 10 * 1024 * 1024  # 10 MB (zdjęcia wgrywane w panelu admina)
SKIPPED_FIELDS = re.compile(r"pass|csrfmiddlewaretoken", re.I)
STRIKE_WINDOW = 600  # s


@dataclass(frozen=True)
class Rule:
    id: str
    category: str
    description: str
    pattern: re.Pattern
    targets: frozenset  # path, query, body, headers, ua


def _rule(rule_id, category, description, regex, targets):
    return Rule(rule_id, category, description, re.compile(regex, re.I | re.S), frozenset(targets.split()))


ARGS = "query body"
RULES = [
    # --- SQL injection ---
    _rule("SQLI-01", "SQL injection", "UNION SELECT", r"\bunion\b[\s(/*!]+(all\s+|distinct\s+)?select\b", ARGS + " path"),
    _rule("SQLI-02", "SQL injection", "tautologia ' OR 1=1", r"['\"`]\s*\)?\s*(or|and|xor)\s+[\w'\"`]+\s*(=|<>|!=|like|>|<)\s*[\w'\"`(]", ARGS),
    _rule("SQLI-03", "SQL injection", "komentarz kończący zapytanie po cudzysłowie", r"'\s*\)?\s*(--(\s|$)|#|/\*)", ARGS),
    _rule("SQLI-04", "SQL injection", "zapytanie łańcuchowe (; DROP …)",
          r";\s*(drop|delete|insert|update|truncate|alter|create|exec|shutdown|grant)\s", ARGS),
    _rule("SQLI-05", "SQL injection", "opóźnienie czasowe (blind SQLi)", r"\b(pg_sleep|sleep|benchmark)\s*\(|\bwaitfor\s+delay\b", ARGS),
    _rule("SQLI-06", "SQL injection", "odwołanie do katalogu systemowego bazy",
          r"\b(information_schema|pg_catalog|pg_shadow|sysobjects|sqlite_master|mysql\.user)\b", ARGS),
    # --- XSS ---
    _rule("XSS-01", "XSS", "znacznik <script>", r"<\s*/?\s*script\b", ARGS + " path"),
    _rule("XSS-02", "XSS", "adres javascript:/vbscript:", r"\b(javascript|vbscript|livescript)\s*:", ARGS + " path"),
    _rule("XSS-03", "XSS", "atrybut obsługi zdarzenia (onerror= …)",
          r"\bon(error|load|mouse\w+|focus\w*|blur|click|dblclick|submit|change|input|key\w+|toggle|animation\w+|pointer\w+|begin)\s*=",
          ARGS + " path"),
    _rule("XSS-04", "XSS", "niebezpieczny znacznik HTML", r"<\s*(iframe|frame|object|embed|svg|math|meta|base|applet|isindex)\b", ARGS + " path"),
    _rule("XSS-05", "XSS", "odczyt ciasteczek / wywołanie okna", r"document\s*\.\s*(cookie|domain|write)|\b(alert|prompt)\s*[(`]", ARGS + " path"),
    _rule("XSS-06", "XSS", "data:text/html / expression()", r"data\s*:\s*text/html|expression\s*\(", ARGS),
    # --- path traversal / LFI ---
    _rule("LFI-01", "path traversal", "wyjście z katalogu ../", r"(\.\.[/\\])|([/\\]\.\.($|[/\\]))", "path query"),
    _rule("LFI-02", "path traversal", "pliki systemowe",
          r"/etc/(passwd|shadow|hosts|group)|c:\\+windows|\bboot\.ini\b|\bwin\.ini\b|/proc/self/", "path " + ARGS),
    # --- wstrzykiwanie poleceń ---
    _rule("CMD-01", "command injection", "polecenie powłoki po ; | &",
          r"(;|\|\|?|&&)\s*(cat|ls|id|whoami|uname|wget|curl|nc|ncat|bash|sh|ping|powershell|cmd(\.exe)?|python3?|perl)(\s|$)", ARGS),
    _rule("CMD-02", "command injection", "podstawienie polecenia $( )", r"\$\(\s*\w+[^)]*\)", ARGS),
    _rule("RCE-01", "Log4Shell / JNDI", "wyrażenie ${jndi:…}", r"\$\{\s*(jndi|env|sys|java)\s*:", ARGS + " headers ua path"),
    # --- skanowanie podatności ---
    _rule("SCAN-01", "skanowanie", "szukanie plików konfiguracyjnych i kopii",
          r"/\.(env|git|svn|hg|htaccess|htpasswd|aws|ssh|docker)(/|$)|\.(bak|old|orig|swp|sql|tar|tgz|zip|7z|rar)$", "path"),
    _rule("SCAN-02", "skanowanie", "szukanie aplikacji, których tu nie ma (WordPress, PHP …)",
          r"\.(php\d?|asp|aspx|jsp|cgi|pl)(/|$)|/(wp-admin|wp-login|wp-content|wp-includes|xmlrpc|phpmyadmin|pma|cgi-bin|actuator|"
          r"server-status|vendor/phpunit|boaform|hnap1|manager/html|solr|console)(/|$)", "path"),
    _rule("SCAN-03", "skanowanie", "znane narzędzie do skanowania (User-Agent)",
          r"sqlmap|nikto|nmap|masscan|acunetix|nessus|openvas|dirbuster|gobuster|\bdirb\b|wpscan|zgrab|nuclei|hydra|w3af|arachni|"
          r"netsparker|havij|feroxbuster|\bffuf\b|wfuzz|commix|xsstrike", "ua"),
]

# --- lista blokad IP w pamięci procesu ---
_blocklist = {"loaded_at": 0.0, "entries": []}
_blocklist_lock = threading.Lock()


def invalidate_blocklist():
    _blocklist["loaded_at"] = 0.0


def _load_blocklist():
    from .models import IPBlock

    entries = []
    now = timezone.now()
    for block in IPBlock.objects.filter(expires_at__isnull=True) | IPBlock.objects.filter(expires_at__gt=now):
        try:
            entries.append((ipaddress.ip_network(block.network, strict=False), block.pk, block.expires_at))
        except ValueError:
            continue
    return entries


def find_block(ip):
    """Aktywna blokada obejmująca adres (krotka: sieć, id, wygasa) albo None."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if time.monotonic() - _blocklist["loaded_at"] > BLOCKLIST_TTL:
        with _blocklist_lock:
            if time.monotonic() - _blocklist["loaded_at"] > BLOCKLIST_TTL:
                _blocklist["entries"] = _load_blocklist()
                _blocklist["loaded_at"] = time.monotonic()
    now = timezone.now()
    for network, pk, expires in _blocklist["entries"]:
        if addr.version == network.version and addr in network and (expires is None or expires > now):
            return network, pk, expires
    return None


def ban_ip(ip, reason, seconds, automatic=True, user=None):
    """Zakłada blokadę adresu (jeśli jeszcze nie ma aktywnej). Zwraca True, gdy powstała nowa."""
    from .models import IPBlock

    try:
        network = str(ipaddress.ip_network(ip, strict=False))
    except ValueError:
        return False
    now = timezone.now()
    active = IPBlock.objects.filter(network=network).filter(expires_at__isnull=True) | \
        IPBlock.objects.filter(network=network, expires_at__gt=now)
    if active.exists():
        return False
    IPBlock.objects.create(network=network, reason=reason[:200], automatic=automatic, created_by=user,
                           expires_at=now + timedelta(seconds=seconds) if seconds else None)
    invalidate_blocklist()
    return True


# --- WAF ---
def _normalize(value):
    """Dekodowanie warstw, którymi atakujący ukrywa ładunek: %xx (dwukrotnie), encje HTML, komentarze SQL."""
    value = unquote_plus(unquote(value))
    value = html.unescape(value)
    value = re.sub(r"/\*.*?\*/", " ", value)  # UNION/**/SELECT
    return value.replace("\x00", "")


def _inputs(request):
    """Pary (cel, nazwa, wartość) do sprawdzenia."""
    yield "path", "ścieżka", _normalize(request.path)
    for name, values in request.GET.lists():
        yield "query", f"parametr {name[:40]}", _normalize(name)
        for value in values:
            yield "query", f"parametr {name[:40]}", _normalize(value)
    if request.method == "POST" and request.content_type in ("application/x-www-form-urlencoded", "multipart/form-data"):
        for name, values in request.POST.lists():
            if SKIPPED_FIELDS.search(name):
                continue
            for value in values:
                yield "body", f"pole {name[:40]}", _normalize(value)
    yield "ua", "User-Agent", request.META.get("HTTP_USER_AGENT", "")
    for header in ("HTTP_REFERER", "HTTP_X_API_VERSION", "HTTP_X_FORWARDED_HOST", "HTTP_ACCEPT_LANGUAGE"):
        if header in request.META:
            yield "headers", header[5:].replace("_", "-").title(), _normalize(request.META[header])


def inspect(request):
    """Pierwsza pasująca reguła: (Rule, gdzie, fragment) albo None."""
    for target, where, value in _inputs(request):
        if not value:
            continue
        for rule in RULES:
            if target in rule.targets:
                match = rule.pattern.search(value)
                if match:
                    start = max(0, match.start() - 20)
                    return rule, where, value[start:match.end() + 20][:120]
    return None


def _protocol_violation(request):
    """(status, opis) przy żądaniu łamiącym podstawowe zasady protokołu, inaczej None."""
    if request.method not in ALLOWED_METHODS:
        return 405, f"niedozwolona metoda {request.method[:10]}"
    if len(request.get_full_path()) > MAX_URL_LENGTH:
        return 414, "zbyt długi adres"
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return 400, "niepoprawny nagłówek Content-Length"
    if length > MAX_BODY:
        return 413, "zbyt duża treść żądania"
    return None


def _blocked_response(status, ref, text):
    body = (f"<!doctype html><html lang=\"pl\"><meta charset=\"utf-8\"><title>Żądanie zablokowane – Owocownik</title>"
            f"<h1>Żądanie zablokowane</h1><p>{html.escape(text)}</p>"
            f"<p>Identyfikator zdarzenia: <code>{ref}</code> – podaj go administratorowi, jeśli to pomyłka.</p></html>")
    response = HttpResponse(body, status=status, content_type="text/html; charset=utf-8")
    if status == 405:
        response["Allow"] = ", ".join(sorted(ALLOWED_METHODS))
    return response


def _strike(ip):
    """Zalicza zablokowane żądanie; po przekroczeniu progu banuje adres."""
    from . import audit
    from .ratelimit import shared_add

    threshold = getattr(settings, "WAF_BAN_THRESHOLD", 20)
    count = shared_add(f"waf-strikes:{ip}:{int(time.time() // STRIKE_WINDOW)}", 1, STRIKE_WINDOW)
    if count >= threshold:
        seconds = getattr(settings, "WAF_BAN_SECONDS", 3600)
        if ban_ip(ip, f"WAF: {count} zablokowanych żądań w {STRIKE_WINDOW // 60} min", seconds):
            audit.log_event(audit.Kind.AUTO_BAN, None, ip_adres=ip, powod="WAF", na_minut=seconds // 60)
            log.error("Automatyczna blokada IP %s (WAF)", ip)


class FirewallMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        mode = getattr(settings, "WAF_MODE", "block")
        if mode == "off":
            return self.get_response(request)
        from . import audit

        ip = client_ip(request)
        block = find_block(ip)
        if block is not None:
            audit.log_event(audit.Kind.BLOCKED_IP_REQUEST, request, throttle=ip, blokada=str(block[0]))
            return _blocked_response(403, "IP-BLOCK", "Twój adres IP jest zablokowany.")

        violation = _protocol_violation(request)
        if violation is not None:
            status, text = violation
            ref = uuid.uuid4().hex[:12]
            audit.log_event(audit.Kind.WAF_BLOCK, request, throttle=f"{ip}:proto", ref=ref, regula="PROTO", opis=text)
            return _blocked_response(status, ref, text)

        try:
            hit = inspect(request)
        except (RequestDataTooBig, TooManyFieldsSent):
            return _blocked_response(413, "SIZE", "Zbyt duży formularz.")
        if hit is not None:
            rule, where, fragment = hit
            ref = uuid.uuid4().hex[:12]
            kind = audit.Kind.WAF_BLOCK if mode == "block" else audit.Kind.WAF_DETECT
            audit.log_event(kind, request, throttle=f"{ip}:{rule.id}", ref=ref, regula=rule.id, kategoria=rule.category,
                            opis=rule.description, gdzie=where, fragment=fragment)
            if mode == "block":
                try:
                    _strike(ip)
                except Exception:
                    log.exception("WAF: nie udało się policzyć blokady")
                return _blocked_response(403, ref, f"Zapora aplikacji (WAF) wykryła w żądaniu wzorzec ataku: {rule.category}.")
        return self.get_response(request)
