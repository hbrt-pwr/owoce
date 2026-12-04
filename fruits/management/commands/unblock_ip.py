"""Awaryjne zdjęcie blokady IP – gdy admin sam się zablokował i nie może wejść do panelu.

W Azure: az containerapp exec -g rg-owoce -n owoce --command "python manage.py unblock_ip 203.0.113.7"
Bez argumentu wypisuje aktywne blokady.
"""
import ipaddress

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from fruits import audit
from fruits.models import IPBlock


class Command(BaseCommand):
    help = "Zdejmuje blokady obejmujące podany adres IP (bez argumentu: lista aktywnych blokad)."

    def add_arguments(self, parser):
        parser.add_argument("ip", nargs="?")

    def handle(self, *args, **options):
        active = IPBlock.objects.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        if not options["ip"]:
            for block in active:
                self.stdout.write(f"{block.network}\t{block.expires_at or 'na stałe'}\t{block.reason}")
            return
        try:
            addr = ipaddress.ip_address(options["ip"])
        except ValueError:
            raise CommandError("To nie jest poprawny adres IP.") from None
        removed = [b for b in active if addr in ipaddress.ip_network(b.network, strict=False)]
        for block in removed:
            audit.log_event(audit.Kind.IP_UNBLOCKED, ip_adres=block.network, przez="manage.py unblock_ip")
            block.delete()
        self.stdout.write(f"Zdjęto blokad: {len(removed)}.")
