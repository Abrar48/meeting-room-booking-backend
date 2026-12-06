from django.core.management.base import BaseCommand

from bookings.email_services import process_email_outbox


class Command(BaseCommand):
    help = "Process pending EmailOutboxJob records using PostgreSQL SKIP LOCKED."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=50)

    def handle(self, *args, **options):
        stats = process_email_outbox(batch_size=options["batch_size"])
        self.stdout.write(
            self.style.SUCCESS(
                f"Outbox processed: claimed={stats['claimed']}, sent={stats['sent']}, "
                f"obsolete={stats['obsolete']}, retried={stats['retried']}, "
                f"failed={stats['failed']}"
            )
        )
