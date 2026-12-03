from datetime import timedelta
from datetime import timezone as dt_timezone

from accounts.models import User
from bookings.models import Booking, MeetingExtensionRequest, Notification

DHAKA_TZ = dt_timezone(timedelta(hours=6))


def _fmt_dhaka(dt) -> str:
    return dt.astimezone(DHAKA_TZ).strftime("%d %b %Y %I:%M %p")


def _create_admin_notifications(
    *,
    booking: Booking,
    notification_type: str,
    title: str,
    message: str,
) -> list[Notification]:
    admin_ids = list(
        User.objects.filter(
            role=User.Role.ADMIN,
            is_active=True,
        ).values_list("id", flat=True),
    )

    if not admin_ids:
        return []

    records = [
        Notification(
            recipient_id=admin_id,
            booking=booking,
            notification_type=notification_type,
            title=title,
            message=message,
        )
        for admin_id in admin_ids
    ]

    return Notification.objects.bulk_create(records)


def _create_user_notification(
    *,
    recipient_id: int | None,
    booking: Booking,
    notification_type: str,
    title: str,
    message: str,
) -> Notification | None:
    if recipient_id is None:
        return None

    return Notification.objects.create(
        recipient_id=recipient_id,
        booking=booking,
        notification_type=notification_type,
        title=title,
        message=message,
    )


def notify_booking_submitted(booking: Booking) -> list[Notification]:
    return _create_admin_notifications(
        booking=booking,
        notification_type=Notification.Type.BOOKING_SUBMITTED,
        title="New booking request",
        message=(
            f"Request #{booking.id} from {booking.team.name} "
            f'for "{booking.purpose}" is pending approval.'
        ),
    )


def notify_booking_approved(booking: Booking) -> Notification | None:
    note_suffix = (
        f" Note: {booking.decision_note}"
        if booking.decision_note
        else ""
    )
    return _create_user_notification(
        recipient_id=booking.requester_id,
        booking=booking,
        notification_type=Notification.Type.BOOKING_APPROVED,
        title="Booking request confirmed",
        message=(
            f'Your request #{booking.id} ("{booking.purpose}") '
            f"has been confirmed.{note_suffix}"
        ),
    )


def notify_booking_rejected(booking: Booking) -> Notification | None:
    note_suffix = (
        f" Reason: {booking.decision_note}"
        if booking.decision_note
        else ""
    )
    return _create_user_notification(
        recipient_id=booking.requester_id,
        booking=booking,
        notification_type=Notification.Type.BOOKING_REJECTED,
        title="Booking request rejected",
        message=(
            f'Your request #{booking.id} ("{booking.purpose}") '
            f"was rejected.{note_suffix}"
        ),
    )


def notify_member_cancelled(booking: Booking) -> list[Notification]:
    return _create_admin_notifications(
        booking=booking,
        notification_type=Notification.Type.BOOKING_CANCELLED,
        title="Pending request cancelled",
        message=(
            f"Request #{booking.id} from {booking.team.name} "
            f'("{booking.purpose}") was cancelled by the requester.'
        ),
    )


def notify_admin_cancelled(
    booking: Booking,
    reason: str,
) -> Notification | None:
    return _create_user_notification(
        recipient_id=booking.requester_id,
        booking=booking,
        notification_type=Notification.Type.BOOKING_CANCELLED,
        title="Confirmed booking cancelled",
        message=(
            f'Your confirmed booking #{booking.id} ("{booking.purpose}") '
            f"was cancelled by an administrator. Reason: {reason}"
        ),
    )


def notify_booking_reassigned(
    *,
    cancelled_booking: Booking,
    approved_booking: Booking,
    reason: str,
    decision_note: str,
) -> None:
    _create_user_notification(
        recipient_id=cancelled_booking.requester_id,
        booking=cancelled_booking,
        notification_type=Notification.Type.BOOKING_REASSIGNED,
        title="Confirmed booking cancelled (reassigned)",
        message=(
            f"Your confirmed booking #{cancelled_booking.id} "
            f'("{cancelled_booking.purpose}") was cancelled due to '
            f"slot reassignment. Reason: {reason}"
        ),
    )

    note_suffix = (
        f" Note: {decision_note}"
        if decision_note
        else ""
    )
    _create_user_notification(
        recipient_id=approved_booking.requester_id,
        booking=approved_booking,
        notification_type=Notification.Type.BOOKING_REASSIGNED,
        title="Booking request confirmed (reassigned)",
        message=(
            f"Your pending request #{approved_booking.id} "
            f'("{approved_booking.purpose}") has been confirmed '
            f"via slot reassignment.{note_suffix}"
        ),
    )


def notify_extension_requested(
    ext: MeetingExtensionRequest,
) -> list[Notification]:
    return _create_admin_notifications(
        booking=ext.booking,
        notification_type=Notification.Type.EXTENSION_REQUESTED,
        title="Meeting extension requires approval",
        message=(
            f"Booking #{ext.booking_id} ({ext.booking.team.name}) requested "
            f"+{ext.requested_minutes} min extension "
            f"(proposed end {_fmt_dhaka(ext.proposed_end_time)})."
        ),
    )


def notify_extension_approved(
    ext: MeetingExtensionRequest,
    *,
    auto: bool,
) -> Notification | None:
    mode_text = "automatically" if auto else "by an administrator"
    note_suffix = (
        f" Note: {ext.decision_note}"
        if ext.decision_note
        else ""
    )
    return _create_user_notification(
        recipient_id=ext.requester_id,
        booking=ext.booking,
        notification_type=Notification.Type.EXTENSION_APPROVED,
        title="Meeting extension approved",
        message=(
            f'Your +{ext.requested_minutes} min extension for booking #{ext.booking_id} '
            f'("{ext.booking.purpose}") was approved {mode_text}. '
            f"New end time: {_fmt_dhaka(ext.proposed_end_time)}.{note_suffix}"
        ),
    )


def notify_extension_rejected(
    ext: MeetingExtensionRequest,
) -> Notification | None:
    note_suffix = (
        f" Reason: {ext.decision_note}"
        if ext.decision_note
        else ""
    )
    return _create_user_notification(
        recipient_id=ext.requester_id,
        booking=ext.booking,
        notification_type=Notification.Type.EXTENSION_REJECTED,
        title="Meeting extension rejected",
        message=(
            f'Your +{ext.requested_minutes} min extension for booking #{ext.booking_id} '
            f'("{ext.booking.purpose}") was rejected.{note_suffix}'
        ),
    )


def notify_extension_withdrawn(
    ext: MeetingExtensionRequest,
) -> list[Notification]:
    return _create_admin_notifications(
        booking=ext.booking,
        notification_type=Notification.Type.EXTENSION_WITHDRAWN,
        title="Extension request withdrawn",
        message=(
            f"Pending +{ext.requested_minutes} min extension for booking #{ext.booking_id} "
            f"({ext.booking.team.name}) was withdrawn by the requester."
        ),
    )


def notify_meeting_rescheduled(
    *,
    booking: Booking,
    old_start,
    old_end,
    new_start,
    new_end,
    reason: str,
) -> list[Notification]:
    recipient_ids = list(
        User.objects.filter(
            team_id=booking.team_id,
            is_active=True,
        ).values_list("id", flat=True),
    )
    if booking.requester_id and booking.requester_id not in recipient_ids:
        if User.objects.filter(id=booking.requester_id, is_active=True).exists():
            recipient_ids.append(booking.requester_id)

    unique_ids = sorted(set(recipient_ids))
    if not unique_ids:
        return []

    reason_text = reason.strip() or "Adjusted to accommodate an approved meeting extension."
    message = (
        f'Confirmed booking #{booking.id} ("{booking.purpose}") was rescheduled '
        f"from {_fmt_dhaka(old_start)}–{_fmt_dhaka(old_end)} "
        f"to {_fmt_dhaka(new_start)}–{_fmt_dhaka(new_end)}. "
        f"Reason: {reason_text}"
    )

    records = [
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.MEETING_RESCHEDULED,
            title="Confirmed meeting rescheduled",
            message=message,
        )
        for uid in unique_ids
    ]
    return Notification.objects.bulk_create(records)


def notify_booking_expired(booking: Booking) -> Notification | None:
    local_date = booking.start_time.astimezone(DHAKA_TZ).strftime("%d %B %Y")
    return _create_user_notification(
        recipient_id=booking.requester_id,
        booking=booking,
        notification_type=Notification.Type.BOOKING_EXPIRED,
        title="Booking request expired",
        message=(
            f'Your meeting request "{booking.purpose}" scheduled for {local_date} '
            "expired because it was not approved before the end of the scheduled meeting date."
        ),
    )


def notify_pending_booking_rescheduled(
    *,
    booking: Booking,
    old_start,
    old_end,
    reason: str,
) -> list[Notification]:
    recipient_ids = list(
        User.objects.filter(
            team_id=booking.team_id,
            is_active=True,
        ).values_list("id", flat=True),
    )
    if booking.requester_id and booking.requester_id not in recipient_ids:
        if User.objects.filter(id=booking.requester_id, is_active=True).exists():
            recipient_ids.append(booking.requester_id)

    unique_ids = sorted(set(recipient_ids))
    if not unique_ids:
        return []

    message = (
        f'Your pending meeting request #{booking.id} ("{booking.purpose}") '
        f"was rescheduled from {_fmt_dhaka(old_start)}–{_fmt_dhaka(old_end)} "
        f"to {_fmt_dhaka(booking.start_time)}–{_fmt_dhaka(booking.end_time)} and approved. "
        f"Reason: {reason}"
    )
    records = [
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.BOOKING_RESCHEDULED,
            title="Booking rescheduled and confirmed",
            message=message,
        )
        for uid in unique_ids
    ]
    return Notification.objects.bulk_create(records)
