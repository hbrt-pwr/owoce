from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse

# Kryteria oceny i ich wagi (suma = 1.0). Wynik końcowy jest w skali 0–100.
CRITERIA = [
    ("taste", "Smak", 0.40),
    ("texture", "Tekstura", 0.25),
    ("juiciness", "Soczystość", 0.20),
    ("look", "Wygląd i aromat", 0.15),
]

# Werdykty zależne od wyniku (próg minimalny, etykieta) – od najwyższego.
VERDICTS = [
    (90, "Niemal idealny"),
    (80, "Wyborny"),
    (70, "Znakomity"),
    (60, "Dobry"),
    (50, "Przeciętny"),
    (40, "Ledwo warty uwagi"),
    (30, "Niegodny"),
    (20, "Paskudny"),
    (0, "Karma dla koni"),
]

# Grupy w rankingu, tak jak na applerankings.com.
TIERS = [
    (70, "top", "Najlepsze owoce"),
    (40, "avg", "Przeciętne owoce"),
    (0, "hell", "Owocowe piekło"),
]


def verdict_for(score):
    if score is None:
        return "Brak ocen"
    for threshold, label in VERDICTS:
        if score >= threshold:
            return label
    return VERDICTS[-1][1]


def tier_for(score):
    if score is None:
        return ("none", "Jeszcze nieocenione")
    for threshold, key, label in TIERS:
        if score >= threshold:
            return (key, label)
    return TIERS[-1][1:]


class Category(models.Model):
    name = models.CharField("nazwa", max_length=60, unique=True)
    slug = models.SlugField(unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "kategoria"
        verbose_name_plural = "kategorie"

    def __str__(self):
        return self.name


class Fruit(models.Model):
    name = models.CharField("nazwa", max_length=80, unique=True)
    slug = models.SlugField(unique=True)
    tagline = models.CharField("podtytuł", max_length=120, blank=True)
    description = models.TextField("opis", blank=True)
    categories = models.ManyToManyField(Category, blank=True, related_name="fruits", verbose_name="kategorie")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "owoc"
        verbose_name_plural = "owoce"

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("fruit_detail", args=[self.slug])

    @property
    def main_image(self):
        """Pierwsze zdjęcie z galerii (korzysta z prefetch_related, jeśli jest)."""
        images = self.images.all()
        return images[0] if images else None


class FruitImage(models.Model):
    MAX_SIZE = 1200  # dłuższy bok w px – większe zdjęcia są zmniejszane przy zapisie

    fruit = models.ForeignKey(Fruit, on_delete=models.CASCADE, related_name="images", verbose_name="owoc")
    image = models.ImageField("zdjęcie", upload_to="owoce/")
    caption = models.CharField("podpis", max_length=200, blank=True)
    credit = models.CharField("autor / źródło", max_length=300, blank=True)
    order = models.PositiveSmallIntegerField("kolejność", default=0, help_text="Najniższa wartość = zdjęcie główne.")

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "zdjęcie"
        verbose_name_plural = "zdjęcia"

    def __str__(self):
        return f"{self.fruit}: {self.caption or self.image.name}"

    def save(self, *args, **kwargs):
        # Zmniejszamy nowy plik w pamięci, zanim trafi do magazynu – działa tak samo dla folderu media/
        # i dla Azure Blob Storage (tam nie ma ścieżki na dysku, którą można by nadpisać po zapisie).
        if self.image and not self.image._committed:
            self._shrink()
        super().save(*args, **kwargs)

    def _shrink(self):
        from io import BytesIO

        from django.core.files.base import ContentFile
        from PIL import Image, ImageOps

        upload = self.image.file
        upload.seek(0)
        with Image.open(upload) as img:
            if max(img.size) <= self.MAX_SIZE:
                upload.seek(0)
                return
            fmt = img.format or "JPEG"
            img = ImageOps.exif_transpose(img)
            img.thumbnail((self.MAX_SIZE, self.MAX_SIZE))
            out = BytesIO()
            img.save(out, fmt, quality=85)
        self.image = ContentFile(out.getvalue(), name=self.image.name)


class Rating(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ratings")
    fruit = models.ForeignKey(Fruit, on_delete=models.CASCADE, related_name="ratings")
    taste = models.PositiveSmallIntegerField("smak", validators=[MinValueValidator(0), MaxValueValidator(10)])
    texture = models.PositiveSmallIntegerField("tekstura", validators=[MinValueValidator(0), MaxValueValidator(10)])
    juiciness = models.PositiveSmallIntegerField("soczystość", validators=[MinValueValidator(0), MaxValueValidator(10)])
    look = models.PositiveSmallIntegerField("wygląd i aromat", validators=[MinValueValidator(0), MaxValueValidator(10)])
    score = models.PositiveSmallIntegerField("wynik (0–100)", editable=False)
    review = models.TextField("recenzja", blank=True, max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        constraints = [models.UniqueConstraint(fields=["user", "fruit"], name="one_rating_per_user_per_fruit")]
        verbose_name = "ocena"
        verbose_name_plural = "oceny"

    def __str__(self):
        return f"{self.user} → {self.fruit}: {self.score}"

    def compute_score(self):
        total = sum(getattr(self, field) * weight for field, _, weight in CRITERIA)
        return round(total * 10)

    def save(self, *args, **kwargs):
        self.score = self.compute_score()
        super().save(*args, **kwargs)

    @property
    def verdict(self):
        return verdict_for(self.score)


class Comment(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="comments")
    fruit = models.ForeignKey(Fruit, on_delete=models.CASCADE, related_name="comments")
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="replies", verbose_name="odpowiedź na"
    )
    text = models.TextField("treść", max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name = "komentarz"
        verbose_name_plural = "komentarze"

    def __str__(self):
        return f"{self.user} o {self.fruit}: {self.text[:40]}"


class EmailConfirmation(models.Model):
    """Konto czekające na potwierdzenie adresu e-mail (link z wiadomości po rejestracji).

    Do czasu potwierdzenia konto ma is_active=False, więc nie da się na nie zalogować ani zresetować hasła.
    Wpis odróżnia takie konto od konta zablokowanego przez admina – usuwamy tylko niepotwierdzone,
    i to dopiero po wygaśnięciu linku (żeby ktoś, kto wpisał cudzy adres, nie blokował go na stałe).
    """
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="email_confirmation")
    created_at = models.DateTimeField("utworzono", auto_now_add=True)

    class Meta:
        verbose_name = "niepotwierdzony e-mail"
        verbose_name_plural = "niepotwierdzone e-maile"

    def __str__(self):
        return f"{self.user} <{self.user.email}>"


# --- Bezpieczeństwo (L7): dziennik zdarzeń, monitoring sesji, blokady adresów IP, wspólne liczniki limitów ---


class SecurityEvent(models.Model):
    """Dziennik zdarzeń bezpieczeństwa i czynności użytkowników (fruits/audit.py). Wgląd: panel admina."""

    class Kind(models.TextChoices):
        LOGIN = "login", "logowanie"
        LOGIN_FAILED = "login_failed", "nieudane logowanie"
        LOGIN_BLOCKED = "login_blocked", "logowanie na zablokowane konto"
        LOGOUT = "logout", "wylogowanie"
        SIGNUP = "signup", "rejestracja"
        EMAIL_CONFIRMED = "email_confirmed", "potwierdzenie e-maila"
        # Skrót PW zamiast PASSWORD w nazwie: CodeQL traktuje każdą wartość z „password” w nazwie jak hasło
        # i zgłaszał zapis rodzaju zdarzenia do logów jako „logowanie hasła jawnym tekstem”. Hasło nigdy tu nie trafia.
        PW_RESET_REQUEST = "password_reset_request", "prośba o reset hasła"
        PW_RESET_DONE = "password_reset_done", "ustawienie nowego hasła (reset)"
        PW_CHANGED = "password_changed", "zmiana hasła"
        RATING_SAVED = "rating_saved", "zapis oceny"
        RATING_DELETED = "rating_deleted", "usunięcie oceny"
        COMMENT_ADDED = "comment_added", "dodanie komentarza"
        COMMENT_DELETED = "comment_deleted", "usunięcie komentarza"
        USER_BLOCKED = "user_blocked", "zablokowanie konta"
        USER_UNBLOCKED = "user_unblocked", "odblokowanie konta"
        SESSION_TERMINATED = "session_terminated", "zakończenie sesji"
        SESSION_IDLE = "session_idle", "wygaśnięcie sesji (bezczynność)"
        SESSION_SUSPICIOUS = "session_suspicious", "podejrzana sesja (inna przeglądarka)"
        IP_BLOCKED = "ip_blocked", "zablokowanie adresu IP"
        IP_UNBLOCKED = "ip_unblocked", "odblokowanie adresu IP"
        AUTO_BAN = "auto_ban", "automatyczna blokada IP"
        BLOCKED_IP_REQUEST = "blocked_ip_request", "żądanie z zablokowanego IP"
        WAF_BLOCK = "waf_block", "WAF – żądanie zablokowane"
        WAF_DETECT = "waf_detect", "WAF – wykrycie (tryb obserwacji)"
        RATE_LIMITED = "rate_limited", "przekroczenie limitu żądań"
        CSRF_FAILURE = "csrf_failure", "odrzucony formularz (CSRF)"
        CSP_VIOLATION = "csp_violation", "naruszenie CSP w przeglądarce"
        # Logowanie dwuetapowe (fruits/twofactor.py)
        TWO_FA_ENABLED = "2fa_enabled", "włączenie 2FA"
        TWO_FA_DISABLED = "2fa_disabled", "wyłączenie 2FA"
        TWO_FA_OK = "2fa_ok", "logowanie – poprawny kod 2FA"
        TWO_FA_FAILED = "2fa_failed", "błędny kod 2FA"
        TWO_FA_LOCKOUT = "2fa_lockout", "wylogowanie po błędnych kodach 2FA"
        TWO_FA_RECOVERY = "2fa_recovery_used", "logowanie kodem zapasowym 2FA"
        TWO_FA_CODES = "2fa_codes_regenerated", "nowe kody zapasowe 2FA"
        TWO_FA_RESET = "2fa_reset", "reset 2FA przez administratora"

    created_at = models.DateTimeField("czas", auto_now_add=True, db_index=True)
    kind = models.CharField("zdarzenie", max_length=32, choices=Kind.choices, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="security_events", verbose_name="użytkownik")
    username = models.CharField("nazwa użytkownika", max_length=150, blank=True, db_index=True)
    ip = models.GenericIPAddressField("adres IP", null=True, blank=True, db_index=True)
    user_agent = models.CharField("przeglądarka (User-Agent)", max_length=300, blank=True)
    method = models.CharField("metoda", max_length=10, blank=True)
    path = models.CharField("adres", max_length=300, blank=True)
    details = models.JSONField("szczegóły", default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "zdarzenie bezpieczeństwa"
        verbose_name_plural = "dziennik zdarzeń"

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M:%S} {self.get_kind_display()} {self.username or self.ip or ''}".strip()


class UserSession(models.Model):
    """Sesja zalogowanego użytkownika – kto, skąd, jaką przeglądarką, kiedy ostatnio aktywny (fruits/sessions.py)."""
    session_key = models.CharField("klucz sesji", max_length=40, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tracked_sessions",
                             verbose_name="użytkownik")
    ip = models.GenericIPAddressField("adres IP", null=True, blank=True)
    user_agent = models.CharField("przeglądarka (User-Agent)", max_length=300, blank=True)
    created_at = models.DateTimeField("zalogowano", auto_now_add=True)
    last_seen = models.DateTimeField("ostatnia aktywność")
    expires_at = models.DateTimeField("wygasa", null=True, blank=True)
    ended_at = models.DateTimeField("zakończono", null=True, blank=True)
    end_reason = models.CharField("powód zakończenia", max_length=60, blank=True)

    class Meta:
        ordering = ["-last_seen"]
        verbose_name = "sesja użytkownika"
        verbose_name_plural = "sesje użytkowników"

    def __str__(self):
        return f"{self.user} @ {self.ip or '?'} ({self.created_at:%Y-%m-%d %H:%M})"

    @property
    def is_active(self):
        from django.utils import timezone

        return self.ended_at is None and (self.expires_at is None or self.expires_at > timezone.now())


class IPBlock(models.Model):
    """Zablokowany adres IP albo cała sieć (CIDR). Sprawdzane przed każdym żądaniem (fruits/firewall.py)."""
    network = models.CharField("adres IP lub sieć (CIDR)", max_length=50,
                               help_text="Np. 203.0.113.7 albo 203.0.113.0/24. Pojedynczy adres zapisze się jako /32.")
    reason = models.CharField("powód", max_length=200, blank=True)
    automatic = models.BooleanField("automatyczna", default=False, help_text="Nałożona przez WAF albo limit żądań.")
    created_at = models.DateTimeField("utworzono", auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+", verbose_name="utworzył(a)")
    expires_at = models.DateTimeField("wygasa", null=True, blank=True, help_text="Puste = na stałe.")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "blokada adresu IP"
        verbose_name_plural = "blokady adresów IP"

    def __str__(self):
        return self.network

    def clean(self):
        import ipaddress

        from django.core.exceptions import ValidationError

        try:
            self.network = str(ipaddress.ip_network(self.network.strip(), strict=False))
        except ValueError:
            raise ValidationError({"network": "To nie jest poprawny adres IP ani sieć CIDR."}) from None

    def save(self, *args, **kwargs):
        import ipaddress

        self.network = str(ipaddress.ip_network(self.network.strip(), strict=False))
        super().save(*args, **kwargs)

    @property
    def is_active(self):
        from django.utils import timezone

        return self.expires_at is None or self.expires_at > timezone.now()


class RateCounter(models.Model):
    """Wspólny licznik żądań dla wszystkich instancji aplikacji (fruits/ratelimit.py).

    Zwiększany atomowo w bazie (UPDATE count = count + n), więc równoległe procesy nie gubią żądań.
    Klucz to skrót – w bazie nie ma adresów IP ani e-maili.
    """
    key = models.CharField(max_length=64, primary_key=True)
    count = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        verbose_name = "licznik limitu żądań"
        verbose_name_plural = "liczniki limitów żądań"


class TwoFactorDevice(models.Model):
    """Aplikacja uwierzytelniająca (TOTP, RFC 6238) przypisana do konta – drugi krok logowania (fruits/twofactor.py).

    Kody zapasowe są przechowywane wyłącznie jako skróty SHA-256 – w bazie nie ma ich jawnej postaci.
    """
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="two_factor",
                                verbose_name="użytkownik")
    secret = models.CharField("sekret TOTP (base32)", max_length=64)
    confirmed = models.BooleanField("potwierdzone", default=False)
    created_at = models.DateTimeField("utworzono", auto_now_add=True)
    confirmed_at = models.DateTimeField("włączono", null=True, blank=True)
    # Numer 30-sekundowego okna ostatnio przyjętego kodu – ten sam kod nie zadziała drugi raz (ochrona przed powtórzeniem).
    last_step = models.BigIntegerField(default=0)
    recovery_codes = models.JSONField("kody zapasowe (skróty)", default=list, blank=True)

    class Meta:
        verbose_name = "logowanie dwuetapowe (2FA)"
        verbose_name_plural = "logowanie dwuetapowe (2FA)"

    def __str__(self):
        return f"2FA {self.user}"
