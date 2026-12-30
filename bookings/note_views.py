from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import requireAdmin, requireAuth
from bookings.models import Booking, MeetingNote
from bookings.note_services import (
    evaluate_note_edit_eligibility,
    get_notes_max_length,
)
from core.responses import api_response


def _no_store(response):
    response["Cache-Control"] = "private, no-store"
    return response


def _is_authorized_for_booking(user: User, booking: Booking) -> bool:
    if user.role == User.Role.ADMIN:
        return True
    return bool(user.team_id is not None and booking.team_id == user.team_id)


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


class MemberMeetingNoteSerializer(serializers.ModelSerializer):
    booking_id = serializers.IntegerField(read_only=True)
    author_id = serializers.IntegerField(read_only=True)
    author_username = serializers.SerializerMethodField()

    def get_author_username(self, obj: MeetingNote) -> str:
        return obj.author.username if obj.author else "Deleted User"

    class Meta:
        model = MeetingNote
        fields = (
            "id",
            "booking_id",
            "author_id",
            "author_username",
            "content",
            "revision",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class AdminMeetingNoteSerializer(serializers.ModelSerializer):
    booking_id = serializers.IntegerField(read_only=True)
    author = serializers.SerializerMethodField()

    class Meta:
        model = MeetingNote
        fields = (
            "id",
            "booking_id",
            "author",
            "content",
            "revision",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_author(self, obj: MeetingNote) -> dict:
        if obj.author is None:
            return {
                "id": None,
                "username": "Deleted User",
                "first_name": "Deleted",
                "last_name": "User",
            }
        return {
            "id": obj.author.id,
            "username": obj.author.username,
            "first_name": obj.author.first_name,
            "last_name": obj.author.last_name,
        }


class MeetingNoteWriteSerializer(serializers.Serializer):
    ALLOWED_FIELDS = frozenset({"content", "expected_revision"})

    content = serializers.CharField(
        required=True,
        allow_blank=True,
        trim_whitespace=False,
    )
    expected_revision = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
    )

    def validate(self, attrs):
        if isinstance(self.initial_data, dict):
            disallowed = sorted(set(self.initial_data.keys()) - self.ALLOWED_FIELDS)
            if disallowed:
                raise serializers.ValidationError(
                    {
                        field: ["This field cannot be set directly."]
                        for field in disallowed
                    }
                )

        content = attrs["content"]
        max_len = get_notes_max_length()
        if len(content) > max_len:
            raise serializers.ValidationError(
                {
                    "content": [
                        f"Meeting note cannot exceed {max_len} characters "
                        f"(received {len(content)})."
                    ]
                }
            )
        return attrs


class MemberMeetingNoteView(APIView):
    """
    GET /api/bookings/<booking_id>/notes/me/
    PUT /api/bookings/<booking_id>/notes/me/

    Individual typed note for the authenticated user on an authorized booking.
    """

    permission_classes = [requireAuth]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(
            Booking.objects.select_related("team"),
            pk=booking_id,
        )
        if not _is_authorized_for_booking(request.user, booking):
            return _no_store(
                api_response(
                    status_text="error",
                    message="You do not have permission to access notes for this booking.",
                    data={},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        note = (
            MeetingNote.objects.select_related("author")
            .filter(booking=booking, author=request.user)
            .first()
        )
        eligibility = evaluate_note_edit_eligibility(booking, now=timezone.now())

        return _no_store(
            api_response(
                status_text="success",
                message="Meeting note retrieved successfully.",
                data={
                    "booking_id": booking.id,
                    "note": (
                        MemberMeetingNoteSerializer(note).data
                        if note is not None
                        else None
                    ),
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_200_OK,
            )
        )

    def put(self, request, booking_id: int):
        serializer = MeetingNoteWriteSerializer(data=request.data)
        if not serializer.is_valid():
            return _no_store(
                api_response(
                    status_text="error",
                    message="Validation failed.",
                    data=serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            )

        content = serializer.validated_data["content"]
        expected_revision = serializer.validated_data.get("expected_revision")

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
                            message="You do not have permission to edit notes for this booking.",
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
                            or "Meeting note editing is not available.",
                            data={"eligibility": eligibility},
                            status_code=status.HTTP_409_CONFLICT,
                        )
                    )

                note = (
                    MeetingNote.objects.select_for_update(of=("self",))
                    .select_related("author")
                    .filter(booking=booking, author=request.user)
                    .first()
                )

                if note is None:
                    if expected_revision not in (None, 0):
                        return _no_store(
                            api_response(
                                status_text="error",
                                message="Note revision mismatch. Please refresh before saving.",
                                data={"current_revision": 0},
                                status_code=status.HTTP_409_CONFLICT,
                            )
                        )
                    note = MeetingNote.objects.create(
                        booking=booking,
                        author=request.user,
                        content=content,
                        revision=1,
                    )
                    created = True
                else:
                    if expected_revision is None or expected_revision != note.revision:
                        return _no_store(
                            api_response(
                                status_text="error",
                                message=(
                                    "This note was updated in another session. "
                                    "Please refresh before saving."
                                ),
                                data={"current_revision": note.revision},
                                status_code=status.HTTP_409_CONFLICT,
                            )
                        )
                    note.content = content
                    note.revision += 1
                    note.save(update_fields=["content", "revision", "updated_at"])
                    created = False
        except IntegrityError:
            return _no_store(
                api_response(
                    status_text="error",
                    message="Concurrent note update detected. Please refresh and try again.",
                    data={},
                    status_code=status.HTTP_409_CONFLICT,
                )
            )

        return _no_store(
            api_response(
                status_text="success",
                message=(
                    "Meeting note saved successfully."
                    if created
                    else "Meeting note updated successfully."
                ),
                data={
                    "booking_id": booking.id,
                    "note": MemberMeetingNoteSerializer(note).data,
                    "eligibility": eligibility,
                },
                status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )
        )


class AdminBookingNotesListView(APIView):
    """
    GET /api/admin/bookings/<booking_id>/notes/

    Read-only ADMIN endpoint listing all saved individual notes for a booking.
    """

    permission_classes = [requireAdmin]

    def get(self, request, booking_id: int):
        booking = get_object_or_404(Booking, pk=booking_id)
        limit = _parse_bounded_int(
            request.query_params.get("limit"),
            default=50,
            minimum=1,
            maximum=100,
        )
        offset = _parse_bounded_int(
            request.query_params.get("offset"),
            default=0,
            minimum=0,
            maximum=10000,
        )

        qs = (
            MeetingNote.objects.select_related("author")
            .filter(booking=booking)
            .order_by("created_at", "id")
        )
        total_count = qs.count()
        items = qs[offset : offset + limit]
        serialized = AdminMeetingNoteSerializer(items, many=True).data

        return _no_store(
            api_response(
                status_text="success",
                message="Booking meeting notes retrieved successfully.",
                data={
                    "booking_id": booking.id,
                    "count": len(serialized),
                    "total_count": total_count,
                    "notes": serialized,
                },
                status_code=status.HTTP_200_OK,
            )
        )
