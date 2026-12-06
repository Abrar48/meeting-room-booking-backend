from django.db.models import Count
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import requireAdmin, requireAuth
from bookings.email_services import (
    ALLOWED_REMINDER_LEADS,
    get_or_create_email_reminder_settings,
)
from bookings.models import EmailOutboxJob


class AdminEmailSettingsView(APIView):
    """GET / PUT / PATCH /api/admin/email-settings/"""

    permission_classes = [requireAuth, requireAdmin]

    def get(self, request):
        cfg = get_or_create_email_reminder_settings()
        return Response(
            {
                "status": "success",
                "data": {
                    "reminders_enabled": cfg.reminders_enabled,
                    "lead_minutes": cfg.lead_minutes,
                    "allowed_lead_minutes": list(ALLOWED_REMINDER_LEADS),
                    "catchup_window_minutes": cfg.catchup_window_minutes,
                },
            },
            status=status.HTTP_200_OK,
        )

    def put(self, request):
        return self._update(request)

    def patch(self, request):
        return self._update(request)

    def _update(self, request):
        cfg = get_or_create_email_reminder_settings()
        data = request.data
        if "reminders_enabled" in data:
            cfg.reminders_enabled = bool(data["reminders_enabled"])
        if "lead_minutes" in data:
            raw_leads = data["lead_minutes"]
            if not isinstance(raw_leads, list):
                return Response(
                    {"status": "error", "message": "lead_minutes must be a list of integers."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            clean_leads = sorted({int(x) for x in raw_leads}, reverse=True)
            if any(x not in ALLOWED_REMINDER_LEADS for x in clean_leads):
                return Response(
                    {
                        "status": "error",
                        "message": (
                    f"Allowed reminder lead times (minutes): {list(ALLOWED_REMINDER_LEADS)}."
                ),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            cfg.lead_minutes = clean_leads
        if "catchup_window_minutes" in data:
            cw = int(data["catchup_window_minutes"])
            if cw < 1 or cw > 120:
                return Response(
                    {
                        "status": "error",
                        "message": "catchup_window_minutes must be between 1 and 120.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            cfg.catchup_window_minutes = cw
        cfg.updated_by = request.user
        cfg.save()
        return self.get(request)


class AdminEmailDeliveryStatusView(APIView):
    """GET /api/admin/email-status/"""

    permission_classes = [requireAuth, requireAdmin]

    def get(self, request):
        counts_raw = EmailOutboxJob.objects.values("status").annotate(total=Count("id"))
        counts = {s: 0 for s in EmailOutboxJob.Status.values}
        for row in counts_raw:
            counts[row["status"]] = row["total"]

        recent_failures = list(
            EmailOutboxJob.objects.filter(status=EmailOutboxJob.Status.FAILED)
            .order_by("-updated_at")[:10]
            .values("id", "event_type", "attempts", "last_error", "updated_at")
        )
        return Response(
            {
                "status": "success",
                "data": {
                    "counts": counts,
                    "total_jobs": sum(counts.values()),
                    "recent_failures": recent_failures,
                },
            },
            status=status.HTTP_200_OK,
        )


class UserEmailPreferenceView(APIView):
    """GET / PATCH /api/auth/email-preferences/"""

    permission_classes = [requireAuth]

    def get(self, request):
        return Response(
            {
                "status": "success",
                "data": {"email_reminders_enabled": request.user.email_reminders_enabled},
            },
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        if "email_reminders_enabled" not in request.data:
            return Response(
                {"status": "error", "message": "email_reminders_enabled is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.user.email_reminders_enabled = bool(request.data["email_reminders_enabled"])
        request.user.save(update_fields=["email_reminders_enabled"])
        return self.get(request)
