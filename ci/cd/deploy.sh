#!/usr/bin/env bash
# Kroki wdrożenia wywoływane przez .github/workflows/cd.yml. Testy: ci/cd/test_deploy.sh
# To samo dla obu środowisk – które to jest, mówią zmienne APP_NAME, JOB_NAME i APP_DOMAIN (ustawia cd.yml).
set -euo pipefail

RG="rg-owoce"
ACR="acrowocefr7k2"
# Bez wartości domyślnych: pomyłka w konfiguracji nie może po cichu trafić w produkcję.
APP="${APP_NAME:?Brak APP_NAME (aplikacja Container Apps)}"
JOB="${JOB_NAME:?Brak JOB_NAME (zadanie migracji)}"
DOMAIN="${APP_DOMAIN:?Brak APP_DOMAIN (publiczny adres)}"
POLL="${POLL_SECONDS:-10}"

output() { echo "$1=$2" >> "$GITHUB_OUTPUT"; }
summary() { echo "$1" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"; }
fail() {
  echo "::error::$1"
  summary "❌ $1"
  exit 1
}
app() { az containerapp show -g "$RG" -n "$APP" --query "$1" -o tsv; }
job() { az containerapp job show -g "$RG" -n "$JOB" --query "$1" -o tsv; }
# Odczyt wymagany: pusta wartość oznacza, że nie ma do czego wracać.
required() { [ -n "$2" ] && [ "$2" != "None" ] || fail "Nie udało się odczytać: $1."; }

latest() {
  # Gdy w trakcie CI (albo czekania na zgodę) do main wszedł nowszy commit, wdroży go jego własny przebieg.
  local head
  head="$(git ls-remote origin refs/heads/main | cut -f1)"
  required "najnowszy commit main" "$head"
  if [ "$head" = "$VERSION" ]; then
    output deploy true
  else
    output deploy false
    summary "⏭️ Pominięto: na main jest już nowszy commit $head."
  fi
}

snapshot() {
  local app_image job_image
  app_image="$(app "properties.template.containers[0].image")"
  job_image="$(job "properties.template.containers[0].image")"
  required "obraz aplikacji" "$app_image"
  required "obraz zadania migracji" "$job_image"
  output app "$app_image"
  output job "$job_image"
  summary "Poprzednia wersja: \`$app_image\`"
  # Punkt, do którego da się odtworzyć bazę (kopie PITR robi Azure), gdyby migracja zepsuła dane.
  summary "Baza sprzed migracji: $(date -u +%Y-%m-%dT%H:%M:%SZ) (UTC)"
}

push() {
  local revision image digest
  docker load -i "$1"
  revision="$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' owoce:ci)"
  [ "$revision" = "$VERSION" ] || fail "Obraz pochodzi z commita $revision, a wdrażany jest $VERSION."
  image="$ACR.azurecr.io/owoce"
  az acr login --name "$ACR"
  docker tag owoce:ci "$image:$VERSION"
  docker push "$image:$VERSION"
  digest="$(docker inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$image:$VERSION" | sed -n "s|^$image@||p" | head -n1)"
  required "skrót obrazu w ACR" "$digest"
  # Dalej używamy skrótu, nie tagu – tag w rejestrze można podmienić.
  output image "$image@$digest"
  summary "Nowy obraz: \`$image:$VERSION\` (\`$digest\`)"
}

migrate() {
  local execution status=""
  required "obraz" "${IMAGE_REF:-}"
  az containerapp job update -g "$RG" -n "$JOB" --image "$IMAGE_REF" -o none
  execution="$(az containerapp job start -g "$RG" -n "$JOB" --query name -o tsv)"
  required "uruchomienie zadania migracji" "$execution"
  for _ in $(seq 1 120); do
    # Pojedynczy błąd API nie przerywa czekania na migrację, która już trwa.
    status="$(az containerapp job execution show -g "$RG" -n "$JOB" --job-execution-name "$execution" \
      --query properties.status -o tsv || true)"
    echo "Migracja $execution: $status"
    case "$status" in
      Succeeded) summary "✅ Migracje wykonane."; return 0 ;;
      Failed | Stopped | Degraded) fail "Migracje zakończyły się błędem ($status). Aplikacja zostaje na starej wersji." ;;
    esac
    sleep "$POLL"
  done
  fail "Migracje nie zakończyły się w wyznaczonym czasie (ostatni stan: ${status:-nieznany})."
}

release() {
  required "obraz" "${IMAGE_REF:-}"
  az containerapp update -g "$RG" -n "$APP" --image "$IMAGE_REF" -o none
}

# Najnowsza rewizja działa na podanym obrazie i jest gotowa. W trybie Single ruch przechodzi na nią dopiero wtedy.
revision_ready() {
  local image="$1" state latest ready current
  state="$(app "[properties.template.containers[0].image, properties.latestRevisionName, properties.latestReadyRevisionName]")" || return 1
  current="$(sed -n 1p <<< "$state")"
  latest="$(sed -n 2p <<< "$state")"
  ready="$(sed -n 3p <<< "$state")"
  echo "Rewizja: $latest, gotowa: $ready, obraz: $current"
  [ "$current" = "$image" ] && [ -n "$latest" ] && [ "$latest" = "$ready" ]
}

healthy() { # <adres> [<wymagana wersja>]
  local body
  body="$(curl -sS --fail --max-time 15 "https://$1/healthz/")" || return 1
  echo "$1: $body"
  jq -e --arg v "${2:-}" '.status == "ok" and ($v == "" or .version == $v)' <<< "$body" > /dev/null
}

wait_for() { # <obraz> [<wersja>] – trzy udane próby z rzędu, bo przez chwilę odpowiadają jeszcze stare instancje
  local fqdn streak=0
  fqdn="$(app properties.configuration.ingress.fqdn)"
  required "adres aplikacji" "$fqdn"
  for _ in $(seq 1 36); do
    if revision_ready "$1" && healthy "$fqdn" "${2:-}" && healthy "$DOMAIN" "${2:-}"; then
      streak=$((streak + 1))
      [ "$streak" -lt 3 ] || return 0
    else
      streak=0
      echo "Jeszcze nie gotowa, czekam…"
    fi
    sleep "$POLL"
  done
  return 1
}

smoke() {
  # Krótki, nieinwazyjny test strony. Pełny skan DAST działa tylko na jednorazowym środowisku w CI.
  local path code headers
  for path in / /jak-oceniamy/ /konto/login/ /rejestracja/; do
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 "https://$DOMAIN$path" || true)"
    echo "GET $path -> $code"
    [ "$code" = 200 ] || { echo "::error::Strona $path zwraca $code."; return 1; }
  done
  code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 "http://$DOMAIN/" || true)"
  [ "$code" = 301 ] || { echo "::error::HTTP nie przekierowuje na HTTPS (kod $code)."; return 1; }
  headers="$(curl -sS -o /dev/null -D - --max-time 20 "https://$DOMAIN/" | tr -d '\r')" || return 1
  for path in "strict-transport-security: max-age=[1-9]" "x-content-type-options: nosniff" "x-frame-options: DENY"; do
    grep -qi "^$path" <<< "$headers" || { echo "::error::Brak nagłówka: $path"; return 1; }
  done
}

verify() {
  required "obraz" "${IMAGE_REF:-}"
  wait_for "$IMAGE_REF" "$1" || fail "Nowa wersja nie działa poprawnie."
  smoke || fail "Test strony $DOMAIN po wdrożeniu nie przeszedł."
  summary "✅ Wdrożono $1 – https://$DOMAIN"
}

rollback() {
  local failed=0
  required "poprzedni obraz aplikacji" "${PREVIOUS_APP:-}"
  required "poprzedni obraz zadania" "${PREVIOUS_JOB:-}"
  az containerapp job update -g "$RG" -n "$JOB" --image "$PREVIOUS_JOB" -o none || failed=1
  if [ "${RELEASE:-skipped}" != skipped ]; then
    if az containerapp update -g "$RG" -n "$APP" --image "$PREVIOUS_APP" -o none; then
      wait_for "$PREVIOUS_APP" || failed=1
    else
      failed=1
    fi
  fi
  [ "$failed" = 0 ] || fail "ROLLBACK NIE POWIÓDŁ SIĘ – potrzebna ręczna interwencja (docs/ci-cd.md)."
  summary "↩️ Wdrożenie nieudane, przywrócono poprzednią wersję: \`$PREVIOUS_APP\`. Migracje bazy nie są cofane."
}

"$@"
