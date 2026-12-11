from datetime import timedelta

from django.contrib import admin, messages
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from . import audit, firewall, sessions
from .models import Category, Comment, EmailConfirmation, Fruit, FruitImage, IPBlock, Rating, SecurityEvent, TwoFactorDevice, UserSession
from .netutil import client_ip, valid_ip

User = get_user_model()


def _thumb(url, size=60):
    # bez atrybutu style – CSP nie pozwala na style wbudowane w HTML (static/admin-extra.css)
    return format_html('<img src="{}" class="owoc-thumb owoc-thumb-{}" alt="">', url, size)


class ExtraCssMixin:
    class Media:
        css = {"all": ["admin-extra.css"]}


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}


class FruitImageInline(ExtraCssMixin, admin.TabularInline):
    model = FruitImage
    extra = 1
    fields = ("preview", "image", "caption", "credit", "order")
    readonly_fields = ("preview",)

    @admin.display(description="podgląd")
    def preview(self, obj):
        return _thumb(obj.image.url) if obj.pk and obj.image else "—"


@admin.register(Fruit)
class FruitAdmin(ExtraCssMixin, admin.ModelAdmin):
    list_display = ("thumbnail", "name", "tagline", "num_images", "created_at")
    list_display_links = ("thumbnail", "name")
    list_filter = ("categories",)
    search_fields = ("name", "tagline")
    prepopulated_fields = {"slug": ("name",)}
    filter_horizontal = ("categories",)
    inlines = [FruitImageInline]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("images")

    @admin.display(description="zdjęcie")
    def thumbnail(self, obj):
        img = obj.main_image
        return _thumb(img.image.url if img else static("placeholder.svg"), 40)

    @admin.display(description="liczba zdjęć")
    def num_images(self, obj):
        return len(obj.images.all())


@admin.register(Rating)
class RatingAdmin(admin.ModelAdmin):
    list_display = ("fruit", "user", "score", "taste", "texture", "juiciness", "look", "updated_at")
    list_filter = ("fruit",)
    search_fields = ("user__username", "fruit__name", "review")
    readonly_fields = ("score",)


@admin.register(Comment)
class CommentAdmin(admin.ModelAdmin):
    list_display = ("fruit", "user", "short_text", "parent", "created_at")
    list_filter = ("fruit",)
    search_fields = ("user__username", "text")

    @admin.display(description="treść")
    def short_text(self, obj):
        return obj.text[:60]


@admin.register(EmailConfirmation)
class EmailConfirmationAdmin(admin.ModelAdmin):
    """Konta czekające na kliknięcie linku z e-maila (nieaktywne). Po dobie znikają same przy kolejnej rejestracji."""
    list_display = ("user", "email", "created_at")
    search_fields = ("user__username", "user__email")
    readonly_fields = ("user", "created_at")

    @admin.display(description="e-mail")
    def email(self, obj):
        return obj.user.email

    def has_add_permission(self, request):
        return False


# --- Bezpieczeństwo: dziennik zdarzeń, sesje, blokady IP, konta użytkowników ---

SEVERITY_CLASS = {"info": "sev-info", "ostrzeżenie": "sev-warn", "krytyczne": "sev-crit"}


class ReadOnlyAdmin(ExtraCssMixin, admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(SecurityEvent)
class SecurityEventAdmin(ReadOnlyAdmin):
    """Wgląd w czynności użytkowników i zdarzenia bezpieczeństwa. Wpisów nie da się edytować."""
    list_display = ("created_at", "severity", "kind", "user_link", "ip", "method", "short_path", "short_details")
    list_filter = ("kind", "created_at")
    search_fields = ("username", "ip", "path", "user_agent")
    date_hierarchy = "created_at"
    list_per_page = 50
    actions = ["block_ips", "block_users"]

    @admin.display(description="waga")
    def severity(self, obj):
        level = audit.severity(obj.kind)
        return format_html('<span class="{}">{}</span>', SEVERITY_CLASS[level], level)

    @admin.display(description="użytkownik", ordering="username")
    def user_link(self, obj):
        if obj.user_id:
            return format_html('<a href="{}">{}</a>', reverse("admin:auth_user_change", args=[obj.user_id]), obj.username)
        return obj.username or "—"

    @admin.display(description="adres")
    def short_path(self, obj):
        return obj.path[:60]

    @admin.display(description="szczegóły")
    def short_details(self, obj):
        return ", ".join(f"{k}: {v}" for k, v in obj.details.items())[:140]

    @admin.action(description="Zablokuj adresy IP z zaznaczonych zdarzeń (24 h)")
    def block_ips(self, request, queryset):
        own = valid_ip(client_ip(request))
        done = 0
        for ip in set(queryset.exclude(ip__isnull=True).values_list("ip", flat=True)):
            if ip == own:
                self.message_user(request, f"Pominięto {ip} – to Twój adres.", messages.WARNING)
            elif firewall.ban_ip(ip, "zablokowany z dziennika zdarzeń", 24 * 3600, automatic=False, user=request.user):
                audit.log_event(audit.Kind.IP_BLOCKED, request, ip_adres=ip, na_godzin=24)
                done += 1
        self.message_user(request, f"Zablokowano adresów: {done}.")

    @admin.action(description="Zablokuj konta użytkowników z zaznaczonych zdarzeń")
    def block_users(self, request, queryset):
        users = User.objects.filter(pk__in=queryset.exclude(user__isnull=True).values("user"))
        _block_users(self, request, users)


def _block_users(model_admin, request, users, reason="zablokowane przez administratora"):
    done = 0
    for user in users:
        if user == request.user or user.is_superuser:
            model_admin.message_user(request, f"Pominięto {user} (własne konto albo superużytkownik).", messages.WARNING)
            continue
        if user.is_active:
            user.is_active = False
            user.save(update_fields=["is_active"])
            ended = sessions.terminate_sessions(user=user, reason="konto zablokowane")
            audit.log_event(audit.Kind.USER_BLOCKED, request, user=user, przez=request.user.username,
                            powod=reason, zakonczone_sesje=ended)
            done += 1
    model_admin.message_user(request, f"Zablokowano kont: {done}. Ich sesje zostały zakończone.")


class ActiveSessionFilter(admin.SimpleListFilter):
    title = "stan"
    parameter_name = "stan"

    def lookups(self, request, model_admin):
        return [("aktywne", "aktywne"), ("zakonczone", "zakończone")]

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "aktywne":
            return queryset.filter(ended_at__isnull=True, expires_at__gt=now)
        if self.value() == "zakonczone":
            return queryset.exclude(ended_at__isnull=True, expires_at__gt=now)
        return queryset


@admin.register(UserSession)
class UserSessionAdmin(ReadOnlyAdmin):
    list_display = ("user", "ip", "browser", "created_at", "last_seen", "active", "end_reason")
    list_filter = (ActiveSessionFilter, "end_reason")
    search_fields = ("user__username", "ip", "user_agent")
    exclude = ("session_key",)
    actions = ["terminate"]

    @admin.display(description="przeglądarka")
    def browser(self, obj):
        return obj.user_agent[:70]

    @admin.display(description="aktywna", boolean=True)
    def active(self, obj):
        return obj.is_active

    @admin.action(description="Zakończ zaznaczone sesje (wyloguj)")
    def terminate(self, request, queryset):
        keys = list(queryset.filter(ended_at__isnull=True).values_list("session_key", flat=True))
        count = sessions.terminate_sessions(session_keys=keys, reason="zakończona przez administratora")
        audit.log_event(audit.Kind.SESSION_TERMINATED, request, liczba_sesji=count, przez="administratora")
        self.message_user(request, f"Zakończono sesji: {count}.")


@admin.register(IPBlock)
class IPBlockAdmin(ExtraCssMixin, admin.ModelAdmin):
    list_display = ("network", "reason", "automatic", "created_at", "expires_at", "active", "created_by")
    list_filter = ("automatic",)
    search_fields = ("network", "reason")
    fields = ("network", "reason", "expires_at")

    @admin.display(description="aktywna", boolean=True)
    def active(self, obj):
        return obj.is_active

    def get_changeform_initial_data(self, request):
        return {"expires_at": timezone.now() + timedelta(days=1), **super().get_changeform_initial_data(request)}

    def save_model(self, request, obj, form, change):
        import ipaddress

        own = valid_ip(client_ip(request))
        if own and ipaddress.ip_address(own) in ipaddress.ip_network(obj.network, strict=False):
            self.message_user(request, "Ta blokada objęłaby Twój własny adres – nie zapisano jej.", messages.ERROR)
            return
        obj.created_by = obj.created_by or request.user
        super().save_model(request, obj, form, change)
        audit.log_event(audit.Kind.IP_BLOCKED, request, ip_adres=obj.network, powod=obj.reason,
                        wygasa=str(obj.expires_at or "nigdy"))

    def delete_model(self, request, obj):
        audit.log_event(audit.Kind.IP_UNBLOCKED, request, ip_adres=obj.network)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            audit.log_event(audit.Kind.IP_UNBLOCKED, request, ip_adres=obj.network)
        super().delete_queryset(request, queryset)


@admin.register(LogEntry)
class LogEntryAdmin(ReadOnlyAdmin):
    """Historia zmian wprowadzonych w panelu admina (zapisuje ją samo Django)."""
    list_display = ("action_time", "user", "content_type", "object_repr", "action_flag", "change_message")
    list_filter = ("action_flag", "content_type")
    search_fields = ("object_repr", "user__username")
    date_hierarchy = "action_time"

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.unregister(User)


@admin.register(User)
class SecureUserAdmin(ExtraCssMixin, UserAdmin):
    """Użytkownicy: stan konta, ostatnie logowanie, aktywne sesje, blokowanie i ostatnia aktywność."""
    list_display = ("username", "email", "status", "is_staff", "two_factor", "last_login", "date_joined", "sessions_count")
    list_filter = ("is_active", "is_staff", "is_superuser")
    actions = ["block", "unblock", "logout_everywhere", "reset_two_factor"]
    readonly_fields = ("recent_activity", "last_login", "date_joined")

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None:
            return fieldsets
        return [*fieldsets, ("Ostatnia aktywność (dziennik zdarzeń)", {"fields": ("recent_activity",)})]

    @admin.display(description="stan konta")
    def status(self, obj):
        if obj.is_active:
            return format_html('<span class="sev-info">aktywne</span>')
        if hasattr(obj, "email_confirmation"):
            return "niepotwierdzone"
        return format_html('<span class="sev-crit">zablokowane</span>')

    @admin.display(description="aktywne sesje")
    def sessions_count(self, obj):
        return UserSession.objects.filter(user=obj, ended_at__isnull=True, expires_at__gt=timezone.now()).count()

    @admin.display(description="ostatnie zdarzenia")
    def recent_activity(self, obj):
        events = SecurityEvent.objects.filter(user=obj)[:20]
        if not events:
            return "brak wpisów"
        rows = format_html_join("", "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>", (
            (f"{e.created_at:%Y-%m-%d %H:%M:%S}", e.get_kind_display(), e.ip or "—", e.path[:60]) for e in events))
        link = reverse("admin:fruits_securityevent_changelist") + f"?q={obj.username}"
        return format_html('<table class="owoc-activity"><tr><th>czas</th><th>zdarzenie</th><th>IP</th><th>adres</th></tr>{}</table>'
                           '<p><a href="{}">Pełny dziennik tego użytkownika</a></p>', rows, link)

    @admin.action(description="Zablokuj zaznaczone konta (i wyloguj)")
    def block(self, request, queryset):
        _block_users(self, request, queryset)

    @admin.action(description="Odblokuj zaznaczone konta")
    def unblock(self, request, queryset):
        done = 0
        for user in queryset.filter(is_active=False, email_confirmation__isnull=True):
            user.is_active = True
            user.save(update_fields=["is_active"])
            audit.log_event(audit.Kind.USER_UNBLOCKED, request, user=user, przez=request.user.username)
            done += 1
        self.message_user(request, f"Odblokowano kont: {done}.")

    @admin.display(description="2FA", boolean=True)
    def two_factor(self, obj):
        return TwoFactorDevice.objects.filter(user=obj, confirmed=True).exists()

    @admin.action(description="Resetuj 2FA (zgubiony telefon) i wyloguj")
    def reset_two_factor(self, request, queryset):
        if not request.user.is_superuser:
            self.message_user(request, "Reset 2FA może wykonać tylko superużytkownik.", level="error")
            return
        done = 0
        for user in queryset:
            if TwoFactorDevice.objects.filter(user=user).delete()[0]:
                ended = sessions.terminate_sessions(user=user, reason="reset 2FA", exclude=request.session.session_key)
                audit.log_event(audit.Kind.TWO_FA_RESET, request, user=user, przez=request.user.username,
                                zakonczone_sesje=ended)
                done += 1
        self.message_user(request, f"Zresetowano 2FA kont: {done}. Przy następnym logowaniu skonfigurują je od nowa.")

    @admin.action(description="Wyloguj ze wszystkich urządzeń")
    def logout_everywhere(self, request, queryset):
        total = 0
        for user in queryset:
            count = sessions.terminate_sessions(user=user, reason="zakończona przez administratora",
                                                exclude=request.session.session_key)
            total += count
            audit.log_event(audit.Kind.SESSION_TERMINATED, request, user=user, liczba_sesji=count, przez=request.user.username)
        self.message_user(request, f"Zakończono sesji: {total}.")

    def save_model(self, request, obj, form, change):
        was_active = User.objects.filter(pk=obj.pk).values_list("is_active", flat=True).first() if change else None
        super().save_model(request, obj, form, change)
        if change and was_active and not obj.is_active:
            ended = sessions.terminate_sessions(user=obj, reason="konto zablokowane")
            audit.log_event(audit.Kind.USER_BLOCKED, request, user=obj, przez=request.user.username,
                            powod="odznaczone „aktywny” w formularzu", zakonczone_sesje=ended)
        elif change and was_active is False and obj.is_active:
            audit.log_event(audit.Kind.USER_UNBLOCKED, request, user=obj, przez=request.user.username)
