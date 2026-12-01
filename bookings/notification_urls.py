from django.urls import path

from bookings.notification_views import (
    NotificationListView,
    NotificationMarkAllReadView,
    NotificationMarkReadView,
)

urlpatterns = [
    path("", NotificationListView.as_view(), name="notification-list"),
    path(
        "read-all/",
        NotificationMarkAllReadView.as_view(),
        name="notification-mark-all-read",
    ),
    path(
        "read-all",
        NotificationMarkAllReadView.as_view(),
        name="notification-mark-all-read-no-slash",
    ),
    path(
        "<int:notification_id>/read/",
        NotificationMarkReadView.as_view(),
        name="notification-mark-read",
    ),
    path(
        "<int:notification_id>/read",
        NotificationMarkReadView.as_view(),
        name="notification-mark-read-no-slash",
    ),
]
