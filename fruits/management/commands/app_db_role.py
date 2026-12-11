"""Zakłada / aktualizuje osobne konto bazy dla aplikacji (zasada najmniejszych uprawnień, fruits/dbaccess.py).

Uruchamiać kontem administratora bazy – robi to zadanie migracji (init_db) przy każdym wdrożeniu, jeśli ma ustawione
DJANGO_APP_DB_USER i DJANGO_APP_DB_PASSWORD. Pierwsze przełączenie aplikacji: deploy/azure/9-konto-bazy.ps1.
"""
import os

from django.core.management.base import BaseCommand, CommandError

from fruits import dbaccess


class Command(BaseCommand):
    help = "Zakłada konto bazy dla aplikacji z prawami tylko do danych (SELECT/INSERT/UPDATE/DELETE)."

    def add_arguments(self, parser):
        parser.add_argument("--user", default=os.environ.get("DJANGO_APP_DB_USER", ""))

    def handle(self, *args, user, **options):
        password = os.environ.get("DJANGO_APP_DB_PASSWORD", "")
        if not user or not password:
            raise CommandError("Ustaw DJANGO_APP_DB_USER i DJANGO_APP_DB_PASSWORD (hasło tylko w zmiennej, nie w argumencie).")
        try:
            dbaccess.ensure_app_role(user, password, out=self.stdout.write)
        except (RuntimeError, ValueError) as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(self.style.SUCCESS(f"Konto {user} gotowe."))
