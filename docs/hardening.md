# Hardening – wybrane dobre praktyki bezpieczeństwa

Zadanie: zaimplementować wybrane best practices / hardening i pokazać, że działają.
Wybraliśmy trzy obszary, których jeszcze nie pokrywały poprzednie etapy (L7: WAF, limity, nagłówki, sesje, dziennik):

| # | Praktyka | Problem, który rozwiązuje | Źródło zalecenia | Gdzie w kodzie |
|---|---|---|---|---|
| 1 | **Logowanie dwuetapowe (2FA, TOTP)** – obowiązkowe dla administratorów | wykradzione hasło admina = pełny panel, łącznie z blokadami i dziennikiem | OWASP ASVS 5.0: 6.3.3, 6.5.1–6.5.5 | `fruits/twofactor.py`, `fruits/security_views.py` |
| 2 | **Najmniejsze uprawnienia w bazie** – osobne konto aplikacji | aplikacja łączyła się kontem administratora PostgreSQL; udane SQL injection mogłoby usuwać tabele i zakładać konta | OWASP ASVS 5.0: 13.2.1, 13.2.2 | `fruits/dbaccess.py`, `deploy/azure/9-konto-bazy.ps1` |
| 3 | **Odrzucanie haseł z wycieków** (Have I Been Pwned, k-anonimowość) | polityka znaków przepuszcza np. `Owocownik2024!`, a takie hasła padają pierwsze przy credential stuffing | OWASP ASVS 5.0: 6.2.12, 6.2.4; NIST SP 800-63B | `fruits/validators.py` |
| + | `/.well-known/security.txt` | brak wskazanego kontaktu do zgłaszania podatności | RFC 9116 | `fruits/security_views.py` |

Zgodność zmierzyliśmy dwoma benchmarkami – **CIS Docker Benchmark v1.6.0** (automatycznie w CI) i **OWASP ASVS 5.0**
(lista kontrolna) – rozdział 5. `manage.py check --deploy` (kontrola ustawień produkcyjnych Django) działało w CI już wcześniej – ostrzeżenia są tam
traktowane jak błędy.

## 1. Logowanie dwuetapowe (2FA)

**Jak działa**
- Po poprawnym haśle sesja jest „zalogowana do połowy”. `TwoFactorMiddleware` przepuszcza tylko stronę z kodem
  (`/konto/2fa/`), konfigurację 2FA i wylogowanie. Panel admina, panel bezpieczeństwa i reszta serwisu czekają na kod.
- **Administratorzy (`is_staff`) muszą mieć 2FA.** Admin bez 2FA przy pierwszym logowaniu trafia na konfigurację:
  kod QR do zeskanowania (Google / Microsoft Authenticator, Aegis…), potwierdzenie pierwszym kodem, 10 kodów zapasowych.
  Zwykły użytkownik może włączyć 2FA sam na stronie **Bezpieczeństwo konta** (i wyłączyć, podając kod).
- TOTP według RFC 6238: kod ważny 30 s (± jedno okno na rozjechany zegar telefonu), **każdy kod działa tylko raz**
  (`last_step`, warunek w samym `UPDATE` – podsłuchany kod nie zadziała w drugiej przeglądarce).
- **Kody zapasowe** (10, każdy jednorazowy) na wypadek utraty telefonu – w bazie przechowywane jak hasła: PBKDF2-SHA256 z osobną solą dla każdego kodu (ASVS 6.5.2).
- **Zgadywanie kodu:** 5 błędnych kodów z rzędu → wylogowanie (trzeba znowu podać hasło), do tego limit 10 prób
  na 5 min na konto (`ratelimit.POST_LIMITS`). Każdy błędny kod trafia do dziennika.
- **Zgubiony telefon:** superużytkownik → Użytkownicy → akcja „Resetuj 2FA (zgubiony telefon) i wyloguj”.
  Awaryjnie (jedyny admin bez telefonu i kodów): portal Azure → aplikacja → Konsola → `python manage.py reset_2fa <konto>`.
- Dziennik zdarzeń: włączenie / wyłączenie 2FA, poprawny i błędny kod, wylogowanie po błędnych kodach, użycie kodu
  zapasowego, nowe kody, reset przez admina. Panel bezpieczeństwa pokazuje, ilu administratorów ma 2FA.
- Algorytm TOTP to kilkanaście linii z biblioteki standardowej; kod QR rysuje `segno` (czysty Python, SVG – zgodny z CSP).

**Ograniczenie:** pierwsze włączenie 2FA odbywa się po samym haśle – kto zna hasło admina, zanim ten włączy 2FA,
mógłby podpiąć swój telefon. Dlatego zdarzenie „włączenie 2FA” jest w dzienniku, a wszyscy obecni administratorzy
powinni włączyć 2FA zaraz po wdrożeniu.

## 2. Najmniejsze uprawnienia w bazie danych

**Było:** aplikacja i migracje łączyły się tym samym kontem administratora serwera PostgreSQL (`owoceadmin`).

**Jest:**

| Konto | Kto go używa | Co może |
|---|---|---|
| `owoceadmin` (administrator) | tylko zadanie migracji `owoce-init` przy wdrożeniu | wszystko: tabele, migracje, zakładanie kont |
| `owoce_app` | aplikacja (każda instancja) | wyłącznie `SELECT / INSERT / UPDATE / DELETE` na danych; bez `CREATE / ALTER / DROP / TRUNCATE`, bez zakładania kont, bez dostępu do `django_migrations`, maks. 30 połączeń |

- Konto zakłada `manage.py app_db_role` (`fruits/dbaccess.py`), wołane przez `init_db` przy **każdym** wdrożeniu,
  gdy zadanie ma `DJANGO_APP_DB_USER` i `DJANGO_APP_DB_PASSWORD`. Tabele z przyszłych migracji dostają prawa same
  (`ALTER DEFAULT PRIVILEGES`).
- Hasło trafia do bazy jako skrót **SCRAM-SHA-256** policzony w aplikacji – jawne hasło nie pojawia się w treści
  zapytania ani w logach serwera bazy.
- Panel **Bezpieczeństwo → Konfiguracja ochrony → „Konto bazy aplikacji”** sam sprawdza, czy konto jest ograniczone
  (superużytkownik, członek `azure_pg_admin`, prawo tworzenia tabel lub kont, właściciel tabel → ✘).

**Włączenie w Azure (raz, po wdrożeniu tej zmiany)** – potrzebne Azure CLI (`az login`):

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\azure\9-konto-bazy.ps1        # produkcja
powershell -ExecutionPolicy Bypass -File .\deploy\azure\9-konto-bazy.ps1 -Dev   # dev.owocownik.pl
```

Skrypt losuje hasło (nigdzie go nie wyświetla), ustawia je w sekretach zadania migracji, uruchamia zadanie (zakłada
konto), przełącza sekret `database-url` aplikacji na nowe konto i tworzy nową rewizję. Jeśli `/healthz/` albo strona
główna nie działają z nowym kontem, sam przywraca poprzedni adres bazy. Ponowne uruchomienie = rotacja hasła.

## 3. Hasła z wycieków danych

- Nowy walidator `PwnedPasswordValidator` w `AUTH_PASSWORD_VALIDATORS` – działa wszędzie, gdzie ustawia się hasło:
  rejestracja, zmiana hasła, reset hasła, panel admina.
- **k-anonimowość:** liczymy SHA-1 hasła i wysyłamy do `api.pwnedpasswords.com` tylko **5 pierwszych znaków**
  skrótu. Serwis zwraca kilkaset pasujących końcówek (z nagłówkiem `Add-Padding` – dopełnione fałszywymi wpisami),
  a porównanie robimy u siebie. Ani hasło, ani pełny skrót nie opuszczają serwera.
- Awaria serwisu (brak sieci, timeout 3 s) nie blokuje rejestracji – hasło przechodzi, w logach zostaje ostrzeżenie.
- Lista wymogów odhaczana na żywo nie pyta serwisu przy każdym znaku – ten punkt sprawdzamy po wysłaniu formularza.
- Wyłączenie: `DJANGO_PWNED_CHECK=0` (tak działa skan DAST w CI i `manage.py test`).

## 4. security.txt

`https://owocownik.pl/.well-known/security.txt` – kontakt do zgłaszania podatności (formularz „Report a vulnerability”
na GitHubie, zmienna `DJANGO_SECURITY_CONTACT`), data ważności, preferowane języki.

## 5. Benchmarki – pomiar zgodności

### CIS Docker Benchmark v1.6.0 (obraz kontenera)

Mierzy Trivy (`--compliance docker-cis-1.6.0`) w kroku CI „Obraz Docker” przy każdym PR – niespełniona kontrola
automatyczna zatrzymuje CI. Kontrole „Manual” benchmark zostawia człowiekowi, więc opisujemy je niżej.

| Kontrola | Przed | Po | Jak |
|---|---|---|---|
| 4.1 Użytkownik w kontenerze (nie root) | ✔ | ✔ | `USER app` (uid 10001) |
| 4.2 Zaufany obraz bazowy *(manual)* | ✔ | ✔ | oficjalny `python:3.12-slim`, aktualizowany przez Dependabota |
| 4.3 Bez zbędnych pakietów *(manual)* | ✔ | ✔ | obraz `slim`, `--no-install-recommends`, bez kompilatorów |
| 4.4 Łatki bezpieczeństwa | ✔ | ✔ | `apt-get upgrade` przy budowie; Grype i Trivy blokują podatności z poprawką |
| 4.5 Docker Content Trust *(manual)* | ✘ | ✘ | nie dotyczy Azure Container Registry w tym projekcie – obraz przypięty skrótem SHA w CD |
| 4.6 HEALTHCHECK w obrazie | ✘ | ✔ | `HEALTHCHECK` → `/healthz/` (nowe) |
| 4.7 `update` nie samodzielnie | ✔ | ✔ | `apt-get update && apt-get upgrade` w jednej warstwie |
| 4.8 Bez bitów setuid/setgid *(manual)* | ✘ | ✔ | `find / -perm /6000 -exec chmod a-s` (nowe) |
| 4.9 COPY zamiast ADD | ✔ | ✔ | tylko `COPY` |
| 4.10 Brak sekretów w obrazie | ✔ | ✔ | Trivy + Gitleaks skanują obraz |
| 4.11 / 4.12 Weryfikowane pakiety i podpisy *(manual)* | ✔ / ✘ | ✔ / ✘ | pip i apt z oficjalnych repozytoriów; podpisywania obrazów nie wdrażaliśmy |

### OWASP ASVS 5.0, poziom 2 (wybrane wymagania, których dotyczy etap)

| Wymaganie | Poziom | Przed | Po | Dowód |
|---|---|---|---|---|
| 6.2.1 Hasło min. 8 znaków | L1 | ✔ | ✔ | `MinimumLengthValidator` (10) |
| 6.2.4 Sprawdzenie listy popularnych haseł | L1 | ✘ | ✔ | `CommonPasswordValidator` (20 000 haseł, działa bez internetu) |
| 6.2.5 Bez reguł składu hasła | L1 | ✘ | ✘ | świadome odstępstwo: reguły znaków były wymaganiem wcześniejszego etapu |
| 6.2.12 Sprawdzenie haseł z wycieków | L2 | ✘ | ✔ | `PwnedPasswordValidator`, test `PwnedPasswordTests` |
| 6.3.1 Ochrona przed brute force | L1 | ✔ | ✔ | limity logowania (L7) + limit i wylogowanie po 5 błędnych kodach 2FA |
| 6.3.3 Uwierzytelnianie wieloskładnikowe | L2 | ✘ | ◐ | 2FA obowiązkowe dla administratorów, dobrowolne dla użytkowników |
| 6.5.1 Kod jednorazowy (TOTP, kody zapasowe) | L2 | – | ✔ | `last_step`, usuwanie zużytego kodu; testy powtórzenia |
| 6.5.2 Kody zapasowe hashowane z solą | L2 | – | ✔ | PBKDF2-SHA256, osobna sól |
| 6.5.3 Sekrety z bezpiecznego generatora | L2 | – | ✔ | moduł `secrets` |
| 6.5.4 Kody zapasowe ≥ 20 bitów entropii | L2 | – | ✔ | 40 bitów |
| 6.5.5 TOTP ważny najwyżej 30 s | L2 | – | ◐ | okres 30 s; przyjmujemy też sąsiednie okno (rozjechany zegar telefonu) |
| 13.2.1 Osobne konta usług, bez wspólnych kont uprzywilejowanych | L2 | ✘ | ✔ | aplikacja `owoce_app`, migracje konto administratora |
| 13.2.2 Najmniejsze uprawnienia w komunikacji z bazą | L2 | ✘ | ✔ | `db_privileges`, test `DatabaseRolePostgresTests` |
| 13.3.1 Sekrety poza kodem | L2 | ✔ | ✔ | sekrety Container Apps, Gitleaks w CI |
| 16.3.1 Logowanie zdarzeń uwierzytelniania (z rodzajem składnika) | L2 | ◐ | ✔ | zdarzenia `2fa_ok`, `2fa_failed`, `2fa_recovery_used`… |

Legenda: ✔ spełnione, ◐ częściowo, ✘ niespełnione, – nie dotyczyło (brak funkcji). Wynik dla tych 15 wymagań:
**przed: 3 ✔, 1 ◐, 6 ✘ (5 nie dotyczyło), po: 12 ✔, 2 ◐, 1 ✘** (świadome odstępstwo 6.2.5).
13.2.1 i 13.2.2 są spełnione w kodzie; na produkcji – po uruchomieniu `deploy/azure/9-konto-bazy.ps1`.

## Zmienne środowiskowe

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `DJANGO_2FA_STAFF` | `1` | 2FA obowiązkowe dla kont z dostępem do panelu |
| `DJANGO_2FA_ISSUER` | `Owocownik` | nazwa w aplikacji uwierzytelniającej |
| `DJANGO_PWNED_CHECK` | `1` (`0` przy testach) | sprawdzanie haseł w wyciekach |
| `DJANGO_PWNED_TIMEOUT` | `3` | limit czasu zapytania (s) |
| `DJANGO_SECURITY_CONTACT` | formularz zgłoszeń na GitHubie | `Contact:` w security.txt |
| `DJANGO_APP_DB_USER` / `DJANGO_APP_DB_PASSWORD` | – | **tylko w zadaniu migracji**: konto bazy aplikacji (ustawia `9-konto-bazy.ps1`) |

## Pokaz na zajęciach

1. **2FA administratora.** Wyloguj się, zaloguj kontem admina samym hasłem i wejdź na `/admin/` → zamiast panelu
   strona „Drugi krok logowania”. Wpisz `000000` → „Nieprawidłowy albo już użyty kod”, wpis „błędny kod 2FA”
   w dzienniku. Wpisz kod z telefonu → panel się otwiera. Pokaż w Dzienniku zdarzeń: logowanie → błędny kod → poprawny kod.
   *(Pierwsza konfiguracja – kod QR i kody zapasowe – zrób przed zajęciami albo pokaż na koncie testowym.)*
2. **Ten sam kod drugi raz.** W drugiej przeglądarce zaloguj to samo konto i wpisz ten sam kod (w ciągu 30 s) → odrzucony.
3. **Najmniejsze uprawnienia w bazie.** Panel **🔒 Bezpieczeństwo → Konfiguracja ochrony**: „Konto bazy aplikacji:
   owoce_app – tylko odczyt i zapis danych ✔”. Portal Azure → aplikacja `owoce` → **Konsola** → `/bin/sh`:
   ```sh
   python manage.py db_privileges
   ```
   Odczyt i zapis danych: DOZWOLONE; `CREATE TABLE`, `ALTER TABLE`, `DROP TABLE`, odczyt historii migracji,
   `CREATE ROLE`: ODMOWA (`permission denied`). Wszystkie próby są cofane (ROLLBACK).
4. **Hasło z wycieku.** Rejestracja z hasłem `Password123!` (spełnia politykę znaków) → „To hasło pojawiło się
   w znanych wyciekach danych (… razy)”. Mocne, losowe hasło przechodzi.
5. **security.txt:** `curl.exe https://owocownik.pl/.well-known/security.txt`.

## Testy

`fruits/tests.py`: `TwoFactorTests` (wektory testowe RFC 6238, wymuszenie dla adminów, jednorazowość kodu,
wylogowanie po 5 błędach, kody zapasowe, reset), `PwnedPasswordTests` (wysyłany jest tylko prefiks skrótu,
dopełnienie, awaria usługi), `DatabaseAccountTests` i `DatabaseRolePostgresTests` (na prawdziwym PostgreSQL w CI:
konto aplikacji czyta i zapisuje dane, a `CREATE` / `DROP` / `ALTER` / `TRUNCATE` / `CREATE ROLE` dostają
`InsufficientPrivilege`), `SecurityTxtTests`.
