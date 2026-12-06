from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone

from django.db.models import Q
from django.utils.dateparse import parse_date
from rest_framework import serializers, status
from rest_framework.views import APIView

from accounts.permissions import requireAdmin
from bookings.models import BookingAuditLog
from core.responses import api_response

DHAKA_TZ = dt_timezone(timedelta(hours=6))


class AdminAuditLogSerializer(serializers.ModelSerializer):
    booking_id = serializers.IntegerField(read_only=True)
    booking_purpose = serializers.CharField(
        source="booking.purpose",
        read_only=True,
        allow_null=True,
    )
    booking_team_name = serializers.CharField(
        source="booking.team.name",
        read_only=True,
        allow_null=True,
    )
    actor = serializers.SerializerMethodField()
    extension_request_id = serializers.IntegerField(read_only=True, allow_null=True)
    reschedule_request_id = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta:
        model = BookingAuditLog
        fields = (
            "id",
            "booking_id",
            "booking_purpose",
            "booking_team_name",
            "actor",
            "action",
            "previous_status",
            "new_status",
            "previous_start_time",
            "previous_end_time",
            "updated_start_time",
            "updated_end_time",
            "original_start_time",
            "original_end_time",
            "duration_delta_minutes",
            "extension_request_id",
            "reschedule_request_id",
            "related_booking_id",
            "correlation_id",
            "reason",
            "created_at",
        )
        read_only_fields = fields

    def get_actor(self, obj: BookingAuditLog):
        if obj.actor is None:
            return None
        return {
            "id": obj.actor.id,
            "username": obj.actor.username,
            "first_name": obj.actor.first_name,
            "last_name": obj.actor.last_name,
        }


def _parse_iso_date(raw: str):
    try:
        return parse_date(raw)
    except ValueError:
        return None


def _parse_positive_int(raw: str | None, field_name: str):
    if raw is None or raw == "":
        return None, None
    if not raw.isdigit() or int(raw) < 1:
        return None, f"Invalid {field_name}. Expected a positive integer."
    return int(raw), None


def _parse_pagination_int(
    raw: str | None,
    *,
    field_name: str,
    default: int,
    minimum: int,
    maximum: int,
):
    if raw is None or raw == "":
        return default, None
    try:
        value = int(raw)
    except ValueError:
        return None, f"Invalid {field_name}. Expected an integer."
    if value < minimum or value > maximum:
        return (
            None,
            f"Invalid {field_name}. Expected between {minimum} and {maximum}.",
        )
    return value, None


class AdminAuditLogListView(APIView):
    """
    GET /api/admin/audit-logs/
    Read-only ADMIN endpoint returning persisted BookingAuditLog records.
    """

    permission_classes = [requireAdmin]
    http_method_names = ["get", "head", "options"]

    def get(self, request):
        queryset = BookingAuditLog.objects.select_related(
            "booking",
            "booking__team",
            "actor",
        ).order_by("-created_at", "-id")

        action_param = request.query_params.get("action")
        if action_param:
            action_upper = action_param.strip().upper()
            valid_actions = {
                choice[0] for choice in BookingAuditLog.Action.choices
            }
            if action_upper not in valid_actions:
                allowed = ", ".join(sorted(valid_actions))
                return api_response(
                    status_text="error",
                    message=f"Invalid action filter. Allowed values: {allowed}.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(action=action_upper)

        booking_id, err = _parse_positive_int(
            request.query_params.get("booking_id"),
            "booking_id",
        )
        if err:
            return api_response(
                status_text="error",
                message=err,
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if booking_id is not None:
            queryset = queryset.filter(booking_id=booking_id)

        actor_id, err = _parse_positive_int(
            request.query_params.get("actor_id"),
            "actor_id",
        )
        if err:
            return api_response(
                status_text="error",
                message=err,
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if actor_id is not None:
            queryset = queryset.filter(actor_id=actor_id)

        start_date_str = request.query_params.get("start_date")
        end_date_str = request.query_params.get("end_date")
        start_date = None
        end_date = None

        if start_date_str:
            start_date = _parse_iso_date(start_date_str)
            if start_date is None:
                return api_response(
                    status_text="error",
                    message="Invalid start_date format. Expected YYYY-MM-DD.",
                    data={},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        if end_date_str:
            end_date = _parse_iso_date(end_date_str)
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
                tzinfo=DHAKA_TZ,
            )
            queryset = queryset.filter(created_at__gte=range_start)

        if end_date:
            range_end = datetime.combine(
                end_date + timedelta(days=1),
                time.min,
                tzinfo=DHAKA_TZ,
            )
            queryset = queryset.filter(created_at__lt=range_end)

        search_param = request.query_params.get("search")
        if search_param and search_param.strip():
            term = search_param.strip()
            search_q = (
                Q(booking__purpose__icontains=term)
                | Q(booking__team__name__icontains=term)
                | Q(actor__username__icontains=term)
                | Q(actor__first_name__icontains=term)
                | Q(actor__last_name__icontains=term)
                | Q(reason__icontains=term)
            )
            if term.isdigit():
                search_q |= Q(booking_id=int(term))
            queryset = queryset.filter(search_q)

        limit, err = _parse_pagination_int(
            request.query_params.get("limit"),
            field_name="limit",
            default=20,
            minimum=1,
            maximum=50,
        )
        if err:
            return api_response(
                status_text="error",
                message=err,
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        offset, err = _parse_pagination_int(
            request.query_params.get("offset"),
            field_name="offset",
            default=0,
            minimum=0,
            maximum=100000,
        )
        if err:
            return api_response(
                status_text="error",
                message=err,
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        total_count = queryset.count()
        page_qs = queryset[offset : offset + limit]
        serialized = AdminAuditLogSerializer(page_qs, many=True).data

        return api_response(
            status_text="success",
            message="Audit logs retrieved successfully.",
            data={
                "count": len(serialized),
                "total_count": total_count,
                "limit": limit,
                "offset": offset,
                "audit_logs": serialized,
            },
            status_code=status.HTTP_200_OK,
        )
