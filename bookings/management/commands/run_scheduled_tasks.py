from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from accounts.rate_limit import cleanup_expired_rate_limits
from bookings.email_services import enqueue_due_reminders, process_email_outbox
from bookings.expiration_services import expire_overdue_pending_bookings

SCHEDULER_LOCK_ID = 910114401


class Command(BaseCommand):
    help = (
        "Run expiration, rate-limit cleanup, meeting reminders, and email outbox "
        "processing under a PostgreSQL advisory lock."
    )

    def handle(self, *args, **options):
        acquired = True
        is_pg = connection.vendor == "postgresql"
        if is_pg:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [SCHEDULER_LOCK_ID])
                acquired = bool(cursor.fetchone()[0])

        if not acquired:
            self.stdout.write("Another scheduled run holds the advisory lock; exiting cleanly.")
            return

        failures = []
        try:
            try:
                expired = expire_overdue_pending_bookings(batch_size=200)
                self.stdout.write(f"expire_pending_bookings: expired={expired}")
            except Exception as exc:
                failures.append(f"expire_pending_bookings: {exc}")

            try:
                max_window = max(
                    settings.AUTH_LOGIN_ACCOUNT_WINDOW_SECONDS,
                    settings.AUTH_LOGIN_IP_WINDOW_SECONDS,
                    settings.AUTH_PASSWORD_CHANGE_WINDOW_SECONDS,
                )
                deleted = cleanup_expired_rate_limits(max_window_seconds=max_window)
                self.stdout.write(f"cleanup_rate_limits: deleted={deleted}")
            except Exception as exc:
                failures.append(f"cleanup_rate_limits: {exc}")

            try:
                queued = enqueue_due_reminders(batch_size=200)
                self.stdout.write(f"process_meeting_reminders: queued={queued}")
            except Exception as exc:
                failures.append(f"process_meeting_reminders: {exc}")

            try:
                stats = process_email_outbox(batch_size=50)
                self.stdout.write(f"process_email_outbox: {stats}")
            except Exception as exc:
                failures.append(f"process_email_outbox: {exc}")
        finally:
            if is_pg:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", [SCHEDULER_LOCK_ID])

        if failures:
            raise CommandError("One or more scheduled tasks failed: " + " | ".join(failures))
