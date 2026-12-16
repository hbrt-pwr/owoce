# Obraz aplikacji Owocownik – ten sam obraz uruchamia każda instancja za load balancerem.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_DEBUG=0 \
    PORT=8000

WORKDIR /app

# Poprawki bezpieczeństwa systemu (np. OpenSSL), które Debian wydał po zbudowaniu obrazu bazowego –
# bez nich Grype w CI blokuje obraz, zanim nowa wersja python:3.12-slim pojawi się w Docker Hub.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Pliki statyczne budowane raz, w obrazie (klucz tylko na czas budowania, prawdziwy przychodzi ze zmiennych).
RUN DJANGO_SECRET_KEY=build-only python manage.py collectstatic --noinput

# Aplikacja nie działa jako root (CIS Docker 4.1). Bez bitów setuid/setgid w systemie (CIS Docker 4.8) – nawet
# po włamaniu do procesu aplikacji nie ma programu, który podniósłby uprawnienia do roota.
RUN useradd --create-home --uid 10001 app && chown -R app /app \
    && (find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true)
USER app

# CIS Docker 4.6: obraz sam mówi, czy działa (docker ps, docker compose). W Azure Container Apps tę samą rolę pełnią
# sondy ingressu na /healthz/; HEALTHCHECK z obrazu jest tam ignorowany.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/healthz/', timeout=4)"

# Commit, z którego powstał obraz – pokazuje go /healthz/ i sprawdza CD. Na końcu, żeby nie unieważniać cache warstw.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
LABEL org.opencontainers.image.revision=${APP_VERSION}

EXPOSE 8000

# HTTP w sieci prywatnej – TLS kończy się na load balancerze.
# Migracje NIE są tu uruchamiane: przy kilku instancjach robi to jednorazowe zadanie przy wdrożeniu
# (docker run ... python manage.py migrate), żeby instancje nie migrowały bazy równocześnie.
CMD gunicorn config.wsgi:application --bind 0.0.0.0:${PORT} --workers ${GUNICORN_WORKERS:-3} --access-logfile -
