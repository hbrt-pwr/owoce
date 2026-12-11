"""Pokaz: jakim kontem aplikacja łączy się z bazą i czego NIE może zrobić (zasada najmniejszych uprawnień).

W Azure: portal → aplikacja kontenera owoce → Konsola:  python manage.py db_privileges
Każda próba jest wykonywana w transakcji, którą polecenie zawsze cofa – nawet dozwolona operacja niczego nie zmienia.
"""
from django.core.management.base import BaseCommand

from fruits import dbaccess


class Command(BaseCommand):
    help = "Pokazuje konto bazy aplikacji i sprawdza, które operacje są dla niego zabronione."

    def handle(self, *args, **options):
        status = dbaccess.account_status()
        if status["user"] is None:
            self.stdout.write(f"Baza {status['vendor']} (lokalnie) – konta i uprawnienia dotyczą tylko PostgreSQL w chmurze.")
            return
        self.stdout.write(f"Konto bazy aplikacji: {status['user']}")
        if status["limited"]:
            self.stdout.write(self.style.SUCCESS("Uprawnienia ograniczone do danych ✔"))
        else:
            self.stdout.write(self.style.ERROR("Za szerokie uprawnienia: " + ", ".join(status["problems"])))
        self.stdout.write("")
        for label, ok, expected, error in dbaccess.run_probes():
            verdict = "DOZWOLONE" if ok else "ODMOWA"
            style = self.style.SUCCESS if ok == expected else self.style.ERROR
            line = f"{label:<45} {verdict}"
            if error:
                line += f"  ({error})"
            self.stdout.write(style(line))
        self.stdout.write("\nWszystkie próby zostały cofnięte (ROLLBACK).")
