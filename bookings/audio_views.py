from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.parsers import JSONParser, MultiPartParser

from accounts.models import User
from accounts.permissions import requireAdmin, requireAuth
from bookings.audio_services import (
    AudioTranscriptionError,
    get_audio_config,
    get_audio_limits,
    transcribe_audio_with_groq,
    validate_audio_upload,
)
from bookings.handwritten_views import _NoStoreAPIView
from bookings.models import Booking, MeetingAudioTranscript
from bookings.note_services import evaluate_note_edit_eligibility, get_notes_max_length
from bookings.note_views import _is_authorized_for_booking, _no_store, _parse_bounded_int
from core.responses import api_response


def _serialize_transcript(
    item: MeetingAudioTranscript,
    *,
    include_author: bool = False,
) -> dict:
    data = {
        "id": item.id,
        "booking_id": item.booking_id,
        "author_id": item.author_id,
        "title": item.title,
        "original_filename": item.original_filename,
        "content_type": item.content_type,
        "size_bytes": item.size_bytes,
        "duration_seconds": item.duration_seconds,
        "recording_source": item.recording_source,
        "transcription_status": item.transcription_status,
        "provider": item.provider,
        "model_name": item.model_name,
        "raw_transcript_text": item.raw_transcript_text,
        "reviewed_text": item.reviewed_text,
        "review_status": item.review_status,
        "confirmed_at": item.confirmed_at.isoformat() if item.confirmed_at else None,
        "revision": item.revision,
        "last_error_code": item.last_error_code or None,
        "last_error_message": item.last_error_message or None,
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
    }
    if include_author:
        if item.author is None:
            data["author"] = {
                "id": None,
                "username": "Deleted User",
                "first_name": "Deleted",
                "last_name": "User",
            }
        else:
            data["author"] = {
                "id": item.author.id,
                "username": item.author.username,
                "first_name": item.author.first_name,
                "last_name": item.author.last_name,
            }
    return data


class AudioTranscriptReviewSerializer(serializers.Serializer):
    ALLOWED_FIELDS = frozenset({"reviewed_text", "confirm", "expected_revision"})

    reviewed_text = serializers.CharField(
        required=True,
        allow_blank=True,
        trim_whitespace=False,
    )
    confirm = serializers.BooleanField(required=False, default=False)
    expected_revision = serializers.IntegerField(required=False, min_value=1)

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
                        "Non-empty reviewed text is required to confirm this audio transcript."
                    ]
                }
            )
        return attrs


class MemberAudioTranscriptListView(_NoStoreAPIView):
    """GET /api/bookings/<booking_id>/audio-transcripts/"""

    permission_classes = [requireAuth]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(Booking.objects.select_related("team"), pk=booking_id)
        if not _is_authorized_for_booking(request.user, booking):
            return _no_store(
                api_response(
                    status_text="error",
                    message=(
                        "You do not have permission to access audio transcripts "
                        "for this booking."
                    ),
                    data={},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        items = MeetingAudioTranscript.objects.filter(
            booking=booking,
            author=request.user,
        ).order_by("created_at", "id")
        eligibility = evaluate_note_edit_eligibility(booking, now=timezone.now())
        serialized = [_serialize_transcript(item) for item in items]

        return _no_store(
            api_response(
                status_text="success",
                message="Audio transcripts retrieved successfully.",
                data={
                    "booking_id": booking.id,
                    "count": len(serialized),
                    "transcripts": serialized,
                    "eligibility": eligibility,
                    "limits": get_audio_limits(),
                },
                status_code=status.HTTP_200_OK,
            )
        )


class MemberAudioTranscriptTranscribeView(_NoStoreAPIView):
    """POST /api/bookings/<booking_id>/audio-transcripts/transcribe/"""

    permission_classes = [requireAuth]
    parser_classes = [MultiPartParser]

    def post(self, request, booking_id: int):
        if request.user.role == User.Role.ADMIN:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Administrators cannot upload or transcribe member audio notes.",
                    data={"error_code": "ADMIN_READ_ONLY"},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        allowed_fields = {"audio", "title", "duration_seconds", "recording_source"}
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

        title = str(request.data.get("title", "") or "").strip()[:120]
        raw_source = str(
            request.data.get("recording_source", MeetingAudioTranscript.RecordingSource.UPLOAD)
            or MeetingAudioTranscript.RecordingSource.UPLOAD
        ).strip()
        valid_sources = set(MeetingAudioTranscript.RecordingSource.values)
        if raw_source not in valid_sources:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Validation failed.",
                    data={"recording_source": ["Invalid recording source."]},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            )

        duration_seconds = None
        raw_dur = request.data.get("duration_seconds")
        if raw_dur is not None and str(raw_dur).strip() != "":
            try:
                duration_seconds = int(raw_dur)
            except (TypeError, ValueError):
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Validation failed.",
                        data={"duration_seconds": ["Must be a non-negative integer."]},
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                )
            if duration_seconds < 0:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Validation failed.",
                        data={"duration_seconds": ["Must be a non-negative integer."]},
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                )

        # Phase 1: check config & booking eligibility/limits under short booking-first lock
        cfg = get_audio_config()
        if not cfg["enabled"]:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Audio transcription is currently disabled.",
                    data={"error_code": "AUDIO_TRANSCRIPTION_DISABLED"},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            )
        if not cfg["api_key"]:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Audio transcription provider API key is not configured.",
                    data={"error_code": "AUDIO_PROVIDER_NOT_CONFIGURED"},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            )

        try:
            validated = validate_audio_upload(request.FILES.get("audio"))
        except AudioTranscriptionError as exc:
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
                        message="You do not have permission to transcribe audio for this booking.",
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
                        or "Audio transcription is not available for this booking.",
                        data={"eligibility": eligibility},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            existing_count = MeetingAudioTranscript.objects.filter(
                booking=booking,
                author=request.user,
            ).count()
            if existing_count >= cfg["max_per_member"]:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=(
                            f"Maximum of {cfg['max_per_member']} audio transcripts per booking "
                            "has been reached."
                        ),
                        data={"error_code": "MAX_AUDIO_TRANSCRIPTS_REACHED"},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

        # Phase 2: external Groq Whisper call strictly OUTSIDE any DB lock
        audio_bytes = validated.data
        audio_filename = validated.safe_filename
        audio_content_type = validated.content_type
        audio_size = validated.size_bytes
        del validated
        try:
            transcript_text, meta = transcribe_audio_with_groq(
                audio_bytes,
                audio_filename,
                audio_content_type,
                config=cfg,
            )
        except AudioTranscriptionError as exc:
            return _no_store(
                api_response(
                    status_text="error",
                    message=exc.message,
                    data={"error_code": exc.code},
                    status_code=exc.http_status,
                )
            )
        finally:
            # Discard raw audio reference explicitly; never stored in PostgreSQL
            del audio_bytes

        # Phase 3: re-check booking eligibility, auth, and slot limit before persisting transcript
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

            fresh_user = User.objects.filter(pk=request.user.pk).first()
            if fresh_user is None or not _is_authorized_for_booking(fresh_user, booking):
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Authorization changed during audio transcription.",
                        data={"error_code": "AUTHORIZATION_REVOKED"},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            eligibility = evaluate_note_edit_eligibility(booking, now=timezone.now())
            if not eligibility["can_edit"]:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Booking eligibility changed during audio transcription.",
                        data={"eligibility": eligibility, "error_code": "TRANSCRIPTION_INELIGIBLE"},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            existing_count = MeetingAudioTranscript.objects.filter(
                booking=booking,
                author=fresh_user,
            ).count()
            if existing_count >= cfg["max_per_member"]:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=(
                            f"Maximum of {cfg['max_per_member']} audio transcripts per booking "
                            "has been reached."
                        ),
                        data={"error_code": "MAX_AUDIO_TRANSCRIPTS_REACHED"},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            item = MeetingAudioTranscript.objects.create(
                booking=booking,
                author=fresh_user,
                title=title,
                original_filename=audio_filename,
                content_type=audio_content_type,
                size_bytes=audio_size,
                duration_seconds=duration_seconds,
                recording_source=raw_source,
                transcription_status=MeetingAudioTranscript.TranscriptionStatus.SUCCEEDED,
                provider=meta["provider"],
                model_name=meta["model"],
                raw_transcript_text=transcript_text,
                reviewed_text="",
                review_status=MeetingAudioTranscript.ReviewStatus.UNVERIFIED,
                confirmed_at=None,
                revision=1,
            )

        return _no_store(
            api_response(
                status_text="success",
                message="Audio transcribed successfully. Please review and confirm the text.",
                data={
                    "booking_id": booking.id,
                    "transcript": _serialize_transcript(item),
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_201_CREATED,
            )
        )


class MemberAudioTranscriptReviewView(_NoStoreAPIView):
    """PATCH /api/bookings/<booking_id>/audio-transcripts/<transcript_id>/review/"""

    permission_classes = [requireAuth]
    parser_classes = [JSONParser]

    def patch(self, request, booking_id: int, transcript_id: int):
        if request.user.role == User.Role.ADMIN:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Administrators cannot modify member audio transcripts.",
                    data={"error_code": "ADMIN_READ_ONLY"},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        serializer = AudioTranscriptReviewSerializer(data=request.data)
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
        expected_revision = serializer.validated_data.get("expected_revision")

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
                        message=(
                            "You do not have permission to review audio transcripts "
                            "for this booking."
                        ),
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
                        or "Audio transcript review is not available.",
                        data={"eligibility": eligibility},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            item = (
                MeetingAudioTranscript.objects.select_for_update()
                .filter(pk=transcript_id, booking_id=booking.id, author_id=request.user.id)
                .first()
            )
            if item is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Audio transcript not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            if expected_revision is not None and expected_revision != item.revision:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=(
                            "This audio transcript was updated in another session. "
                            "Please refresh before saving."
                        ),
                        data={"current_revision": item.revision},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            item.reviewed_text = reviewed_text
            item.revision += 1
            if confirm:
                item.review_status = MeetingAudioTranscript.ReviewStatus.CONFIRMED
                item.confirmed_at = now_utc
            else:
                item.review_status = MeetingAudioTranscript.ReviewStatus.UNVERIFIED
                item.confirmed_at = None

            item.save(
                update_fields=[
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
                    "Audio transcript confirmed successfully."
                    if confirm
                    else "Audio transcript draft saved as unverified."
                ),
                data={
                    "booking_id": booking.id,
                    "transcript": _serialize_transcript(item),
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_200_OK,
            )
        )


class MemberAudioTranscriptDetailView(_NoStoreAPIView):
    """DELETE /api/bookings/<booking_id>/audio-transcripts/<transcript_id>/"""

    permission_classes = [requireAuth]

    def delete(self, request, booking_id: int, transcript_id: int):
        if request.user.role == User.Role.ADMIN:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Administrators cannot delete member audio transcripts.",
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
                        message=(
                            "You do not have permission to delete audio transcripts "
                            "for this booking."
                        ),
                        data={},
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                )

            eligibility = evaluate_note_edit_eligibility(booking, now=timezone.now())
            if not eligibility["can_edit"]:
                return _no_store(
                    api_response(
                        status_text="error",
                        message=eligibility["blocked_reason"]
                        or "Audio transcript deletion is not available.",
                        data={"eligibility": eligibility},
                        status_code=status.HTTP_409_CONFLICT,
                    )
                )

            item = (
                MeetingAudioTranscript.objects.select_for_update()
                .filter(pk=transcript_id, booking_id=booking.id, author_id=request.user.id)
                .first()
            )
            if item is None:
                return _no_store(
                    api_response(
                        status_text="error",
                        message="Audio transcript not found.",
                        data={},
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                )

            deleted_id = item.id
            item.delete()

        return _no_store(
            api_response(
                status_text="success",
                message="Audio transcript deleted successfully.",
                data={
                    "booking_id": booking.id,
                    "deleted_transcript_id": deleted_id,
                },
                status_code=status.HTTP_200_OK,
            )
        )


class AdminAudioTranscriptListView(_NoStoreAPIView):
    """GET /api/admin/bookings/<booking_id>/audio-transcripts/ (read-only)."""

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
            MeetingAudioTranscript.objects.select_related("author")
            .filter(booking=booking)
            .order_by("author_id", "created_at", "id")
        )
        total_count = qs.count()
        items = qs[offset : offset + limit]
        serialized = [_serialize_transcript(item, include_author=True) for item in items]

        return _no_store(
            api_response(
                status_text="success",
                message="Booking audio transcripts retrieved successfully.",
                data={
                    "booking_id": booking.id,
                    "count": len(serialized),
                    "total_count": total_count,
                    "transcripts": serialized,
                },
                status_code=status.HTTP_200_OK,
            )
        )
