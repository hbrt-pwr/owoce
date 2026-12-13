"""Walidatory haseł – polityka Owocownika (AUTH_PASSWORD_VALIDATORS w config/settings.py).

Hasło: co najmniej 10 znaków (wbudowany MinimumLengthValidator) oraz po co najmniej jednej wielkiej literze,
małej literze, cyfrze i znaku specjalnym (ten walidator, osobno dla każdej klasy znaków – dzięki temu lista
wymogów przy rejestracji odhacza każdy punkt osobno).
"""
from django.core.exceptions import ValidationError


def _is_symbol(ch):
    return not ch.isalnum() and not ch.isspace()


class CharacterClassValidator:
    KINDS = {
        "upper": (str.isupper, "co najmniej jedną wielką literę"),
        "lower": (str.islower, "co najmniej jedną małą literę"),
        "digit": (str.isdigit, "co najmniej jedną cyfrę"),
        "symbol": (_is_symbol, "co najmniej jeden znak specjalny (np. ! ? @ # - _)"),
    }

    def __init__(self, kind):
        if kind not in self.KINDS:
            raise ValueError(f"Nieznany rodzaj znaków: {kind}")
        self.kind = kind
        self.test, self.text = self.KINDS[kind]

    def validate(self, password, user=None):
        if not any(self.test(ch) for ch in password):
            raise ValidationError(f"Hasło musi zawierać {self.text}.", code=f"password_no_{self.kind}")

    def get_help_text(self):
        return f"Twoje hasło musi zawierać {self.text}."


class PwnedPasswordValidator:
    """Odrzuca hasła, które pojawiły się w znanych wyciekach danych (Have I Been Pwned, „Pwned Passwords”).

    k-anonimowość: liczymy SHA-1 hasła i wysyłamy tylko jego 5 pierwszych znaków. Serwis zwraca kilkaset końcówek
    skrótów z tym początkiem (z dopełnieniem fałszywymi wpisami – Add-Padding), a porównanie robimy u siebie.
    Ani hasło, ani jego pełny skrót nie opuszczają serwera. Zalecenie NIST SP 800-63B: sprawdzać nowe hasła
    z listami haseł z wycieków.

    Gdy serwis nie odpowiada (awaria, brak sieci), hasło przechodzi i zostaje ostrzeżenie w logach –
    awaria cudzej usługi nie może zablokować rejestracji. Nie bierze udziału w liście sprawdzanej na żywo
    przy wpisywaniu hasła (live_check = False): tam szłoby zapytanie przy każdym znaku.
    """
    live_check = False
    API = "https://api.pwnedpasswords.com/range/"

    def validate(self, password, user=None):
        from django.conf import settings

        if not getattr(settings, "PWNED_PASSWORDS_CHECK", False) or not password:
            return
        count = pwned_count(password, getattr(settings, "PWNED_PASSWORDS_TIMEOUT", 3))
        if count:
            raise ValidationError(
                "To hasło pojawiło się w znanych wyciekach danych (%(count)s razy) – atakujący sprawdzają takie "
                "hasła w pierwszej kolejności. Wybierz inne.", code="password_pwned", params={"count": f"{count:,}".replace(",", " ")})

    def get_help_text(self):
        return "Twoje hasło nie może występować w znanych wyciekach danych."


def pwned_count(password, timeout=3):
    """Ile razy hasło wystąpiło w wyciekach (0 = nie wystąpiło albo serwis nie odpowiedział)."""
    import hashlib
    import logging
    import urllib.request

    # SHA-1 to format wymagany przez API (k-anonimowość) – skrót nie jest nigdzie przechowywany, a serwis dostaje
    # tylko jego 5 pierwszych znaków. Hasła w bazie nadal hashuje Django (PBKDF2). Wyjątek w ci/sarif_gate.py.
    digest = hashlib.sha1(password.encode("utf-8"), usedforsecurity=False).hexdigest().upper()  # nosec B324
    prefix, suffix = digest[:5], digest[5:]
    request = urllib.request.Request(PwnedPasswordValidator.API + prefix,
                                     headers={"Add-Padding": "true", "User-Agent": "Owocownik-password-check"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310 – stały adres https
            body = response.read(2_000_000).decode("utf-8", "replace")
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("Pwned Passwords nie odpowiada – hasło nie zostało sprawdzone w wyciekach")
        return 0
    for line in body.splitlines():
        candidate, _, count = line.strip().partition(":")
        if candidate == suffix:
            try:
                return int(count)  # wpisy-dopełnienie mają licznik 0
            except ValueError:
                return 0
    return 0
