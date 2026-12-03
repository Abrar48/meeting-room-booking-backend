from django.db import migrations
from django.db.models import F


def backfill_original_times(apps, schema_editor):
    Booking = apps.get_model("bookings", "Booking")
    Booking.objects.filter(original_start_time__isnull=True).update(
        original_start_time=F("start_time"),
        original_end_time=F("end_time"),
    )


class Migration(migrations.Migration):
    dependencies = [
        (
            "bookings",
            "0003_booking_actual_finish_time_booking_actual_start_time_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(
            backfill_original_times,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
