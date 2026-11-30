"""Authentication. Identifier-first: /realm decides, then /login or the IdP."""

from django.urls import path

from accounts import views

urlpatterns = [
    path("realm", views.RealmView.as_view(), name="auth-realm"),
    path("login", views.LoginView.as_view(), name="auth-login"),
    path("logout", views.LogoutView.as_view(), name="auth-logout"),
    path("signup", views.SignupView.as_view(), name="auth-signup"),
    path("verify-email", views.VerifyEmailView.as_view(), name="auth-verify-email"),
    path("mfa/verify", views.MfaVerifyView.as_view(), name="auth-mfa-verify"),
    path("mfa", views.MfaStatusView.as_view(), name="auth-mfa-status"),
    path("mfa/totp/activate", views.TotpActivateView.as_view(), name="auth-mfa-totp-activate"),
    path(
        "mfa/totp/deactivate", views.TotpDeactivateView.as_view(), name="auth-mfa-totp-deactivate"
    ),
    path("password/change", views.ChangePasswordView.as_view(), name="auth-password-change"),
    path("sessions", views.SessionListView.as_view(), name="auth-sessions"),
    path(
        "sessions/<int:session_id>", views.SessionDetailView.as_view(), name="auth-session-detail"
    ),
]
