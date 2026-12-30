from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils import timezone
from rest_framework import status

from accounts.models import User
from bookings.locks import acquire_booking_schedule_lock
from bookings.models import Booking, BookingAuditLog
from bookings.notifications import (
    notify_booking_expired,
    notify_pending_booking_rescheduled,
)
from bookings.services import ensure_aware_utc, has_overlapping_booking

DHAKA_TZ = dt_timezone(timedelta(hours=6))


class BookingRuleError(Exception):
    def __init__(self, detail: str, *, status_code: int = status.HTTP_400_BAD_REQUEST):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def get_booking_local_date(booking: Booking):
    """
    Evaluate the scheduled meeting date in Asia/Dhaka from the booking's
    scheduled start_time. Cross-midnight bookings (if any exist) belong to
    their start_time local calendar date in Asia/Dhaka.
    """
    return ensure_aware_utc(booking.start_time).astimezone(DHAKA_TZ).date()


def is_pending_booking_expired(booking: Booking, *, now=None) -> bool:
    if booking.status != Booking.Status.PENDING:
        return False
    current_time = ensure_aware_utc(now or timezone.now())
    today_dhaka = current_time.astimezone(DHAKA_TZ).date()
    return get_booking_local_date(booking) < today_dhaka


def expire_pending_booking(booking: Booking, *, now=None) -> bool:
    """
    Transition a single locked PENDING booking to EXPIRED if its scheduled
    Asia/Dhaka date is strictly earlier than today's Asia/Dhaka date.
    Caller must hold @transaction.atomic and row lock.
    """
    current_time = ensure_aware_utc(now or timezone.now())
    if not is_pending_booking_expired(booking, now=current_time):
        return False

    local_date_str = get_booking_local_date(booking).strftime("%d %B %Y")
    system_reason = (
        f"Expired automatically at midnight Asia/Dhaka after scheduled meeting "
        f"date ({local_date_str}) ended without approval."
    )

    booking.status = Booking.Status.EXPIRED
    booking.expired_at = current_time
    if not booking.decision_note:
        booking.decision_note = system_reason
    booking.save(update_fields=["status", "expired_at", "decision_note", "updated_at"])

    BookingAuditLog.objects.create(
        booking=booking,
        actor=None,
        action=BookingAuditLog.Action.EXPIRED,
        previous_status=Booking.Status.PENDING,
        new_status=Booking.Status.EXPIRED,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or booking.end_time,
        reason=system_reason,
    )
    notify_booking_expired(booking)
    return True


def expire_overdue_pending_bookings(*, now=None, batch_size: int = 200) -> int:
    """
    Safely expire all PENDING bookings whose scheduled Asia/Dhaka local date
    is earlier than today's Asia/Dhaka local date. Safe for repeated and
    concurrent execution.
    """
    current_time = ensure_aware_utc(now or timezone.now())
    today_dhaka = current_time.astimezone(DHAKA_TZ).date()
    cutoff_utc = datetime.combine(
        today_dhaka,
        time.min,
        tzinfo=DHAKA_TZ,
    ).astimezone(dt_timezone.utc)

    if not Booking.objects.filter(
        status=Booking.Status.PENDING,
        start_time__lt=cutoff_utc,
    ).exists():
        return 0

    expired_count = 0
    while True:
        with transaction.atomic():
            acquire_booking_schedule_lock()
            overdue = list(
                Booking.objects.select_for_update(of=("self",))
                .select_related("team", "requester")
                .filter(
                    status=Booking.Status.PENDING,
                    start_time__lt=cutoff_utc,
                )
                .order_by("id")[:batch_size]
            )
            if not overdue:
                break
            for booking in overdue:
                if expire_pending_booking(booking, now=current_time):
                    expired_count += 1
            if len(overdue) < batch_size:
                break

    return expired_count


def reschedule_and_approve_pending_booking(
    *,
    booking_id: int,
    admin_user: User,
    new_start_time: datetime,
    new_end_time: datetime,
    reason: str,
    decision_note: str = "",
    now=None,
) -> Booking:
    """
    Reschedule a same-day PENDING booking to a future available slot on its
    scheduled Asia/Dhaka date and approve it atomically.
    """
    current_time = ensure_aware_utc(now or timezone.now())
    # Reconcile any overdue bookings first so expired records persist cleanly
    # even if this call raises 409 below.
    expire_overdue_pending_bookings(now=current_time)

    new_start_utc = ensure_aware_utc(new_start_time)
    new_end_utc = ensure_aware_utc(new_end_time)
    clean_reason = reason.strip()
    clean_note = decision_note.strip()

    if not clean_reason:
        raise BookingRuleError(
            "A rescheduling reason is required.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if new_end_utc <= new_start_utc:
        raise BookingRuleError(
            "New end time must be strictly after new start time.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if new_start_utc <= current_time:
        raise BookingRuleError(
            "New start time must be in the future.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        acquire_booking_schedule_lock()
        booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("team", "requester")
            .filter(id=booking_id)
            .first()
        )
        if booking is None:
            raise BookingRuleError(
                "Booking request not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        if booking.status == Booking.Status.EXPIRED:
            raise BookingRuleError(
                "This booking request has expired and can no longer be rescheduled.",
                status_code=status.HTTP_409_CONFLICT,
            )

        if booking.status != Booking.Status.PENDING:
            raise BookingRuleError(
                f"Only PENDING booking requests can be rescheduled and approved. "
                f"Current status is {booking.status}.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        scheduled_local_date = get_booking_local_date(booking)
        new_start_local_date = new_start_utc.astimezone(DHAKA_TZ).date()
        new_end_local_date = (
            new_end_utc - timedelta(microseconds=1)
        ).astimezone(DHAKA_TZ).date()

        if (
            new_start_local_date != scheduled_local_date
            or new_end_local_date != scheduled_local_date
        ):
            raise BookingRuleError(
                "Rescheduled meeting must remain within the original scheduled "
                "calendar day (Asia/Dhaka).",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        if has_overlapping_booking(
            start_time=new_start_utc,
            end_time=new_end_utc,
            exclude_booking_id=booking.id,
            lock_rows=True,
        ):
            raise BookingRuleError(
                "The selected replacement slot overlaps with an existing confirmed booking.",
                status_code=status.HTTP_409_CONFLICT,
            )

        old_start = booking.start_time
        old_end = booking.end_time
        if booking.original_start_time is None:
            booking.original_start_time = old_start
        if booking.original_end_time is None:
            booking.original_end_time = old_end

        booking.start_time = new_start_utc
        booking.end_time = new_end_utc
        booking.status = Booking.Status.APPROVED
        booking.rescheduled_count += 1
        booking.decision_note = clean_note or clean_reason
        booking.save(
            update_fields=[
                "start_time",
                "end_time",
                "original_start_time",
                "original_end_time",
                "status",
                "rescheduled_count",
                "decision_note",
                "updated_at",
            ]
        )

        delta_minutes = int((new_start_utc - old_start).total_seconds() // 60)
        BookingAuditLog.objects.create(
            booking=booking,
            actor=admin_user,
            action=BookingAuditLog.Action.PENDING_RESCHEDULED,
            previous_status=Booking.Status.PENDING,
            new_status=Booking.Status.APPROVED,
            previous_start_time=old_start,
            previous_end_time=old_end,
            updated_start_time=new_start_utc,
            updated_end_time=new_end_utc,
            original_start_time=booking.original_start_time,
            original_end_time=booking.original_end_time,
            duration_delta_minutes=delta_minutes,
            reason=clean_reason,
        )

        notify_pending_booking_rescheduled(
            booking=booking,
            old_start=old_start,
            old_end=old_end,
            reason=clean_reason,
        )

        return booking
