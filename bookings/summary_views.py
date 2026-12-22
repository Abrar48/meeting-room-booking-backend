from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView

from accounts.permissions import requireAdmin
from bookings.models import Booking, MeetingSummary
from bookings.summary_services import (
    SummaryError,
    collect_source_notes,
    evaluate_summary_eligibility,
    generate_booking_summary,
    serialize_summary_response,
)
from core.responses import api_response


def _no_store(response):
    response["Cache-Control"] = "private, no-store"
    return response


class AdminBookingSummaryView(APIView):
    """GET /api/admin/bookings/<booking_id>/summary/

    Read-only ADMIN endpoint retrieving saved summary status & metadata.
    Makes zero AI provider calls.
    """

    permission_classes = [requireAdmin]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(Booking, pk=booking_id)
        now_utc = timezone.now()
        summary = MeetingSummary.objects.filter(booking=booking).first()
        eligibility = evaluate_summary_eligibility(booking, now=now_utc)
        sources = collect_source_notes(booking)
        data = serialize_summary_response(
            booking,
            summary,
            eligibility=eligibility,
            current_fingerprint=sources["fingerprint"],
            cached=False,
        )
        return _no_store(
            api_response(
                status_text="success",
                message="Meeting summary status retrieved successfully.",
                data=data,
                status_code=status.HTTP_200_OK,
            )
        )


class AdminBookingSummaryGenerateView(APIView):
    """POST /api/admin/bookings/<booking_id>/summary/generate/

    ADMIN-only endpoint triggering generation (or returning matching saved summary).
    """

    permission_classes = [requireAdmin]

    def post(self, request, booking_id: int):
        try:
            data, http_status = generate_booking_summary(
                booking_id=booking_id,
                actor=request.user,
            )
        except SummaryError as exc:
            return _no_store(
                api_response(
                    status_text="error",
                    message=exc.message,
                    data={"error_code": exc.code},
                    status_code=exc.http_status,
                )
            )

        message = (
            "Existing matching meeting summary retrieved."
            if data.get("cached")
            else "AI meeting summary generated successfully."
        )
        return _no_store(
            api_response(
                status_text="success",
                message=message,
                data=data,
                status_code=http_status,
            )
        )
