from django.core.management.base import BaseCommand

from bookings.email_services import enqueue_due_reminders


class Command(BaseCommand):
    help = "Queue due upcoming meeting reminder email jobs into EmailOutboxJob."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=200)

    def handle(self, *args, **options):
        count = enqueue_due_reminders(batch_size=options["batch_size"])
        self.stdout.write(self.style.SUCCESS(f"Queued {count} reminder email job(s)."))
