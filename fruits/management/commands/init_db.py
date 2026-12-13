"""Przygotowanie bazy przy wdrożeniu: migracje + przykładowe zdjęcia + sprzątanie danych bezpieczeństwa.

Uruchomienie: python manage.py init_db
W Azure uruchamia to jednorazowe zadanie (Container Apps Job) przy każdym wdrożeniu – nie robią tego
instancje aplikacji przy starcie, żeby kilka instancji nie migrowało bazy jednocześnie.
Polecenie można odpalać wielokrotnie: migracje już wykonane i zdjęcia już wgrane są pomijane.
"""
import os

from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Wykonuje migracje i wgrywa przykładowe zdjęcia (do uruchamiania przy wdrożeniu)."

    def handle(self, *args, **options):
        call_command("migrate", interactive=False)
        call_command("load_sample_photos")
        call_command("security_cleanup")  # stare wpisy dziennika zdarzeń, wygasłe sesje i blokady
        if os.environ.get("DJANGO_APP_DB_USER") and os.environ.get("DJANGO_APP_DB_PASSWORD"):
            # osobne konto bazy aplikacji z prawami tylko do danych (fruits/dbaccess.py) – także dla tabel z nowych migracji
            call_command("app_db_role")
        self.stdout.write(self.style.SUCCESS("Baza gotowa."))
