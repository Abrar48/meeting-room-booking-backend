from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import requireAdmin, requireAuth
from bookings.handwritten_services import (
    HandwrittenImageError,
    get_handwritten_limits,
    validate_and_normalize_image,
)
from bookings.models import Booking, HandwrittenMeetingNote
from bookings.note_services import (
    evaluate_note_edit_eligibility,
    get_notes_max_length,
)
from bookings.note_views import (
    _is_authorized_for_booking,
    _no_store,
    _parse_bounded_int,
)
from bookings.ocr_services import OcrError, run_handwritten_note_ocr
from core.responses import api_response


def _serialize_metadata(note: HandwrittenMeetingNote, *, include_author: bool = False) -> dict:
    data = {
        "id": note.id,
        "booking_id": note.booking_id,
        "author_id": note.author_id,
        "page_number": note.page_number,
        "content_type": note.content_type,
        "original_filename": note.original_filename,
        "size_bytes": note.size_bytes,
        "width": note.width,
        "height": note.height,
        "ocr_draft_text": note.ocr_draft_text,
        "reviewed_text": note.reviewed_text,
        "review_status": note.review_status,
        "revision": note.revision,
        "confirmed_at": note.confirmed_at.isoformat() if note.confirmed_at else None,
        "ocr_status": note.ocr_status,
        "ocr_attempt_started_at": (
            note.ocr_attempt_started_at.isoformat() if note.ocr_attempt_started_at else None
        ),
        "ocr_attempt_completed_at": (
            note.ocr_attempt_completed_at.isoformat() if note.ocr_attempt_completed_at else None
        ),
        "ocr_provider": note.ocr_provider,
        "ocr_model_name": note.ocr_model_name,
        "ocr_prompt_version": note.ocr_prompt_version,
        "ocr_usage_metadata": note.ocr_usage_metadata,
        "ocr_last_error_code": note.ocr_last_error_code or None,
        "ocr_last_error_message": note.ocr_last_error_message or None,
        "created_at": note.created_at.isoformat(),
        "updated_at": note.updated_at.isoformat(),
    }
    if include_author:
        if note.author is None:
            data["author"] = {
                "id": None,
                "username": "Deleted User",
                "first_name": "Deleted",
                "last_name": "User",
            }
        else:
            data["author"] = {
                "id": note.author.id,
                "username": note.author.username,
                "first_name": note.author.first_name,
                "last_name": note.author.last_name,
            }
    return data


def _build_image_response(note: HandwrittenMeetingNote) -> HttpResponse:
    ext = "png" if note.content_type == "image/png" else "jpg"
    resp = HttpResponse(bytes(note.image_data), content_type=note.content_type)
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Content-Disposition"] = f'inline; filename="handwritten-note-{note.id}.{ext}"'
    return resp


class _NoStoreAPIView(APIView):
    """Ensures every response (including DRF 401/403/404/405) sets private, no-store."""

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class HandwrittenReviewSerializer(serializers.Serializer):
    ALLOWED_FIELDS = frozenset({"reviewed_text", "confirm", "expected_revision"})

    reviewed_text = serializers.CharField(
        required=True,
        allow_blank=True,
        trim_whitespace=False,
    )
    confirm = serializers.BooleanField(required=False, default=False)
    expected_revision = serializers.IntegerField(required=True, min_value=1)

    def validate(self, attrs):
        if isinstance(self.initial_data, dict):
            disallowed = sorted(set(self.initial_data.keys()) - self.ALLOWED_FIELDS)
            if disallowed:
                raise serializers.ValidationError(
                    {field: ["This field cannot be set directly."] for field in disallowed}
                )

        text = attrs["reviewed_text"]
        max_len = get_notes_max_length()
        if len(text) > max_len:
            raise serializers.ValidationError(
                {
                    "reviewed_text": [
                        f"Reviewed text cannot exceed {max_len} characters (received {len(text)})."
                    ]
                }
            )
        if attrs["confirm"] and not text.strip():
            raise serializers.ValidationError(
                {
                    "reviewed_text": [
                        "Non-empty reviewed text is required to confirm this handwritten note."
                    ]
                }
            )
        return attrs


class MemberHandwrittenNoteListCreateView(_NoStoreAPIView):
    """
    GET /api/bookings/<booking_id>/handwritten-notes/
    POST /api/bookings/<booking_id>/handwritten-notes/
    """

    permission_classes = [requireAuth]
    parser_classes = [MultiPartParser]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(Booking.objects.select_related("team"), pk=booking_id)
        if not _is_authorized_for_booking(request.user, booking):
            return _no_store(
                api_response(
                    status_text="error",
                    message=(
                        "You do not have permission to access handwritten notes for this booking."
                    ),
                    data={},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        notes = (
            HandwrittenMeetingNote.objects.defer("image_data")
            .filter(booking=booking, author=request.user)
            .order_by("page_number", "created_at", "id")
        )
        eligibility = evaluate_note_edit_eligibility(booking, now=timezone.now())
        limits = get_handwritten_limits()
        serialized = [_serialize_metadata(n) for n in notes]

        return _no_store(
            api_response(
                status_text="success",
                message="Handwritten meeting notes retrieved successfully.",
                data={
                    "booking_id": booking.id,
                    "count": len(serialized),
                    "notes": serialized,
                    "eligibility": eligibility,
                    "limits": {
                        "max_upload_bytes": limits["max_upload_bytes"],
                        "max_stored_bytes": limits["max_stored_bytes"],
                        "max_pixels": limits["max_pixels"],
                        "max_pages_per_member": limits["max_pages_per_member"],
                        "max_reviewed_text_length": get_notes_max_length(),
                    },
                },
                status_code=status.HTTP_200_OK,
            )
        )

    def post(self, request, booking_id: int):
        # Reject mass-assignment attempts of protected fields
        allowed_upload_fields = {"image"}
        disallowed = sorted(set(request.data.keys()) - allowed_upload_fields)
        if disallowed:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Validation failed.",
                    data={field: ["This field cannot be set directly."] for field in disallowed},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            )

        uploaded = request.FILES.get("image")
        try:
            normalized = validate_and_normalize_image(uploaded)
        except HandwrittenImageError as exc:
            return _no_store(
                api_response(
                    status_text="error",
                    message=exc.message,
                    data={"error_code": exc.code},
                    status_code=exc.http_status,
                )
            )

        limits = get_handwritten_limits()
        max_pages = limits["max_pages_per_member"]

        try:
            with transaction.atomic():
                booking = (
                    Booking.objects.select_for_update()
                    .select_related("team")
                    .filter(pk=booking_id)
                    .first()
                )
                if booking is None:
                    return _no_store(
                        api_response(
                            status_text="error",
                            message="Booking not found.",
                            data={},
                            status_code=status.HTTP_404_NOT_FOUND,
                        )
                    )

                if not _is_authorized_for_booking(request.user, booking):
                    return _no_store(
                        api_response(
                            status_text="error",
                            message="You do not have permission to upload notes for this booking.",
                            data={},
                            status_code=status.HTTP_403_FORBIDDEN,
                        )
                    )

                now_utc = timezone.now()
                eligibility = evaluate_note_edit_eligibility(booking, now=now_utc)
                if not eligibility["can_edit"]:
                    return _no_store(
                        api_response(
                            status_text="error",
                            message=eligibility["blocked_reason"]
                            or "Handwritten note upload is not available.",
                            data={"eligibility": eligibility},
                            status_code=status.HTTP_409_CONFLICT,
                        )
                    )

                existing_qs = HandwrittenMeetingNote.objects.select_for_update().filter(
                    booking=booking, author=request.user
                )
                existing_pages = list(existing_qs.values_list("page_number", flat=True))
                if len(existing_pages) >= max_pages:
                    return _no_store(
                        api_response(
                            status_text="error",
                            message=(
                                f"Maximum of {max_pages} handwritten pages per booking "
                                "has been reached."
                            ),
                            data={"error_code": "MAX_PAGES_REACHED"},
                            status_code=status.HTTP_409_CONFLICT,
                        )
                    )

                used_pages = set(existing_pages)
                next_page = next(p for p in range(1, max_pages + 1) if p not in used_pages)
                note = HandwrittenMeetingNote.objects.create(
                    booking=booking,
                    author=request.user,
                    page_number=next_page,
                    image_data=normalized.data,
                    content_type=normalized.content_type,
                    original_filename=normalized.safe_filename,
                    size_bytes=normalized.size_bytes,
                    width=normalized.width,
                    height=normalized.height,
                    ocr_draft_text="",
                    reviewed_text="",
                    review_status=HandwrittenMeetingNote.ReviewStatus.UNVERIFIED,
                    revision=1,
                    confirmed_at=None,
                )
        except IntegrityError:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Concurrent upload conflict. Please retry.",
                    data={"error_code": "CONCURRENT_UPLOAD_CONFLICT"},
                    status_code=status.HTTP_409_CONFLICT,
                )
            )

        return _no_store(
            api_response(
                status_text="success",
                message="Handwritten meeting note uploaded successfully.",
                data={
                    "booking_id": booking.id,
                    "note": _serialize_metadata(note),
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_201_CREATED,
            )
        )


class MemberHandwrittenNoteDetailView(_NoStoreAPIView):
    """DELETE /api/bookings/<booking_id>/handwritten-notes/<note_id>/"""

    permission_classes = [requireAuth]

    def delete(self, request, booking_id: int, note_id: int):
        if request.user.role == User.Role.ADMIN:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Administrators cannot delete member handwritten notes.",
                    data={"error_code": "ADMIN_READ_ONLY"},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        with transaction.atomic():
            booking = (
                Booking.objects.select_for_update()
                .select_related("team")
                .filter(pk=booking_id)
                .first()
            )
            if booking is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Booking not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            if not _is_authorized_for_booking(request.user, booking):
                return _no_store(
                    api_response(
                        status_text="error",
                        message="You do not have permission to delete notes for this booking.",
                        data={},
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                )

            now_utc = timezone.now()
            eligibility = evaluate_note_edit_eligibility(booking, now=now_utc)
            if not eligibility["can_edit"]:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=eligibility["blocked_reason"]
                        or "Handwritten note deletion is not available.",
                        data={"eligibility": eligibility},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            note = (
                HandwrittenMeetingNote.objects.defer("image_data")
                .select_for_update()
                .filter(pk=note_id, booking_id=booking.id, author_id=request.user.id)
                .first()
            )
            if note is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Handwritten note not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            if (
                note.ocr_status == HandwrittenMeetingNote.OcrStatus.PROCESSING
                and note.ocr_lease_expires_at is not None
                and note.ocr_lease_expires_at > now_utc
            ):
                return _no_store(
                    api_response(
                        status_text="error",
                        message=(
                            "Cannot delete this handwritten note while OCR extraction "
                            "is in progress."
                        ),
                        data={"error_code": "OCR_IN_PROGRESS"},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            deleted_id = note.id
            deleted_page = note.page_number
            note.delete()

        return _no_store(
            api_response(
                status_text="success",
                message="Handwritten meeting note deleted successfully.",
                data={
                    "booking_id": booking.id,
                    "deleted_note_id": deleted_id,
                    "page_number": deleted_page,
                },
                status_code=status.HTTP_200_OK,
            )
        )


class MemberHandwrittenNoteImageView(_NoStoreAPIView):
    """
    GET /api/bookings/<booking_id>/handwritten-notes/<note_id>/image/
    PUT /api/bookings/<booking_id>/handwritten-notes/<note_id>/image/
    """

    permission_classes = [requireAuth]
    parser_classes = [MultiPartParser]

    def get(self, request, booking_id: int, note_id: int):
        booking = get_object_or_404(Booking.objects.select_related("team"), pk=booking_id)
        if not _is_authorized_for_booking(request.user, booking):
            return _no_store(
                api_response(
                    status_text="error",
                    message="You do not have permission to access this image.",
                    data={},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        note = HandwrittenMeetingNote.objects.filter(
            pk=note_id, booking_id=booking.id, author_id=request.user.id
        ).first()
        if note is None:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Handwritten note not found.",
                    data={},
                    status_code=status.HTTP_404_NOT_FOUND,
                )
            )

        return _build_image_response(note)

    def put(self, request, booking_id: int, note_id: int):
        if request.user.role == User.Role.ADMIN:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Administrators cannot replace member handwritten notes.",
                    data={"error_code": "ADMIN_READ_ONLY"},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        allowed_fields = {"image", "expected_revision"}
        disallowed = sorted(set(request.data.keys()) - allowed_fields)
        if disallowed:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Validation failed.",
                    data={field: ["This field cannot be set directly."] for field in disallowed},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            )

        expected_revision = None
        raw_rev = request.data.get("expected_revision")
        if raw_rev is not None and str(raw_rev).strip() != "":
            try:
                expected_revision = int(raw_rev)
            except (TypeError, ValueError):
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Validation failed.",
                        data={"expected_revision": ["Must be a positive integer."]},
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                )
            if expected_revision < 1:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Validation failed.",
                        data={"expected_revision": ["Must be a positive integer."]},
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                )

        uploaded = request.FILES.get("image")
        try:
            normalized = validate_and_normalize_image(uploaded)
        except HandwrittenImageError as exc:
            return _no_store(
                api_response(
                    status_text="error",
                    message=exc.message,
                    data={"error_code": exc.code},
                    status_code=exc.http_status,
                )
            )

        with transaction.atomic():
            booking = (
                Booking.objects.select_for_update()
                .select_related("team")
                .filter(pk=booking_id)
                .first()
            )
            if booking is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Booking not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            if not _is_authorized_for_booking(request.user, booking):
                return _no_store(
                    api_response(
                        status_text="error",
                        message="You do not have permission to replace notes for this booking.",
                        data={},
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                )

            now_utc = timezone.now()
            eligibility = evaluate_note_edit_eligibility(booking, now=now_utc)
            if not eligibility["can_edit"]:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=eligibility["blocked_reason"]
                        or "Handwritten note replacement is not available.",
                        data={"eligibility": eligibility},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            note = (
                HandwrittenMeetingNote.objects.select_for_update()
                .filter(pk=note_id, booking_id=booking.id, author_id=request.user.id)
                .first()
            )
            if note is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Handwritten note not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            if (
                note.ocr_status == HandwrittenMeetingNote.OcrStatus.PROCESSING
                and note.ocr_lease_expires_at is not None
                and note.ocr_lease_expires_at > now_utc
            ):
                return _no_store(
                    api_response(
                        status_text="error",
                        message=(
                            "Cannot replace this handwritten note while OCR extraction "
                            "is in progress."
                        ),
                        data={"error_code": "OCR_IN_PROGRESS"},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            if expected_revision is not None and expected_revision != note.revision:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=(
                            "This handwritten note was updated in another session. "
                            "Please refresh before replacing the photo."
                        ),
                        data={"current_revision": note.revision},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            # Replace image and strictly reset OCR + human review state
            note.image_data = normalized.data
            note.content_type = normalized.content_type
            note.original_filename = normalized.safe_filename
            note.size_bytes = normalized.size_bytes
            note.width = normalized.width
            note.height = normalized.height
            note.ocr_draft_text = ""
            note.ocr_status = HandwrittenMeetingNote.OcrStatus.NOT_REQUESTED
            note.ocr_attempt_id = None
            note.ocr_attempt_started_at = None
            note.ocr_attempt_completed_at = None
            note.ocr_lease_expires_at = None
            note.ocr_provider = ""
            note.ocr_model_name = ""
            note.ocr_prompt_version = ""
            note.ocr_usage_metadata = {}
            note.ocr_last_error_code = ""
            note.ocr_last_error_message = ""
            note.reviewed_text = ""
            note.review_status = HandwrittenMeetingNote.ReviewStatus.UNVERIFIED
            note.confirmed_at = None
            note.revision += 1
            note.save(
                update_fields=[
                    "image_data",
                    "content_type",
                    "original_filename",
                    "size_bytes",
                    "width",
                    "height",
                    "ocr_draft_text",
                    "ocr_status",
                    "ocr_attempt_id",
                    "ocr_attempt_started_at",
                    "ocr_attempt_completed_at",
                    "ocr_lease_expires_at",
                    "ocr_provider",
                    "ocr_model_name",
                    "ocr_prompt_version",
                    "ocr_usage_metadata",
                    "ocr_last_error_code",
                    "ocr_last_error_message",
                    "reviewed_text",
                    "review_status",
                    "confirmed_at",
                    "revision",
                    "updated_at",
                ]
            )

        return _no_store(
            api_response(
                status_text="success",
                message=(
                    "Handwritten meeting note photo replaced. "
                    "Previous OCR draft and review status were reset to UNVERIFIED."
                ),
                data={
                    "booking_id": booking.id,
                    "note": _serialize_metadata(note),
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_200_OK,
            )
        )


class MemberHandwrittenNoteReviewView(_NoStoreAPIView):
    """PUT /api/bookings/<booking_id>/handwritten-notes/<note_id>/review/"""

    permission_classes = [requireAuth]
    parser_classes = [JSONParser]

    def put(self, request, booking_id: int, note_id: int):
        serializer = HandwrittenReviewSerializer(data=request.data)
        if not serializer.is_valid():
            return _no_store(
                api_response(
                    status_text="error",
                    message="Validation failed.",
                    data=serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            )

        reviewed_text = serializer.validated_data["reviewed_text"]
        confirm = serializer.validated_data["confirm"]
        expected_revision = serializer.validated_data["expected_revision"]

        with transaction.atomic():
            booking = (
                Booking.objects.select_for_update()
                .select_related("team")
                .filter(pk=booking_id)
                .first()
            )
            if booking is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Booking not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            if not _is_authorized_for_booking(request.user, booking):
                return _no_store(
                    api_response(
                        status_text="error",
                        message="You do not have permission to review notes for this booking.",
                        data={},
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                )

            now_utc = timezone.now()
            eligibility = evaluate_note_edit_eligibility(booking, now=now_utc)
            if not eligibility["can_edit"]:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=eligibility["blocked_reason"]
                        or "Handwritten note review is not available.",
                        data={"eligibility": eligibility},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            note = (
                HandwrittenMeetingNote.objects.defer("image_data")
                .select_for_update()
                .filter(pk=note_id, booking_id=booking.id, author_id=request.user.id)
                .first()
            )
            if note is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Handwritten note not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            if expected_revision != note.revision:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=(
                            "This handwritten note was updated in another session. "
                            "Please refresh before saving."
                        ),
                        data={"current_revision": note.revision},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            note.reviewed_text = reviewed_text
            note.revision += 1
            if confirm:
                note.review_status = HandwrittenMeetingNote.ReviewStatus.CONFIRMED
                note.confirmed_at = now_utc
            else:
                # Any unconfirmed edit invalidates prior confirmation
                note.review_status = HandwrittenMeetingNote.ReviewStatus.UNVERIFIED
                note.confirmed_at = None

            note.save(
                update_fields=[
                    "reviewed_text",
                    "review_status",
                    "revision",
                    "confirmed_at",
                    "updated_at",
                ]
            )

        return _no_store(
            api_response(
                status_text="success",
                message=(
                    "Handwritten note confirmed successfully."
                    if confirm
                    else "Handwritten note review saved as unverified."
                ),
                data={
                    "booking_id": booking.id,
                    "note": _serialize_metadata(note),
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_200_OK,
            )
        )


class AdminHandwrittenNoteListView(_NoStoreAPIView):
    """GET /api/admin/bookings/<booking_id>/handwritten-notes/ (read-only)."""

    permission_classes = [requireAdmin]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(Booking, pk=booking_id)
        limit = _parse_bounded_int(
            request.query_params.get("limit"), default=50, minimum=1, maximum=100
        )
        offset = _parse_bounded_int(
            request.query_params.get("offset"), default=0, minimum=0, maximum=10000
        )

        qs = (
            HandwrittenMeetingNote.objects.select_related("author")
            .defer("image_data")
            .filter(booking=booking)
            .order_by("author_id", "page_number", "created_at", "id")
        )
        total_count = qs.count()
        items = qs[offset : offset + limit]
        serialized = [_serialize_metadata(n, include_author=True) for n in items]

        return _no_store(
            api_response(
                status_text="success",
                message="Booking handwritten notes retrieved successfully.",
                data={
                    "booking_id": booking.id,
                    "count": len(serialized),
                    "total_count": total_count,
                    "notes": serialized,
                },
                status_code=status.HTTP_200_OK,
            )
        )


class AdminHandwrittenNoteImageView(_NoStoreAPIView):
    """GET /api/admin/bookings/<booking_id>/handwritten-notes/<note_id>/image/ (read-only)."""

    permission_classes = [requireAdmin]

    def get(self, request, booking_id: int, note_id: int):
        booking = get_object_or_404(Booking, pk=booking_id)
        note = HandwrittenMeetingNote.objects.filter(pk=note_id, booking_id=booking.id).first()
        if note is None:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Handwritten note not found.",
                    data={},
                    status_code=status.HTTP_404_NOT_FOUND,
                )
            )
        return _build_image_response(note)


# Re-export User role check helper reference guard
_ = User.Role.ADMIN


class MemberHandwrittenNoteOcrView(_NoStoreAPIView):
    """POST /api/bookings/<booking_id>/handwritten-notes/<note_id>/ocr/

    Triggers AI OCR extraction for the authenticated member's own handwritten note.
    Never overwrites human-reviewed text or confirmed status.
    """

    permission_classes = [requireAuth]

    def post(self, request, booking_id: int, note_id: int):
        try:
            note, eligibility = run_handwritten_note_ocr(
                booking_id=booking_id,
                note_id=note_id,
                actor=request.user,
            )
        except OcrError as exc:
            return _no_store(
                api_response(
                    status_text="error",
                    message=exc.message,
                    data={"error_code": exc.code},
                    status_code=exc.http_status,
                )
            )

        return _no_store(
            api_response(
                status_text="success",
                message="Handwritten note OCR extraction completed successfully.",
                data={
                    "booking_id": booking_id,
                    "note": _serialize_metadata(note),
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_200_OK,
            )
        )
