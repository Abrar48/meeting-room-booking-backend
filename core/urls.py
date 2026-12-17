"""
URL configuration for core project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import include, path

from bookings.lifecycle_views import PublicRoomAvailabilityView
from core.views import health_check

urlpatterns = [
    path("api/admin/", include("bookings.admin_urls")),
    path("admin/", include("bookings.admin_urls")),
    path('admin/', admin.site.urls),
    path("api/health/", health_check, name="health-check"),
    path(
        "api/public/room-availability/",
        PublicRoomAvailabilityView.as_view(),
        name="public-room-availability",
    ),
    path(
        "api/public/room-availability",
        PublicRoomAvailabilityView.as_view(),
        name="public-room-availability-no-slash",
    ),
    path("api/auth/", include("accounts.urls")),
    path("auth/", include("accounts.urls")),
    path("api/bookings/", include("bookings.urls")),
    path("bookings/", include("bookings.urls")),
    path("api/notifications/", include("bookings.notification_urls")),
    path("notifications/", include("bookings.notification_urls")),
]
