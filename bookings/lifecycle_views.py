from django.conf import settings
from django.db.models import Case, IntegerField, Q, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from accounts.models import User
from accounts.ownership import requireSameTeamOrAdmin
from accounts.permissions import requireAdmin, requireAuth
from bookings.lifecycle_services import (
    LifecycleRuleError,
    approve_extension_request,
    calculate_extension_impact,
    finish_meeting,
    get_global_room_status,
    get_public_room_availability,
    modify_pending_extension,
    reject_extension_request,
    request_meeting_extension,
    serialize_impact_preview,
    start_meeting,
    withdraw_pending_extension,
)
from bookings.models import Booking, MeetingExtensionRequest
from bookings.serializers import (
    AdminBookingListSerializer,
    AdminExtensionApproveSerializer,
    AdminExtensionRejectSerializer,
    AdminExtensionRequestSerializer,
    BookingDetailSerializer,
    MeetingExtensionCreateSerializer,
    MeetingExtensionModifySerializer,
    MeetingExtensionSerializer,
)
from core.responses import api_response


def _policies_payload() -> dict:
    return {
        "extension_presets": list(settings.MEETING_EXTENSION_PRESETS),
        "max_cumulative_extension_minutes": (
            settings.MEETING_MAX_CUMULATIVE_EXTENSION_MINUTES
        ),
        "max_reschedule_delay_minutes": settings.MEETING_MAX_RESCHEDULE_DELAY_MINUTES,
        "ending_soon_minutes": settings.MEETING_ENDING_SOON_MINUTES,
        "reschedule_same_local_day": settings.MEETING_RESCHEDULE_SAME_LOCAL_DAY,
    }


def _lifecycle_error_response(exc: LifecycleRuleError):
    return api_response(
        status_text="error",
        message=str(exc.detail),
        data=exc.extra_data or {},
        status_code=exc.status_code,
    )


class PublicRoomAvailabilityView(APIView):
    """
    GET /api/public/room-availability/
    Read-only anonymous endpoint returning sanitized live room availability.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "public_availability"

    def get(self, request):
        payload = get_public_room_availability()
        response = api_response(
            status_text="success",
            message="Public room availability retrieved successfully.",
            data=payload,
            status_code=status.HTTP_200_OK,
        )
        response["Cache-Control"] = "no-store"
        return response


class CurrentMeetingView(APIView):
    """
    GET /api/bookings/current-meeting/
    Returns server_time, active_meeting, upcoming_meeting, and lifecycle policies.
    """

    permission_classes = [requireAuth]

    def get(self, request):
        user = request.user
        now_utc = timezone.now()

        base_qs = (
            Booking.objects.select_related("team", "requester", "started_by", "finished_by")
            .prefetch_related("extension_requests", "attendances")
            .filter(
                status=Booking.Status.APPROVED,
                actual_finish_time__isnull=True,
                released_early=False,
            )
        )

        if user.role != User.Role.ADMIN:
            if user.team_id is None:
                return api_response(
                    status_text="success",
                    message="Current meeting status retrieved successfully.",
                    data={
                        "server_time": now_utc.isoformat(),
                        "active_meeting": None,
                        "upcoming_meeting": None,
                        "upcoming_meetings": [],
                        "room_status": get_global_room_status(
                            viewer_team_id=None,
                            now=now_utc,
                        ),
                        "policies": _policies_payload(),
                    },
                    status_code=status.HTTP_200_OK,
                )
            base_qs = base_qs.filter(team_id=user.team_id)

        active_booking = (
            base_qs.filter(
                Q(actual_start_time__isnull=False)
                | Q(start_time__lte=now_utc, end_time__gt=now_utc)
            )
            .annotate(
                _is_current_window=Case(
                    When(end_time__gt=now_utc, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
                _is_started=Case(
                    When(actual_start_time__isnull=False, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
            )
            .order_by("_is_current_window", "_is_started", "-start_time")
            .first()
        )

        upcoming_qs = base_qs.filter(
            actual_start_time__isnull=True,
            start_time__gt=now_utc,
        ).order_by("start_time")
        if active_booking is not None:
            upcoming_qs = upcoming_qs.exclude(id=active_booking.id)
        upcoming_list = list(upcoming_qs[:5])
        upcoming_booking = upcoming_list[0] if upcoming_list else None

        ctx = {"now": now_utc, "actor": user}
        return api_response(
            status_text="success",
            message="Current meeting status retrieved successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "active_meeting": (
                    BookingDetailSerializer(active_booking, context=ctx).data
                    if active_booking is not None
                    else None
                ),
                "upcoming_meeting": (
                    BookingDetailSerializer(upcoming_booking, context=ctx).data
                    if upcoming_booking is not None
                    else None
                ),
                "upcoming_meetings": BookingDetailSerializer(
                    upcoming_list, many=True, context=ctx
                ).data,
                "room_status": get_global_room_status(
                    viewer_team_id=user.team_id,
                    now=now_utc,
                ),
                "policies": _policies_payload(),
            },
            status_code=status.HTTP_200_OK,
        )


class StartMeetingView(APIView):
    """POST /api/bookings/<booking_id>/start/"""

    permission_classes = [requireAuth]

    def post(self, request, booking_id: int):
        now_utc = timezone.now()
        try:
            booking = start_meeting(
                booking_id=booking_id,
                actor=request.user,
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        return api_response(
            status_text="success",
            message="Meeting started successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "booking": BookingDetailSerializer(
                    booking, context={"now": now_utc, "actor": request.user}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )


class FinishMeetingView(APIView):
    """POST /api/bookings/<booking_id>/finish/"""

    permission_classes = [requireAuth]

    def post(self, request, booking_id: int):
        now_utc = timezone.now()
        try:
            booking = finish_meeting(
                booking_id=booking_id,
                actor=request.user,
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        msg = (
            "Meeting finished early and room slot released."
            if booking.released_early
            else "Meeting finished successfully."
        )
        return api_response(
            status_text="success",
            message=msg,
            data={
                "server_time": now_utc.isoformat(),
                "booking": BookingDetailSerializer(
                    booking, context={"now": now_utc, "actor": request.user}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )


class BookingExtensionListCreateView(APIView):
    """GET/POST /api/bookings/<booking_id>/extensions/"""

    permission_classes = [requireAuth]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(
            Booking.objects.select_related("team", "requester"),
            id=booking_id,
        )
        requireSameTeamOrAdmin(request.user, booking.team_id)
        extensions = booking.extension_requests.select_related(
            "requester", "decided_by"
        ).order_by("-created_at")

        return api_response(
            status_text="success",
            message="Meeting extension requests retrieved successfully.",
            data={
                "extensions": MeetingExtensionSerializer(extensions, many=True).data,
                "policies": _policies_payload(),
            },
            status_code=status.HTTP_200_OK,
        )

    def post(self, request, booking_id: int):
        serializer = MeetingExtensionCreateSerializer(data=request.data)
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
            booking, ext, impact = request_meeting_extension(
                booking_id=booking_id,
                actor=request.user,
                requested_minutes=validated["requested_minutes"],
                note=validated.get("note", ""),
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        is_auto = ext.approval_mode == MeetingExtensionRequest.ApprovalMode.AUTO
        msg = (
            "Meeting extended automatically with no schedule conflicts."
            if is_auto
            else "Extension request submitted for admin approval."
        )
        return api_response(
            status_text="success",
            message=msg,
            data={
                "server_time": now_utc.isoformat(),
                "auto_approved": is_auto,
                "extension": MeetingExtensionSerializer(ext).data,
                "booking": BookingDetailSerializer(
                    booking, context={"now": now_utc}
                ).data,
                "impact_preview": serialize_impact_preview(impact),
            },
            status_code=status.HTTP_201_CREATED,
        )


class BookingExtensionModifyView(APIView):
    """PATCH /api/bookings/<booking_id>/extensions/<extension_id>/"""

    permission_classes = [requireAuth]

    def patch(self, request, booking_id: int, extension_id: int):
        serializer = MeetingExtensionModifySerializer(data=request.data)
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
            booking, ext, impact = modify_pending_extension(
                booking_id=booking_id,
                extension_id=extension_id,
                actor=request.user,
                requested_minutes=validated["requested_minutes"],
                note=validated.get("note"),
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        is_auto = ext.approval_mode == MeetingExtensionRequest.ApprovalMode.AUTO
        msg = (
            "Extension updated and auto-approved with no schedule conflicts."
            if is_auto
            else "Pending extension request updated successfully."
        )
        return api_response(
            status_text="success",
            message=msg,
            data={
                "server_time": now_utc.isoformat(),
                "auto_approved": is_auto,
                "extension": MeetingExtensionSerializer(ext).data,
                "booking": BookingDetailSerializer(
                    booking, context={"now": now_utc}
                ).data,
                "impact_preview": serialize_impact_preview(impact),
            },
            status_code=status.HTTP_200_OK,
        )


class BookingExtensionWithdrawView(APIView):
    """POST /api/bookings/<booking_id>/extensions/<extension_id>/withdraw/"""

    permission_classes = [requireAuth]

    def post(self, request, booking_id: int, extension_id: int):
        now_utc = timezone.now()
        try:
            ext = withdraw_pending_extension(
                booking_id=booking_id,
                extension_id=extension_id,
                actor=request.user,
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        return api_response(
            status_text="success",
            message="Extension request withdrawn successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "extension": MeetingExtensionSerializer(ext).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminExtensionRequestListView(APIView):
    """GET /api/admin/extension-requests/"""

    permission_classes = [requireAdmin]

    def get(self, request):
        now_utc = timezone.now()
        queryset = (
            MeetingExtensionRequest.objects.select_related(
                "booking",
                "booking__team",
                "booking__requester",
                "requester",
                "decided_by",
            )
            .prefetch_related("booking__extension_requests")
            .order_by("-created_at")
        )

        status_param = request.query_params.get("status")
        if status_param:
            status_upper = status_param.strip().upper()
            valid_statuses = {
                choice[0] for choice in MeetingExtensionRequest.Status.choices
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

        serialized = AdminExtensionRequestSerializer(
            queryset,
            many=True,
            context={"now": now_utc},
        ).data

        return api_response(
            status_text="success",
            message="Extension requests retrieved successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "count": len(serialized),
                "extension_requests": serialized,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminExtensionPreviewView(APIView):
    """GET /api/admin/extension-requests/<extension_id>/preview/"""

    permission_classes = [requireAdmin]

    def get(self, request, extension_id: int):
        now_utc = timezone.now()
        ext = get_object_or_404(
            MeetingExtensionRequest.objects.select_related(
                "booking",
                "booking__team",
                "booking__requester",
                "requester",
                "decided_by",
            ),
            id=extension_id,
        )
        try:
            impact = calculate_extension_impact(
                booking=ext.booking,
                additional_minutes=ext.requested_minutes,
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        return api_response(
            status_text="success",
            message="Extension impact preview calculated successfully.",
            data={
                "server_time": now_utc.isoformat(),
                "extension_request": AdminExtensionRequestSerializer(
                    ext, context={"now": now_utc}
                ).data,
                "impact_preview": serialize_impact_preview(impact),
            },
            status_code=status.HTTP_200_OK,
        )


class AdminExtensionApproveView(APIView):
    """POST /api/admin/extension-requests/<extension_id>/approve/"""

    permission_classes = [requireAdmin]

    def post(self, request, extension_id: int):
        serializer = AdminExtensionApproveSerializer(data=request.data)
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
            ext, impact = approve_extension_request(
                extension_id=extension_id,
                admin_user=request.user,
                decision_note=validated.get("decision_note", ""),
                preview_hash=validated.get("preview_hash"),
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        rescheduled = [s.booking for s in impact.shifts]
        booking = ext.booking
        return api_response(
            status_text="success",
            message=(
                f"Extension approved and {len(rescheduled)} downstream "
                "meeting(s) rescheduled."
                if rescheduled
                else "Extension approved successfully."
            ),
            data={
                "server_time": now_utc.isoformat(),
                "extension_request": AdminExtensionRequestSerializer(
                    ext, context={"now": now_utc}
                ).data,
                "booking": AdminBookingListSerializer(
                    booking, context={"now": now_utc}
                ).data,
                "rescheduled_bookings": AdminBookingListSerializer(
                    rescheduled, many=True, context={"now": now_utc}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminExtensionRejectView(APIView):
    """POST /api/admin/extension-requests/<extension_id>/reject/"""

    permission_classes = [requireAdmin]

    def post(self, request, extension_id: int):
        serializer = AdminExtensionRejectSerializer(data=request.data)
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
            ext = reject_extension_request(
                extension_id=extension_id,
                admin_user=request.user,
                decision_note=validated["decision_note"],
                now=now_utc,
            )
        except LifecycleRuleError as exc:
            return _lifecycle_error_response(exc)

        return api_response(
            status_text="success",
            message="Extension request rejected.",
            data={
                "server_time": now_utc.isoformat(),
                "extension_request": AdminExtensionRequestSerializer(
                    ext, context={"now": now_utc}
                ).data,
            },
            status_code=status.HTTP_200_OK,
        )
