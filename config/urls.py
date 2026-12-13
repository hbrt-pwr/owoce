from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth.views import LoginView
from django.urls import include, path

from fruits import security_views
from fruits.forms import LoginForm

admin.site.site_header = "Owocownik – panel administratora"
admin.site.site_title = "Owocownik – admin"

urlpatterns = [
    # panel bezpieczeństwa (tylko admini) – przed resztą panelu, żeby admin nie potraktował adresu jak modelu
    path("admin/bezpieczenstwo/", security_views.dashboard, name="security_dashboard"),
    path("admin/bezpieczenstwo/zadanie/", security_views.request_inspector, name="request_inspector"),
    path("admin/", admin.site.urls),
    # logowanie z komunikatem „konto niepotwierdzone / zablokowane” – przed resztą widoków konta z Django
    path("konto/login/", LoginView.as_view(authentication_form=LoginForm), name="login"),
    # widoki konta z zapisem w dzienniku zdarzeń (fruits/security_views.py)
    path("konto/bezpieczenstwo/", security_views.account_security, name="account_security"),
    # logowanie dwuetapowe (fruits/twofactor.py)
    path("konto/2fa/", security_views.two_factor_verify, name="two_factor_verify"),
    path("konto/2fa/wlacz/", security_views.two_factor_setup, name="two_factor_setup"),
    path("konto/2fa/zarzadzaj/", security_views.two_factor_manage, name="two_factor_manage"),
    path("konto/password_reset/", security_views.AuditedPasswordResetView.as_view(), name="password_reset"),
    path("konto/reset/<uidb64>/<token>/", security_views.AuditedPasswordResetConfirmView.as_view(), name="password_reset_confirm"),
    path("konto/password_change/", security_views.AuditedPasswordChangeView.as_view(), name="password_change"),
    path("konto/", include("django.contrib.auth.urls")),
    path("bezpieczenstwo/csp-raport/", security_views.csp_report, name="csp_report"),
    path(".well-known/security.txt", security_views.security_txt, name="security_txt"),
    path("", include("fruits.urls")),
]

# Lokalnie Django samo serwuje wgrane zdjęcia (działa tylko przy DEBUG=True).
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
