"""Dane testowe dla DAST. Wypisuje sesję zwykłego użytkownika, żeby skaner widział też formularze po zalogowaniu."""
import secrets

import django

django.setup()

from django.contrib.auth import (  # noqa: E402
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
    get_user_model,
)
from django.contrib.sessions.backends.db import SessionStore  # noqa: E402

from fruits.models import Comment, Fruit  # noqa: E402

user = get_user_model().objects.create_user("dast", email="dast@example.com", password=secrets.token_urlsafe(24))
Comment.objects.create(user=user, fruit=Fruit.objects.order_by("pk").first(), text="Komentarz testowy DAST")

# Strony owoców różnią się tylko treścią; trzy wystarczą, a przy trzydziestu skan nie mieścił się w limicie czasu.
Fruit.objects.exclude(pk__in=list(Fruit.objects.order_by("pk").values_list("pk", flat=True)[:3])).delete()

session = SessionStore()
session[SESSION_KEY] = str(user.pk)
session[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
session[HASH_SESSION_KEY] = user.get_session_auth_hash()
session.create()
print(f"DAST_SESSION={session.session_key}")
