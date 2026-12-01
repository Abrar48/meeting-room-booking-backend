from accounts.models import User
from bookings.models import Booking, Notification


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
