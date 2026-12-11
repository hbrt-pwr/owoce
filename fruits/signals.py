"""Sygnały Django → dziennik zdarzeń i monitoring sesji."""
from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from . import audit, firewall, sessions, twofactor
from .models import IPBlock


@receiver(user_logged_in)
def on_login(sender, request, user, **kwargs):
    if request is None:
        return
    sessions.start_tracking(request, user)
    twofactor.on_login(request, user)
    audit.log_event(audit.Kind.LOGIN, request, user=user)


@receiver(user_logged_out)
def on_logout(sender, request, user, **kwargs):
    if request is None:
        return
    sessions.end_tracking([request.session.session_key], "wylogowanie")
    if not getattr(request, "_security_logout", False):
        audit.log_event(audit.Kind.LOGOUT, request, user=user)


@receiver(user_login_failed)
def on_login_failed(sender, credentials, request=None, **kwargs):
    # credentials ma już zamaskowane hasło – zapisujemy tylko nazwę użytkownika
    username = str(credentials.get("username", ""))[:150]
    user = get_user_model().objects.filter(username=username).first() if username else None
    audit.log_event(audit.Kind.LOGIN_FAILED, request, user=user, username=username,
                    konto_istnieje=user is not None)


@receiver([post_save, post_delete], sender=IPBlock)
def on_ip_block_change(sender, **kwargs):
    firewall.invalidate_blocklist()
