# CI/CD Owocownika

Każda zmiana trafia na produkcję tą samą drogą: gałąź → Pull Request → kontrole CI → 2 akceptacje → `main` →
te same kontrole jeszcze raz → automatyczne wdrożenie na **środowisko deweloperskie** (https://dev.owocownik.pl) →
**zgoda właściciela** → wdrożenie **tego samego obrazu** na produkcję (https://owocownik.pl). Oba wdrożenia mają
sprawdzenie i wycofanie.

| Plik | Rola |
|---|---|
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) | kontrole: w PR, na `main` (wywołuje je CD) i co tydzień |
| [`.github/workflows/cd.yml`](../.github/workflows/cd.yml) | wdrożenie po pushu do `main`: dev, a po zgodzie produkcja |
| [`ci/cd/deploy.sh`](../ci/cd/deploy.sh) | kroki wdrożenia, wspólne dla obu środowisk (testy: `ci/cd/test_deploy.sh`) |
| [`ci/dast/`](../ci/dast/) | środowisko i plan skanu DAST |
| [`.github/ruleset-main.json`](../.github/ruleset-main.json) | reguła ochrony gałęzi `main` |
| [`deploy/azure/7-dev.ps1`](../deploy/azure/7-dev.ps1) | zasoby środowiska dev w Azure (uruchamia właściciel) |
| [`deploy/azure/6-cicd.ps1`](../deploy/azure/6-cicd.ps1) | konfiguracja GitHuba i Azure dla CI/CD (uruchamia właściciel) |

## Środowiska

| | development | production |
|---|---|---|
| Adres | https://dev.owocownik.pl | https://owocownik.pl |
| Wdrożenie | automatycznie po każdym merge'u do `main` | po udanym dev i **zgodzie** właściciela (przycisk „Review deployments” w Actions) |
| Container App / zadanie migracji | `owoce-dev` / `owoce-dev-init` | `owoce` / `owoce-init` |
| Skalowanie | 0–1 instancji (bez ruchu śpi, pierwsze wejście trwa kilkanaście sekund) | 1–4 instancje |
| Baza | `owoce_dev` | `owoce` |
| Zdjęcia (Storage) | kontener `media-dev` | kontener `media` |
| Sekrety | własny `DJANGO_SECRET_KEY`, adres bazy `owoce_dev` | własne |
| E-mail | tylko w logach aplikacji (`az containerapp logs show -g rg-owoce -n owoce-dev`) | SMTP home.pl |
| Tożsamość GitHub Actions | `id-owoce-github-dev` – **brak uprawnień do produkcji** | `id-owoce-github` |

Wspólne: środowisko Container Apps `cae-owoce` (ten sam adres IP i load balancer), rejestr ACR, konto Storage i serwer
PostgreSQL (osobna baza, to samo konto administratora). Środowisko dev kosztuje zwykle 0–3 USD/mies., bo bez ruchu
nie ma żadnej działającej instancji.

**Dlaczego tak**: produkcja dostaje bit w bit ten obraz (po skrócie SHA-256), który chwilę wcześniej przeszedł migracje
i testy na dev. Nieudane wdrożenie na dev zatrzymuje cały proces – produkcja zostaje nietknięta.

## Schemat

```mermaid
flowchart TB
    START([Początek pracy nad zmianą]) --> BR[Nowa gałąź] --> CODE[Zmiany w kodzie] --> PUSH[Push na GitHub]
    PUSH --> PP{Push protection:<br>czy w commicie jest sekret?}
    PP -->|Tak| CODE
    PP -->|Nie| PR[Pull Request do main]

    PR --> PAR{{Kontrole CI – równolegle}}
    subgraph CI[CI]
      PAR --> SEC[Sekrety<br>Gitleaks – cała historia]
      PAR --> LINT[Jakość i konfiguracja<br>Ruff, Django check --deploy,<br>migracje, Hadolint, Actionlint]
      PAR --> SAST[SAST<br>Bandit, CodeQL, Zizmor]
      PAR --> SCA[Zależności – SCA<br>pip-audit, Dependency Review]
      PAR --> TEST[Testy Django na PostgreSQL<br>pokrycie ≥ 80%, testy wdrożenia]
      PAR --> IMG[Budowa obrazu<br>Gitleaks i Grype na obrazie]
      IMG --> DAST[DAST – OWASP ZAP, skan aktywny<br>obraz + pusta baza, 2 przebiegi:<br>anonimowy i zalogowany]
      SEC & LINT & SAST & SCA & TEST & DAST --> OK{CI OK?}
    end
    OK -->|Nie| REP[Raport błędów] --> CODE
    OK -->|Tak| REV{Co najmniej 2 akceptacje,<br>uwagi rozwiązane?}
    REV -->|Nie| WAIT[Oczekiwanie / poprawki] --> REV
    REV -->|Tak| NEW{Nowe commity w PR<br>albo na main?}
    NEW -->|Tak: akceptacje i CI tracą ważność| PAR
    NEW -->|Nie| MERGE[Merge do main]

    MERGE --> CI2[Ponowne pełne CI na main<br>+ obraz do wdrożenia]
    CI2 --> CI2OK{CI OK?}
    CI2OK -->|Nie| NODEP[Brak wdrożenia, raport błędu]
    CI2OK -->|Tak| DLATEST{Nadal najnowszy<br>commit na main?}
    DLATEST -->|Nie| SKIP[Pominięte – wdroży<br>nowszy przebieg]

    subgraph DEV[dev.owocownik.pl]
      DLATEST -->|Tak| DOIDC{Logowanie do Azure<br>OIDC, tożsamość dev}
      DOIDC -->|OK| DSNAP[Zapamiętanie wersji<br>owoce-dev i owoce-dev-init]
      DSNAP --> ACR[Push do ACR obrazu z CI<br>tag = SHA commita, dalej skrót SHA-256]
      ACR --> DMIG{Migracje bazy owoce_dev<br>zadanie owoce-dev-init OK?}
      DMIG -->|Tak| DREL[Aktualizacja owoce-dev]
      DREL --> DVER{Rewizja gotowa, /healthz/ = SHA 3×,<br>test stron i nagłówków OK?}
      DVER -->|Nie| DRB[Rollback dev]
      DMIG -->|Nie| DRB
    end
    DOIDC -->|Błąd| NODEP
    DRB --> NOPROD([Wdrożenie nieudane na dev –<br>produkcja nietknięta])

    DVER -->|Tak| ENV{Środowisko production:<br>zgoda właściciela?}
    ENV -->|Odmowa| NOPROD2([Produkcja zostaje<br>na poprzedniej wersji])
    ENV -->|Zgoda| LATEST{Nadal najnowszy<br>commit na main?}
    LATEST -->|Nie| SKIP

    subgraph PROD[owocownik.pl]
      LATEST -->|Tak| OIDC{Logowanie do Azure<br>OIDC, tożsamość produkcji}
      OIDC -->|OK| SNAP[Zapamiętanie wersji aplikacji i zadania<br>oraz czasu do odtworzenia bazy]
      SNAP --> MIG[Zadanie owoce-init<br>migrate, zdjęcia, sprzątanie dziennika]
      MIG --> MIGOK{Migracje OK?}
      MIGOK -->|Nie| RBJ[Przywrócenie obrazu zadania<br>aplikacja zostaje na starej wersji]
      MIGOK -->|Tak| REL[Aktualizacja Container App]
      REL --> VER{Nowa rewizja gotowa?<br>/healthz/ = SHA commita, 3× z rzędu?<br>test stron i nagłówków OK?}
      VER -->|Nie| RB[Rollback aplikacji i zadania]
    end
    OIDC -->|Błąd| NODEP
    VER -->|Tak| DONE([Wdrożenie zakończone sukcesem])
    RB --> RBV{Poprzednia wersja<br>działa?}
    RBV -->|Tak| BACK([Wdrożenie nieudane,<br>poprzednia wersja przywrócona])
    RBV -->|Nie| MAN([Raport błędu –<br>wymagana interwencja])
    RBJ --> BACK
```

Rollback na dev działa tak samo jak na produkcji (aplikacja i zadanie, ze sprawdzeniem poprzedniej wersji).

## Kontrole bezpieczeństwa

| Rodzaj | Narzędzie | Co sprawdza | Co blokuje |
|---|---|---|---|
| **Sekrety** | GitHub push protection | commity w chwili pusha | rozpoznany token / klucz |
| | Gitleaks | cała historia gita i zawartość obrazu | każde znalezisko |
| **SAST** | Bandit | kod Pythona | każde znalezisko |
| | CodeQL | Python, JavaScript i workflowy (przepływ danych), także w PR cały kod, nie tylko zmienione linie | waga ≥ 7.0 (`ci/sarif_gate.py`) |
| | Zizmor, Actionlint | workflowy GitHub Actions | każde znalezisko |
| **SCA** | pip-audit | biblioteki Pythona | każda znana podatność |
| | Dependency Review | zależności dodane w PR | wysoka waga |
| | Grype | system i biblioteki w obrazie | wysoka waga, gdy jest poprawka |
| | Dependabot | aktualizacje (PR co tydzień) | – |
| **DAST** | OWASP ZAP | działająca aplikacja: skan pasywny i **aktywny** | ryzyko średnie i wysokie, błąd 500 |
| **Konfiguracja** | `check --deploy`, Hadolint | ustawienia produkcyjne, Dockerfile | każde ostrzeżenie |

Wyjątki są zapisane w kodzie z uzasadnieniem (`ci/dast/gate.py`, `ci/sarif_gate.py`, `# nosec`), więc przechodzą recenzję.

### DAST

`ci/dast/run.sh` uruchamia **ten sam obraz, który trafi na produkcję**, z pustą bazą PostgreSQL w sieci kontenerów.
Skan aktywny wysyła formularze i złośliwe dane, dlatego **nigdy nie działa na produkcji ani na dev** (zakładałby konta,
wysyłał maile i dodawał fikcyjne oceny; dev jest dla ludzi testujących zmiany). Na dev i produkcji po wdrożeniu jest tylko
krótki test stron, przekierowania HTTPS i nagłówków.

Skan ma zabezpieczenia przed pozornym sukcesem. Nie przechodzi, gdy: sesja testowa nie działa, pająk znalazł za mało stron,
skan został ucięty limitem czasu, nie dotarł do formularzy (logowanie, rejestracja, ocena, komentarz) albo nie ma raportu.

Lokalnie (Docker, Git Bash / Linux): `docker build -t owoce:ci . && bash ci/dast/run.sh owoce:ci dast-wyniki`.

## Zmiany względem pierwszego schematu

| Było | Jest | Dlaczego |
|---|---|---|
| brak DAST | OWASP ZAP po zbudowaniu obrazu | testy Django to testy funkcjonalne, nie analiza dynamiczna bezpieczeństwa |
| brak kontroli sekretów | push protection + Gitleaks (historia i obraz) | sekret w historii publicznego repo jest ujawniony na zawsze |
| SAST: Bandit | Bandit + CodeQL + Zizmor | CodeQL śledzi przepływ danych, Zizmor sprawdza sam pipeline |
| brak skanu obrazu | Grype | podatności są też w systemie obrazu, nie tylko w bibliotekach |
| testy na SQLite | testy na PostgreSQL | taka baza jest na produkcji |
| kontrole jedna po drugiej | równolegle, jeden wynik „CI OK” | szybciej, autor widzi wszystkie błędy naraz |
| obraz budowany ponownie w CD | wdrażany obraz sprawdzony w CI | wdrażamy dokładnie to, co przeszło skany |
| CD przez `workflow_run` | CD wywołuje CI i od niego zależy | `workflow_run` działa z uprawnieniami także po przebiegach z obcych forków |
| akcje i obrazy po tagu | po skrótach SHA | tag można podmienić (atak na łańcuch dostaw) |
| zaufanie OIDC do gałęzi | do środowiska `production` | środowisko ma własne reguły i opcjonalną ręczną zgodę |
| rola `AcrPush` | `AcrPush` + aktualizacja aplikacji i zadania | sam `AcrPush` nie pozwala nic wdrożyć |
| `/healthz/` = ok | gotowa rewizja + SHA commita + 3 próby | w trakcie podmiany „ok” odpowiada jeszcze stara wersja |
| rollback aplikacji | rollback aplikacji **i zadania**, ze sprawdzeniem | także po anulowaniu i przekroczeniu czasu |
| – | pominięcie nieaktualnego commita | starszy, wolniejszy przebieg nie nadpisze nowszej wersji |
| wdrożenie prosto na produkcję | dev → zgoda → produkcja, ten sam obraz | błąd migracji czy konfiguracji wychodzi na dev, nie u użytkowników |
| jedna tożsamość Azure | osobna tożsamość dla dev, bez praw do produkcji | przebieg dev nie może (nawet przez pomyłkę) zmienić produkcji |

## Konfiguracja (jednorazowo, właściciel repozytorium i subskrypcji)

```powershell
winget install GitHub.cli
gh auth login
az login
powershell -ExecutionPolicy Bypass -File .\deploy\azure\7-dev.ps1
powershell -ExecutionPolicy Bypass -File .\deploy\azure\4-domena.ps1 -Domain dev.owocownik.pl -AppName owoce-dev
powershell -ExecutionPolicy Bypass -File .\deploy\azure\6-cicd.ps1
```

`7-dev.ps1` zakłada zasoby dev (tabela w sekcji *Środowiska*) i losuje dla nich nowy `DJANGO_SECRET_KEY`. `4-domena.ps1`
wypisuje rekordy do dodania w strefie DNS owocownik.pl w home.pl: **CNAME `dev`** → adres techniczny `owoce-dev` oraz
**TXT `asuid.dev`** → identyfikator weryfikacyjny; potem podpina domenę i darmowy certyfikat.

`6-cicd.ps1` ustawia:
1. środowiska `development` (bez zgody) i `production` (**wymagana zgoda właściciela**; `-NoApproval` ją wyłącza),
   oba wpuszczają tylko `main`;
2. wykrywanie sekretów z push protection i alerty Dependabot;
3. tożsamości `id-owoce-github` (produkcja) i `id-owoce-github-dev` (dev) – bezpłatne, każda z federacją OIDC tylko dla
   swojego środowiska i rolami tylko do swojej aplikacji i zadania;
4. zmienne `AZURE_CLIENT_ID`, `AZURE_DEV_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` (to nie są sekrety).
   Bez `AZURE_DEV_CLIENT_ID` CD nic nie wdraża (produkcja czeka na udane dev).

Reguły gałęzi `main` skrypt domyślnie nie rusza. Z `-Ruleset` ustawia ją z pliku `.github/ruleset-main.json`: zmiany tylko
przez PR, **2 akceptacje**, wymagane **CI OK** na aktualnej gałęzi, unieważnianie akceptacji po nowych commitach,
akceptacja ostatniego pusha przez inną osobę, zakaz force push i usuwania – bez wyjątków dla admina.

**Tożsamość zarządzana zamiast App Registration**: działa tak samo (OIDC, bez hasła), ale leży w `rg-owoce`, więc nie wymaga
uprawnień w katalogu uczelni i znika razem z grupą zasobów.

**Subject**: repozytoria założone po 15.07.2026 mają w tokenie numery właściciela i repozytorium, więc
`repo:hbrt-pwr/owoce:ref:refs/heads/main` nigdy by nie pasował. Skrypt czyta format z GitHuba. Błąd `AADSTS700213`
w kroku logowania oznacza niezgodność – komunikat podaje `subject`, który przyszedł.

Do 2 akceptacji potrzebne są **3 osoby z prawem zapisu** – autor nie akceptuje własnego PR.

## Gdy coś pójdzie nie tak

- **CI czerwone** – podsumowanie przebiegu w zakładce Actions; raport DAST jest w artefakcie `raport-dast`.
- **Nieudane migracje** – aplikacja zostaje na starej wersji; logi: portal → `owoce-init` → Execution history.
- **Migracje nie są cofane** przez rollback. Dlatego muszą działać też ze starym kodem: najpierw dodaj kolumnę, a usuń starą
  dopiero w następnym wdrożeniu. W ostateczności bazę odtwarza się z kopii na czas podany w podsumowaniu wdrożenia
  (portal → serwer PostgreSQL → Restore).
- **Nieudany rollback** – `az containerapp update -g rg-owoce -n owoce --image <poprzedni obraz z podsumowania>`
  (na dev: `-n owoce-dev`).
- **Wdrożenie na produkcję czeka** – Actions → przebieg „Owocownik CD” → *Review deployments* → `production` → *Approve*.
  Odrzucenie zostawia produkcję na poprzedniej wersji; nowszy merge przejdzie przez dev i poprosi o zgodę od nowa.
- **Dev pierwszy raz po przerwie odpowiada wolno** – aplikacja dev śpi bez ruchu (0 instancji), start trwa kilkanaście sekund.
- **Link aktywacji konta na dev** – maile z dev nie wychodzą, są w logach: `az containerapp logs show -g rg-owoce -n owoce-dev --tail 100`.
- **Pauza** (`pauza.ps1`) – baza jest zatrzymana (także dla dev), więc wdrożenie skończy się błędem migracji na dev.
  Najpierw `wznow.ps1`.
- **Wyłączenie wdrożeń** – `gh variable delete AZURE_DEV_CLIENT_ID --repo hbrt-pwr/owoce` (bez dev nie ma też produkcji).
- **Awaryjne wdrożenie ręczne** – `3-wdrozenie.ps1` wdraża produkcję jak dotąd (z pominięciem dev).
