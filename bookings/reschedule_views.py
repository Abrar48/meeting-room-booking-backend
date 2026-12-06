from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView

from accounts.models import User
from accounts.ownership import requireSameTeamOrAdmin
from accounts.permissions import requireAdmin, requireAuth
from bookings.models import Booking, MeetingRescheduleRequest
from bookings.reschedule_services import (
    RescheduleRuleError,
    admin_direct_reschedule,
    approve_or_resolve_reschedule_request,
    assign_awaiting_reschedule_slot,
    cancel_awaiting_reschedule_booking,
    check_reschedule_availability,
    create_reschedule_request,
    modify_reschedule_request,
    reject_reschedule_request,
    withdraw_reschedule_request,
)
from bookings.serializers import (
    AdminAssignSlotSerializer,
    AdminBookingListSerializer,
    AdminCancelAwaitingSerializer,
    AdminDirectRescheduleSerializer,
    AdminRescheduleApproveSerializer,
    AdminReschedulePreviewSerializer,
    AdminRescheduleRejectSerializer,
    AdminRescheduleRequestSerializer,
    BookingDetailSerializer,
    MeetingRescheduleRequestSerializer,
    RescheduleAvailabilitySerializer,
    RescheduleRequestCreateSerializer,
    RescheduleRequestModifySerializer,
)
from core.responses import api_response


def _reschedule_error_response(exc: RescheduleRuleError):
    return api_response(
        status_text="error",
        message=str(exc.detail),
        data=exc.extra_data or {},
        status_code=exc.status_code,
    )


class BookingRescheduleAvailabilityView(APIView):
    """POST /api/bookings/<booking_id>/reschedule-availability/"""

    permission_classes = [requireAuth]

    def post(self, request, booking_id: int):
        booking = get_object_or_404(
            Booking.objects.select_related("team", "requester"),
            id=booking_id,
        )
        requireSameTeamOrAdmin(request.user, booking.team_id)

        serializer = RescheduleAvailabilitySerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        try:
            availability = check_reschedule_availability(
                booking=booking,
                target_start=validated["start_time"],
                target_end=validated["end_time"],
                now=now_utc,
                include_private_conflict_details=(
                    request.user.role == User.Role.ADMIN
                ),
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Availability checked successfully.",
            data={"server_time": now_utc.isoformat(), "availability": availability},
            status_code=status.HTTP_200_OK,
        )


class BookingRescheduleRequestListCreateView(APIView):
    """GET/POST /api/bookings/<booking_id>/reschedule-requests/"""

    permission_classes = [requireAuth]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(
            Booking.objects.select_related("team", "requester"),
            id=booking_id,
        )
        requireSameTeamOrAdmin(request.user, booking.team_id)
        requests_qs = booking.reschedule_requests.select_related(
            "requester", "decided_by"
        ).order_by("-created_at", "-id")
        return api_response(
            status_text="success",
            message="Reschedule requests retrieved successfully.",
            data={
                "reschedule_requests": MeetingRescheduleRequestSerializer(
                    requests_qs, many=True
                ).data
            },
            status_code=status.HTTP_200_OK,
        )

    def post(self, request, booking_id: int):
        serializer = RescheduleRequestCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        try:
            res_req, availability = create_reschedule_request(
                booking_id=booking_id,
                actor=request.user,
                requested_start_time=validated["requested_start_time"],
                requested_end_time=validated["requested_end_time"],
                reason=validated["reason"],
                priority_requested=validated.get("priority_requested", False),
                now=now_utc,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        booking = res_req.booking
        return api_response(
            status_text="success",
            message="Reschedule request submitted for administrator review.",
            data={
                "server_time": now_utc.isoformat(),
                "reschedule_request": MeetingRescheduleRequestSerializer(res_req).data,
                "booking": BookingDetailSerializer(
                    booking, context={"now": now_utc}
                ).data,
                "availability": availability,
            },
            status_code=status.HTTP_201_CREATED,
        )


class BookingRescheduleRequestModifyView(APIView):
    """PATCH /api/bookings/<booking_id>/reschedule-requests/<request_id>/"""

    permission_classes = [requireAuth]

    def patch(self, request, booking_id: int, request_id: int):
        serializer = RescheduleRequestModifySerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        try:
            res_req, availability = modify_reschedule_request(
                booking_id=booking_id,
                request_id=request_id,
                actor=request.user,
                requested_start_time=validated["requested_start_time"],
                requested_end_time=validated["requested_end_time"],
                reason=validated.get("reason"),
                priority_requested=validated.get("priority_requested"),
                now=now_utc,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Reschedule request updated successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "reschedule_request": MeetingRescheduleRequestSerializer(res_req).data,
                "booking": BookingDetailSerializer(
                    res_req.booking, context={"now": now_utc}
                ).data,
                "availability": availability,
            },
            status_code=status.HTTP_200_OK,
        )


class BookingRescheduleRequestWithdrawView(APIView):
    """POST /api/bookings/<booking_id>/reschedule-requests/<request_id>/withdraw/"""

    permission_classes = [requireAuth]

    def post(self, request, booking_id: int, request_id: int):
        now_utc = timezone.now()
        try:
            res_req = withdraw_reschedule_request(
                booking_id=booking_id,
                request_id=request_id,
                actor=request.user,
                now=now_utc,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Reschedule request withdrawn successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "reschedule_request": MeetingRescheduleRequestSerializer(res_req).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminRescheduleRequestListView(APIView):
    """GET /api/admin/reschedule-requests/"""

    permission_classes = [requireAdmin]

    def get(self, request):
        now_utc = timezone.now()
        queryset = (
            MeetingRescheduleRequest.objects.select_related(
                "booking",
                "booking__team",
                "booking__requester",
                "requester",
                "decided_by",
            )
            .prefetch_related(
                "booking__extension_requests",
                "booking__reschedule_requests",
            )
            .order_by("-created_at", "-id")
        )

        status_param = request.query_params.get("status")
        if status_param:
            status_upper = status_param.strip().upper()
            valid = {c[0] for c in MeetingRescheduleRequest.Status.choices}
            if status_upper not in valid:
                return api_response(
                    status_text="error",
                    message=f"Invalid status filter. Allowed: {', '.join(sorted(valid))}.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(status=status_upper)

        serialized = AdminRescheduleRequestSerializer(
            queryset, many=True, context={"now": now_utc}
        ).data

        return api_response(
            status_text="success",
            message="Reschedule requests retrieved successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "count": len(serialized),
                "reschedule_requests": serialized,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminRescheduleRequestPreviewView(APIView):
    """POST /api/admin/reschedule-requests/<request_id>/preview/"""

    permission_classes = [requireAdmin]

    def post(self, request, request_id: int):
        res_req = get_object_or_404(
            MeetingRescheduleRequest.objects.select_related(
                "booking",
                "booking__team",
                "booking__requester",
                "requester",
                "decided_by",
            ),
            id=request_id,
        )
        serializer = AdminReschedulePreviewSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        target_start = validated.get("target_start_time") or res_req.requested_start_time
        target_end = validated.get("target_end_time") or res_req.requested_end_time

        try:
            availability = check_reschedule_availability(
                booking=res_req.booking,
                target_start=target_start,
                target_end=target_end,
                request_obj=res_req,
                now=now_utc,
                include_private_conflict_details=True,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Reschedule conflict preview calculated successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "reschedule_request": AdminRescheduleRequestSerializer(
                    res_req, context={"now": now_utc}
                ).data,
                "availability": availability,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminRescheduleRequestApproveView(APIView):
    """POST /api/admin/reschedule-requests/<request_id>/approve/"""

    permission_classes = [requireAdmin]

    def post(self, request, request_id: int):
        serializer = AdminRescheduleApproveSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        try:
            res_req, booking, displaced = approve_or_resolve_reschedule_request(
                request_id=request_id,
                admin_user=request.user,
                target_start=validated.get("target_start_time"),
                target_end=validated.get("target_end_time"),
                reason=validated.get("reason", ""),
                resolutions=validated.get("resolutions", []),
                preview_hash=validated.get("preview_hash"),
                expected_version=validated.get("expected_version"),
                now=now_utc,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Reschedule request approved successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "reschedule_request": AdminRescheduleRequestSerializer(
                    res_req, context={"now": now_utc}
                ).data,
                "booking": AdminBookingListSerializer(
                    booking, context={"now": now_utc}
                ).data,
                "displaced_bookings": AdminBookingListSerializer(
                    displaced, many=True, context={"now": now_utc}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminRescheduleRequestRejectView(APIView):
    """POST /api/admin/reschedule-requests/<request_id>/reject/"""

    permission_classes = [requireAdmin]

    def post(self, request, request_id: int):
        serializer = AdminRescheduleRejectSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        try:
            res_req = reject_reschedule_request(
                request_id=request_id,
                admin_user=request.user,
                decision_note=serializer.validated_data["decision_note"],
                now=now_utc,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Reschedule request rejected.",
            data={
                "server_time": now_utc.isoformat(),
                "reschedule_request": AdminRescheduleRequestSerializer(
                    res_req, context={"now": now_utc}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminDirectReschedulePreviewView(APIView):
    """POST /api/admin/bookings/<booking_id>/direct-reschedule/preview/"""

    permission_classes = [requireAdmin]

    def post(self, request, booking_id: int):
        booking = get_object_or_404(
            Booking.objects.select_related("team", "requester"),
            id=booking_id,
        )
        serializer = RescheduleAvailabilitySerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        try:
            availability = check_reschedule_availability(
                booking=booking,
                target_start=validated["start_time"],
                target_end=validated["end_time"],
                now=now_utc,
                include_private_conflict_details=True,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Direct reschedule preview calculated successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "booking": AdminBookingListSerializer(
                    booking, context={"now": now_utc}
                ).data,
                "availability": availability,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminDirectRescheduleView(APIView):
    """POST /api/admin/bookings/<booking_id>/direct-reschedule/"""

    permission_classes = [requireAdmin]

    def post(self, request, booking_id: int):
        serializer = AdminDirectRescheduleSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        try:
            booking, displaced = admin_direct_reschedule(
                booking_id=booking_id,
                admin_user=request.user,
                target_start=validated["target_start_time"],
                target_end=validated["target_end_time"],
                reason=validated["reason"],
                resolutions=validated.get("resolutions", []),
                preview_hash=validated.get("preview_hash"),
                now=now_utc,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Booking rescheduled successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "booking": AdminBookingListSerializer(
                    booking, context={"now": now_utc}
                ).data,
                "displaced_bookings": AdminBookingListSerializer(
                    displaced, many=True, context={"now": now_utc}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminAssignSlotView(APIView):
    """POST /api/admin/bookings/<booking_id>/assign-slot/"""

    permission_classes = [requireAdmin]

    def post(self, request, booking_id: int):
        serializer = AdminAssignSlotSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        validated = serializer.validated_data
        try:
            booking = assign_awaiting_reschedule_slot(
                booking_id=booking_id,
                admin_user=request.user,
                new_start_time=validated["new_start_time"],
                new_end_time=validated["new_end_time"],
                reason=validated["reason"],
                now=now_utc,
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="New slot assigned and booking confirmed.",
            data={
                "server_time": now_utc.isoformat(),
                "booking": AdminBookingListSerializer(
                    booking, context={"now": now_utc}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminCancelAwaitingView(APIView):
    """POST /api/admin/bookings/<booking_id>/cancel-awaiting/"""

    permission_classes = [requireAdmin]

    def post(self, request, booking_id: int):
        serializer = AdminCancelAwaitingSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        now_utc = timezone.now()
        try:
            booking = cancel_awaiting_reschedule_booking(
                booking_id=booking_id,
                admin_user=request.user,
                reason=serializer.validated_data["reason"],
            )
        except RescheduleRuleError as exc:
            return _reschedule_error_response(exc)

        return api_response(
            status_text="success",
            message="Postponed booking permanently cancelled.",
            data={
                "server_time": now_utc.isoformat(),
                "booking": AdminBookingListSerializer(
                    booking, context={"now": now_utc}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )
