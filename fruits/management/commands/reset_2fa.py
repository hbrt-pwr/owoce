"""Awaryjny reset logowania dwuetapowego, gdy jedyny administrator zgubił telefon i kody zapasowe.

W Azure: portal → aplikacja kontenera → Konsola:  python manage.py reset_2fa <nazwa_konta>
Przy następnym logowaniu konto skonfiguruje 2FA od nowa. Wszystkie sesje konta są kończone.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from fruits import audit, sessions
from fruits.models import TwoFactorDevice


class Command(BaseCommand):
    help = "Usuwa 2FA konta (zgubiony telefon) i kończy jego sesje."

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, *args, username, **options):
        user = get_user_model().objects.filter(username=username).first()
        if user is None:
            raise CommandError(f"Nie ma konta {username!r}.")
        if not TwoFactorDevice.objects.filter(user=user).delete()[0]:
            self.stdout.write(f"Konto {username} nie ma włączonego 2FA.")
            return
        ended = sessions.terminate_sessions(user=user, reason="reset 2FA")
        audit.log_event(audit.Kind.TWO_FA_RESET, user=user, przez="manage.py reset_2fa", zakonczone_sesje=ended)
        self.stdout.write(self.style.SUCCESS(f"Zresetowano 2FA konta {username} (zakończone sesje: {ended})."))
