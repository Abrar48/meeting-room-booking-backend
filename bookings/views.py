from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from accounts.models import User
from accounts.ownership import requireSameTeamOrAdmin
from accounts.permissions import requireAdmin, requireAuth
from bookings.expiration_services import (
    DHAKA_TZ,
    BookingRuleError,
    expire_overdue_pending_bookings,
    reschedule_and_approve_pending_booking,
)
from bookings.locks import acquire_booking_schedule_lock
from bookings.models import Booking, BookingAuditLog
from bookings.notifications import (
    notify_admin_cancelled,
    notify_booking_approved,
    notify_booking_rejected,
    notify_booking_submitted,
    notify_member_cancelled,
)
from bookings.serializers import (
    AdminBookingListSerializer,
    AdminCancelSerializer,
    AdminDecisionSerializer,
    AdminPendingRescheduleSerializer,
    BookingCreateSerializer,
    BookingDetailSerializer,
    get_schedule_serializer_class,
)
from bookings.services import (
    ensure_aware_utc,
    has_overlapping_booking,
    validate_booking_slot,
)
from core.email_services import (
    schedule_email_after_commit,
    send_booking_requested_email,
    send_booking_status_email,
)
from core.responses import api_response


class ScheduleListView(APIView):
    """
    GET /api/bookings/schedule?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD
    Returns confirmed (APPROVED) bookings overlapping the requested date range.
    Strips private notes and requester info for non-admin callers.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        start_date_str = request.query_params.get("start_date")
        end_date_str = request.query_params.get("end_date")

        today_utc = datetime.now(dt_timezone.utc).date()

        if start_date_str:
            start_date = parse_date(start_date_str)
            if start_date is None:
                return api_response(
                    status_text="error",
                    message="Invalid start_date format. Expected YYYY-MM-DD.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
        else:
            start_date = today_utc

        if end_date_str:
            end_date = parse_date(end_date_str)
            if end_date is None:
                return api_response(
                    status_text="error",
                    message="Invalid end_date format. Expected YYYY-MM-DD.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
        else:
            end_date = start_date + timedelta(days=7)

        if end_date < start_date:
            return api_response(
                status_text="error",
                message="end_date cannot be earlier than start_date.",
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        range_tz = (
            DHAKA_TZ
            if request.query_params.get("tz") == "Asia/Dhaka"
            else dt_timezone.utc
        )
        range_start = datetime.combine(
            start_date,
            time.min,
            tzinfo=range_tz,
        ).astimezone(dt_timezone.utc)
        range_end = datetime.combine(
            end_date + timedelta(days=1),
            time.min,
            tzinfo=range_tz,
        ).astimezone(dt_timezone.utc)

        now_utc = timezone.now()
        include_own_team = (
            request.query_params.get("include_own_team", "").lower() == "true"
        )
        if include_own_team and getattr(request.user, "is_authenticated", False):
            expire_overdue_pending_bookings(now=now_utc)

        confirmed_bookings = (
            Booking.objects.select_related("team", "requester")
            .prefetch_related("extension_requests")
            .filter(
                status=Booking.Status.APPROVED,
                start_time__lt=range_end,
                end_time__gt=range_start,
            )
            .order_by("start_time")
        )

        serializer_class = get_schedule_serializer_class(request.user)
        serialized_bookings = serializer_class(
            confirmed_bookings,
            many=True,
            context={"now": now_utc},
        ).data

        response_payload = {
            "server_time": now_utc.isoformat(),
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "count": len(serialized_bookings),
            "bookings": serialized_bookings,
        }

        if (
            include_own_team
            and getattr(request.user, "is_authenticated", False)
            and getattr(request.user, "is_active", False)
            and getattr(request.user, "role", None) == User.Role.TEAM_MEMBER
            and getattr(request.user, "team_id", None) is not None
        ):
            own_requests = (
                Booking.objects.select_related("team", "requester")
                .prefetch_related("extension_requests")
                .filter(
                    team_id=request.user.team_id,
                    start_time__lt=range_end,
                    end_time__gt=range_start,
                )
                .exclude(status=Booking.Status.APPROVED)
                .order_by("start_time")
            )
            response_payload["own_team_requests"] = BookingDetailSerializer(
                own_requests,
                many=True,
                context={"now": now_utc},
            ).data

        return api_response(
            status_text="success",
            message="Confirmed room schedule retrieved successfully.",
            data=response_payload,
            status_code=status.HTTP_200_OK,
        )


class BookingListCreateView(APIView):
    """
    POST /api/bookings/
    Allows an authenticated team member to submit a new booking request.
    Validates time range and overlap against APPROVED bookings.
    """

    permission_classes = [requireAuth]

    def post(self, request):
        user = request.user

        if user.team is None:
            return api_response(
                status_text="error",
                message="You must be assigned to a team to submit a booking request.",
                data={},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        serializer = BookingCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        validated = serializer.validated_data
        requested_team_id = validated.get("team_id")

        if requested_team_id is not None and requested_team_id != user.team_id:
            return api_response(
                status_text="error",
                message="You can only submit booking requests for your own team.",
                data={},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        start_utc = ensure_aware_utc(validated["start_time"])
        end_utc = ensure_aware_utc(validated["end_time"])

        validate_booking_slot(
            start_time=start_utc,
            end_time=end_utc,
        )

        with transaction.atomic():
            booking = Booking.objects.create(
                team=user.team,
                requester=user,
                purpose=validated["purpose"].strip(),
                start_time=start_utc,
                end_time=end_utc,
                original_start_time=start_utc,
                original_end_time=end_utc,
                status=Booking.Status.PENDING,
                notes=validated.get("notes", ""),
            )
            notify_booking_submitted(booking)
            schedule_email_after_commit(send_booking_requested_email, booking)

        response_data = BookingDetailSerializer(booking).data
        return api_response(
            status_text="success",
            message="Booking request submitted successfully and is pending approval.",
            data={"booking": response_data},
            status_code=status.HTTP_201_CREATED,
        )


class MyTeamRequestsView(APIView):
    """
    GET /api/bookings/my-requests
    Returns booking requests belonging to the signed-in user's team.
    """

    permission_classes = [requireAuth]

    def get(self, request):
        user = request.user

        if user.team is None:
            return api_response(
                status_text="error",
                message="You are not assigned to any team.",
                data={},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        requireSameTeamOrAdmin(user, user.team_id)

        expire_overdue_pending_bookings()

        queryset = (
            Booking.objects.select_related("team", "requester", "started_by", "finished_by")
            .prefetch_related("extension_requests", "attendances")
            .filter(team=user.team)
            .order_by("-created_at")
        )

        status_param = request.query_params.get("status")
        if status_param:
            status_upper = status_param.strip().upper()
            valid_statuses = {
                choice[0] for choice in Booking.Status.choices
            }
            if status_upper not in valid_statuses:
                allowed = ", ".join(sorted(valid_statuses))
                return api_response(
                    status_text="error",
                    message=f"Invalid status filter. Allowed values: {allowed}.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(status=status_upper)

        now_utc = timezone.now()
        serialized_requests = BookingDetailSerializer(
            queryset,
            many=True,
            context={"now": now_utc, "actor": user},
        ).data

        return api_response(
            status_text="success",
            message="Team booking requests retrieved successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "team_id": user.team.id,
                "team_name": user.team.name,
                "count": len(serialized_requests),
                "requests": serialized_requests,
            },
            status_code=status.HTTP_200_OK,
        )


class CancelOwnPendingBookingView(APIView):
    """
    PATCH /api/bookings/<id>/cancel
    Allows a user to cancel their own PENDING booking request.
    """

    permission_classes = [requireAuth]

    def patch(self, request, booking_id: int):
        expire_overdue_pending_bookings()
        with transaction.atomic():
            return self._execute_cancel(request, booking_id)

    def _execute_cancel(self, request, booking_id: int):
        booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("team", "requester")
            .filter(id=booking_id)
            .first()
        )

        if booking is None:
            return api_response(
                status_text="error",
                message="Booking request not found.",
                data={},
                status_code=status.HTTP_404_NOT_FOUND,
            )

        requireSameTeamOrAdmin(request.user, booking.team_id)

        if booking.requester_id != request.user.id:
            return api_response(
                status_text="error",
                message="You are only allowed to cancel your own booking requests.",
                data={},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        if booking.status == Booking.Status.EXPIRED:
            return api_response(
                status_text="error",
                message="Expired booking requests cannot be cancelled.",
                data={},
                status_code=status.HTTP_409_CONFLICT,
            )

        if booking.status != Booking.Status.PENDING:
            return api_response(
                status_text="error",
                message=(
                    "Only PENDING booking requests can be cancelled. "
                    f"Current status is {booking.status}."
                ),
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        booking.status = Booking.Status.CANCELLED
        booking.save(update_fields=["status", "updated_at"])
        notify_member_cancelled(booking)

        response_data = BookingDetailSerializer(booking).data
        return api_response(
            status_text="success",
            message="Booking request cancelled successfully.",
            data={"booking": response_data},
            status_code=status.HTTP_200_OK,
        )


class AdminBookingListView(APIView):
    """
    GET /api/admin/bookings
    Admin-only booking list with optional status, date, and team filters.
    """

    permission_classes = [requireAdmin]

    def get(self, request):
        expire_overdue_pending_bookings()
        queryset = (
            Booking.objects.select_related("team", "requester")
            .order_by("-created_at")
        )

        status_param = request.query_params.get("status")
        if status_param:
            status_upper = status_param.strip().upper()
            valid_statuses = {
                choice[0] for choice in Booking.Status.choices
            }
            if status_upper not in valid_statuses:
                allowed = ", ".join(sorted(valid_statuses))
                return api_response(
                    status_text="error",
                    message=f"Invalid status filter. Allowed values: {allowed}.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(status=status_upper)

        team_param = (
            request.query_params.get("team_id")
            or request.query_params.get("team")
        )
        if team_param:
            if not team_param.isdigit():
                return api_response(
                    status_text="error",
                    message="Invalid team filter. Expected a numeric team ID.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(team_id=int(team_param))

        start_date_str = request.query_params.get("start_date")
        end_date_str = request.query_params.get("end_date")
        start_date = None
        end_date = None

        if start_date_str:
            start_date = parse_date(start_date_str)
            if start_date is None:
                return api_response(
                    status_text="error",
                    message="Invalid start_date format. Expected YYYY-MM-DD.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        if end_date_str:
            end_date = parse_date(end_date_str)
            if end_date is None:
                return api_response(
                    status_text="error",
                    message="Invalid end_date format. Expected YYYY-MM-DD.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        if start_date and end_date and end_date < start_date:
            return api_response(
                status_text="error",
                message="end_date cannot be earlier than start_date.",
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        if start_date:
            range_start = datetime.combine(
                start_date,
                time.min,
                tzinfo=dt_timezone.utc,
            )
            queryset = queryset.filter(end_time__gt=range_start)

        if end_date:
            range_end = datetime.combine(
                end_date + timedelta(days=1),
                time.min,
                tzinfo=dt_timezone.utc,
            )
            queryset = queryset.filter(start_time__lt=range_end)

        serialized = AdminBookingListSerializer(
            queryset,
            many=True,
        ).data

        return api_response(
            status_text="success",
            message="All bookings retrieved successfully.",
            data={
                "count": len(serialized),
                "bookings": serialized,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminApproveBookingView(APIView):
    """
    PATCH /api/admin/bookings/<id>/approve
    Admin approves PENDING booking with overlap revalidation and audit log.
    """

    permission_classes = [requireAdmin]

    def patch(self, request, booking_id: int):
        expire_overdue_pending_bookings()
        with transaction.atomic():
            return self._execute_approve(request, booking_id)

    def _execute_approve(self, request, booking_id: int):
        acquire_booking_schedule_lock()

        serializer = AdminDecisionSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("team", "requester")
            .filter(id=booking_id)
            .first()
        )

        if booking is None:
            return api_response(
                status_text="error",
                message="Booking request not found.",
                data={},
                status_code=status.HTTP_404_NOT_FOUND,
            )

        if booking.status == Booking.Status.EXPIRED:
            return api_response(
                status_text="error",
                message="Expired booking requests cannot be approved.",
                data={},
                status_code=status.HTTP_409_CONFLICT,
            )

        if booking.status != Booking.Status.PENDING:
            return api_response(
                status_text="error",
                message=(
                    "Only PENDING booking requests can be approved. "
                    f"Current status is {booking.status}."
                ),
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        if booking.start_time <= timezone.now():
            return api_response(
                status_text="error",
                message=(
                    "The requested meeting start time has passed. "
                    "Use Reschedule & Approve to assign a future time slot on the same day."
                ),
                data={},
                status_code=status.HTTP_409_CONFLICT,
            )

        if has_overlapping_booking(
            start_time=booking.start_time,
            end_time=booking.end_time,
            exclude_booking_id=booking.id,
            lock_rows=True,
        ):
            return api_response(
                status_text="error",
                message=(
                    "Cannot approve request because it overlaps with an existing "
                    "confirmed booking."
                ),
                data={},
                status_code=status.HTTP_409_CONFLICT,
            )

        previous_status = booking.status
        decision_note = serializer.validated_data.get(
            "decision_note",
            "",
        ).strip()

        booking.status = Booking.Status.APPROVED
        if decision_note:
            booking.decision_note = decision_note

        booking.save(
            update_fields=["status", "decision_note", "updated_at"]
        )

        from bookings.reschedule_services import supersede_pending_reschedules_for_booking

        supersede_pending_reschedules_for_booking(
            booking,
            actor=request.user,
            reason="Closed because the confirmed booking was cancelled by Admin.",
            expire=True,
        )

        BookingAuditLog.objects.create(
            booking=booking,
            actor=request.user,
            action=BookingAuditLog.Action.APPROVED,
            previous_status=previous_status,
            new_status=Booking.Status.APPROVED,
            reason=decision_note,
        )

        notify_booking_approved(booking)
        schedule_email_after_commit(
            send_booking_status_email, booking, "APPROVED", decision_note
        )

        response_data = AdminBookingListSerializer(booking).data
        return api_response(
            status_text="success",
            message="Booking request approved successfully.",
            data={"booking": response_data},
            status_code=status.HTTP_200_OK,
        )


class AdminRejectBookingView(APIView):
    """
    PATCH /api/admin/bookings/<id>/reject
    Admin rejects a PENDING booking and creates an audit log.
    """

    permission_classes = [requireAdmin]

    def patch(self, request, booking_id: int):
        expire_overdue_pending_bookings()
        with transaction.atomic():
            return self._execute_reject(request, booking_id)

    def _execute_reject(self, request, booking_id: int):
        serializer = AdminDecisionSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("team", "requester")
            .filter(id=booking_id)
            .first()
        )

        if booking is None:
            return api_response(
                status_text="error",
                message="Booking request not found.",
                data={},
                status_code=status.HTTP_404_NOT_FOUND,
            )

        if booking.status == Booking.Status.EXPIRED:
            return api_response(
                status_text="error",
                message="Expired booking requests cannot be rejected.",
                data={},
                status_code=status.HTTP_409_CONFLICT,
            )

        if booking.status != Booking.Status.PENDING:
            return api_response(
                status_text="error",
                message=(
                    "Only PENDING booking requests can be rejected. "
                    f"Current status is {booking.status}."
                ),
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        previous_status = booking.status
        decision_note = serializer.validated_data.get(
            "decision_note",
            "",
        ).strip()

        booking.status = Booking.Status.REJECTED
        if decision_note:
            booking.decision_note = decision_note

        booking.save(
            update_fields=["status", "decision_note", "updated_at"]
        )

        from bookings.reschedule_services import supersede_pending_reschedules_for_booking

        supersede_pending_reschedules_for_booking(
            booking,
            actor=request.user,
            reason="Closed because the confirmed booking was cancelled by Admin.",
            expire=True,
        )

        BookingAuditLog.objects.create(
            booking=booking,
            actor=request.user,
            action=BookingAuditLog.Action.REJECTED,
            previous_status=previous_status,
            new_status=Booking.Status.REJECTED,
            reason=decision_note,
        )

        notify_booking_rejected(booking)
        schedule_email_after_commit(
            send_booking_status_email, booking, "REJECTED", decision_note
        )

        response_data = AdminBookingListSerializer(booking).data
        return api_response(
            status_text="success",
            message="Booking request rejected successfully.",
            data={"booking": response_data},
            status_code=status.HTTP_200_OK,
        )


class AdminCancelBookingView(APIView):
    """
    PATCH /api/admin/bookings/<id>/admin-cancel
    Admin cancels an APPROVED booking with a required cancellation reason.
    """

    permission_classes = [requireAdmin]

    def patch(self, request, booking_id: int):
        expire_overdue_pending_bookings()
        with transaction.atomic():
            return self._execute_approve(request, booking_id)

    def _execute_approve(self, request, booking_id: int):
        acquire_booking_schedule_lock()

        serializer = AdminCancelSerializer(data=request.data)

        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("team", "requester")
            .filter(id=booking_id)
            .first()
        )

        if booking is None:
            return api_response(
                status_text="error",
                message="Booking not found.",
                data={},
                status_code=status.HTTP_404_NOT_FOUND,
            )

        if booking.status != Booking.Status.APPROVED:
            return api_response(
                status_text="error",
                message=(
                    "Only APPROVED bookings can be cancelled by an admin. "
                    f"Current status is {booking.status}."
                ),
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        reason = serializer.validated_data["reason"].strip()
        previous_status = booking.status

        booking.status = Booking.Status.CANCELLED
        booking.decision_note = reason

        booking.save(
            update_fields=["status", "decision_note", "updated_at"]
        )

        from bookings.reschedule_services import supersede_pending_reschedules_for_booking

        supersede_pending_reschedules_for_booking(
            booking,
            actor=request.user,
            reason="Closed because the confirmed booking was cancelled by Admin.",
            expire=True,
        )

        BookingAuditLog.objects.create(
            booking=booking,
            actor=request.user,
            action=BookingAuditLog.Action.CANCELLED,
            previous_status=previous_status,
            new_status=Booking.Status.CANCELLED,
            reason=reason,
        )

        notify_admin_cancelled(booking, reason)
        schedule_email_after_commit(send_booking_status_email, booking, "CANCELLED", reason)

        response_data = AdminBookingListSerializer(booking).data

        return api_response(
            status_text="success",
            message=(
                "Confirmed booking cancelled successfully. "
                "The slot is now available."
            ),
            data={"booking": response_data},
            status_code=status.HTTP_200_OK,
        )


class AdminRescheduleApproveBookingView(APIView):
    """
    POST /api/admin/bookings/<id>/reschedule-approve/
    Reschedule a same-day PENDING booking to a future available slot on the
    same Asia/Dhaka calendar day and approve it atomically.
    """

    permission_classes = [requireAdmin]

    def post(self, request, booking_id: int):
        serializer = AdminPendingRescheduleSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        validated = serializer.validated_data
        try:
            booking = reschedule_and_approve_pending_booking(
                booking_id=booking_id,
                admin_user=request.user,
                new_start_time=validated["new_start_time"],
                new_end_time=validated["new_end_time"],
                reason=validated["reason"],
                decision_note=validated.get("decision_note", ""),
            )
        except BookingRuleError as exc:
            return api_response(
                status_text="error",
                message=exc.detail,
                data={},
                status_code=exc.status_code,
            )

        schedule_email_after_commit(
            send_booking_status_email, booking, "RESCHEDULED", validated["reason"]
        )
        return api_response(
            status_text="success",
            message="Booking rescheduled and approved successfully.",
            data={"booking": AdminBookingListSerializer(booking).data},
            status_code=status.HTTP_200_OK,
        )