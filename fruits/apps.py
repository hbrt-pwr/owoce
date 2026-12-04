from django.apps import AppConfig


class FruitsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "fruits"
    verbose_name = "Owoce i oceny"

    def ready(self):
        from . import signals  # noqa: F401 – rejestruje odbiorców sygnałów (dziennik zdarzeń, sesje)
