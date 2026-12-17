from django.db import transaction
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.views import APIView

from accounts.permissions import requireAuth
from bookings.models import Notification
from core.responses import api_response


class NotificationSerializer(serializers.ModelSerializer):
    booking_id = serializers.IntegerField(read_only=True, allow_null=True)
    registration_request_id = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta:
        model = Notification
        fields = (
            "id",
            "notification_type",
            "title",
            "message",
            "booking_id",
            "registration_request_id",
            "is_read",
            "created_at",
            "read_at",
        )
        read_only_fields = fields


def _parse_bounded_int(
    raw_value: str | None,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    if raw_value is None:
        return default
    try:
        parsed = int(raw_value)
    except ValueError:
        return default
    return max(minimum, min(parsed, maximum))


class NotificationListView(APIView):
    """
    GET /api/notifications/
    Return the authenticated user's notifications (newest first) and unread count.
    """

    permission_classes = [requireAuth]

    def get(self, request):
        limit = _parse_bounded_int(
            request.query_params.get("limit"),
            default=20,
            minimum=1,
            maximum=50,
        )
        offset = _parse_bounded_int(
            request.query_params.get("offset"),
            default=0,
            minimum=0,
            maximum=10000,
        )

        base_qs = Notification.objects.filter(
            recipient=request.user,
        )
        total_count = base_qs.count()
        unread_count = base_qs.filter(is_read=False).count()

        page_qs = base_qs.order_by("-created_at", "-id")[
            offset : offset + limit
        ]
        serialized = NotificationSerializer(page_qs, many=True).data

        return api_response(
            status_text="success",
            message="Notifications retrieved successfully.",
            data={
                "count": len(serialized),
                "total_count": total_count,
                "unread_count": unread_count,
                "notifications": serialized,
            },
            status_code=status.HTTP_200_OK,
        )


class NotificationMarkReadView(APIView):
    """
    PATCH /api/notifications/<id>/read/
    Idempotently mark a single notification belonging to the current user as read.
    """

    permission_classes = [requireAuth]

    @transaction.atomic
    def patch(self, request, notification_id: int):
        notification = (
            Notification.objects.select_for_update()
            .filter(id=notification_id, recipient=request.user)
            .first()
        )

        if notification is None:
            return api_response(
                status_text="error",
                message="Notification not found.",
                data={},
                status_code=status.HTTP_404_NOT_FOUND,
            )

        if not notification.is_read:
            notification.is_read = True
            notification.read_at = timezone.now()
            notification.save(update_fields=["is_read", "read_at"])

        unread_count = Notification.objects.filter(
            recipient=request.user,
            is_read=False,
        ).count()

        return api_response(
            status_text="success",
            message="Notification marked as read.",
            data={
                "notification": NotificationSerializer(notification).data,
                "unread_count": unread_count,
            },
            status_code=status.HTTP_200_OK,
        )


class NotificationMarkAllReadView(APIView):
    """
    PATCH /api/notifications/read-all/
    Mark all unread notifications belonging to the current user as read.
    """

    permission_classes = [requireAuth]

    @transaction.atomic
    def patch(self, request):
        now = timezone.now()
        updated_count = Notification.objects.filter(
            recipient=request.user,
            is_read=False,
        ).update(is_read=True, read_at=now)

        return api_response(
            status_text="success",
            message="All notifications marked as read.",
            data={
                "updated_count": updated_count,
                "unread_count": 0,
            },
            status_code=status.HTTP_200_OK,
        )
