#!/usr/bin/env bash
# DAST: stawia obraz aplikacji z pustą bazą, skanuje go OWASP ZAP i ocenia wynik.
# Użycie: ci/dast/run.sh <obraz> <katalog na raporty>
set -euo pipefail

ZAP="ghcr.io/zaproxy/zaproxy@sha256:9624669db72f54d86c4b46a7064518bd9bf79d8c61a4c31befa9923489f328af"
export DAST_IMAGE="$1"
mkdir -p "$2"
OUT="$(cd "$2" && pwd)"
cd "$(dirname "$0")"

# Wartości losowe na czas jednego skanu – nic stałego nie leży w repozytorium.
random_hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }
DAST_SECRET_KEY="$(random_hex 40)"
DAST_CSRF="$(random_hex 16)"
export DAST_SECRET_KEY

compose() { docker compose -f compose.yml "$@"; }
# shellcheck disable=SC2317 # wywoływane przez trap
cleanup() {
  status=$?
  compose logs --no-color web > "$OUT/aplikacja.log" 2>&1 || true
  docker rm -f owoce-zap > /dev/null 2>&1 || true
  compose down -v --remove-orphans > /dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

compose up -d --wait
compose exec -T web python manage.py init_db > /dev/null
DAST_SESSION="$(compose exec -T -e DJANGO_SETTINGS_MODULE=config.settings web python - < seed.py | tr -d '\r' | sed -n 's/^DAST_SESSION=//p')"
if [ -z "$DAST_SESSION" ]; then
  echo "::error::Nie udało się utworzyć sesji testowej."
  exit 1
fi

# Bez działającej sesji skan sprawdziłby tylko strony publiczne, a wyglądałby na udany.
# Produkcyjne nazwy ciasteczek mają prefiks __Host- (config/settings.py).
compose exec -T web python - "$DAST_SESSION" <<'PY'
import sys
import urllib.request

req = urllib.request.Request("http://localhost:8000/konto/password_change/", headers={
    "Cookie": f"__Host-sessionid={sys.argv[1]}", "X-Forwarded-Proto": "https"})
url = urllib.request.urlopen(req, timeout=10).geturl()
if not url.endswith("/konto/password_change/"):
    sys.exit("Sesja testowa nie działa: " + url)
print("Sesja testowa działa.")
PY

gate=0
run_zap() { # <nazwa przebiegu> <nagłówek Cookie>
  local name="$1" code=0 seconds
  # Plan i raporty kopiujemy przez `docker cp`, a nie montujemy – ZAP działa jako inny użytkownik niż runner.
  docker create --name owoce-zap --network owoce-dast_default "$ZAP" \
    bash -c "mkdir -p /zap/wrk/out && zap.sh -cmd -autorun /zap/plan.yaml" > /dev/null
  # ZAP nie podstawia zmiennych środowiskowych w regułach replacera, więc robimy to sami.
  sed "s/@COOKIE@/$2/" plan.yaml > "$OUT/plan.yaml"
  tar -C "$OUT" -cf - --mode=644 plan.yaml | docker cp - owoce-zap:/zap/
  rm "$OUT/plan.yaml"
  docker start -a owoce-zap 2>&1 | tee "$OUT/zap-$name.log" || code=$?
  docker cp owoce-zap:/zap/wrk/out/. - | tar -C "$OUT" -xf - || true
  docker rm -f owoce-zap > /dev/null
  if [ ! -s "$OUT/zap.json" ] || [ "$code" -eq 1 ]; then
    echo "::error::Przebieg $name: plan ZAP zakończył się błędem (kod $code)."
    exit 1
  fi
  mv "$OUT/zap.json" "$OUT/zap-$name.json"
  mv "$OUT/zap.html" "$OUT/zap-$name.html"
  # Skan ucięty limitem czasu (plan.yaml: 15 min) pominął część reguł, więc nie jest wynikiem.
  seconds="$(sed -nE 's/.*Job activeScan finished, time taken: ([0-9]+):([0-9]+):([0-9]+).*/\1*3600+\2*60+\3/p' "$OUT/zap-$name.log" | sed -E 's/(^|[*+])0+([0-9])/\1\2/g')"
  if [ -z "$seconds" ] || [ "$((seconds))" -ge 895 ]; then
    echo "::error::Przebieg $name: skan aktywny nie dobiegł końca."
    gate=1
  fi
}
run_zap anonimowy "__Host-csrftoken=$DAST_CSRF"
run_zap zalogowany "__Host-sessionid=$DAST_SESSION; __Host-csrftoken=$DAST_CSRF"

# Ścieżki względne: Python na Windows nie rozumie ścieżek Git Bash.
cp gate.py "$OUT/gate.py"
(cd "$OUT" && python3 gate.py "${GITHUB_STEP_SUMMARY:-podsumowanie.md}" zap-anonimowy.json zap-zalogowany.json) || gate=1
rm -f "$OUT/gate.py"

# Skan aktywny podsyła złośliwe dane – każdy błąd 500 to nieobsłużone wejście.
compose logs --no-color web > "$OUT/aplikacja.log" 2>&1
if grep -q "Internal Server Error" "$OUT/aplikacja.log"; then
  echo "::error::Aplikacja zwróciła błąd 500 podczas skanu – szczegóły w aplikacja.log."
  grep "Internal Server Error" "$OUT/aplikacja.log" | sed "s/^[^|]*| //" | sort | uniq -c | sort -rn | sed -n 1,20p
  gate=1
fi

# Skan, którego formularze odbijają się od CSRF albo logowania, wygląda na czysty, choć niczego nie sprawdził.
for form in 'POST /owoc/[^ ]+/komentarz/ HTTP[^"]*" 302' 'POST /owoc/[^ ]+/ocen/ HTTP[^"]*" 302' \
  'POST /konto/login/ HTTP[^"]*" 200' 'POST /rejestracja/ HTTP[^"]*" (200|302)'; do
  if ! grep -qE "$form" "$OUT/aplikacja.log"; then
    echo "::error::Skan nie dotarł do formularza: $form"
    gate=1
  fi
done
exit "$gate"
