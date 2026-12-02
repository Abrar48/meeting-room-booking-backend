from django.conf import settings
from django.core.management.base import BaseCommand

from accounts.rate_limit import cleanup_expired_rate_limits


class Command(BaseCommand):
    help = "Remove expired auth_rate_limits rows without touching active locks."

    def handle(self, *args, **options):
        max_window = max(
            settings.AUTH_LOGIN_ACCOUNT_WINDOW_SECONDS,
            settings.AUTH_LOGIN_IP_WINDOW_SECONDS,
            settings.AUTH_PASSWORD_CHANGE_WINDOW_SECONDS,
        )
        deleted = cleanup_expired_rate_limits(max_window_seconds=max_window)
        self.stdout.write(
            self.style.SUCCESS(
                f"Cleaned up {deleted} expired rate-limit record(s).",
            ),
        )
