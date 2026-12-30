from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import requireAdmin, requireAuth
from bookings.attendance_services import (
    AttendanceRuleError,
    admin_update_attendance,
    self_check_in,
    serialize_attendance,
)
from bookings.models import Booking, MeetingAttendance
from core.responses import api_response


def _attendance_error_response(exc: AttendanceRuleError):
    return api_response(
        status_text="error",
        message=str(exc.detail),
        data=exc.extra_data or {},
        status_code=exc.status_code,
    )


class BookingCheckInView(APIView):
    """
    POST /api/bookings/<booking_id>/check-in/
    Allows an authenticated member of booking.team (or ADMIN) to mark
    ONLY themselves as PRESENT while the meeting is IN_PROGRESS.
    """

    permission_classes = [requireAuth]

    def post(self, request, booking_id: int):
        if request.user.role != User.Role.ADMIN and isinstance(request.data, dict):
            supplied_user_id = request.data.get("user_id")
            if supplied_user_id is not None and str(supplied_user_id) != str(
                request.user.id
            ):
                return api_response(
                    status_text="error",
                    message="You can only check in yourself.",
                    data={},
                    status_code=status.HTTP_403_FORBIDDEN,
                )

        try:
            attendance = self_check_in(
                booking_id=booking_id,
                actor=request.user,
                now=timezone.now(),
            )
        except AttendanceRuleError as exc:
            return _attendance_error_response(exc)

        return api_response(
            status_text="success",
            message="Checked in successfully.",
            data={"attendance": serialize_attendance(attendance)},
            status_code=status.HTTP_200_OK,
        )


class AdminBookingAttendanceListView(APIView):
    """
    GET /api/admin/bookings/<booking_id>/attendance/
    Admin-only list of all attendance records for a booking.
    """

    permission_classes = [requireAdmin]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(
            Booking.objects.select_related("team"),
            id=booking_id,
        )
        attendances = (
            MeetingAttendance.objects.select_related("user", "marked_by")
            .filter(booking=booking)
            .order_by("id")
        )
        serialized = [serialize_attendance(item) for item in attendances]
        return api_response(
            status_text="success",
            message="Booking attendance retrieved successfully.",
            data={
                "booking_id": booking.id,
                "team_id": booking.team_id,
                "team_name": booking.team.name,
                "count": len(serialized),
                "attendances": serialized,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminBookingAttendanceUpdateView(APIView):
    """
    PATCH /api/admin/bookings/<booking_id>/attendance/<user_id>/
    Admin-only endpoint to toggle a team member's attendance (PRESENT <-> ABSENT)
    during or after the meeting (IN_PROGRESS, FINISHED, EARLY_FINISHED).
    """

    permission_classes = [requireAdmin]

    def patch(self, request, booking_id: int, user_id: int):
        raw_status = (
            request.data.get("status") if isinstance(request.data, dict) else None
        )
        if not isinstance(raw_status, str):
            return api_response(
                status_text="error",
                message="Invalid status. Allowed values: PRESENT, ABSENT.",
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        new_status = raw_status.strip().upper()
        if new_status not in (
            MeetingAttendance.Status.PRESENT,
            MeetingAttendance.Status.ABSENT,
        ):
            return api_response(
                status_text="error",
                message="Invalid status. Allowed values: PRESENT, ABSENT.",
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            attendance = admin_update_attendance(
                booking_id=booking_id,
                target_user_id=user_id,
                new_status=new_status,
                actor=request.user,
                now=timezone.now(),
            )
        except AttendanceRuleError as exc:
            return _attendance_error_response(exc)

        return api_response(
            status_text="success",
            message="Attendance updated successfully.",
            data={"attendance": serialize_attendance(attendance)},
            status_code=status.HTTP_200_OK,
        )
