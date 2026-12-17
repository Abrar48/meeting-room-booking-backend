from datetime import timedelta
from datetime import timezone as dt_timezone

from accounts.models import User
from bookings.email_services import (
    queue_awaiting_assigned_email,
    queue_booking_decision_email,
    queue_conflict_displaced_email,
    queue_direct_reschedule_email,
    queue_extension_decision_email,
    queue_registration_decision_email,
    queue_reschedule_decision_email,
    queue_reschedule_submitted_email,
)
from bookings.models import (
    Booking,
    MeetingExtensionRequest,
    MeetingRescheduleRequest,
    Notification,
)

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
    notif = _create_user_notification(
        recipient_id=booking.requester_id,
        booking=booking,
        notification_type=Notification.Type.BOOKING_APPROVED,
        title="Booking request confirmed",
        message=(
            f'Your request #{booking.id} ("{booking.purpose}") '
            f"has been confirmed.{note_suffix}"
        ),
    )
    queue_booking_decision_email(booking, "BOOKING_APPROVED", reason=booking.decision_note or "")
    return notif


def notify_booking_rejected(booking: Booking) -> Notification | None:
    note_suffix = (
        f" Reason: {booking.decision_note}"
        if booking.decision_note
        else ""
    )
    notif = _create_user_notification(
        recipient_id=booking.requester_id,
        booking=booking,
        notification_type=Notification.Type.BOOKING_REJECTED,
        title="Booking request rejected",
        message=(
            f'Your request #{booking.id} ("{booking.purpose}") '
            f"was rejected.{note_suffix}"
        ),
    )
    queue_booking_decision_email(booking, "BOOKING_REJECTED", reason=booking.decision_note or "")
    return notif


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
    notif = _create_user_notification(
        recipient_id=booking.requester_id,
        booking=booking,
        notification_type=Notification.Type.BOOKING_CANCELLED,
        title="Confirmed booking cancelled",
        message=(
            f'Your confirmed booking #{booking.id} ("{booking.purpose}") '
            f"was cancelled by an administrator. Reason: {reason}"
        ),
    )
    queue_booking_decision_email(booking, "BOOKING_CANCELLED", reason=reason)
    return notif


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
    notif = _create_user_notification(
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
    if not auto:
        queue_extension_decision_email(ext, approved=True, reason=ext.decision_note or "")
    return notif


def notify_extension_rejected(
    ext: MeetingExtensionRequest,
) -> Notification | None:
    note_suffix = (
        f" Reason: {ext.decision_note}"
        if ext.decision_note
        else ""
    )
    notif = _create_user_notification(
        recipient_id=ext.requester_id,
        booking=ext.booking,
        notification_type=Notification.Type.EXTENSION_REJECTED,
        title="Meeting extension rejected",
        message=(
            f'Your +{ext.requested_minutes} min extension for booking #{ext.booking_id} '
            f'("{ext.booking.purpose}") was rejected.{note_suffix}'
        ),
    )
    queue_extension_decision_email(ext, approved=False, reason=ext.decision_note or "")
    return notif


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
    created = Notification.objects.bulk_create(records)
    queue_conflict_displaced_email(
        booking,
        outcome="SHIFT",
        old_start=old_start,
        old_end=old_end,
        reason=reason_text,
    )
    return created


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
    created = Notification.objects.bulk_create(records)
    queue_direct_reschedule_email(booking, old_start, old_end, reason=reason)
    return created


def _team_recipient_ids(booking: Booking) -> list[int]:
    recipient_ids = list(
        User.objects.filter(
            team_id=booking.team_id,
            is_active=True,
        ).values_list("id", flat=True),
    )
    if booking.requester_id and booking.requester_id not in recipient_ids:
        if User.objects.filter(id=booking.requester_id, is_active=True).exists():
            recipient_ids.append(booking.requester_id)
    return sorted(set(recipient_ids))


def notify_reschedule_requested(res_req: MeetingRescheduleRequest) -> list[Notification]:
    booking = res_req.booking
    priority_tag = " [Priority Consideration Requested]" if res_req.priority_requested else ""
    notifs = _create_admin_notifications(
        booking=booking,
        notification_type=Notification.Type.RESCHEDULE_REQUESTED,
        title=f"Reschedule requested{priority_tag}",
        message=(
            f'{booking.team.name} (@{res_req.requester.username}) requested to reschedule '
            f'booking #{booking.id} ("{booking.purpose}") from '
            f"{_fmt_dhaka(res_req.original_start_time)}–{_fmt_dhaka(res_req.original_end_time)} "
            f"to {_fmt_dhaka(res_req.requested_start_time)}–"
            f"{_fmt_dhaka(res_req.requested_end_time)}. "
            f"Reason: {res_req.reason}"
        ),
    )
    queue_reschedule_submitted_email(res_req)
    return notifs


def notify_reschedule_modified(res_req: MeetingRescheduleRequest) -> list[Notification]:
    booking = res_req.booking
    return _create_admin_notifications(
        booking=booking,
        notification_type=Notification.Type.RESCHEDULE_MODIFIED,
        title="Reschedule request modified",
        message=(
            f'{booking.team.name} (@{res_req.requester.username}) updated reschedule request '
            f'#{res_req.id} (v{res_req.version}) for booking #{booking.id} ("{booking.purpose}") '
            f"to {_fmt_dhaka(res_req.requested_start_time)}–"
            f"{_fmt_dhaka(res_req.requested_end_time)}. "
            f"Reason: {res_req.reason}"
        ),
    )


def notify_reschedule_withdrawn(res_req: MeetingRescheduleRequest) -> list[Notification]:
    booking = res_req.booking
    return _create_admin_notifications(
        booking=booking,
        notification_type=Notification.Type.RESCHEDULE_WITHDRAWN,
        title="Reschedule request withdrawn",
        message=(
            f'{booking.team.name} (@{res_req.requester.username}) withdrew reschedule request '
            f'#{res_req.id} for booking #{booking.id} ("{booking.purpose}").'
        ),
    )


def notify_reschedule_approved(
    res_req: MeetingRescheduleRequest,
    *,
    old_start,
    old_end,
) -> list[Notification]:
    booking = res_req.booking
    uids = _team_recipient_ids(booking)
    if not uids:
        return []
    reason_text = res_req.decision_note.strip() or res_req.reason
    message = (
        f'Your reschedule request for booking #{booking.id} ("{booking.purpose}") was approved. '
        f"Previous: {_fmt_dhaka(old_start)}–{_fmt_dhaka(old_end)}. "
        f"New confirmed schedule: {_fmt_dhaka(booking.start_time)}–{_fmt_dhaka(booking.end_time)}. "
        f"Note: {reason_text}"
    )
    created = Notification.objects.bulk_create([
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.RESCHEDULE_APPROVED,
            title="Reschedule request approved",
            message=message,
        )
        for uid in uids
    ])
    queue_reschedule_decision_email(res_req, approved=True, reason=reason_text)
    return created


def notify_reschedule_rejected(res_req: MeetingRescheduleRequest) -> list[Notification]:
    booking = res_req.booking
    uids = _team_recipient_ids(booking)
    if not uids:
        return []
    message = (
        f'Your reschedule request for booking #{booking.id} ("{booking.purpose}") was rejected. '
        f"Original schedule ({_fmt_dhaka(booking.start_time)}–{_fmt_dhaka(booking.end_time)}) "
        f"remains confirmed. Reason: {res_req.decision_note}"
    )
    created = Notification.objects.bulk_create([
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.RESCHEDULE_REJECTED,
            title="Reschedule request rejected",
            message=message,
        )
        for uid in uids
    ])
    queue_reschedule_decision_email(res_req, approved=False, reason=res_req.decision_note)
    return created


def notify_reschedule_closed(
    res_req: MeetingRescheduleRequest,
    *,
    expired: bool,
    reason: str,
) -> Notification | None:
    booking = res_req.booking
    ntype = (
        Notification.Type.RESCHEDULE_EXPIRED
        if expired
        else Notification.Type.RESCHEDULE_SUPERSEDED
    )
    title = (
        "Reschedule request expired"
        if expired
        else "Reschedule request superseded"
    )
    return _create_user_notification(
        recipient_id=res_req.requester_id,
        booking=booking,
        notification_type=ntype,
        title=title,
        message=(
            f'Reschedule request #{res_req.id} for booking #{booking.id} ("{booking.purpose}") '
            f"was closed. {reason}"
        ),
    )


def notify_direct_rescheduled(
    *,
    booking: Booking,
    old_start,
    old_end,
    reason: str,
) -> list[Notification]:
    uids = _team_recipient_ids(booking)
    if not uids:
        return []
    message = (
        f'Admin rescheduled your confirmed booking #{booking.id} ("{booking.purpose}") '
        f"from {_fmt_dhaka(old_start)}–{_fmt_dhaka(old_end)} "
        f"to {_fmt_dhaka(booking.start_time)}–{_fmt_dhaka(booking.end_time)}. "
        f"Reason: {reason}"
    )
    created = Notification.objects.bulk_create([
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.BOOKING_DIRECT_RESCHEDULED,
            title="Confirmed meeting rescheduled by Admin",
            message=message,
        )
        for uid in uids
    ])
    queue_direct_reschedule_email(booking, old_start, old_end, reason=reason)
    return created


def notify_conflict_cancelled(
    *,
    booking: Booking,
    old_start,
    old_end,
    reason: str,
) -> list[Notification]:
    uids = _team_recipient_ids(booking)
    if not uids:
        return []
    message = (
        f'Confirmed booking #{booking.id} ("{booking.purpose}") scheduled for '
        f"{_fmt_dhaka(old_start)}–{_fmt_dhaka(old_end)} was cancelled due to a priority "
        f"scheduling conflict. Reason: {reason}"
    )
    created = Notification.objects.bulk_create([
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.BOOKING_CANCELLED,
            title="Confirmed meeting cancelled (priority conflict)",
            message=message,
        )
        for uid in uids
    ])
    queue_conflict_displaced_email(
        booking, outcome="CANCEL", old_start=old_start, old_end=old_end, reason=reason
    )
    return created


def notify_conflict_postponed(
    *,
    booking: Booking,
    old_start,
    old_end,
    reason: str,
) -> list[Notification]:
    uids = _team_recipient_ids(booking)
    if not uids:
        return []
    message = (
        f'Confirmed booking #{booking.id} ("{booking.purpose}") scheduled for '
        f"{_fmt_dhaka(old_start)}–{_fmt_dhaka(old_end)} has been postponed and is awaiting "
        f"a replacement schedule from Admin. Reason: {reason}"
    )
    created = Notification.objects.bulk_create([
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.BOOKING_POSTPONED,
            title="Meeting postponed (Awaiting Reschedule)",
            message=message,
        )
        for uid in uids
    ])
    queue_conflict_displaced_email(
        booking, outcome="POSTPONE", old_start=old_start, old_end=old_end, reason=reason
    )
    return created


def notify_awaiting_reschedule_assigned(
    *,
    booking: Booking,
    old_start,
    old_end,
    reason: str,
) -> list[Notification]:
    uids = _team_recipient_ids(booking)
    if not uids:
        return []
    message = (
        f'Your postponed booking #{booking.id} ("{booking.purpose}") has been assigned a new '
        f"confirmed schedule: {_fmt_dhaka(booking.start_time)}–{_fmt_dhaka(booking.end_time)} "
        f"(previously {_fmt_dhaka(old_start)}–{_fmt_dhaka(old_end)}). Reason: {reason}"
    )
    created = Notification.objects.bulk_create([
        Notification(
            recipient_id=uid,
            booking=booking,
            notification_type=Notification.Type.AWAITING_RESCHEDULE_ASSIGNED,
            title="New schedule assigned to postponed meeting",
            message=message,
        )
        for uid in uids
    ])
    queue_awaiting_assigned_email(booking, reason=reason)
    return created


def notify_registration_submitted(reg_req) -> list[Notification]:
    admin_ids = list(
        User.objects.filter(
            role=User.Role.ADMIN,
            is_active=True,
        ).values_list("id", flat=True),
    )
    if not admin_ids:
        return []

    message = (
        f'{reg_req.full_name} (@{reg_req.user.username}, {reg_req.user.email}) '
        f'requested a Team Member account for "{reg_req.requested_team.name}".'
    )
    records = [
        Notification(
            recipient_id=admin_id,
            booking=None,
            registration_request=reg_req,
            notification_type=Notification.Type.REGISTRATION_SUBMITTED,
            title="New registration request",
            message=message,
        )
        for admin_id in admin_ids
    ]
    return Notification.objects.bulk_create(records)


def notify_registration_approved(reg_req) -> Notification:
    team_name = reg_req.approved_team.name if reg_req.approved_team else reg_req.requested_team.name
    note_suffix = (
        f" Note: {reg_req.decision_note}"
        if reg_req.decision_note
        else ""
    )
    notif = Notification.objects.create(
        recipient_id=reg_req.user_id,
        booking=None,
        registration_request=reg_req,
        notification_type=Notification.Type.REGISTRATION_APPROVED,
        title="Account registration approved",
        message=(
            f'Your account registration has been approved for team "{team_name}".'
            f"{note_suffix}"
        ),
    )
    queue_registration_decision_email(
        reg_req,
        approved=True,
        reason=reg_req.decision_note,
    )
    return notif


def notify_registration_rejected(reg_req) -> None:
    queue_registration_decision_email(
        reg_req,
        approved=False,
        reason=reg_req.decision_note,
    )
