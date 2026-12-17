from django.urls import path

from accounts.views import (
    AdminCheckView,
    ChangePasswordView,
    LoginView,
    MeView,
    PublicRegistrationTeamsView,
    PublicRegistrationView,
)
from bookings.email_views import UserEmailPreferenceView

urlpatterns = [
    path("login/", LoginView.as_view(), name="auth-login"),
    path(
        "registration-teams/",
        PublicRegistrationTeamsView.as_view(),
        name="auth-registration-teams",
    ),
    path(
        "registration-teams",
        PublicRegistrationTeamsView.as_view(),
        name="auth-registration-teams-no-slash",
    ),
    path("register/", PublicRegistrationView.as_view(), name="auth-register"),
    path("register", PublicRegistrationView.as_view(), name="auth-register-no-slash"),
    path("me/", MeView.as_view(), name="auth-me"),
    path(
        "change-password/",
        ChangePasswordView.as_view(),
        name="auth-change-password",
    ),
    path(
        "change-password",
        ChangePasswordView.as_view(),
        name="auth-change-password-no-slash",
    ),
    path("admin-only/", AdminCheckView.as_view(), name="auth-admin-only"),
    path("email-preferences/", UserEmailPreferenceView.as_view(), name="auth-email-preferences"),
    path(
        "email-preferences",
        UserEmailPreferenceView.as_view(),
        name="auth-email-preferences-no-slash",
    ),
]
