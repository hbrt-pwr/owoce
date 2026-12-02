#!/usr/bin/env bash
# Testy ci/cd/deploy.sh na atrapach az, curl, docker i git – nic nie łączy się z Azure.
set -euo pipefail

DEPLOY="$(cd "$(dirname "$0")" && pwd)/deploy.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir "$WORK/bin"
export GITHUB_OUTPUT="$WORK/output" GITHUB_STEP_SUMMARY="$WORK/summary" CALLS="$WORK/calls" POLL_SECONDS=0 VERSION=nowy
export PATH="$WORK/bin:$PATH" STATE="$WORK"
export APP_NAME=owoce JOB_NAME=owoce-init APP_DOMAIN=owocownik.pl

cat > "$WORK/bin/az" <<'AZ'
#!/usr/bin/env bash
echo "az $*" >> "$CALLS"
case "$*" in
  *"job show"*) echo acr/owoce:stary ;;
  *"job start"*) echo owoce-init-1 ;;
  *"job execution show"*) echo "${JOB_STATUS:-Succeeded}" ;;
  *"job update"*) exit "${JOB_UPDATE:-0}" ;;
  *"containerapp update"*) [ "${APP_UPDATE:-0}" = 0 ] || exit 1; sed 's/.*--image \([^ ]*\).*/\1/' <<< "$*" > "$STATE/image" ;;
  *latestReadyRevisionName*) cat "$STATE/image"; echo owoce--2; echo "${READY:-owoce--2}" ;;
  *ingress.fqdn*) echo technical.example ;;
  *"containerapp show"*) printf '%s\n' "${APP_IMAGE-acr/owoce:stary}" ;;
esac
AZ
cat > "$WORK/bin/curl" <<'CURL'
#!/usr/bin/env bash
case "$*" in
  *healthz*) [ "${HEALTH:-ok}" != down ] || exit 22; echo "{\"status\": \"ok\", \"db\": true, \"version\": \"${LIVE:-nowy}\"}" ;;
  *"-D -"*) echo "$*" >> "$CALLS"; printf 'HTTP/2 200\r\nstrict-transport-security: max-age=31536000\r\nx-content-type-options: nosniff\r\nx-frame-options: %s\r\n' "${FRAME:-DENY}" ;;
  *http://*) printf 301 ;;
  *) printf '%s' "${PAGE:-200}" ;;
esac
CURL
cat > "$WORK/bin/git" <<'GIT'
#!/usr/bin/env bash
printf '%s\trefs/heads/main\n' "${HEAD_SHA:-nowy}"
GIT
cat > "$WORK/bin/docker" <<'DOCKER'
#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "$*" in
  *RepoDigests*) echo "acrowocefr7k2.azurecr.io/owoce@sha256:abc" ;;
  *Labels*) echo "${LABEL:-nowy}" ;;
esac
DOCKER
chmod +x "$WORK"/bin/*

passed=0
# t <nazwa> <oczekiwany kod> <wzorzec w wyjściu/wywołaniach albo !wzorzec> <polecenie…>
t() {
  local name="$1" expected="$2" pattern="$3" code=0
  shift 3
  : > "$GITHUB_OUTPUT"; : > "$GITHUB_STEP_SUMMARY"; : > "$CALLS"
  echo "${START_IMAGE:-acr/owoce:nowy}" > "$STATE/image"
  bash "$DEPLOY" "$@" > "$WORK/log" 2>&1 || code=$?
  cat "$GITHUB_OUTPUT" "$CALLS" >> "$WORK/log"
  if [ "$code" != "$expected" ] || { [ "${pattern:0:1}" = "!" ] && grep -q -- "${pattern:1}" "$WORK/log"; } ||
    { [ "${pattern:0:1}" != "!" ] && ! grep -q -- "$pattern" "$WORK/log"; }; then
    echo "BŁĄD: $name (kod $code, oczekiwany $expected, wzorzec: $pattern)"
    cat "$WORK/log"
    exit 1
  fi
  passed=$((passed + 1))
  echo "ok  $name"
}

export IMAGE_REF=acr/owoce:nowy PREVIOUS_APP=acr/owoce:stary PREVIOUS_JOB=acr/owoce:stary-job
t "najnowszy commit jest wdrażany" 0 "deploy=true" latest
HEAD_SHA=inny t "starszy commit jest pomijany" 0 "deploy=false" latest
t "zapamiętuje poprzedni obraz" 0 "app=acr/owoce:stary" snapshot
APP_IMAGE="" t "bez poprzedniego obrazu przerywa" 1 "Nie udało się odczytać: obraz aplikacji" snapshot
t "wysyła obraz i zwraca skrót" 0 "image=acrowocefr7k2.azurecr.io/owoce@sha256:abc" push plik.tar.gz
LABEL=obcy t "odrzuca obraz z innego commita" 1 "!docker push" push plik.tar.gz
t "migracje udane" 0 "Migracje wykonane" migrate
JOB_STATUS=Failed t "migracje nieudane przerywają" 1 "!containerapp update" migrate
JOB_STATUS=Running t "migracje bez końca przerywają" 1 "wyznaczonym czasie" migrate
JOB_UPDATE=1 t "błąd aktualizacji zadania nie uruchamia migracji" 1 "!job start" migrate
t "nowa wersja działa" 0 "Wdrożono nowy" verify nowy
LIVE=stary t "odpowiedź starej wersji nie jest sukcesem" 1 "nie działa poprawnie" verify nowy
READY=owoce--1 t "niegotowa rewizja nie jest sukcesem" 1 "nie działa poprawnie" verify nowy
HEALTH=down t "brak odpowiedzi nie jest sukcesem" 1 "nie działa poprawnie" verify nowy
PAGE=500 t "błąd 500 na stronie przerywa" 1 "zwraca 500" verify nowy
FRAME=brak t "brak nagłówka bezpieczeństwa przerywa" 1 "Brak nagłówka" verify nowy
RELEASE=failure LIVE=stary t "rollback przywraca aplikację" 0 "containerapp update -g rg-owoce -n owoce --image acr/owoce:stary" rollback
RELEASE=failure t "rollback przywraca zadanie" 0 "job update -g rg-owoce -n owoce-init --image acr/owoce:stary-job" rollback
RELEASE=skipped t "po nieudanej migracji nie rusza aplikacji" 0 "!containerapp update" rollback
RELEASE=failure APP_UPDATE=1 t "nieudany rollback jest zgłaszany" 1 "ROLLBACK NIE POWIÓDŁ SIĘ" rollback
RELEASE=failure HEALTH=down t "niezdrowa poprzednia wersja jest zgłaszana" 1 "ROLLBACK NIE POWIÓDŁ SIĘ" rollback
RELEASE=failure JOB_UPDATE=1 t "błąd zadania nie blokuje rollbacku aplikacji" 1 "containerapp update -g rg-owoce -n owoce --image acr/owoce:stary" rollback
# Środowisko deweloperskie: te same kroki, inne zasoby – nic nie może dotknąć produkcji.
APP_NAME="" t "bez nazwy aplikacji nic nie robi" 1 "Brak APP_NAME" snapshot
JOB_NAME="" t "bez nazwy zadania nic nie robi" 1 "Brak JOB_NAME" migrate
APP_DOMAIN="" t "bez adresu nic nie robi" 1 "Brak APP_DOMAIN" verify nowy
export APP_NAME=owoce-dev JOB_NAME=owoce-dev-init APP_DOMAIN=dev.owocownik.pl
t "dev: migracje w zadaniu dev" 0 "job update -g rg-owoce -n owoce-dev-init --image" migrate
t "dev: migracje nie ruszają zadania produkcji" 0 "!-n owoce-init " migrate
t "dev: nowa wersja trafia do aplikacji dev" 0 "containerapp update -g rg-owoce -n owoce-dev --image acr/owoce:nowy" release
t "dev: sprawdzany jest adres dev" 0 "https://dev.owocownik.pl/" verify nowy
t "dev: produkcja nie jest sprawdzana" 0 "!https://owocownik.pl/" verify nowy
RELEASE=failure t "dev: rollback przywraca aplikację dev" 0 "containerapp update -g rg-owoce -n owoce-dev --image acr/owoce:stary" rollback
RELEASE=failure t "dev: rollback nie rusza produkcji" 0 "!-n owoce " rollback
echo "Testy skryptu wdrożenia: $passed OK"
