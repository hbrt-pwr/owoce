import io
import os
import secrets
import subprocess
import sys
import tempfile
import time
import unittest

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection as _connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import Comment, Fruit, FruitImage, Rating

PW = "Owocowe-Haslo-123"
SCORES = {"taste": 9, "texture": 8, "juiciness": 7, "look": 6, "review": "Pyszne"}


def _confirmation_link(index=-1):
    """Link potwierdzający z (domyślnie ostatniego) wysłanego e-maila."""
    from django.core import mail

    return next(line.strip() for line in mail.outbox[index].body.splitlines() if "/rejestracja/potwierdz/" in line)


def pass_2fa(client, user):
    """Drugi krok logowania w testach: konto dostaje aplikację uwierzytelniającą i podaje aktualny kod."""
    from . import twofactor
    from .models import TwoFactorDevice

    device, _ = TwoFactorDevice.objects.get_or_create(user=user, defaults={"secret": twofactor.new_secret(), "confirmed": True})
    TwoFactorDevice.objects.filter(pk=device.pk).update(confirmed=True, last_step=0)
    code = twofactor.code_at(device.secret, int(time.time() // twofactor.STEP))
    client.post(reverse("two_factor_verify"), {"code": code})
    return client


class FruitSiteTests(TestCase):
    def setUp(self):
        self.fruit = Fruit.objects.get(slug="jablko")  # z migracji 0002
        self.alice = User.objects.create_user("alice", password=PW)
        self.bob = User.objects.create_user("bob", password=PW)
        self.admin = User.objects.create_user("szef", password=PW, is_staff=True)

    def test_seed_has_fruits_but_no_ratings(self):
        self.assertGreater(Fruit.objects.count(), 20)
        self.assertEqual(Rating.objects.count(), 0)
        self.assertEqual(Comment.objects.count(), 0)

    def test_pages_render(self):
        for url in [reverse("home"), reverse("how_we_rate"), self.fruit.get_absolute_url(),
                    reverse("login"), reverse("signup"), reverse("profile", args=["alice"])]:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertContains(self.client.get(reverse("home") + "?kategoria=cytrusowe"), "Cytryna")

    def test_signup_logs_in_only_after_email_confirmation(self):
        r = self.client.post(reverse("signup"), {"username": "nowy", "email": "nowy@example.com",
                                                 "password1": PW, "password2": PW})
        self.assertRedirects(r, reverse("signup_done"))
        self.assertNotContains(self.client.get(reverse("home")), "Wyloguj")
        self.client.post(_confirmation_link())
        self.assertContains(self.client.get(reverse("home")), "Wyloguj")

    def test_site_name_is_owocownik(self):
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn("<title>Ranking – Owocownik</title>", html)
        self.assertNotIn("FruitRankings", html)
        self.assertNotIn("wersja lokalna", html)

    def test_fruit_menu_uses_slugs_and_external_script(self):
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn('<option value="jablko">', html)
        self.assertIn("fruit-menu.js", html)
        self.assertNotIn("onchange", html)
        # static/fruit-menu.js skleja adres ze stałej ścieżki "/owoc/" i sluga.
        self.assertEqual(reverse("fruit_detail", args=["jablko"]), "/owoc/jablko/")

    def test_anonymous_cannot_rate_or_comment(self):
        r = self.client.post(reverse("rate", args=["jablko"]), SCORES)
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("login"), r["Location"])
        self.client.post(reverse("add_comment", args=["jablko"]), {"text": "hej"})
        self.assertEqual(Rating.objects.count() + Comment.objects.count(), 0)

    def test_rating_score_and_single_rating_per_user(self):
        self.client.login(username="alice", password=PW)
        self.client.post(reverse("rate", args=["jablko"]), SCORES)
        rating = Rating.objects.get()
        # 9*0.4 + 8*0.25 + 7*0.2 + 6*0.15 = 7.9 -> 79
        self.assertEqual(rating.score, 79)
        self.client.post(reverse("rate", args=["jablko"]), {**SCORES, "taste": 10})
        self.assertEqual(Rating.objects.count(), 1)
        self.assertEqual(Rating.objects.get().score, 83)

    def test_invalid_rating_rejected(self):
        self.client.login(username="alice", password=PW)
        self.client.post(reverse("rate", args=["jablko"]), {**SCORES, "taste": 11})
        self.assertEqual(Rating.objects.count(), 0)

    def test_ranking_orders_by_average(self):
        banan = Fruit.objects.get(slug="banan")
        Rating.objects.create(user=self.alice, fruit=self.fruit, taste=2, texture=2, juiciness=2, look=2)
        Rating.objects.create(user=self.alice, fruit=banan, taste=10, texture=9, juiciness=9, look=9)
        Rating.objects.create(user=self.bob, fruit=banan, taste=8, texture=8, juiciness=8, look=8)
        html = self.client.get(reverse("home")).content.decode()
        self.assertLess(html.index("Banan"), html.index("Jabłko"))
        self.assertIn("Najlepsze owoce", html)
        self.assertIn("Owocowe piekło", html)
        self.assertIn("2 oceny", html)

    def test_comments_replies_and_permissions(self):
        self.client.login(username="alice", password=PW)
        self.client.post(reverse("add_comment", args=["jablko"]), {"text": "Moje ulubione"})
        parent = Comment.objects.get()
        self.client.login(username="bob", password=PW)
        self.client.post(reverse("add_comment", args=["jablko"]), {"text": "Zgadzam się", "parent_id": parent.pk})
        reply = Comment.objects.get(parent=parent)
        self.assertContains(self.client.get(self.fruit.get_absolute_url()), "Zgadzam się")

        # bob nie może usunąć komentarza alice
        r = self.client.post(reverse("delete_comment", args=[parent.pk]))
        self.assertEqual(r.status_code, 403)
        # ale może usunąć swój
        self.client.post(reverse("delete_comment", args=[reply.pk]))
        self.assertFalse(Comment.objects.filter(pk=reply.pk).exists())
        # admin może usunąć cudzy
        self.client.login(username="szef", password=PW)
        pass_2fa(self.client, self.admin)
        self.client.post(reverse("delete_comment", args=[parent.pk]))
        self.assertEqual(Comment.objects.count(), 0)

    def test_admin_can_moderate_ratings(self):
        rating = Rating.objects.create(user=self.alice, fruit=self.fruit, taste=5, texture=5, juiciness=5, look=5)
        self.client.login(username="bob", password=PW)
        self.assertEqual(self.client.post(reverse("delete_rating", args=[rating.pk])).status_code, 403)
        self.client.login(username="szef", password=PW)
        pass_2fa(self.client, self.admin)
        self.client.post(reverse("delete_rating", args=[rating.pk]))
        self.assertEqual(Rating.objects.count(), 0)

    def test_placeholder_without_photos_and_gallery_with_photos(self):
        self.assertContains(self.client.get(self.fruit.get_absolute_url()), "placeholder.svg")
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            buf = io.BytesIO()
            Image.new("RGB", (3000, 1500), "red").save(buf, "JPEG")
            img = FruitImage.objects.create(
                fruit=self.fruit, caption="Testowe", image=SimpleUploadedFile("t.jpg", buf.getvalue(), "image/jpeg")
            )
            # duże zdjęcie zmniejszone do 1200 px dłuższego boku
            with Image.open(img.image.path) as saved:
                self.assertEqual(saved.size, (1200, 600))
            html = self.client.get(self.fruit.get_absolute_url()).content.decode()
            self.assertIn(img.image.url, html)
            self.assertIn("Testowe", html)
            self.assertIn(img.image.url, self.client.get(reverse("home")).content.decode())

    def test_logout_requires_post_and_ends_session(self):
        self.client.login(username="alice", password=PW)
        self.client.post(reverse("logout"))
        self.assertNotContains(self.client.get(reverse("home")), "Wyloguj")


class AccountTests(TestCase):
    """Rejestracja z wymogami hasła na żywo i „Nie pamiętasz hasła?”."""

    def test_signup_requires_unique_email(self):
        User.objects.create_user("ala", email="Ala@example.com", password=PW)
        data = {"username": "nowy", "password1": PW, "password2": PW}
        self.assertFormError(self.client.post(reverse("signup"), data).context["form"], "email", "To pole jest wymagane.")
        r = self.client.post(reverse("signup"), {**data, "email": "ala@EXAMPLE.com"})
        self.assertFormError(r.context["form"], "email", "Konto z tym adresem e-mail już istnieje.")
        self.assertFalse(User.objects.filter(username="nowy").exists())

    def test_signup_page_lists_password_rules(self):
        html = self.client.get(reverse("signup")).content.decode()
        self.assertIn('class="pw-rules"', html)
        self.assertIn("co najmniej 10 znaków", html)
        self.assertIn("co najmniej jedną wielką literę", html)
        self.assertIn("co najmniej jeden znak specjalny", html)
        self.assertIn("password-rules.js", html)

    def test_password_check_reports_unmet_rules(self):
        url = reverse("password_check")

        def check(pw):
            return self.client.post(url, {"password": pw}).json()["ok"][:5]  # szósta: lista popularnych haseł

        # kolejność jak w AUTH_PASSWORD_VALIDATORS: długość ≥ 10, wielka, mała, cyfra, znak specjalny
        self.assertEqual(check("abc"), [False, False, True, False, False])
        self.assertEqual(check("abcdefghij"), [True, False, True, False, False])
        self.assertEqual(check("ABCDEFGHIJ1"), [True, True, False, True, False])
        self.assertEqual(check("Abcdefghi1"), [True, True, True, True, False])
        self.assertEqual(check("Żółć-gęśla1"), [True, True, True, True, True])  # polskie litery też się liczą
        self.assertEqual(check("Abc defgh1"), [True, True, True, True, False])  # spacja to nie znak specjalny
        self.assertEqual(check(PW), [True, True, True, True, True])
        popular = self.client.post(url, {"password": "Password1!"}).json()["ok"]  # „password1!” z listy Django
        self.assertFalse(popular[5])  # ASVS 6.2.4: popularne hasło spełnia reguły znaków, ale jest odrzucane
        self.assertTrue(self.client.post(url, {"password": PW}).json()["ok"][5])
        self.assertEqual(self.client.get(url).status_code, 405)  # hasło tylko w treści POST

    def test_signup_enforces_password_policy(self):
        data = {"username": "nowy", "email": "nowy@example.com"}
        for weak in ["Krotkie1!", "bezwielkich1!", "BEZMALYCH1!", "BezCyfr!!!!", "BezSymbolu12"]:
            r = self.client.post(reverse("signup"), {**data, "password1": weak, "password2": weak})
            self.assertEqual(r.status_code, 200, weak)
            self.assertTrue(r.context["form"].errors["password2"], weak)
        self.assertFalse(User.objects.filter(username="nowy").exists())
        # podobieństwo do nazwy użytkownika nie jest sprawdzane; popularne hasła tak (ASVS 6.2.4), ale to nie jest jedno z nich
        ok = "Nowy-nowy-1"
        r = self.client.post(reverse("signup"), {**data, "password1": ok, "password2": ok})
        self.assertRedirects(r, reverse("signup_done"))

    def test_password_check_requires_csrf(self):
        client = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(client.post(reverse("password_check"), {"password": "x"}).status_code, 403)

    def test_login_page_links_to_password_reset(self):
        self.assertContains(self.client.get(reverse("login")), reverse("password_reset"))

    def test_password_reset_flow(self):
        from django.core import mail

        User.objects.create_user("ala", email="ala@example.com", password=PW)
        r = self.client.post(reverse("password_reset"), {"email": "ala@example.com"})
        self.assertRedirects(r, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.subject, "Owocownik – ustawienie nowego hasła")
        self.assertEqual(msg.to, ["ala@example.com"])
        link = next(line for line in msg.body.splitlines() if "/konto/reset/" in line).strip()
        self.assertTrue(link.startswith("http://testserver/konto/reset/"))

        r = self.client.get(link, follow=True)  # Django przekierowuje na adres z „set-password” zamiast tokenu
        self.assertContains(r, "Ustaw nowe hasło")
        self.assertContains(r, 'class="pw-rules"')
        new_pw = "Nowe-Owocowe-Haslo-456"
        r = self.client.post(r.redirect_chain[-1][0], {"new_password1": new_pw, "new_password2": new_pw})
        self.assertRedirects(r, reverse("password_reset_complete"))
        self.assertTrue(self.client.login(username="ala", password=new_pw))

    def test_password_reset_unknown_email_sends_nothing_but_looks_the_same(self):
        from django.core import mail

        r = self.client.post(reverse("password_reset"), {"email": "nikt@example.com"})
        self.assertRedirects(r, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 0)

    def test_password_reset_link_expires_after_one_hour(self):
        from datetime import datetime, timedelta
        from unittest import mock

        from django.contrib.auth.tokens import PasswordResetTokenGenerator, default_token_generator

        user = User.objects.create_user("ala", email="ala@example.com", password=PW)
        start = datetime(2026, 11, 11, 12, 0, 0)
        with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=start):
            token = default_token_generator.make_token(user)
        for minutes, valid in [(59, True), (61, False)]:
            with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=start + timedelta(minutes=minutes)):
                self.assertEqual(default_token_generator.check_token(user, token), valid, minutes)


class EmailConfirmationTests(TestCase):
    """Potwierdzanie adresu e-mail przy rejestracji (fruits/accounts.py)."""

    DATA = {"username": "nowy", "email": "nowy@example.com", "password1": PW, "password2": PW}

    def signup(self, **extra):
        return self.client.post(reverse("signup"), {**self.DATA, **extra})

    def test_signup_sends_confirmation_from_kontakt_and_account_is_inactive(self):
        from django.core import mail

        r = self.signup()
        self.assertRedirects(r, reverse("signup_done"))
        self.assertContains(self.client.get(reverse("signup_done")), "nowy@example.com")
        user = User.objects.get(username="nowy")
        self.assertFalse(user.is_active)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.subject, "Owocownik – potwierdź adres e-mail")
        self.assertEqual(msg.from_email, "Owocownik <kontakt@owocownik.pl>")
        self.assertEqual(msg.to, ["nowy@example.com"])
        self.assertTrue(_confirmation_link().startswith("http://testserver/rejestracja/potwierdz/"))
        self.assertFalse(self.client.login(username="nowy", password=PW))

    def test_login_before_confirmation_explains_and_links_resend(self):
        self.signup()
        r = self.client.post(reverse("login"), {"username": "nowy", "password": PW})
        self.assertContains(r, "Konto nie jest jeszcze aktywne")
        self.assertContains(r, reverse("resend_confirmation"))
        # złe hasło – zwykły komunikat, bez zdradzania, że konto czeka na potwierdzenie
        r = self.client.post(reverse("login"), {"username": "nowy", "password": "Zle-haslo-123"})
        self.assertContains(r, "Nieprawidłowa nazwa użytkownika lub hasło.")
        self.assertNotContains(r, "nie jest jeszcze aktywne")

    def test_link_opened_by_get_does_not_activate(self):
        self.signup()
        r = self.client.get(_confirmation_link())
        self.assertContains(r, "Potwierdź i aktywuj konto")
        self.assertFalse(User.objects.get(username="nowy").is_active)

    def test_confirmation_activates_logs_in_and_link_is_single_use(self):
        from .models import EmailConfirmation

        self.signup()
        link = _confirmation_link()
        r = self.client.post(link)
        self.assertRedirects(r, reverse("home"))
        self.assertTrue(User.objects.get(username="nowy").is_active)
        self.assertFalse(EmailConfirmation.objects.exists())
        self.assertContains(self.client.get(reverse("home")), "Wyloguj")
        self.client.post(reverse("logout"))
        self.assertTrue(self.client.login(username="nowy", password=PW))
        self.client.logout()
        self.assertContains(self.client.get(link), "Link nie działa")

    def test_bad_token_rejected(self):
        self.signup()
        link = _confirmation_link()
        self.assertContains(self.client.post(link[:-4] + "xyz/"), "Link nie działa")
        self.assertContains(self.client.post("/rejestracja/potwierdz/zzzz/abc-def/"), "Link nie działa")
        self.assertFalse(User.objects.get(username="nowy").is_active)

    def test_pending_email_cannot_be_registered_twice_but_resend_works(self):
        from django.core import mail

        self.signup()
        r = self.signup(username="ktos-inny")
        self.assertFormError(r.context["form"], "email",
                             "Na ten adres wysłaliśmy już link potwierdzający – sprawdź skrzynkę (także spam) "
                             "albo wyślij link ponownie.")
        self.assertContains(r, reverse("resend_confirmation"))
        r = self.client.post(reverse("resend_confirmation"), {"email": "NOWY@example.com"})
        self.assertRedirects(r, reverse("signup_done"))
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].to, ["nowy@example.com"])
        self.client.post(_confirmation_link())
        self.assertTrue(User.objects.get(username="nowy").is_active)

    def test_resend_for_unknown_or_active_address_sends_nothing_but_looks_the_same(self):
        from django.core import mail

        User.objects.create_user("ala", email="ala@example.com", password=PW)
        for email in ["nikt@example.com", "ala@example.com"]:
            r = self.client.post(reverse("resend_confirmation"), {"email": email})
            self.assertRedirects(r, reverse("signup_done"))
        self.assertEqual(len(mail.outbox), 0)

    def test_expired_unconfirmed_account_is_removed_and_frees_email(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import EmailConfirmation

        self.signup(username="intruz")  # ktoś wpisał cudzy adres
        link = _confirmation_link()
        EmailConfirmation.objects.update(created_at=timezone.now() - timedelta(hours=25))
        self.assertContains(self.client.post(link), "Link nie działa")
        r = self.signup()  # właściciel adresu zakłada konto po dobie
        self.assertRedirects(r, reverse("signup_done"))
        self.assertFalse(User.objects.filter(username="intruz").exists())
        self.assertEqual(User.objects.get(email__iexact="nowy@example.com").username, "nowy")

    def test_token_expires_after_a_day(self):
        from datetime import datetime, timedelta
        from unittest import mock

        from django.contrib.auth.tokens import PasswordResetTokenGenerator

        from .accounts import confirmation_token

        user = User.objects.create_user("x", email="x@example.com", password=PW, is_active=False)
        start = datetime(2026, 11, 13, 12, 0, 0)
        with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=start):
            token = confirmation_token.make_token(user)
        for hours, valid in [(23, True), (25, False)]:
            with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=start + timedelta(hours=hours)):
                self.assertEqual(confirmation_token.check_token(user, token), valid, hours)

    def test_admin_deactivated_account_is_not_purged_or_resent(self):
        from django.core import mail

        User.objects.create_user("zablokowany", email="ban@example.com", password=PW, is_active=False)
        self.signup(username="inny", email="inny@example.com")
        self.assertTrue(User.objects.filter(username="zablokowany").exists())
        self.client.post(reverse("resend_confirmation"), {"email": "ban@example.com"})
        self.assertEqual(len(mail.outbox), 1)  # tylko mail z rejestracji „inny”

    def test_smtp_failure_leaves_no_account(self):
        from smtplib import SMTPException
        from unittest import mock

        with mock.patch("django.core.mail.EmailMessage.send", side_effect=SMTPException("brak")):
            r = self.signup()
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Nie udało się wysłać e-maila")
        self.assertFalse(User.objects.filter(username="nowy").exists())

    def test_password_reset_does_not_work_for_unconfirmed_account(self):
        from django.core import mail

        self.signup()
        self.client.post(reverse("password_reset"), {"email": "nowy@example.com"})
        self.assertEqual(len(mail.outbox), 1)  # tylko mail potwierdzający


class RateLimitTests(TestCase):
    """Ochrona przed celowym spamowaniem żądaniami (fruits/ratelimit.py)."""

    def setUp(self):
        from django.core.cache import caches

        from . import firewall, ratelimit

        caches["default"].clear()
        ratelimit.reset_counters()
        firewall.invalidate_blocklist()

    def test_global_limit_per_ip(self):
        from unittest import mock

        from . import ratelimit

        with mock.patch.object(ratelimit, "GLOBAL_LIMIT", (5, 60)), mock.patch("time.time", return_value=1_800_000_010):
            for _ in range(5):
                self.assertEqual(self.client.get(reverse("how_we_rate")).status_code, 200)
            r = self.client.get(reverse("how_we_rate"))
            self.assertEqual(r.status_code, 429)
            self.assertIn("Za dużo żądań", r.content.decode())
            self.assertTrue(1 <= int(r["Retry-After"]) <= 60)
            # inny adres IP ma własny licznik
            self.assertEqual(self.client.get(reverse("how_we_rate"), REMOTE_ADDR="10.9.8.7").status_code, 200)
            # sonda load balancera nigdy nie jest blokowana
            self.assertEqual(self.client.get("/healthz/").status_code, 200)

    def test_login_attempts_limited_per_username(self):
        User.objects.create_user("ala", email="ala@example.com", password=PW)
        for _ in range(10):
            r = self.client.post(reverse("login"), {"username": "ala", "password": "zle-haslo"})
            self.assertEqual(r.status_code, 200)
        r = self.client.post(reverse("login"), {"username": "ala", "password": PW})
        self.assertEqual(r.status_code, 429)  # nawet dobre hasło – trzeba odczekać
        self.assertNotIn("_auth_user_id", self.client.session)
        # inny login z tego samego IP nadal działa (limit na IP jest wyższy)
        User.objects.create_user("ola", password=PW)
        self.assertEqual(self.client.post(reverse("login"), {"username": "ola", "password": PW}).status_code, 302)

    def test_password_reset_mails_limited_per_address(self):
        from django.core import mail

        User.objects.create_user("ala", email="ala@example.com", password=PW)
        for _ in range(3):
            self.client.post(reverse("password_reset"), {"email": "ala@example.com"})
        r = self.client.post(reverse("password_reset"), {"email": "ALA@example.com"})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(len(mail.outbox), 3)

    def test_password_check_returns_json_429(self):
        from unittest import mock

        from . import ratelimit

        with mock.patch.dict(ratelimit.POST_LIMITS, {"password_check": [(2, 60, "ip")]}):
            for _ in range(2):
                self.assertEqual(self.client.post(reverse("password_check"), {"password": "x"}).status_code, 200)
            r = self.client.post(reverse("password_check"), {"password": "x"})
            self.assertEqual(r.status_code, 429)
            self.assertEqual(r.json(), {"error": "too_many_requests"})

    def test_client_ip_uses_last_forwarded_for_entry(self):
        from django.test import RequestFactory

        from .ratelimit import client_ip

        req = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="1.2.3.4, 203.0.113.9", REMOTE_ADDR="10.0.0.5")
        with override_settings(RATELIMIT_USE_X_FORWARDED_FOR=True):
            self.assertEqual(client_ip(req), "203.0.113.9")  # pierwszy wpis mógł podrobić klient
        with override_settings(RATELIMIT_USE_X_FORWARDED_FOR=False):
            self.assertEqual(client_ip(req), "10.0.0.5")

    def test_broken_counter_store_does_not_block_site(self):
        from unittest import mock

        broken = mock.patch("fruits.ratelimit.shared_add", side_effect=RuntimeError("baza liczników padła"))
        with broken, self.assertLogs("fruits.ratelimit", "ERROR"):
            for _ in range(12):  # więcej niż SYNC_EVERY – ogólny limit też próbuje wysłać licznik
                self.assertEqual(self.client.get(reverse("home")).status_code, 200)
            self.assertEqual(self.client.post(reverse("password_check"), {"password": "x"}).status_code, 200)

    def _settings_in_subprocess(self, extra_env, code):
        env = {**os.environ, **extra_env, "DJANGO_SETTINGS_MODULE": "config.settings"}
        project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = "import django; django.setup(); " + code
        return subprocess.run([sys.executable, "-c", code], env=env, cwd=project_dir, capture_output=True, text=True)

    def test_limits_come_from_environment(self):
        # limity zmienia się zmienną środowiskową (np. w Azure), bez zmiany kodu
        out = self._settings_in_subprocess(
            {"DJANGO_RATELIMIT_GLOBAL": "5/30", "DJANGO_RATELIMIT_LOGIN_USER": "2/60", "DJANGO_RATELIMIT_POST": "7/10",
             "DJANGO_RATELIMIT_RESET_EMAIL": "1/600", "DJANGO_RATELIMIT_BAN_AFTER": "2"},
            "from fruits import ratelimit as r; "
            "print(r.GLOBAL_LIMIT, r.POST_LIMITS['login'], r.POST_LIMITS['password_reset'], r.DEFAULT_POST_LIMIT, r.BAN_AFTER)",
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "(5, 30) [(50, 300, 'ip'), (2, 60, 'ip+username')] "
                                             "[(10, 3600, 'ip'), (1, 600, 'email')] [(7, 10, 'ip+user')] 2")

    def test_default_limits_without_environment(self):
        from . import ratelimit

        names = [n for n in os.environ if n.startswith("DJANGO_RATELIMIT_") and n != "DJANGO_RATELIMIT_BAN_SECONDS"]
        self.assertEqual(names, [], "testy zakładają domyślne limity")
        self.assertEqual(ratelimit.GLOBAL_LIMIT, (600, 60))
        self.assertEqual(ratelimit.POST_LIMITS["login"], [(50, 300, "ip"), (10, 300, "ip+username")])
        self.assertEqual(ratelimit.DEFAULT_POST_LIMIT, [(60, 60, "ip+user")])

    def test_invalid_limit_stops_startup(self):
        # literówka w zmiennej ma zatrzymać start z czytelnym błędem, a nie po cichu wyłączyć limit
        for value in ("600", "abc/60", "0/60", "10/0", "1/2/3"):
            out = self._settings_in_subprocess({"DJANGO_RATELIMIT_GLOBAL": value}, "")
            self.assertNotEqual(out.returncode, 0, value)
            self.assertIn("DJANGO_RATELIMIT_GLOBAL", out.stderr, value)


class CloudReadinessTests(TestCase):
    """Elementy potrzebne do działania za load balancerem (L3)."""

    def test_health_check_ok_even_for_unknown_host(self):
        # sonda load balancera przychodzi na prywatny IP instancji, spoza ALLOWED_HOSTS
        r = self.client.get("/healthz/", HTTP_HOST="10.0.1.4")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok", "db": True, "version": "dev"})

    def test_health_check_reports_database_failure(self):
        from unittest import mock

        with mock.patch("fruits.health.connection.cursor", side_effect=RuntimeError("baza padła")):
            with self.assertLogs("fruits.health", "ERROR"):
                r = self.client.get("/healthz/")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json(), {"status": "error", "db": False})

    def test_nul_byte_is_bad_request(self):
        # PostgreSQL odrzuca bajt NUL wyjątkiem – ma być 400, a nie 500
        for url in ("/?q=%00", "/?kategoria=a%00b", "/uzytkownik/a%00b/"):
            self.assertEqual(self.client.get(url).status_code, 400, url)
        self.assertEqual(self.client.get("/?q=jab").status_code, 200)

    def test_other_pages_still_check_host(self):
        self.assertEqual(self.client.get("/", HTTP_HOST="zly-host.example").status_code, 400)

    def test_https_from_load_balancer_header(self):
        # TLS kończy się na load balancerze; aplikacja wie o HTTPS z nagłówka X-Forwarded-Proto
        with override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            r = self.client.get(reverse("home"), HTTP_X_FORWARDED_PROTO="https")
            self.assertTrue(r.wsgi_request.is_secure())

    def test_blob_storage_uses_managed_identity_without_key(self):
        # w Azure Container Apps zdjęcia zapisujemy tożsamością zarządzaną, bez klucza Storage
        env = {**os.environ, "AZURE_ACCOUNT_NAME": "owocetest", "DJANGO_SETTINGS_MODULE": "config.settings"}
        env.pop("AZURE_ACCOUNT_KEY", None)
        code = (
            "from django.conf import settings as s; o = s.STORAGES['default']['OPTIONS']; "
            "print(s.STORAGES['default']['BACKEND'], 'account_key' in o, type(o['token_credential']).__name__)"
        )
        project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run([sys.executable, "-c", code], env=env, cwd=project_dir, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.split(), ["storages.backends.azure_storage.AzureStorage", "False", "DefaultAzureCredential"])

    def test_small_photo_is_not_reencoded(self):
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            buf = io.BytesIO()
            Image.new("RGB", (400, 300), "green").save(buf, "PNG")
            img = FruitImage.objects.create(
                fruit=Fruit.objects.get(slug="jablko"), image=SimpleUploadedFile("m.png", buf.getvalue(), "image/png")
            )
            with open(img.image.path, "rb") as fh:
                self.assertEqual(fh.read(), buf.getvalue())


# ---------------------------------------------------------------------------------------------
# L7 – bezpieczeństwo: nagłówki, Cache-Control, WAF, blokady IP, limity, dziennik zdarzeń, sesje
# ---------------------------------------------------------------------------------------------
class SecurityTestCase(TestCase):
    def setUp(self):
        from django.core.cache import caches

        from . import firewall, ratelimit

        caches["default"].clear()
        ratelimit.reset_counters()
        firewall.invalidate_blocklist()
        self.addCleanup(firewall.invalidate_blocklist)
        self.fruit = Fruit.objects.get(slug="jablko")
        self.alice = User.objects.create_user("alice", email="alice@example.com", password=PW)
        self.root = User.objects.create_superuser("root", email="root@example.com", password=PW)

    def events(self, kind):
        from .models import SecurityEvent

        return SecurityEvent.objects.filter(kind=kind)


class SecurityHeadersTests(SecurityTestCase):
    def test_security_headers_on_every_page(self):
        for url in [reverse("home"), reverse("login"), "/nie-ma-takiej-strony/", "/healthz/"]:
            r = self.client.get(url)
            csp = r["Content-Security-Policy"]
            self.assertIn("default-src 'self'", csp, url)
            self.assertIn("script-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertNotIn("unsafe-inline", csp)
            self.assertIn("camera=()", r["Permissions-Policy"])
            self.assertEqual(r["Cross-Origin-Resource-Policy"], "same-origin")
            self.assertEqual(r["X-Permitted-Cross-Domain-Policies"], "none")
        r = self.client.get(reverse("home"))
        self.assertEqual(r["X-Frame-Options"], "DENY")
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r["Referrer-Policy"], "same-origin")
        self.assertEqual(r["Cross-Origin-Opener-Policy"], "same-origin")

    def test_cache_control_policy(self):
        public = self.client.get(reverse("home"))["Cache-Control"]
        self.assertIn("private", public)
        self.assertIn("no-cache", public)
        self.assertNotIn("no-store", public)
        for url in [reverse("login"), reverse("signup"), "/nie-ma-takiej-strony/"]:
            self.assertIn("no-store", self.client.get(url)["Cache-Control"], url)
        self.client.force_login(self.alice)
        self.assertIn("no-store", self.client.get(reverse("home"))["Cache-Control"])  # strona z danymi zalogowanego

    def test_templates_have_no_inline_scripts_or_styles(self):
        from pathlib import Path

        for path in Path("templates").rglob("*.html"):
            html = path.read_text(encoding="utf-8")
            for forbidden in ("onclick=", "onchange=", "onsubmit=", "<style", "style=\"", "javascript:"):
                self.assertNotIn(forbidden, html, f"{path}: {forbidden}")
        self.assertIn("confirm.js", self.client.get(reverse("home")).content.decode())

    def test_rate_limit_page_is_csp_safe(self):
        from django.test import RequestFactory

        from .ratelimit import _too_many

        r = _too_many(RequestFactory().get("/"), 30)
        self.assertNotIn("<style", r.content.decode())
        self.assertEqual(r["Retry-After"], "30")

    def test_csp_allows_blob_storage_images(self):
        import importlib

        from config import settings as project_settings

        with mock_env(AZURE_ACCOUNT_NAME="stkonto", DJANGO_CSP_IMG_EXTRA="https://cdn.example.com"):
            csp = importlib.reload(project_settings).CONTENT_SECURITY_POLICY
        importlib.reload(project_settings)
        self.assertIn("img-src 'self' data: https://stkonto.blob.core.windows.net https://cdn.example.com", csp)


def mock_env(**values):
    from unittest import mock

    return mock.patch.dict(os.environ, values)


class FirewallTests(SecurityTestCase):
    def test_attacks_are_blocked_and_logged(self):
        from .models import SecurityEvent

        attacks = [
            reverse("home") + "?q=' OR 1=1 --",
            reverse("home") + "?q=1 UNION/**/SELECT password FROM auth_user",
            reverse("home") + "?q=<script>alert(1)</script>",
            reverse("home") + "?q=%253Cscript%253Ealert(1)",  # podwójne kodowanie
            reverse("home") + "?q=<img src=x onerror=alert(1)>",
            reverse("home") + "?kategoria=../../etc/passwd",
            reverse("home") + "?q=;cat /etc/hosts",
            reverse("home") + "?q=${jndi:ldap://zly.example/a}",
            "/.env",
            "/.git/config",
            "/wp-login.php",
            "/backup.sql",
        ]
        responses = []
        for url in attacks:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 403, url)
            self.assertContains(r, "Identyfikator zdarzenia", status_code=403)
            responses.append(r)
        # ta sama reguła z tego samego IP trafia do dziennika najwyżej raz na minutę (SCAN-01 ×3, XSS-01 ×2)
        self.assertEqual(self.events(SecurityEvent.Kind.WAF_BLOCK).count(), len(attacks) - 3)
        event = self.events(SecurityEvent.Kind.WAF_BLOCK).last()  # najstarsze
        self.assertEqual(event.details["regula"], "SQLI-02")
        self.assertIn("1=1", event.details["fragment"])
        self.assertEqual(event.ip, "127.0.0.1")
        self.assertContains(responses[0], event.details["ref"], status_code=403)  # identyfikator do zgłoszenia pomyłki

    def test_scanner_user_agent_and_bad_method(self):
        self.assertEqual(self.client.get(reverse("home"), HTTP_USER_AGENT="sqlmap/1.8").status_code, 403)
        r = self.client.generic("PUT", reverse("home"))
        self.assertEqual(r.status_code, 405)
        self.assertIn("POST", r["Allow"])
        self.assertEqual(self.client.get(reverse("home") + "?q=" + "a" * 3000).status_code, 414)
        self.assertEqual(self.client.post(reverse("home"), CONTENT_LENGTH=str(50 * 1024 * 1024)).status_code, 413)

    def test_legitimate_traffic_passes(self):
        self.assertEqual(self.client.get(reverse("home") + "?q=jabłko").status_code, 200)
        self.assertEqual(self.client.get(reverse("home") + "?q=on i ona – \"słodkie\" & kwaśne").status_code, 200)
        self.client.force_login(self.alice)
        r = self.client.post(reverse("add_comment", args=["jablko"]),
                             {"text": "Jabłko \"Ligol\" – najlepsze! On mówi, że 10/10 & basta; select owoc dnia."})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Comment.objects.count(), 1)

    def test_passwords_are_not_inspected(self):
        r = self.client.post(reverse("login"), {"username": "alice", "password": "Ab1' OR 1=1 --x"})
        self.assertEqual(r.status_code, 200)  # zwykłe „złe hasło”, a nie blokada WAF

    def test_detect_and_off_modes(self):
        from .models import SecurityEvent

        url = reverse("home") + "?q=<script>alert(1)</script>"
        with override_settings(WAF_MODE="detect"):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.events(SecurityEvent.Kind.WAF_DETECT).count(), 1)
        with override_settings(WAF_MODE="off"):
            self.assertEqual(self.client.get(url, REMOTE_ADDR="10.0.0.9").status_code, 200)
        self.assertEqual(SecurityEvent.objects.filter(kind__startswith="waf").count(), 1)

    def test_repeated_attacks_ban_the_address(self):
        from .models import IPBlock, SecurityEvent

        with override_settings(WAF_BAN_THRESHOLD=3):
            for i in range(3):
                self.assertEqual(self.client.get(f"/wp-login.php?n={i}").status_code, 403)
        block = IPBlock.objects.get()
        self.assertTrue(block.automatic)
        self.assertEqual(block.network, "127.0.0.1/32")
        self.assertEqual(self.events(SecurityEvent.Kind.AUTO_BAN).count(), 1)
        r = self.client.get(reverse("home"))  # nawet zwykłe żądanie
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "adres IP jest zablokowany", status_code=403)
        self.assertEqual(self.client.get("/healthz/").status_code, 200)  # sonda load balancera działa dalej
        self.assertEqual(self.client.get(reverse("home"), REMOTE_ADDR="10.1.1.1").status_code, 200)

    def test_ip_blocks_networks_and_expiry(self):
        from datetime import timedelta

        from django.core.exceptions import ValidationError
        from django.utils import timezone

        from .models import IPBlock

        block = IPBlock.objects.create(network="203.0.113.0/24", reason="test")
        self.assertEqual(self.client.get(reverse("home"), REMOTE_ADDR="203.0.113.77").status_code, 403)
        self.assertEqual(self.client.get(reverse("home"), REMOTE_ADDR="203.0.114.1").status_code, 200)
        block.expires_at = timezone.now() - timedelta(minutes=1)
        block.save()
        self.assertEqual(self.client.get(reverse("home"), REMOTE_ADDR="203.0.113.77").status_code, 200)
        self.assertEqual(IPBlock.objects.create(network=" 2001:db8::1 ").network, "2001:db8::1/128")
        with self.assertRaises(ValidationError):
            IPBlock(network="nie-adres").clean()

    def test_unblock_command(self):
        from django.core.management import call_command

        from .models import IPBlock

        IPBlock.objects.create(network="198.51.100.0/24")
        out = io.StringIO()
        call_command("unblock_ip", stdout=out)
        self.assertIn("198.51.100.0/24", out.getvalue())
        call_command("unblock_ip", "198.51.100.20", stdout=out)
        self.assertFalse(IPBlock.objects.exists())
        self.assertEqual(self.client.get(reverse("home"), REMOTE_ADDR="198.51.100.20").status_code, 200)


class AntiDdosTests(SecurityTestCase):
    def test_global_limit_is_shared_between_processes(self):
        """Główna poprawka: licznik nie zeruje się w innym procesie/instancji (wcześniej był w pamięci procesu)."""
        from unittest import mock

        from . import ratelimit

        # stały zegar – przejście przez granicę minuty w trakcie testu wyzerowałoby okno
        with mock.patch.object(ratelimit, "GLOBAL_LIMIT", (20, 60)), mock.patch("time.time", return_value=1_800_000_010):
            for _ in range(11):  # 1. żądanie i co 10. trafiają do wspólnego licznika → w bazie 11
                self.assertEqual(self.client.get(reverse("how_we_rate")).status_code, 200)
            ratelimit.reset_counters()  # „inny proces gunicorna / inna instancja” – pusta pamięć lokalna
            for _ in range(9):
                self.assertEqual(self.client.get(reverse("how_we_rate")).status_code, 200)
            self.assertEqual(self.client.get(reverse("how_we_rate")).status_code, 429)

    def test_flood_gets_automatic_ban(self):
        from unittest import mock

        from . import ratelimit
        from .models import IPBlock, SecurityEvent

        with mock.patch.object(ratelimit, "GLOBAL_LIMIT", (5, 60)), mock.patch("time.time", return_value=1_800_000_010):
            codes = [self.client.get(reverse("how_we_rate")).status_code for _ in range(12)]
        self.assertEqual(codes[:5], [200] * 5)
        self.assertEqual(codes[5:11], [429] * 6)
        self.assertEqual(codes[11], 403)  # po przekroczeniu 2× limitu adres jest zablokowany
        self.assertTrue(IPBlock.objects.get(network="127.0.0.1/32").automatic)
        self.assertEqual(self.events(SecurityEvent.Kind.RATE_LIMITED).count(), 1)
        self.assertEqual(self.events(SecurityEvent.Kind.AUTO_BAN).count(), 1)

    def test_repeated_windows_get_ban(self):
        from unittest import mock

        from . import ratelimit
        from .models import IPBlock

        with mock.patch.object(ratelimit, "GLOBAL_LIMIT", (3, 60)):
            for minute in range(3):
                with mock.patch("time.time", return_value=1_800_000_000 + minute * 60):
                    for _ in range(5):
                        self.client.get(reverse("how_we_rate"))
        self.assertTrue(IPBlock.objects.filter(network="127.0.0.1/32", automatic=True).exists())

    def test_shared_counter_is_cumulative(self):
        from .ratelimit import shared_add

        self.assertEqual(shared_add("x", 3, 60), 3)
        self.assertEqual(shared_add("x", 4, 60), 7)
        self.assertEqual(shared_add("y", 1, 60), 1)


class AuditLogTests(SecurityTestCase):
    def test_login_logout_and_failed_login_are_logged(self):
        from .models import SecurityEvent, UserSession

        self.client.post(reverse("login"), {"username": "alice", "password": "zle-haslo"}, HTTP_USER_AGENT="Firefox")
        failed = self.events(SecurityEvent.Kind.LOGIN_FAILED).get()
        self.assertEqual((failed.username, failed.user, failed.ip), ("alice", self.alice, "127.0.0.1"))
        self.assertNotIn("zle-haslo", str(failed.details))
        self.client.post(reverse("login"), {"username": "nikt", "password": "x"})
        self.assertFalse(self.events(SecurityEvent.Kind.LOGIN_FAILED).get(username="nikt").details["konto_istnieje"])

        self.client.post(reverse("login"), {"username": "alice", "password": PW}, HTTP_USER_AGENT="Firefox")
        self.assertEqual(self.events(SecurityEvent.Kind.LOGIN).get().user, self.alice)
        tracked = UserSession.objects.get(user=self.alice)
        self.assertEqual((tracked.ip, tracked.user_agent), ("127.0.0.1", "Firefox"))
        self.assertTrue(tracked.is_active)

        self.client.post(reverse("logout"), HTTP_USER_AGENT="Firefox")
        self.assertEqual(self.events(SecurityEvent.Kind.LOGOUT).get().user, self.alice)
        tracked.refresh_from_db()
        self.assertEqual(tracked.end_reason, "wylogowanie")

    def test_user_activity_is_logged(self):
        from .models import SecurityEvent

        self.client.force_login(self.alice)
        self.client.post(reverse("rate", args=["jablko"]), SCORES)
        self.client.post(reverse("add_comment", args=["jablko"]), {"text": "Dobre"})
        comment = Comment.objects.get()
        self.client.post(reverse("delete_comment", args=[comment.pk]))
        self.client.post(reverse("delete_rating", args=[Rating.objects.get().pk]))
        kinds = list(SecurityEvent.objects.filter(user=self.alice).values_list("kind", flat=True))
        for kind in ("rating_saved", "comment_added", "comment_deleted", "rating_deleted"):
            self.assertIn(kind, kinds)
        self.assertEqual(self.events(SecurityEvent.Kind.COMMENT_DELETED).get().details["tresc"], "Dobre")

    def test_signup_confirmation_and_password_reset_are_logged(self):
        from .models import SecurityEvent

        self.client.post(reverse("signup"), {"username": "nowy", "email": "nowy@example.com", "password1": PW, "password2": PW})
        self.client.post(_confirmation_link())
        self.assertTrue(self.events(SecurityEvent.Kind.SIGNUP).filter(username="nowy").exists())
        self.assertTrue(self.events(SecurityEvent.Kind.EMAIL_CONFIRMED).filter(username="nowy").exists())
        self.client.post(reverse("password_reset"), {"email": "alice@example.com"})
        self.assertEqual(self.events(SecurityEvent.Kind.PW_RESET_REQUEST).get().details["email"], "alice@example.com")

    def test_password_reset_ends_all_sessions(self):
        from django.core import mail

        from .models import SecurityEvent

        other = self.client_class()
        other.force_login(self.alice)
        self.client.post(reverse("password_reset"), {"email": "alice@example.com"})
        link = next(line.strip() for line in mail.outbox[-1].body.splitlines() if "/konto/reset/" in line)
        r = self.client.get(link, follow=True)
        new = "Nowe-Haslo-456!"
        self.client.post(r.redirect_chain[-1][0], {"new_password1": new, "new_password2": new})
        self.assertTrue(self.events(SecurityEvent.Kind.PW_RESET_DONE).filter(user=self.alice).exists())
        self.assertNotContains(other.get(reverse("home")), "Wyloguj")

    def test_password_change_keeps_current_session_only(self):
        from .models import SecurityEvent

        other = self.client_class()
        other.force_login(self.alice)
        self.client.force_login(self.alice)
        new = "Nowe-Haslo-456!"
        r = self.client.post(reverse("password_change"), {"old_password": PW, "new_password1": new, "new_password2": new})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self.events(SecurityEvent.Kind.PW_CHANGED).exists())
        self.assertContains(self.client.get(reverse("home")), "Wyloguj")
        self.assertNotContains(other.get(reverse("home")), "Wyloguj")

    def test_csrf_failure_and_csp_reports_are_logged(self):
        import json

        from django.test import Client

        from .models import SecurityEvent

        r = Client(enforce_csrf_checks=True).post(reverse("login"), {"username": "alice", "password": PW})
        self.assertEqual(r.status_code, 403)
        self.assertTrue(self.events(SecurityEvent.Kind.CSRF_FAILURE).exists())

        report = {"csp-report": {"violated-directive": "script-src", "blocked-uri": "https://zly.example/x.js",
                                 "document-uri": "https://owocownik.pl/"}}
        r = self.client.post(reverse("csp_report"), json.dumps(report), content_type="application/csp-report")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(self.events(SecurityEvent.Kind.CSP_VIOLATION).get().details["dyrektywa"], "script-src")
        self.assertEqual(self.client.post(reverse("csp_report"), "{zle", content_type="application/json").status_code, 400)

    def test_logging_failure_never_breaks_request(self):
        from unittest import mock

        from . import audit

        with mock.patch.object(audit.SecurityEvent.objects, "create", side_effect=RuntimeError("baza padła")), \
                self.assertLogs("fruits.audit", "ERROR"):
            self.assertIsNone(audit.log_event(audit.Kind.LOGIN))
            r = self.client.post(reverse("login"), {"username": "alice", "password": "zle"})
        self.assertEqual(r.status_code, 200)

    def test_cleanup_command(self):
        from datetime import timedelta

        from django.core.management import call_command
        from django.utils import timezone

        from .models import SecurityEvent

        old = SecurityEvent.objects.create(kind=SecurityEvent.Kind.LOGIN)
        SecurityEvent.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=400))
        SecurityEvent.objects.create(kind=SecurityEvent.Kind.LOGIN)
        call_command("security_cleanup", stdout=io.StringIO())
        self.assertEqual(SecurityEvent.objects.count(), 1)


class SessionMonitorTests(SecurityTestCase):
    def login(self, user=None, ua="Firefox"):
        client = self.client_class(HTTP_USER_AGENT=ua)
        client.post(reverse("login"), {"username": (user or self.alice).username, "password": PW})
        if (user or self.alice).is_staff:
            pass_2fa(client, user)
        return client

    def test_stolen_cookie_from_other_browser_ends_session(self):
        from .models import SecurityEvent, UserSession

        client = self.login()
        self.assertContains(client.get(reverse("home")), "Wyloguj")
        r = client.get(reverse("home"), HTTP_USER_AGENT="curl/8.0")
        self.assertRedirects(r, reverse("login") + "?next=/", fetch_redirect_response=False)
        self.assertNotContains(client.get(reverse("home")), "Wyloguj")
        self.assertEqual(self.events(SecurityEvent.Kind.SESSION_SUSPICIOUS).get().user, self.alice)
        self.assertFalse(self.events(SecurityEvent.Kind.LOGOUT).exists())
        self.assertEqual(UserSession.objects.get().end_reason, "podejrzana – inna przeglądarka")

    def test_idle_timeout_is_shorter_for_admins(self):
        import time

        from . import sessions
        from .models import SecurityEvent

        alice, root = self.login(), self.login(self.root)
        for client in (alice, root):
            s = client.session
            s[sessions.SEEN_KEY] = time.time() - 2 * 3600  # 2 h bezczynności
            s.save()
        self.assertContains(alice.get(reverse("home")), "Wyloguj")  # zwykły użytkownik: limit 3 dni
        r = root.get(reverse("home"), follow=True)  # admin: limit 30 min
        self.assertContains(r, "Sesja wygasła z powodu bezczynności")
        self.assertEqual(self.events(SecurityEvent.Kind.SESSION_IDLE).get().user, self.root)

    def test_last_seen_and_sessions_from_before_monitoring(self):
        from . import sessions
        from .models import UserSession

        client = self.login()
        UserSession.objects.all().delete()  # jak sesja sprzed wdrożenia monitoringu
        s = client.session
        del s[sessions.SEEN_KEY]
        del s[sessions.UA_KEY]
        s.save()
        client.get(reverse("home"))
        self.assertEqual(UserSession.objects.get().user, self.alice)

    def test_user_sees_sessions_and_logs_out_other_devices(self):
        from .models import SecurityEvent

        laptop, phone = self.login(ua="Firefox"), self.login(ua="Telefon")
        page = laptop.get(reverse("account_security"))
        self.assertContains(page, "Telefon")
        self.assertContains(page, "ta sesja")
        self.assertContains(self.client.get(reverse("profile", args=["alice"])), "Bezpieczeństwo konta", count=0)
        self.assertContains(laptop.get(reverse("profile", args=["alice"])), "Bezpieczeństwo konta")
        laptop.post(reverse("account_security"))
        self.assertNotContains(phone.get(reverse("home")), "Wyloguj")
        self.assertContains(laptop.get(reverse("home")), "Wyloguj")
        self.assertEqual(self.events(SecurityEvent.Kind.SESSION_TERMINATED).get().details["liczba_sesji"], 1)

    def test_admin_blocks_user_and_ends_sessions(self):
        from .models import SecurityEvent

        victim = self.login()
        admin = self.login(self.root)
        r = admin.post(reverse("admin:auth_user_changelist"), {"action": "block", "_selected_action": [self.alice.pk, self.root.pk]})
        self.assertEqual(r.status_code, 302)
        self.alice.refresh_from_db()
        self.assertFalse(self.alice.is_active)
        self.assertNotContains(victim.get(reverse("home")), "Wyloguj")
        self.assertTrue(User.objects.get(pk=self.root.pk).is_active)  # własnego konta nie zablokuje
        self.assertEqual(self.events(SecurityEvent.Kind.USER_BLOCKED).get().user, self.alice)

        r = self.client_class().post(reverse("login"), {"username": "alice", "password": PW})
        self.assertContains(r, "zablokowane przez administratora")
        self.assertEqual(self.events(SecurityEvent.Kind.LOGIN_BLOCKED).count(), 1)
        r = self.client_class().post(reverse("login"), {"username": "alice", "password": "zle-haslo"})
        self.assertNotContains(r, "zablokowane")  # bez dobrego hasła nie zdradzamy stanu konta

        admin.post(reverse("admin:auth_user_changelist"), {"action": "unblock", "_selected_action": [self.alice.pk]})
        self.alice.refresh_from_db()
        self.assertTrue(self.alice.is_active)
        self.assertTrue(self.events(SecurityEvent.Kind.USER_UNBLOCKED).exists())

    def test_admin_session_actions(self):
        from .models import UserSession

        victim = self.login()
        admin = self.login(self.root)
        tracked = UserSession.objects.get(user=self.alice)
        admin.post(reverse("admin:fruits_usersession_changelist"), {"action": "terminate", "_selected_action": [tracked.pk]})
        self.assertNotContains(victim.get(reverse("home")), "Wyloguj")
        victim = self.login()
        admin.post(reverse("admin:auth_user_changelist"), {"action": "logout_everywhere", "_selected_action": [self.alice.pk]})
        self.assertNotContains(victim.get(reverse("home")), "Wyloguj")


class SecurityAdminTests(SecurityTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.client_class(HTTP_USER_AGENT="Firefox")
        self.admin.post(reverse("login"), {"username": "root", "password": PW})
        pass_2fa(self.admin, self.root)

    def test_security_pages_render_for_staff_only(self):
        from . import audit
        from .models import IPBlock

        audit.log_event(audit.Kind.WAF_BLOCK, None, regula="XSS-01")
        IPBlock.objects.create(network="192.0.2.0/24", reason="test")
        pages = [reverse("security_dashboard"), reverse("request_inspector"), reverse("admin:index"),
                 reverse("admin:fruits_securityevent_changelist"), reverse("admin:fruits_usersession_changelist") + "?stan=aktywne",
                 reverse("admin:fruits_usersession_changelist") + "?stan=zakonczone",
                 reverse("admin:fruits_ipblock_changelist"), reverse("admin:fruits_ipblock_add"),
                 reverse("admin:auth_user_changelist"), reverse("admin:auth_user_change", args=[self.alice.pk]),
                 reverse("admin:admin_logentry_changelist")]
        for url in pages:
            self.assertEqual(self.admin.get(url).status_code, 200, url)
        self.assertContains(self.admin.get(reverse("admin:index")), "Bezpieczeństwo")
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse("security_dashboard")).status_code, 302)

    def test_request_inspector_shows_request_without_secrets(self):
        r = self.admin.get(reverse("request_inspector"), HTTP_X_FORWARDED_FOR="198.51.100.1, 203.0.113.5")
        html = r.content.decode()
        self.assertIn("Firefox", html)
        self.assertIn("198.51.100.1, 203.0.113.5", html)
        self.assertIn("sessionid=•••", html)
        self.assertNotIn(self.admin.session.session_key, html)

    def test_dashboard_blocks_ip_but_not_own(self):
        from .models import IPBlock, SecurityEvent

        self.admin.post(reverse("security_dashboard"), {"ip": "203.0.113.9"})
        self.assertTrue(IPBlock.objects.filter(network="203.0.113.9/32", automatic=False, created_by=self.root).exists())
        self.admin.post(reverse("security_dashboard"), {"ip": "203.0.113.9"})  # już jest
        self.admin.post(reverse("security_dashboard"), {"ip": "127.0.0.1"})
        self.admin.post(reverse("security_dashboard"), {"ip": "nie-ip"})
        self.assertEqual(IPBlock.objects.count(), 1)
        self.assertEqual(self.events(SecurityEvent.Kind.IP_BLOCKED).count(), 1)

    def test_admin_cannot_block_own_address_and_unblock_is_logged(self):
        from .models import IPBlock, SecurityEvent

        self.admin.post(reverse("admin:fruits_ipblock_add"), {"network": "127.0.0.0/8", "reason": "x", "expires_at_0": "", "expires_at_1": ""})
        self.assertFalse(IPBlock.objects.exists())
        self.admin.post(reverse("admin:fruits_ipblock_add"), {"network": "192.0.2.1", "reason": "x", "expires_at_0": "", "expires_at_1": ""})
        block = IPBlock.objects.get()
        self.assertEqual(block.created_by, self.root)
        self.admin.post(reverse("admin:fruits_ipblock_delete", args=[block.pk]), {"post": "yes"})
        self.assertFalse(IPBlock.objects.exists())
        self.assertTrue(self.events(SecurityEvent.Kind.IP_UNBLOCKED).exists())
        IPBlock.objects.create(network="192.0.2.2")
        self.admin.post(reverse("admin:fruits_ipblock_changelist"),
                        {"action": "delete_selected", "_selected_action": [IPBlock.objects.get().pk], "post": "yes"})
        self.assertEqual(self.events(SecurityEvent.Kind.IP_UNBLOCKED).count(), 2)

    def test_event_actions_block_ips_and_users(self):
        from django.test import RequestFactory

        from . import audit
        from .models import IPBlock, SecurityEvent

        req = RequestFactory().get("/", REMOTE_ADDR="203.0.113.50")
        audit.log_event(audit.Kind.LOGIN_FAILED, req, user=self.alice)
        audit.log_event(audit.Kind.LOGIN_FAILED, None, username="root")
        ids = list(SecurityEvent.objects.values_list("pk", flat=True))
        self.admin.post(reverse("admin:fruits_securityevent_changelist"), {"action": "block_ips", "_selected_action": ids})
        self.assertTrue(IPBlock.objects.filter(network="203.0.113.50/32").exists())
        self.admin.post(reverse("admin:fruits_securityevent_changelist"), {"action": "block_users", "_selected_action": ids})
        self.assertFalse(User.objects.get(pk=self.alice.pk).is_active)

    def test_user_form_toggle_logs_block(self):
        from .models import SecurityEvent

        url = reverse("admin:auth_user_change", args=[self.alice.pk])
        data = {"username": "alice", "email": "alice@example.com", "date_joined_0": "2026-01-01", "date_joined_1": "10:00:00",
                "is_active": "", "initial-date_joined_0": "2026-01-01", "initial-date_joined_1": "10:00:00"}
        r = self.admin.post(url, data)
        self.assertEqual(r.status_code, 302, r.content.decode()[:2000] if r.status_code != 302 else "")
        self.assertTrue(self.events(SecurityEvent.Kind.USER_BLOCKED).exists())
        data["is_active"] = "on"
        self.admin.post(url, data)
        self.assertTrue(self.events(SecurityEvent.Kind.USER_UNBLOCKED).exists())


class AuditLogInjectionTests(SecurityTestCase):
    def test_log_line_cannot_be_forged_with_newlines(self):
        from . import audit

        with self.assertLogs("fruits.audit", "WARNING") as logs:
            audit.log_event(audit.Kind.LOGIN_FAILED, None, username="alice\nAUDIT login user=root")
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("\n", logs.records[0].getMessage())


# ---------------------------------------------------------------------------------------------
# Hardening: logowanie dwuetapowe, hasła z wycieków, osobne konto bazy, security.txt
# ---------------------------------------------------------------------------------------------
class TwoFactorTests(SecurityTestCase):
    def login(self, user, ua="Firefox"):
        client = self.client_class(HTTP_USER_AGENT=ua)
        client.post(reverse("login"), {"username": user.username, "password": PW})
        return client

    def device(self, user):
        from . import twofactor
        from .models import TwoFactorDevice

        return TwoFactorDevice.objects.create(user=user, secret=twofactor.new_secret(), confirmed=True)

    def current_code(self, device, offset=0):
        from . import twofactor

        return twofactor.code_at(device.secret, int(time.time() // twofactor.STEP) + offset)

    def test_totp_matches_rfc6238_test_vectors(self):
        import base64

        from . import twofactor

        secret = base64.b32encode(b"12345678901234567890").decode()  # sekret z RFC 6238, dodatek B (SHA-1)
        self.assertEqual(twofactor.code_at(secret, 59 // 30), "287082")  # 94287082 → ostatnie 6 cyfr
        self.assertEqual(twofactor.code_at(secret, 1111111109 // 30), "081804")
        self.assertEqual(twofactor.matching_step(secret, "081804", now=1111111109 + 30), 1111111109 // 30)  # zegar +30 s
        self.assertIsNone(twofactor.matching_step(secret, "081804", now=1111111109 + 90))
        self.assertIsNone(twofactor.matching_step(secret, "abc"))

    def test_admin_must_set_up_2fa_before_panel_opens(self):
        from . import twofactor
        from .models import SecurityEvent, TwoFactorDevice

        admin = self.login(self.root)
        r = admin.get(reverse("admin:index"))
        self.assertRedirects(r, reverse("two_factor_setup") + "?next=/admin/", fetch_redirect_response=False)
        for url in (reverse("security_dashboard"), reverse("home"), reverse("account_security")):
            self.assertEqual(admin.get(url).status_code, 302, url)  # cała strona czeka na drugi krok
        page = admin.get(reverse("two_factor_setup"))
        self.assertContains(page, "<svg")
        self.assertContains(page, "musi mieć logowanie dwuetapowe")
        self.assertContains(admin.post(reverse("two_factor_setup"), {"code": "000000"}), "Kod się nie zgadza")
        device = TwoFactorDevice.objects.get(user=self.root)
        r = admin.post(reverse("two_factor_setup"), {"code": self.current_code(device), "next": "/admin/"})
        self.assertContains(r, "Kody zapasowe")
        self.assertEqual(r.content.decode().count("<li><code>"), twofactor.RECOVERY_COUNT)
        self.assertEqual(admin.get(reverse("admin:index")).status_code, 200)
        self.assertTrue(TwoFactorDevice.objects.get(user=self.root).confirmed)
        self.assertTrue(self.events(SecurityEvent.Kind.TWO_FA_ENABLED).exists())

    def test_code_is_required_after_password_and_works_only_once(self):
        from .models import SecurityEvent

        device = self.device(self.root)
        admin = self.login(self.root)
        self.assertRedirects(admin.get(reverse("admin:index")), reverse("two_factor_verify") + "?next=/admin/",
                             fetch_redirect_response=False)
        code = self.current_code(device)
        r = admin.post(reverse("two_factor_verify"), {"code": code, "next": "/admin/"})
        self.assertRedirects(r, "/admin/", fetch_redirect_response=False)
        self.assertEqual(admin.get(reverse("security_dashboard")).status_code, 200)
        self.assertTrue(self.events(SecurityEvent.Kind.TWO_FA_OK).exists())
        # ten sam kod podsłuchany i użyty w drugiej przeglądarce – odrzucony
        thief = self.login(self.root, ua="Chrome")
        self.assertContains(thief.post(reverse("two_factor_verify"), {"code": code}), "Nieprawidłowy albo już użyty kod")
        self.assertEqual(thief.get(reverse("admin:index")).status_code, 302)
        # obca strona w parametrze next nie jest celem przekierowania
        other = self.login(self.root, ua="Edge")
        r = other.post(reverse("two_factor_verify"), {"code": self.current_code(device, 1), "next": "https://evil.example/"})
        self.assertRedirects(r, reverse("admin:index"), fetch_redirect_response=False)

    def test_five_wrong_codes_log_out(self):
        from . import twofactor
        from .models import SecurityEvent

        self.device(self.root)
        admin = self.login(self.root)
        for _ in range(twofactor.MAX_FAILURES - 1):
            self.assertContains(admin.post(reverse("two_factor_verify"), {"code": "000000"}), "Pozostało prób")
        r = admin.post(reverse("two_factor_verify"), {"code": "000000"})
        self.assertRedirects(r, reverse("login"), fetch_redirect_response=False)
        self.assertRedirects(admin.get(reverse("two_factor_verify")), reverse("login") + "?next=/konto/2fa/",
                             fetch_redirect_response=False)  # trzeba znowu podać hasło
        self.assertEqual(self.events(SecurityEvent.Kind.TWO_FA_FAILED).count(), twofactor.MAX_FAILURES)
        self.assertTrue(self.events(SecurityEvent.Kind.TWO_FA_LOCKOUT).exists())

    def test_recovery_code_works_once(self):
        from . import twofactor
        from .models import SecurityEvent

        device = self.device(self.root)
        codes = twofactor.new_recovery_codes(device)
        self.assertNotIn(codes[0].replace("-", ""), str(device.recovery_codes))  # w bazie tylko skróty
        self.assertTrue(all(c.startswith("pbkdf2_sha256$120000$") for c in device.recovery_codes))  # ASVS 6.5.2: z solą
        self.assertEqual(len({c.split("$")[2] for c in device.recovery_codes}), 10)  # każdy kod ma własną sól
        admin = self.login(self.root)
        r = admin.post(reverse("two_factor_verify"), {"code": codes[0].upper(), "next": "/admin/"}, follow=True)
        self.assertContains(r, "Zostało kodów: 9")
        self.assertTrue(self.events(SecurityEvent.Kind.TWO_FA_RECOVERY).exists())
        again = self.login(self.root, ua="Chrome")
        self.assertContains(again.post(reverse("two_factor_verify"), {"code": codes[0]}), "Nieprawidłowy")

    def test_old_sha256_recovery_codes_still_work(self):
        import hashlib

        from . import twofactor

        device = self.device(self.root)
        device.recovery_codes = [hashlib.sha256(b"abcd2345").hexdigest()]  # format sprzed ASVS 6.5.2
        device.save()
        self.assertFalse(twofactor.use_recovery_code(device, "abcd-2346"))
        self.assertTrue(twofactor.use_recovery_code(device, "ABCD-2345"))
        self.assertFalse(twofactor.use_recovery_code(device, "abcd-2345"))

    def test_regular_user_can_enable_and_disable_2fa(self):
        from .models import SecurityEvent, TwoFactorDevice

        alice = self.login(self.alice)
        self.assertEqual(alice.get(reverse("home")).status_code, 200)  # bez 2FA – bez drugiego kroku
        self.assertContains(alice.get(reverse("account_security")), "Włącz 2FA")
        alice.get(reverse("two_factor_setup"))
        device = TwoFactorDevice.objects.get(user=self.alice)
        alice.post(reverse("two_factor_setup"), {"code": self.current_code(device)})
        # kolejne logowanie wymaga kodu także od zwykłego użytkownika
        later = self.login(self.alice, ua="Chrome")
        self.assertEqual(later.get(reverse("home")).status_code, 302)
        later.post(reverse("two_factor_verify"), {"code": self.current_code(device, 1)})
        self.assertEqual(later.get(reverse("home")).status_code, 200)
        # wyłączenie wymaga aktualnego kodu
        later.post(reverse("two_factor_manage"), {"action": "disable", "code": "000000"})
        self.assertTrue(TwoFactorDevice.objects.filter(user=self.alice).exists())
        # kody z bieżących okien są już zużyte (ochrona przed powtórzeniem) – w teście „przesuwamy zegar”
        TwoFactorDevice.objects.filter(pk=device.pk).update(last_step=0)
        later.post(reverse("two_factor_manage"), {"action": "disable", "code": self.current_code(device)})
        self.assertFalse(TwoFactorDevice.objects.filter(user=self.alice).exists())
        self.assertTrue(self.events(SecurityEvent.Kind.TWO_FA_DISABLED).exists())

    def test_admin_cannot_disable_own_2fa(self):
        from .models import TwoFactorDevice

        device = self.device(self.root)
        admin = pass_2fa(self.login(self.root), self.root)
        admin.post(reverse("two_factor_manage"), {"action": "disable", "code": self.current_code(device, 1)})
        self.assertTrue(TwoFactorDevice.objects.filter(user=self.root).exists())

    def test_superuser_resets_lost_2fa_and_command_does_too(self):
        from io import StringIO

        from django.core.management import call_command

        from .models import SecurityEvent, TwoFactorDevice

        staff = User.objects.create_user("moderator", password=PW, is_staff=True)
        self.device(staff)
        admin = pass_2fa(self.login(self.root), self.root)
        admin.post(reverse("admin:auth_user_changelist"), {"action": "reset_two_factor", "_selected_action": [staff.pk]})
        self.assertFalse(TwoFactorDevice.objects.filter(user=staff).exists())
        self.assertEqual(self.events(SecurityEvent.Kind.TWO_FA_RESET).get().user, staff)
        out = StringIO()
        call_command("reset_2fa", "root", stdout=out)
        self.assertIn("Zresetowano 2FA konta root", out.getvalue())
        self.assertFalse(TwoFactorDevice.objects.filter(user=self.root).exists())

    def test_disabled_requirement_lets_staff_in_without_code(self):
        with override_settings(TWO_FACTOR_REQUIRED_FOR_STAFF=False):
            admin = self.login(self.root)
            self.assertEqual(admin.get(reverse("admin:index")).status_code, 200)


class PwnedPasswordTests(SecurityTestCase):
    def fake_api(self, body=None, error=None):
        from unittest import mock

        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = (body or "").encode()
        return mock.patch("urllib.request.urlopen", side_effect=error, return_value=response)

    def lines_for(self, password, count):
        import hashlib

        digest = hashlib.sha1(password.encode(), usedforsecurity=False).hexdigest().upper()  # noqa: S324
        return digest[:5], f"0000000000000000000000000000000000A:0\r\n{digest[5:]}:{count}\r\n"

    @override_settings(PWNED_PASSWORDS_CHECK=True)
    def test_leaked_password_is_rejected_and_only_hash_prefix_leaves_server(self):
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError

        prefix, body = self.lines_for(PW, 12345)
        with self.fake_api(body) as urlopen, self.assertRaisesMessage(ValidationError, "wyciekach danych (12 345 razy)"):
            validate_password(PW)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.pwnedpasswords.com/range/" + prefix)
        self.assertNotIn(PW, request.full_url)
        self.assertEqual(request.get_header("Add-padding"), "true")

    @override_settings(PWNED_PASSWORDS_CHECK=True)
    def test_unknown_password_padding_and_outage_pass(self):
        from django.contrib.auth.password_validation import validate_password

        with self.fake_api("0123456789ABCDEF0123456789ABCDEF012:5\r\n"):
            validate_password(PW)  # nie ma w wyciekach
        prefix, body = self.lines_for(PW, 0)
        with self.fake_api(body):
            validate_password(PW)  # wpis-dopełnienie (licznik 0)
        with self.fake_api(error=OSError("brak sieci")), self.assertLogs("fruits.validators", "WARNING"):
            validate_password(PW)  # awaria usługi nie blokuje rejestracji

    @override_settings(PWNED_PASSWORDS_CHECK=True)
    def test_signup_shows_leak_error(self):
        _, body = self.lines_for(PW, 3)
        with self.fake_api(body):
            r = self.client.post(reverse("signup"), {"username": "nowy", "email": "nowy@example.com",
                                                     "password1": PW, "password2": PW})
        self.assertContains(r, "pojawiło się w znanych wyciekach danych")
        self.assertFalse(User.objects.filter(username="nowy").exists())

    @override_settings(PWNED_PASSWORDS_CHECK=True)
    def test_live_check_does_not_ask_external_service(self):
        from unittest import mock

        with mock.patch("urllib.request.urlopen") as urlopen:
            data = self.client.post(reverse("password_check"), {"password": PW}).json()
            page = self.client.get(reverse("signup"))
        urlopen.assert_not_called()
        self.assertEqual(len(data["ok"]), 6)  # 5 reguł znaków + lista popularnych haseł (bez zapytań na zewnątrz)
        self.assertContains(page, "nie może występować w znanych wyciekach danych")
        self.assertContains(page, "sprawdzimy po wysłaniu formularza")


class DatabaseAccountTests(SecurityTestCase):
    def test_scram_verifier_format(self):
        import base64

        from . import dbaccess

        value = dbaccess.scram_sha256("haslo-do-bazy", salt=b"0123456789abcdef")
        self.assertEqual(value, dbaccess.scram_sha256("haslo-do-bazy", salt=b"0123456789abcdef"))
        method, rest = value.split("$", 1)
        self.assertEqual(method, "SCRAM-SHA-256")
        params, keys = rest.split("$")
        iterations, salt = params.split(":")
        stored, server = keys.split(":")
        self.assertEqual((iterations, base64.b64decode(salt)), ("4096", b"0123456789abcdef"))
        self.assertEqual((len(base64.b64decode(stored)), len(base64.b64decode(server))), (32, 32))
        self.assertNotIn("haslo", value)

    def test_role_name_and_password_are_validated(self):
        from django.db import connection

        from . import dbaccess

        if connection.vendor != "postgresql":
            with self.assertRaises(RuntimeError):
                dbaccess.ensure_app_role("owoce_app", "x" * 30, out=lambda _: None)
            return
        with self.assertRaises(ValueError):
            dbaccess.ensure_app_role('owoce"; DROP TABLE x; --', "x" * 30, out=lambda _: None)
        with self.assertRaises(ValueError):
            dbaccess.ensure_app_role("owoce_app", "krotkie", out=lambda _: None)

    def test_app_db_role_command_needs_environment(self):
        from unittest import mock

        from django.core.management import CommandError, call_command

        with mock.patch.dict(os.environ, {"DJANGO_APP_DB_USER": "", "DJANGO_APP_DB_PASSWORD": ""}):
            with self.assertRaisesMessage(CommandError, "DJANGO_APP_DB_USER"):
                call_command("app_db_role")

    def test_dashboard_and_command_show_database_account(self):
        from io import StringIO

        from django.core.management import call_command
        from django.db import connection

        admin = self.client_class(HTTP_USER_AGENT="Firefox")
        admin.post(reverse("login"), {"username": "root", "password": PW})
        pass_2fa(admin, self.root)
        page = admin.get(reverse("security_dashboard"))
        self.assertContains(page, "Konto bazy aplikacji")
        self.assertContains(page, "Logowanie dwuetapowe (2FA)")
        self.assertContains(page, "Hasła z wycieków")
        out = StringIO()
        call_command("db_privileges", stdout=out)
        if connection.vendor == "postgresql":  # w CI łączymy się superużytkownikiem – panel ma to wykazać
            self.assertContains(page, "za szerokie uprawnienia")
            self.assertIn("Za szerokie uprawnienia", out.getvalue())
            self.assertIn("cofnięte (ROLLBACK)", out.getvalue())
        else:
            self.assertIn("lokalnie", out.getvalue())


class SecurityTxtTests(SecurityTestCase):
    def test_security_txt(self):
        r = self.client.get("/.well-known/security.txt")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/plain; charset=utf-8")
        body = r.content.decode()
        self.assertIn("Contact: https://github.com/hbrt-pwr/owoce/security/advisories/new", body)
        self.assertRegex(body, r"Expires: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")




@unittest.skipUnless(_connection.vendor == "postgresql", "konta bazy są tylko w PostgreSQL (CI)")
class DatabaseRolePostgresTests(TransactionTestCase):
    """Na prawdziwym PostgreSQL: konto aplikacji czyta i zapisuje dane, ale nie zmieni struktury bazy."""
    ROLE = "owoce_test_app"
    PASSWORD = secrets.token_urlsafe(24)  # losowe przy każdym uruchomieniu – żadnego hasła w repozytorium

    def tearDown(self):
        with _connection.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [self.ROLE])
            if cur.fetchone():
                cur.execute(f"DROP OWNED BY {self.ROLE}")
                cur.execute(f"DROP ROLE {self.ROLE}")

    def connect_as_app(self):
        import psycopg

        s = _connection.settings_dict
        conn = psycopg.connect(host=s["HOST"] or "localhost", port=s["PORT"] or 5432, dbname=s["NAME"],
                               user=self.ROLE, password=self.PASSWORD, autocommit=True)
        self.addCleanup(conn.close)
        return conn

    def test_app_role_can_use_data_but_not_change_schema(self):
        from io import StringIO
        from unittest import mock

        import psycopg
        from django.core.management import call_command

        out = StringIO()
        with mock.patch.dict(os.environ, {"DJANGO_APP_DB_USER": self.ROLE, "DJANGO_APP_DB_PASSWORD": self.PASSWORD}):
            call_command("app_db_role", stdout=out)
            call_command("app_db_role", stdout=out)  # drugi raz – bez błędu (wdrożenie uruchamia to za każdym razem)
        self.assertIn("Utworzono konto bazy", out.getvalue())
        self.assertIn("Zaktualizowano konto bazy", out.getvalue())

        conn = self.connect_as_app()
        cur = conn.cursor()
        cur.execute("SELECT current_user")
        self.assertEqual(cur.fetchone()[0], self.ROLE)
        cur.execute("SELECT count(*) FROM fruits_fruit")
        self.assertGreater(cur.fetchone()[0], 20)
        cur.execute("INSERT INTO fruits_securityevent (created_at, kind, username, user_agent, method, path, details) "
                    "VALUES (now(), 'login', '', '', '', '', '{}') RETURNING id")
        self.assertTrue(cur.fetchone()[0])
        cur.execute("UPDATE fruits_fruit SET name = name WHERE slug = 'jablko'")
        cur.execute("DELETE FROM fruits_securityevent")
        for sql in ("CREATE TABLE hack (id int)", "DROP TABLE django_session", "ALTER TABLE fruits_fruit ADD COLUMN x int",
                    "SELECT * FROM django_migrations", "CREATE ROLE hacker", "TRUNCATE fruits_fruit CASCADE"):
            with self.subTest(sql=sql), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute(sql)
