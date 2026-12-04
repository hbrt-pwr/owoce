"""Sprzątanie danych bezpieczeństwa: stare wpisy dziennika, zakończone sesje, wygasłe blokady i liczniki.

Uruchamiane przy każdym wdrożeniu (init_db); można też ręcznie: python manage.py security_cleanup
"""
from datetime import timedelta

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone

from fruits.models import IPBlock, RateCounter, SecurityEvent, UserSession


class Command(BaseCommand):
    help = "Usuwa stare wpisy dziennika zdarzeń, zakończone sesje i wygasłe blokady IP."

    def handle(self, *args, **options):
        now = timezone.now()
        events = SecurityEvent.objects.filter(created_at__lt=now - timedelta(days=settings.SECURITY_LOG_RETENTION_DAYS)).delete()[0]
        old = now - timedelta(days=30)
        tracked = (UserSession.objects.filter(ended_at__lt=old).delete()[0]
                   + UserSession.objects.filter(expires_at__lt=old).delete()[0])
        blocks = IPBlock.objects.filter(expires_at__lt=old).delete()[0]
        counters = RateCounter.objects.filter(expires_at__lt=now).delete()[0]
        call_command("clearsessions")  # wygasłe sesje Django
        self.stdout.write(f"Usunięto: zdarzeń {events}, sesji {tracked}, blokad {blocks}, liczników {counters}.")
