# L7 – Elementy bezpieczeństwa (kod i konfiguracja)

Zakres ustalony na zajęciach:

| Wymaganie | Stan | Gdzie |
|---|---|---|
| Logowanie i wgląd do czynności, użytkowników, możliwość blokowania | ✅ dziennik zdarzeń, monitoring sesji, blokowanie kont i adresów IP | `fruits/audit.py`, `fruits/sessions.py`, `fruits/admin.py`, panel **Admin → Bezpieczeństwo** |
| X-Frame-Options i inne nagłówki bezpieczeństwa | ✅ CSP, HSTS, X-Frame-Options, nosniff, Referrer-Policy, Permissions-Policy, COOP, CORP | `fruits/headers.py`, `config/settings.py` |
| Cache-Control | ✅ no-store dla stron z danymi i błędów, no-cache dla stron publicznych, rok dla plików statycznych | `fruits/headers.py` |
| WAF | ✅ zapora aplikacji (reguły OWASP-owe, tryby block/detect, automatyczne blokady) + blokady IP w ingressie Azure | `fruits/firewall.py`, `deploy/azure/8-ochrona.ps1` |
| Usługi anty-DDoS (rate limiting „od nowa”) | ✅ przebudowany limit żądań: wspólny dla wszystkich instancji, eskalacja do blokady IP; Azure DDoS Protection (infrastruktura) | `fruits/ratelimit.py` |
| CDN | ❌ nie trzeba (ustalenie) | – |
| IPS / IDS | ❌ nie implementujemy (ustalenie) | – |

Na zajęcia: **schemat blokowy** (niżej i `docs/schemat-l7.png`), **implementacja** (ten dokument + kod),
**pokazanie nagłówków** i **odczyt requesta** (rozdział „Pokaz na zajęciach”).

## Schemat blokowy

![Droga żądania przez zabezpieczenia](schemat-l7.png)

```mermaid
flowchart TD
    K[Klient] -->|HTTPS| D[Azure DDoS Protection – L3/L4]
    D --> I[Ingress Container Apps: TLS, HTTP→HTTPS, blokady IP, autoskalowanie 1–4]
    I -->|HTTP + X-Forwarded-For| H{/healthz/?}
    H -->|tak| H200[200 – sonda]
    H -->|nie| B{IP zablokowany?}
    B -->|tak| B403[403]
    B -->|nie| P{WAF: protokół OK?}
    P -->|nie| P4xx[405 / 414 / 413]
    P -->|tak| W{WAF: wzorzec ataku?}
    W -->|tak| W403[403 + dziennik; ≥20 w 10 min → blokada IP 1 h]
    W -->|nie| R{Limit 600/min na IP?}
    R -->|ponad| R429[429; 2× limit lub 3 okna → blokada IP 15 min]
    R -->|w limicie| C{CSRF OK?}
    C -->|nie| C403[403 + dziennik]
    C -->|tak| S{Sesja: ta sama przeglądarka, nie bezczynna?}
    S -->|nie| SL[wylogowanie + dziennik]
    S -->|tak| F{Limit formularza?}
    F -->|ponad| F429[429]
    F -->|w limicie| V[Widok + zapis czynności w dzienniku]
    V --> O[Odpowiedź + nagłówki: CSP, HSTS, XFO, nosniff, Referrer-Policy, Permissions-Policy, COOP, CORP, Cache-Control]
```

Kolejność warstw w aplikacji = kolejność `MIDDLEWARE` w `config/settings.py`. Najtańsze odrzucenia są najwcześniej
(zablokowany adres nie dotyka sesji ani bazy), a nagłówki bezpieczeństwa dokłada pierwsza warstwa, więc mają je
wszystkie odpowiedzi – także 403 z WAF i 429 z limitu.

## 1. Elementy bezpieczeństwa w kodzie

### Dziennik zdarzeń (wgląd do czynności)
`fruits/audit.py`, model `SecurityEvent`. Każdy wpis: czas, rodzaj, użytkownik, IP klienta, User-Agent, metoda, adres,
szczegóły (JSON). Zapis idzie też do logów aplikacji (prefiks `AUDIT`), które zbiera Azure Log Analytics – ślad zostaje,
nawet gdyby ktoś wyczyścił tabelę.

| Grupa | Zdarzenia |
|---|---|
| Konto | logowanie, nieudane logowanie (z nazwą, bez hasła), logowanie na zablokowane konto, wylogowanie, rejestracja, potwierdzenie e-maila, prośba o reset hasła, nowe hasło (reset), zmiana hasła |
| Czynności | zapis oceny, usunięcie oceny, dodanie komentarza, usunięcie komentarza (z treścią i informacją, czy to moderacja) |
| Administracja | zablokowanie / odblokowanie konta, zakończenie sesji, zablokowanie / odblokowanie IP, historia zmian w panelu (Django `LogEntry`) |
| Ataki | WAF – blokada / wykrycie, automatyczna blokada IP, żądanie z zablokowanego IP, przekroczenie limitu, odrzucony formularz (CSRF), naruszenie CSP zgłoszone przez przeglądarkę, podejrzana sesja, wygaśnięcie sesji |

Zdarzenia generowane masowo przez atakującego zapisują się najwyżej raz na minutę na adres i powód – inaczej zalew
żądań zalewałby też bazę. Wpisów nie da się edytować w panelu; usuwać może tylko superużytkownik. Wpisy starsze niż
90 dni usuwa `manage.py security_cleanup` (uruchamiane przy każdym wdrożeniu).

### Monitoring sesji
`fruits/sessions.py`, model `UserSession`.
- Każde logowanie = wpis z IP, przeglądarką, czasem logowania i ostatniej aktywności (odświeżane najwyżej raz na minutę).
- **Wygaszanie po bezczynności**: admin po 30 min, zwykły użytkownik po 3 dniach (`DJANGO_SESSION_IDLE_STAFF`, `DJANGO_SESSION_IDLE`).
- **Wykrywanie przejętego ciasteczka**: sesja jest przypięta do przeglądarki (skrót User-Agenta z chwili logowania).
  Ciasteczko użyte w innej przeglądarce → sesja natychmiast kończona, wpis „podejrzana sesja”. Adresu IP celowo nie
  wiążemy (telefon zmienia IP przy przejściu Wi-Fi ↔ LTE).
- Użytkownik widzi swoje sesje i ostatnie zdarzenia na stronie **Profil → Bezpieczeństwo konta** (`/konto/bezpieczenstwo/`)
  i może wylogować pozostałe urządzenia. Zmiana i reset hasła kończą pozostałe sesje.
- Admin: **Sesje użytkowników** (filtr „aktywne”, akcja „Zakończ zaznaczone sesje”), **Użytkownicy → Wyloguj ze wszystkich urządzeń**.

### Blokowanie
- **Konta**: Użytkownicy → akcja „Zablokuj zaznaczone konta (i wyloguj)” albo odznaczenie „Aktywny” w formularzu.
  Zablokowane konto traci od razu wszystkie sesje; przy próbie logowania (tylko z poprawnym hasłem – bez zdradzania,
  czy konto istnieje) widzi komunikat o blokadzie. Nie da się zablokować siebie ani superużytkownika.
- **Adresy IP i sieci (CIDR)**: Blokady adresów IP (ręcznie, z czasem wygaśnięcia), akcja w dzienniku zdarzeń
  „Zablokuj adresy IP z zaznaczonych zdarzeń”, przycisk przy podejrzanych adresach w panelu Bezpieczeństwo.
  Panel nie pozwala zablokować własnego adresu. Awaryjnie: `manage.py unblock_ip <ip>`.
- **Automatycznie**: WAF i limit żądań (niżej).

### WAF – zapora aplikacji
`fruits/firewall.py`. Sprawdza ścieżkę, parametry, pola formularzy (bez haseł i tokenu CSRF) i wybrane nagłówki
po zdekodowaniu (`%xx` dwukrotnie, encje HTML, komentarze SQL `/**/`).

| Reguły | Przykład zablokowanego żądania |
|---|---|
| SQLI-01…06 – SQL injection | `?q=' OR 1=1 --`, `UNION/**/SELECT`, `pg_sleep(5)`, `information_schema` |
| XSS-01…06 – cross-site scripting | `<script>`, `javascript:`, `onerror=`, `<svg`, `document.cookie` |
| LFI-01…02 – path traversal | `../../etc/passwd` |
| CMD-01…02, RCE-01 – wstrzykiwanie poleceń, Log4Shell | `;cat /etc/hosts`, `$(id)`, `${jndi:ldap://…}` |
| SCAN-01…03 – skanowanie | `/.env`, `/.git/config`, `/wp-login.php`, `*.sql`, User-Agent `sqlmap`, `nikto`, `nuclei`… |
| PROTO – protokół | metoda inna niż GET/HEAD/POST/OPTIONS (405), adres > 2048 znaków (414), treść > 10 MB (413) |

Zablokowane żądanie dostaje 403 z identyfikatorem zdarzenia (ten sam jest w dzienniku – użytkownik może zgłosić pomyłkę).
**20 zablokowanych żądań w 10 min → automatyczna blokada IP na godzinę.** Tryby (`DJANGO_WAF`): `block` (domyślny),
`detect` – tylko zapis w dzienniku (używa go skan DAST w CI, żeby sprawdzał samą aplikację), `off`.

### Anty-DDoS: limity żądań i automatyczne blokady
`fruits/ratelimit.py`. **Dlaczego od nowa:** stary ogólny limit liczył się w pamięci każdego procesu osobno –
przy 3 procesach gunicorna i do 4 instancjach „600/min” wynosiło w praktyce ~7200/min, a autoskalowanie podnosiło
ten próg w trakcie ataku. Przekroczenie nie miało też żadnych skutków poza 429.

Teraz:
- liczniki są **wspólne dla wszystkich procesów i instancji** (tabela `RateCounter`, atomowe `UPDATE count = count + n`);
- ogólny limit **600 żądań/min na IP** – proces dosyła licznik paczkami co 10 żądań (i zawsze tuż przed progiem), więc
  baza dostaje ~10× mniej zapisów, a decyzja jest dokładna;
- limity formularzy: logowanie 50/5 min na IP i 10/5 min na IP+login, rejestracja 20/h, reset hasła 10/h na IP i 3/h na
  e-mail, pozostałe POST-y 60/min;
- **eskalacja**: 2× limit w jednej minucie albo przekroczenie w 3 minutach w ciągu 10 min → **automatyczna blokada IP
  na 15 min**; kolejne żądania odrzuca zapora od razu (lista blokad jest w pamięci procesu, odświeżana co 30 s);
- adres klienta = ostatni wpis `X-Forwarded-For` (dopisany przez ingress – wcześniejszych nie da się podrobić);
- awaria bazy liczników nie blokuje strony (żądanie przechodzi, błąd trafia do logów).

### Pozostałe zabezpieczenia w kodzie (wcześniejsze etapy)
Polityka haseł (min. 10 znaków + 4 klasy znaków), potwierdzanie e-maila, reset hasła z linkiem ważnym 1 h, CSRF na
każdym formularzu, ORM bez surowego SQL, autoescape szablonów, uprawnienia przy usuwaniu ocen i komentarzy, zmniejszanie
wgrywanych zdjęć, odrzucanie bajtu NUL, aplikacja w kontenerze bez roota.

## 2. Konfiguracja aplikacji – połączenie, nagłówki, cache

### Połączenie
- TLS kończy się na ingressie Azure (darmowy certyfikat zarządzany dla owocownik.pl); HTTP → HTTPS robi ingress.
- **HSTS** `max-age=31536000` – przeglądarka przez rok sama używa HTTPS.
- Ciasteczka: `Secure`, `HttpOnly` (sesja i CSRF), `SameSite=Lax`, prefiks **`__Host-`** (`__Host-sessionid`,
  `__Host-csrftoken`) – przeglądarka przyjmie je tylko z HTTPS, bez `Domain`, dla całej strony; subdomena nie podrzuci
  własnej sesji. *Po wdrożeniu wszyscy zostaną jednorazowo wylogowani (zmiana nazwy ciasteczka).*
- Nagłówek `Server: gunicorn` ukryty (`gunicorn.conf.py`) – nie zdradzamy oprogramowania serwera.

### Nagłówki odpowiedzi

| Nagłówek | Wartość | Po co |
|---|---|---|
| `Content-Security-Policy` | `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: https://stowocefr7k2.blob.core.windows.net; …; frame-ancestors 'none'; form-action 'self'; object-src 'none'; base-uri 'self'; upgrade-insecure-requests; report-uri …` | wstrzyknięty skrypt się nie wykona (brak `unsafe-inline` – `onclick` przeniesione do `static/confirm.js`); naruszenia zgłaszane do dziennika |
| `Strict-Transport-Security` | `max-age=31536000` | tylko HTTPS |
| `X-Frame-Options` | `DENY` | brak osadzania w ramce (clickjacking) |
| `X-Content-Type-Options` | `nosniff` | przeglądarka nie zgaduje typu pliku |
| `Referrer-Policy` | `same-origin` | adres naszej strony nie wycieka do innych serwisów |
| `Permissions-Policy` | `camera=(), microphone=(), geolocation=(), payment=(), usb=(), …` | strona nie potrzebuje tych funkcji przeglądarki |
| `Cross-Origin-Opener-Policy` | `same-origin` | izolacja okna od innych stron |
| `Cross-Origin-Resource-Policy` | `same-origin` | inne strony nie osadzą naszych odpowiedzi |
| `X-Permitted-Cross-Domain-Policies` | `none` | zakaz dla starych wtyczek (Flash/PDF) |

### Cache-Control

| Odpowiedź | Cache-Control | Dlaczego |
|---|---|---|
| strony zalogowanego, `/konto/`, `/rejestracja/`, `/admin/`, POST, błędy 4xx/5xx, odpowiedzi ustawiające ciasteczka | `max-age=0, no-cache, no-store, must-revalidate, private` | dane osobowe i formularze nie zostają w cache (np. wspólny komputer w bibliotece) |
| publiczne strony dla niezalogowanych | `private, no-cache` | przeglądarka zawsze pyta o aktualny ranking; pośrednicy nie cache'ują |
| pliki statyczne z hashem w nazwie (WhiteNoise) | `max-age=315360000, public, immutable` | szybkość – nowa wersja ma nową nazwę |
| zdjęcia w Azure Blob Storage (nowo wgrywane) | `public, max-age=604800` | pliki nie są nadpisywane |

## 3. Konfiguracja środowiska – WAF, CDN, anty-DDoS, IPS/IDS

| Element | Decyzja |
|---|---|
| **Anty-DDoS L3/L4** | Azure DDoS Protection (infrastruktura) – automatycznie i bezpłatnie chroni publiczny adres środowiska `cae-owoce`. Płatne „DDoS Network/IP Protection” (od ok. 200 USD/mies.) poza budżetem Azure for Students. |
| **Anty-DDoS L7** | limity i automatyczne blokady w aplikacji (wyżej) + autoskalowanie 1–4 instancji, które pochłania skoki ruchu, a górną granicą chroni budżet. |
| **Blokady w warstwie sieci** | reguły „Deny” w ingressie Container Apps – `deploy/azure/8-ochrona.ps1 -Block <ip>`; połączenie odrzuca load balancer, aplikacja go nie widzi. Bezpłatne. |
| **WAF** | zapora aplikacji w kodzie (wyżej) – działa na każdej instancji, bez kosztów. Opcja zarządzana (nie wdrażana): Azure Front Door **Premium** z regułami OWASP (DRS) ok. 330 USD/mies. lub Standard z regułami własnymi ok. 35 USD/mies. + dodatkowo przeniesienie DNS owocownik.pl z home.pl do Azure DNS (domena główna nie może być CNAME). |
| **CDN** | nie wdrażamy (ustalenie) – pliki statyczne mają długi cache w przeglądarce, ruch jest mały. |
| **IPS / IDS** | nie implementujemy (ustalenie). Częściowo zastępuje je dziennik zdarzeń + automatyczne blokady. |

`8-ochrona.ps1` bez parametrów pokazuje stan: ingress (HTTPS-only), reguły blokad, autoskalowanie, nagłówki na żywo.

### Zmienne środowiskowe (opcjonalne – domyślne wartości są bezpieczne)

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `DJANGO_WAF` | `block` | `block` / `detect` / `off` |
| `DJANGO_WAF_BAN_THRESHOLD`, `DJANGO_WAF_BAN_SECONDS` | `20`, `3600` | po ilu blokadach WAF w 10 min i na ile sekund blokować IP |
| `DJANGO_RATELIMIT` | `1` | `0` wyłącza limity (awaryjnie) |
| `DJANGO_RATELIMIT_BAN_SECONDS` | `900` | blokada po zalewie żądań |
| `DJANGO_SESSION_IDLE`, `DJANGO_SESSION_IDLE_STAFF` | 3 dni, 30 min | wygaszanie sesji po bezczynności |
| `DJANGO_SESSION_BIND_UA` | `1` | przypięcie sesji do przeglądarki |
| `DJANGO_SECURITY_LOG_DAYS` | `90` | jak długo trzymać dziennik |
| `DJANGO_CSP_IMG_EXTRA` | – | dodatkowe źródła obrazków w CSP |
| `DJANGO_RATELIMIT_GLOBAL` | `600/60` | wszystkie żądania z jednego IP (`liczba/sekundy`) |
| `DJANGO_RATELIMIT_LOGIN_IP`, `DJANGO_RATELIMIT_LOGIN_USER` | `50/300`, `10/300` | próby logowania z IP oraz z IP na jedną nazwę konta |
| `DJANGO_RATELIMIT_SIGNUP` | `20/3600` | rejestracje z jednego IP |
| `DJANGO_RATELIMIT_RESET_IP`, `DJANGO_RATELIMIT_RESET_EMAIL` | `10/3600`, `3/3600` | reset hasła i ponowny mail z potwierdzeniem: z IP i na jeden e-mail |
| `DJANGO_RATELIMIT_POST` | `60/60` | pozostałe formularze (oceny, komentarze…) na konto, niezalogowany – na IP |
| `DJANGO_RATELIMIT_BAN_AFTER` | `3` | po ilu oknach z przekroczonym ogólnym limitem w 10 min blokować IP |

Limity mają postać `liczba/sekundy` (np. `100/60` = 100 żądań na minutę). Zła wartość zatrzymuje start aplikacji
z czytelnym błędem, zamiast po cichu wyłączyć limit. Panel admina → Bezpieczeństwo pokazuje aktualne wartości.

**Zmiana limitu w Azure bez nowego PR** – nowa rewizja kontenera wstaje w ok. minutę, a wdrożenie z CI/CD podmienia
tylko obraz, więc ustawione zmienne zostają:
```powershell
az containerapp update -g rg-owoce -n owoce --set-env-vars DJANGO_RATELIMIT_GLOBAL=60/60 DJANGO_RATELIMIT_LOGIN_USER=3/300
```
Powrót do wartości domyślnych: `az containerapp update -g rg-owoce -n owoce --remove-env-vars DJANGO_RATELIMIT_GLOBAL DJANGO_RATELIMIT_LOGIN_USER`.
To samo da się zrobić w portalu: aplikacja `owoce` → Containers → Edit and deploy → kontener → Environment variables.

## 4. Pokaz na zajęciach

1. **Nagłówki** – w PowerShellu:
   ```powershell
   curl.exe -sI https://owocownik.pl/
   ```
   albo w przeglądarce: F12 → Sieć → kliknij żądanie dokumentu → Nagłówki odpowiedzi. Porównaj stronę główną
   (`Cache-Control: private, no-cache`) z `/konto/login/` (`no-store`).
2. **Odczyt requesta** – zaloguj się jako admin → **Panel admina → 🔒 Bezpieczeństwo → Podgląd żądania**: metoda, adres,
   adres klienta wyliczony z `X-Forwarded-For`, nagłówki żądania (ciasteczka zamaskowane), werdykt WAF, nagłówki odpowiedzi.
3. **WAF** – otwórz `https://owocownik.pl/?q=' OR 1=1 --` → strona „Żądanie zablokowane” z identyfikatorem → w panelu
   **Dziennik zdarzeń** wpis „WAF – żądanie zablokowane” z regułą `SQLI-02`, fragmentem i tym samym identyfikatorem.
   Inne: `/?q=<script>alert(1)</script>`, `/.env`, `/wp-login.php`.
   ⚠️ 20 ataków w 10 min zablokuje Twój adres na godzinę – pokazuj z telefonu (LTE) albo zdejmij blokadę:
   `az containerapp exec -g rg-owoce -n owoce --command "python manage.py unblock_ip <twoje-ip>"`.
4. **Brute force** – 11 razy złe hasło dla jednego loginu → 429; w dzienniku wpisy „nieudane logowanie” i „przekroczenie limitu”.
5. **Przejęcie sesji** – zaloguj się w Chrome, skopiuj wartość ciasteczka `__Host-sessionid` (F12 → Aplikacja → Ciasteczka)
   do innej przeglądarki (np. Firefox, rozszerzeniem do ciasteczek) → strona wylogowuje, w dzienniku „podejrzana sesja”.
6. **Blokowanie konta** – Użytkownicy → zaznacz konto testowe → „Zablokuj zaznaczone konta” → zalogowana sesja tego
   konta zostaje wylogowana, a logowanie pokazuje „konto zablokowane”.
7. **Panel Bezpieczeństwo** – zdarzenia z 24 h, najaktywniejsze podejrzane adresy z przyciskiem „Zablokuj 24 h”,
   aktywne blokady i sesje, pełna konfiguracja ochrony.

## 5. Testy
`manage.py test fruits` – 84 testy (37 nowych dla L7): nagłówki i Cache-Control na każdej stronie, brak skryptów
wbudowanych w szablony, blokowanie ataków i przepuszczanie zwykłego ruchu (polskie komentarze, hasła ze znakami
specjalnymi), tryby WAF, automatyczne blokady, licznik wspólny dla procesów, dziennik zdarzeń, przejęcie i wygaśnięcie
sesji, blokowanie kont, panel admina. Pokrycie kodu 92% (próg CI: 80%).
