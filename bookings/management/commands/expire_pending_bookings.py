from django.core.management.base import BaseCommand

from bookings.expiration_services import expire_overdue_pending_bookings


class Command(BaseCommand):
    help = (
        "Expire PENDING bookings whose scheduled Asia/Dhaka meeting date has passed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=200,
            help="Maximum overdue bookings locked per transaction batch (default: 200).",
        )

    def handle(self, *args, **options):
        batch_size = max(1, options["batch_size"])
        expired_count = expire_overdue_pending_bookings(batch_size=batch_size)
        self.stdout.write(
            self.style.SUCCESS(f"Expired {expired_count} overdue pending booking(s).")
        )
