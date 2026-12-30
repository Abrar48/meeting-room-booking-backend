from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from accounts.models import User
from bookings.lifecycle_services import compute_booking_lifecycle_summary
from bookings.models import Booking, BookingAuditLog, MeetingAttendance

ADMIN_EDITABLE_LIFECYCLE_STATUSES = ("IN_PROGRESS", "FINISHED", "EARLY_FINISHED")


class AttendanceRuleError(APIException):
    def __init__(
        self,
        detail: str,
        *,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        extra_data: dict | None = None,
    ):
        self.status_code = status_code
        self.detail = detail
        self.extra_data = extra_data or {}


def _full_name(user: User | None) -> str:
    if user is None:
        return "Deleted User"
    name = f"{user.first_name} {user.last_name}".strip()
    return name or user.username


def serialize_attendance(attendance: MeetingAttendance) -> dict:
    user = attendance.user
    marked_by = attendance.marked_by
    return {
        "id": attendance.id,
        "booking_id": attendance.booking_id,
        "user_id": user.id if user is not None else None,
        "username": user.username if user is not None else "Deleted User",
        "full_name": _full_name(user),
        "status": attendance.status,
        "checked_in_at": (
            attendance.checked_in_at.isoformat()
            if attendance.checked_in_at is not None
            else None
        ),
        "marked_by": (
            {
                "id": marked_by.id,
                "username": marked_by.username,
                "full_name": _full_name(marked_by),
            }
            if marked_by is not None
            else None
        ),
        "updated_at": attendance.updated_at.isoformat() if attendance.updated_at else None,
    }


def seed_attendance_on_meeting_start(
    booking: Booking,
    *,
    starter: User,
    now=None,
) -> None:
    """
    Ensure MeetingAttendance rows exist for all active members of booking.team
    when a meeting transitions to IN_PROGRESS.
    The starter (if belonging to booking.team) is automatically marked PRESENT
    with checked_in_at = now; all other active team members start as ABSENT.
    """
    current_time = now or timezone.now()
    active_member_ids = list(
        User.objects.filter(team_id=booking.team_id, is_active=True).values_list(
            "id", flat=True
        )
    )

    existing_user_ids = set(
        MeetingAttendance.objects.filter(
            booking=booking,
            user_id__in=active_member_ids,
        ).values_list("user_id", flat=True)
    )

    to_create = [
        MeetingAttendance(
            booking=booking,
            user_id=uid,
            status=(
                MeetingAttendance.Status.PRESENT
                if uid == starter.id
                else MeetingAttendance.Status.ABSENT
            ),
            checked_in_at=current_time if uid == starter.id else None,
            marked_by=starter if uid == starter.id else None,
        )
        for uid in active_member_ids
        if uid not in existing_user_ids
    ]
    if to_create:
        MeetingAttendance.objects.bulk_create(to_create, ignore_conflicts=True)

    # Guarantee starter is marked PRESENT if they belong to the team
    # (handles pre-existing ABSENT rows or race conditions).
    if starter.id in active_member_ids:
        existing_starter = MeetingAttendance.objects.filter(
            booking=booking,
            user_id=starter.id,
        ).first()
        if existing_starter is not None and (
            existing_starter.status != MeetingAttendance.Status.PRESENT
            or existing_starter.checked_in_at is None
        ):
            existing_starter.status = MeetingAttendance.Status.PRESENT
            if existing_starter.checked_in_at is None:
                existing_starter.checked_in_at = current_time
            existing_starter.marked_by = starter
            existing_starter.save(
                update_fields=["status", "checked_in_at", "marked_by", "updated_at"]
            )


@transaction.atomic
def self_check_in(*, booking_id: int, actor: User, now=None) -> MeetingAttendance:
    current_time = now or timezone.now()
    booking = (
        Booking.objects.select_for_update()
        .select_related("team")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise AttendanceRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if actor.role != User.Role.ADMIN and actor.team_id != booking.team_id:
        raise AttendanceRuleError(
            "You can only check in to meetings for your own team.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    lifecycle = compute_booking_lifecycle_summary(booking, now=current_time)
    if lifecycle["lifecycle_status"] != "IN_PROGRESS":
        raise AttendanceRuleError(
            "Check-in is only allowed while the meeting is IN_PROGRESS.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    attendance, created = MeetingAttendance.objects.select_for_update().get_or_create(
        booking=booking,
        user=actor,
        defaults={
            "status": MeetingAttendance.Status.PRESENT,
            "checked_in_at": current_time,
            "marked_by": actor,
        },
    )
    if not created and attendance.status != MeetingAttendance.Status.PRESENT:
        attendance.status = MeetingAttendance.Status.PRESENT
        if attendance.checked_in_at is None:
            attendance.checked_in_at = current_time
        attendance.marked_by = actor
        attendance.save(
            update_fields=["status", "checked_in_at", "marked_by", "updated_at"]
        )

    return attendance


@transaction.atomic
def admin_update_attendance(
    *,
    booking_id: int,
    target_user_id: int,
    new_status: str,
    actor: User,
    now=None,
) -> MeetingAttendance:
    current_time = now or timezone.now()
    booking = (
        Booking.objects.select_for_update()
        .select_related("team")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise AttendanceRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    lifecycle = compute_booking_lifecycle_summary(booking, now=current_time)
    if lifecycle["lifecycle_status"] not in ADMIN_EDITABLE_LIFECYCLE_STATUSES:
        raise AttendanceRuleError(
            "Attendance can only be updated while the meeting is "
            "IN_PROGRESS, FINISHED, or EARLY_FINISHED.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    target_user = User.objects.filter(id=target_user_id).first()
    if target_user is None:
        raise AttendanceRuleError(
            "User not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    attendance = (
        MeetingAttendance.objects.select_for_update()
        .filter(booking=booking, user=target_user)
        .first()
    )
    if attendance is None and target_user.team_id != booking.team_id:
        raise AttendanceRuleError(
            "The specified user does not belong to this booking's team.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if attendance is None:
        prev_status = MeetingAttendance.Status.ABSENT
        attendance = MeetingAttendance.objects.create(
            booking=booking,
            user=target_user,
            status=new_status,
            checked_in_at=(
                current_time if new_status == MeetingAttendance.Status.PRESENT else None
            ),
            marked_by=actor,
        )
    else:
        prev_status = attendance.status
        attendance.status = new_status
        if new_status == MeetingAttendance.Status.PRESENT:
            attendance.checked_in_at = attendance.checked_in_at or current_time
        else:
            attendance.checked_in_at = None
        attendance.marked_by = actor
        attendance.save(
            update_fields=["status", "checked_in_at", "marked_by", "updated_at"]
        )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=actor,
        action=BookingAuditLog.Action.ATTENDANCE_UPDATED,
        previous_status=booking.status,
        new_status=booking.status,
        reason=(
            f"Attendance for {target_user.username} updated "
            f"from {prev_status} to {new_status}."
        ),
    )

    return attendance
