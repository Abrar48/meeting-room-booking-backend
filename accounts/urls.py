from django.urls import path

from accounts.views import (
    AdminCheckView,
    ChangePasswordView,
    LoginView,
    MeView,
)
from bookings.email_views import UserEmailPreferenceView

urlpatterns = [
    path("login/", LoginView.as_view(), name="auth-login"),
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
