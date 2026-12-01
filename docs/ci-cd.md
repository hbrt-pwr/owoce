# CI/CD Owocownika

Każda zmiana trafia na produkcję tą samą drogą: gałąź → Pull Request → kontrole CI → 2 akceptacje → `main` →
te same kontrole jeszcze raz → automatyczne wdrożenie do Azure ze sprawdzeniem i wycofaniem.

| Plik | Rola |
|---|---|
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) | kontrole: w PR, na `main` (wywołuje je CD) i co tydzień |
| [`.github/workflows/cd.yml`](../.github/workflows/cd.yml) | wdrożenie po pushu do `main` |
| [`ci/cd/deploy.sh`](../ci/cd/deploy.sh) | kroki wdrożenia (testy: `ci/cd/test_deploy.sh`) |
| [`ci/dast/`](../ci/dast/) | środowisko i plan skanu DAST |
| [`.github/ruleset-main.json`](../.github/ruleset-main.json) | reguła ochrony gałęzi `main` |
| [`deploy/azure/6-cicd.ps1`](../deploy/azure/6-cicd.ps1) | konfiguracja GitHuba i Azure (uruchamia właściciel) |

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
    CI2OK -->|Tak| ENV{Środowisko production<br>gałąź main, opcjonalna zgoda}
    ENV -->|Odmowa| NODEP
    ENV -->|Zgoda| LATEST{Nadal najnowszy<br>commit na main?}
    LATEST -->|Nie| SKIP[Pominięte – wdroży<br>nowszy przebieg]
    LATEST -->|Tak| OIDC{Logowanie do Azure<br>przez OIDC}
    OIDC -->|Błąd| NODEP
    OIDC -->|OK| SNAP[Zapamiętanie wersji aplikacji i zadania<br>oraz czasu do odtworzenia bazy]
    SNAP --> ACR[Push do ACR obrazu z CI<br>tag = SHA commita, dalej skrót SHA-256]
    ACR --> MIG[Zadanie owoce-init<br>migrate, createcachetable, zdjęcia]
    MIG --> MIGOK{Migracje OK?}
    MIGOK -->|Nie| RBJ[Przywrócenie obrazu zadania<br>aplikacja zostaje na starej wersji]
    MIGOK -->|Tak| REL[Aktualizacja Container App]
    REL --> VER{Nowa rewizja gotowa?<br>/healthz/ = SHA commita, 3× z rzędu?<br>test stron i nagłówków OK?}
    VER -->|Tak| DONE([Wdrożenie zakończone sukcesem])
    VER -->|Nie| RB[Rollback aplikacji i zadania]
    RB --> RBV{Poprzednia wersja<br>działa?}
    RBV -->|Tak| BACK([Wdrożenie nieudane,<br>poprzednia wersja przywrócona])
    RBV -->|Nie| MAN([Raport błędu –<br>wymagana interwencja])
    RBJ --> BACK
```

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
Skan aktywny wysyła formularze i złośliwe dane, dlatego **nigdy nie działa na produkcji** (zakładałby konta, wysyłał maile
i dodawał fikcyjne oceny). Na produkcji po wdrożeniu jest tylko krótki test stron, przekierowania HTTPS i nagłówków.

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

## Konfiguracja (jednorazowo, właściciel repozytorium i subskrypcji)

```powershell
winget install GitHub.cli
gh auth login
az login
powershell -ExecutionPolicy Bypass -File .\deploy\azure\6-cicd.ps1
```

Skrypt ustawia:
1. środowisko `production` wpuszczające tylko `main` (`-ManualApproval` dodaje ręczną zgodę przed każdym wdrożeniem);
2. regułę `main`: zmiany tylko przez PR, **2 akceptacje**, wymagane **CI OK** na aktualnej gałęzi, unieważnianie akceptacji
   po nowych commitach, akceptacja ostatniego pusha przez inną osobę, zakaz force push i usuwania – bez wyjątków dla admina;
3. wykrywanie sekretów z push protection i alerty Dependabot;
4. tożsamość `id-owoce-github` (bezpłatna) z federacją OIDC i rolami do czterech konkretnych zasobów;
5. zmienne `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` (to nie są sekrety). Bez nich CD jest pomijane.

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
- **Nieudany rollback** – `az containerapp update -g rg-owoce -n owoce --image <poprzedni obraz z podsumowania>`.
- **Pauza** (`pauza.ps1`) – baza jest zatrzymana, więc wdrożenie skończy się błędem migracji. Najpierw `wznow.ps1`.
- **Wyłączenie wdrożeń** – `gh variable delete AZURE_CLIENT_ID --repo hbrt-pwr/owoce`.
- **Awaryjne wdrożenie ręczne** – `3-wdrozenie.ps1` działa jak dotąd.
