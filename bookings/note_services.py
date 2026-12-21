from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from bookings.lifecycle_services import compute_booking_lifecycle_summary
from bookings.models import Booking


def get_notes_grace_minutes() -> int:
    return int(getattr(settings, "MEETING_NOTES_GRACE_MINUTES", 30))


def get_notes_max_length() -> int:
    return int(getattr(settings, "MEETING_NOTES_MAX_LENGTH", 10000))


def evaluate_note_edit_eligibility(booking: Booking, *, now=None) -> dict:
    """
    Determine authoritative note-writing eligibility from backend lifecycle state.

    Allowed only for APPROVED bookings that have explicitly started (actual_start_time set),
    either while IN_PROGRESS or within MEETING_NOTES_GRACE_MINUTES after effective completion
    (actual_finish_time for explicit/early finish, or booking.end_time for natural completion).
    """
    current_time = now or timezone.now()
    grace_minutes = get_notes_grace_minutes()
    max_length = get_notes_max_length()
    summary = compute_booking_lifecycle_summary(booking, now=current_time)
    lifecycle_status = summary["lifecycle_status"]

    if booking.status != Booking.Status.APPROVED:
        return {
            "can_edit": False,
            "phase": "NOT_ELIGIBLE",
            "lifecycle_status": lifecycle_status,
            "edit_window_ends_at": None,
            "grace_minutes": grace_minutes,
            "blocked_reason": (
                f"Meeting notes are only available for started approved meetings "
                f"(current status: {booking.status})."
            ),
            "max_content_length": max_length,
        }

    if booking.actual_start_time is None:
        return {
            "can_edit": False,
            "phase": "NOT_STARTED",
            "lifecycle_status": lifecycle_status,
            "edit_window_ends_at": None,
            "grace_minutes": grace_minutes,
            "blocked_reason": "Meeting notes become available only after the meeting starts.",
            "max_content_length": max_length,
        }

    completion_time = (
        booking.actual_finish_time
        if booking.actual_finish_time is not None
        else booking.end_time
    )
    edit_window_ends_at = completion_time + timedelta(minutes=grace_minutes)

    if booking.actual_finish_time is None and current_time < booking.end_time:
        return {
            "can_edit": True,
            "phase": "IN_PROGRESS",
            "lifecycle_status": lifecycle_status,
            "edit_window_ends_at": edit_window_ends_at.isoformat(),
            "grace_minutes": grace_minutes,
            "blocked_reason": None,
            "max_content_length": max_length,
        }

    if current_time <= edit_window_ends_at:
        return {
            "can_edit": True,
            "phase": "GRACE_PERIOD",
            "lifecycle_status": lifecycle_status,
            "edit_window_ends_at": edit_window_ends_at.isoformat(),
            "grace_minutes": grace_minutes,
            "blocked_reason": None,
            "max_content_length": max_length,
        }

    return {
        "can_edit": False,
        "phase": "CLOSED",
        "lifecycle_status": lifecycle_status,
        "edit_window_ends_at": edit_window_ends_at.isoformat(),
        "grace_minutes": grace_minutes,
        "blocked_reason": (
            f"The {grace_minutes}-minute post-meeting note editing window has closed."
        ),
        "max_content_length": max_length,
    }
