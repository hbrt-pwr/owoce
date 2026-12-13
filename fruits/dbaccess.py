"""Zasada najmniejszych uprawnień w bazie danych: osobne konto PostgreSQL dla aplikacji.

Dotąd aplikacja łączyła się kontem administratora serwera bazy (to samo, które tworzy tabele w migracjach).
Udane SQL injection albo przejęty kontener dawałyby wtedy pełną władzę nad bazą: usuwanie tabel, zmianę ich
struktury, zakładanie nowych kont. Teraz:

- konto administratora ma tylko zadanie migracji przy wdrożeniu (Container Apps Job `owoce-init`),
- aplikacja łączy się kontem `owoce_app`, które może wyłącznie czytać i zmieniać DANE w istniejących tabelach
  (SELECT / INSERT / UPDATE / DELETE). Nie może tworzyć, zmieniać ani usuwać tabel, zakładać kont,
  nie widzi historii migracji i ma limit równoczesnych połączeń.

Konto zakłada i aktualizuje `manage.py app_db_role` (wołane przez `init_db` przy każdym wdrożeniu, jeśli zadanie ma
ustawione DJANGO_APP_DB_USER i DJANGO_APP_DB_PASSWORD) – uprawnienia do tabel z nowych migracji nadaje się same
(ALTER DEFAULT PRIVILEGES). Hasło trafia do bazy od razu jako skrót SCRAM-SHA-256 liczony tutaj, więc jawne hasło
nie pojawia się w treści zapytania ani w logach serwera bazy.
"""
import base64
import hashlib
import hmac
import os
import re

from django.db import DatabaseError, connection, transaction

ROLE_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
CONNECTION_LIMIT = 30  # 4 instancje × 3 procesy gunicorna = 12 połączeń; zapas na restart, ale nie na zalew
DATA_PRIVILEGES = "SELECT, INSERT, UPDATE, DELETE"
HIDDEN_TABLES = ("django_migrations",)  # aplikacja nie musi znać ani zmieniać historii migracji


def scram_sha256(password, salt=None, iterations=4096):
    """Skrót hasła w formacie, który PostgreSQL przyjmuje w CREATE/ALTER ROLE … PASSWORD (RFC 5802 / 7677)."""
    salt = salt or os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def _q(name):
    return connection.ops.quote_name(name)


def ensure_app_role(role, password, out=print):
    """Zakłada albo aktualizuje konto aplikacji i nadaje mu wyłącznie prawa do danych w tej bazie.

    Uruchamiać kontem właściciela tabel (administrator, zadanie migracji). Można wielokrotnie.
    """
    if connection.vendor != "postgresql":
        raise RuntimeError("Osobne konto bazy dotyczy tylko PostgreSQL (lokalny SQLite nie ma kont).")
    if not ROLE_RE.match(role):
        raise ValueError("Nazwa konta: małe litery, cyfry i _, do 63 znaków.")
    if len(password) < 20:
        raise ValueError("Hasło konta aplikacji musi mieć co najmniej 20 znaków.")
    verifier = scram_sha256(password)
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("SELECT current_user")
        owner = cur.fetchone()[0]
        if owner == role:
            raise RuntimeError("Konto aplikacji zakłada się kontem administratora, a nie samym sobą.")
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
        verb = "ALTER" if cur.fetchone() else "CREATE"
        # Bez SUPERUSER / CREATEDB / CREATEROLE (domyślnie i tak ich nie ma; sprawdzamy to niżej).
        cur.execute(f"{verb} ROLE {_q(role)} WITH LOGIN CONNECTION LIMIT {CONNECTION_LIMIT} PASSWORD %s", [verifier])
        out(f"{'Zaktualizowano' if verb == 'ALTER' else 'Utworzono'} konto bazy {role}.")

        cur.execute(f"GRANT USAGE ON SCHEMA public TO {_q(role)}")
        cur.execute(f"GRANT {DATA_PRIVILEGES} ON ALL TABLES IN SCHEMA public TO {_q(role)}")
        cur.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {_q(role)}")
        # Tabele i sekwencje z przyszłych migracji (tworzy je właściciel) dostaną te same prawa automatycznie.
        cur.execute(f"ALTER DEFAULT PRIVILEGES FOR ROLE {_q(owner)} IN SCHEMA public "
                    f"GRANT {DATA_PRIVILEGES} ON TABLES TO {_q(role)}")
        cur.execute(f"ALTER DEFAULT PRIVILEGES FOR ROLE {_q(owner)} IN SCHEMA public "
                    f"GRANT USAGE, SELECT ON SEQUENCES TO {_q(role)}")
        for table in HIDDEN_TABLES:
            cur.execute("SELECT to_regclass(%s)", [f"public.{table}"])
            if cur.fetchone()[0]:
                cur.execute(f"REVOKE ALL ON {_q(table)} FROM {_q(role)}")
        out(f"Prawa {role}: {DATA_PRIVILEGES} na danych, bez tworzenia i usuwania tabel, bez {', '.join(HIDDEN_TABLES)}.")

        cur.execute("SELECT rolsuper, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = %s", [role])
        if any(cur.fetchone()):
            raise RuntimeError(f"Konto {role} ma uprawnienia administracyjne (SUPERUSER / CREATEROLE / CREATEDB) – "
                               "odbierz je ręcznie, aplikacja nie powinna z niego korzystać.")


def account_status():
    """Jakim kontem łączy się aplikacja i czy ma ograniczone uprawnienia (panel bezpieczeństwa, db_privileges)."""
    if connection.vendor != "postgresql":
        return {"vendor": connection.vendor, "user": None, "limited": None, "problems": []}
    with connection.cursor() as cur:
        cur.execute("""
            SELECT current_user, r.rolsuper, r.rolcreaterole, r.rolcreatedb, has_schema_privilege('public', 'CREATE'),
                   (SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tableowner = current_user),
                   EXISTS (SELECT 1 FROM pg_roles a WHERE a.rolname = 'azure_pg_admin'
                           AND pg_has_role(current_user, a.oid, 'MEMBER'))
            FROM pg_roles r WHERE r.rolname = current_user
        """)
        user, superuser, createrole, createdb, create_in_schema, owned_tables, azure_admin = cur.fetchone()
    problems = [text for flag, text in [
        (superuser, "superużytkownik"), (azure_admin, "administrator serwera (azure_pg_admin)"),
        (createrole, "może zakładać konta"), (createdb, "może tworzyć bazy"),
        (create_in_schema, "może tworzyć tabele"), (owned_tables, f"jest właścicielem tabel ({owned_tables})"),
    ] if flag]
    return {"vendor": "postgresql", "user": user, "limited": not problems, "problems": problems}


# Próby do pokazu (manage.py db_privileges): (opis, SQL, czy aplikacja POWINNA móc to zrobić)
PROBES = [
    ("Odczyt danych (SELECT z tabeli owoców)", "SELECT count(*) FROM fruits_fruit", True),
    ("Zapis danych (UPDATE, cofany)", "UPDATE fruits_fruit SET name = name WHERE false", True),
    ("Utworzenie tabeli (CREATE TABLE)", "CREATE TABLE owoce_probe (id int)", False),
    ("Zmiana struktury tabeli (ALTER TABLE)", "ALTER TABLE fruits_fruit ADD COLUMN owoce_probe int", False),
    ("Usunięcie tabeli (DROP TABLE)", "DROP TABLE django_session", False),
    ("Odczyt historii migracji", "SELECT count(*) FROM django_migrations", False),
    ("Założenie konta w bazie (CREATE ROLE)", "CREATE ROLE owoce_probe", False),
]


def run_probes():
    """Wykonuje PROBES w transakcji, która ZAWSZE jest cofana – nawet dozwolona operacja niczego nie zmienia.

    Zwraca listę (opis, czy się udało, czy powinno się udać, komunikat błędu).
    """
    results = []
    with transaction.atomic():
        for label, sql, expected in PROBES:
            try:
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute(sql)
                ok, error = True, ""
            except DatabaseError as exc:
                ok, error = False, str(exc).strip().splitlines()[0][:120]
            results.append((label, ok, expected, error))
        transaction.set_rollback(True)
    return results
