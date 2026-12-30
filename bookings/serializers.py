from django.utils import timezone
from rest_framework import serializers

from accounts.models import User
from bookings.lifecycle_services import (
    compute_booking_lifecycle_summary,
    evaluate_start_eligibility,
    get_booking_lifecycle_state,
)
from bookings.models import (
    Booking,
    MeetingExtensionRequest,
    MeetingRescheduleRequest,
)


def _serialize_actor(user):
    if user is None:
        return None
    full_name = f"{user.first_name} {user.last_name}".strip() or user.username
    return {
        "id": user.id,
        "username": user.username,
        "full_name": full_name,
    }


def _get_pending_extension(booking: Booking):
    prefetched = getattr(booking, "_prefetched_objects_cache", {})
    if "extension_requests" in prefetched:
        for ext in prefetched["extension_requests"]:
            if ext.status == MeetingExtensionRequest.Status.PENDING:
                return ext
        return None
    return (
        booking.extension_requests.filter(
            status=MeetingExtensionRequest.Status.PENDING
        )
        .order_by("-created_at", "-id")
        .first()
    )


def _get_latest_extension(booking: Booking):
    prefetched = getattr(booking, "_prefetched_objects_cache", {})
    if "extension_requests" in prefetched:
        items = list(prefetched["extension_requests"])
        if not items:
            return None
        items.sort(key=lambda x: (x.created_at, x.id), reverse=True)
        return items[0]
    return booking.extension_requests.order_by("-created_at", "-id").first()


def _get_pending_reschedule(booking: Booking):
    prefetched = getattr(booking, "_prefetched_objects_cache", {})
    if "reschedule_requests" in prefetched:
        for req in prefetched["reschedule_requests"]:
            if req.status == MeetingRescheduleRequest.Status.PENDING:
                return req
        return None
    return (
        booking.reschedule_requests.filter(
            status=MeetingRescheduleRequest.Status.PENDING
        )
        .order_by("-created_at", "-id")
        .first()
    )


def _get_latest_reschedule(booking: Booking):
    prefetched = getattr(booking, "_prefetched_objects_cache", {})
    if "reschedule_requests" in prefetched:
        items = list(prefetched["reschedule_requests"])
        if not items:
            return None
        items.sort(key=lambda x: (x.created_at, x.id), reverse=True)
        return items[0]
    return booking.reschedule_requests.order_by("-created_at", "-id").first()


class MeetingRescheduleRequestSerializer(serializers.ModelSerializer):
    requested_by_id = serializers.IntegerField(
        source="requester.id", read_only=True, allow_null=True
    )
    requested_by_username = serializers.SerializerMethodField()

    def get_requested_by_username(self, obj):
        return obj.requester.username if obj.requester else "Deleted User"
    decided_by_id = serializers.IntegerField(
        source="decided_by.id", read_only=True, allow_null=True
    )
    decided_by_username = serializers.CharField(
        source="decided_by.username", read_only=True, allow_null=True
    )

    class Meta:
        model = MeetingRescheduleRequest
        fields = (
            "id",
            "booking_id",
            "requested_by_id",
            "requested_by_username",
            "original_start_time",
            "original_end_time",
            "requested_start_time",
            "requested_end_time",
            "reason",
            "priority_requested",
            "version",
            "status",
            "approved_start_time",
            "approved_end_time",
            "decided_by_id",
            "decided_by_username",
            "decision_note",
            "decided_at",
            "created_at",
            "updated_at",
        )


class MeetingExtensionSerializer(serializers.ModelSerializer):
    requested_by_id = serializers.IntegerField(
        source="requester.id",
        read_only=True,
        allow_null=True,
    )
    requested_by_username = serializers.SerializerMethodField()

    def get_requested_by_username(self, obj):
        return obj.requester.username if obj.requester else "Deleted User"
    decided_by_id = serializers.IntegerField(
        source="decided_by.id",
        read_only=True,
        allow_null=True,
    )
    decided_by_username = serializers.CharField(
        source="decided_by.username",
        read_only=True,
        allow_null=True,
    )
    auto_approved = serializers.SerializerMethodField()

    class Meta:
        model = MeetingExtensionRequest
        fields = (
            "id",
            "booking_id",
            "requested_by_id",
            "requested_by_username",
            "requested_minutes",
            "note",
            "status",
            "approval_mode",
            "auto_approved",
            "previous_end_time",
            "proposed_end_time",
            "decided_by_id",
            "decided_by_username",
            "decision_note",
            "decided_at",
            "created_at",
            "updated_at",
        )

    def get_auto_approved(self, obj: MeetingExtensionRequest) -> bool:
        return obj.approval_mode == MeetingExtensionRequest.ApprovalMode.AUTO


class LifecycleTrackingFieldsMixin(serializers.Serializer):
    lifecycle_status = serializers.SerializerMethodField()
    effective_scheduled_start_time = serializers.SerializerMethodField()
    effective_scheduled_end_time = serializers.SerializerMethodField()
    effective_completion_time = serializers.SerializerMethodField()
    completion_time_source = serializers.SerializerMethodField()
    actual_duration_minutes = serializers.SerializerMethodField()
    time_saved_minutes = serializers.SerializerMethodField()
    started_early_minutes = serializers.SerializerMethodField()

    def _lifecycle_summary(self, obj: Booking) -> dict:
        cache = getattr(self, "_lifecycle_summary_cache", None)
        if cache is None:
            cache = {}
            self._lifecycle_summary_cache = cache
        if obj.id not in cache:
            cache[obj.id] = compute_booking_lifecycle_summary(
                obj, now=self.context.get("now") or timezone.now()
            )
        return cache[obj.id]

    def get_lifecycle_status(self, obj: Booking) -> str:
        return self._lifecycle_summary(obj)["lifecycle_status"]

    def get_effective_scheduled_start_time(self, obj: Booking):
        return self._lifecycle_summary(obj)["effective_scheduled_start_time"]

    def get_effective_scheduled_end_time(self, obj: Booking):
        return self._lifecycle_summary(obj)["effective_scheduled_end_time"]

    def get_effective_completion_time(self, obj: Booking):
        return self._lifecycle_summary(obj)["effective_completion_time"]

    def get_completion_time_source(self, obj: Booking):
        return self._lifecycle_summary(obj)["completion_time_source"]

    def get_actual_duration_minutes(self, obj: Booking):
        return self._lifecycle_summary(obj)["actual_duration_minutes"]

    def get_time_saved_minutes(self, obj: Booking):
        return self._lifecycle_summary(obj)["time_saved_minutes"]

    def get_started_early_minutes(self, obj: Booking):
        return self._lifecycle_summary(obj)["started_early_minutes"]


class PublicScheduleBookingSerializer(LifecycleTrackingFieldsMixin, serializers.ModelSerializer):
    team_id = serializers.IntegerField(source="team.id", read_only=True)
    team_name = serializers.CharField(source="team.name", read_only=True)
    lifecycle_state = serializers.SerializerMethodField()
    has_pending_extension = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = (
            "id",
            "team_id",
            "team_name",
            "purpose",
            "start_time",
            "end_time",
            "original_start_time",
            "original_end_time",
            "actual_start_time",
            "actual_finish_time",
            "released_early",
            "scheduled_start_before_early_start",
            "scheduled_end_before_early_finish",
            "cumulative_extension_minutes",
            "rescheduled_count",
            "lifecycle_state",
            "lifecycle_status",
            "effective_scheduled_start_time",
            "effective_scheduled_end_time",
            "effective_completion_time",
            "completion_time_source",
            "actual_duration_minutes",
            "time_saved_minutes",
            "started_early_minutes",
            "has_pending_extension",
            "status",
        )

    def get_lifecycle_state(self, obj: Booking) -> str:
        return get_booking_lifecycle_state(obj, now=self.context.get("now") or timezone.now())

    def get_has_pending_extension(self, obj: Booking) -> bool:
        return _get_pending_extension(obj) is not None


class AdminScheduleBookingSerializer(PublicScheduleBookingSerializer):
    requester_id = serializers.IntegerField(
        source="requester.id",
        read_only=True,
        allow_null=True,
    )
    requester_username = serializers.SerializerMethodField()

    def get_requester_username(self, obj):
        return obj.requester.username if obj.requester else "Deleted User"

    class Meta(PublicScheduleBookingSerializer.Meta):
        fields = PublicScheduleBookingSerializer.Meta.fields + (
            "requester_id",
            "requester_username",
            "notes",
            "decision_note",
        )


def get_schedule_serializer_class(user):
    """Return the schedule serializer permitted for the user's role."""
    if (
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "role", None) == User.Role.ADMIN
    ):
        return AdminScheduleBookingSerializer

    return PublicScheduleBookingSerializer


class BookingCreateSerializer(serializers.Serializer):
    team_id = serializers.IntegerField(required=False, allow_null=True)
    purpose = serializers.CharField(max_length=255, required=True)
    start_time = serializers.DateTimeField(required=True)
    end_time = serializers.DateTimeField(required=True)
    notes = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
    )


class BookingDetailSerializer(LifecycleTrackingFieldsMixin, serializers.ModelSerializer):
    team_id = serializers.IntegerField(source="team.id", read_only=True)
    team_name = serializers.CharField(source="team.name", read_only=True)
    requester_id = serializers.IntegerField(
        source="requester.id",
        read_only=True,
        allow_null=True,
    )
    requester_username = serializers.SerializerMethodField()

    def get_requester_username(self, obj):
        return obj.requester.username if obj.requester else "Deleted User"
    lifecycle_state = serializers.SerializerMethodField()
    pending_extension = serializers.SerializerMethodField()
    latest_extension = serializers.SerializerMethodField()
    pending_reschedule = serializers.SerializerMethodField()
    latest_reschedule = serializers.SerializerMethodField()
    can_start = serializers.SerializerMethodField()
    is_early_start = serializers.SerializerMethodField()
    start_blocked_reason = serializers.SerializerMethodField()
    my_attendance_status = serializers.SerializerMethodField()
    started_by = serializers.SerializerMethodField()
    finished_by = serializers.SerializerMethodField()
    latest_extension_requested_by = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            "id",
            "team_id",
            "team_name",
            "requester_id",
            "requester_username",
            "purpose",
            "start_time",
            "end_time",
            "original_start_time",
            "original_end_time",
            "actual_start_time",
            "actual_finish_time",
            "released_early",
            "scheduled_start_before_early_start",
            "scheduled_end_before_early_finish",
            "cumulative_extension_minutes",
            "rescheduled_count",
            "lifecycle_state",
            "lifecycle_status",
            "effective_scheduled_start_time",
            "effective_scheduled_end_time",
            "effective_completion_time",
            "completion_time_source",
            "actual_duration_minutes",
            "time_saved_minutes",
            "started_early_minutes",
            "can_start",
            "is_early_start",
            "start_blocked_reason",
            "my_attendance_status",
            "started_by",
            "finished_by",
            "latest_extension_requested_by",
            "pending_extension",
            "latest_extension",
            "pending_reschedule",
            "latest_reschedule",
            "expired_at",
            "status",
            "notes",
            "decision_note",
            "created_at",
            "updated_at",
        ]

    def get_lifecycle_state(self, obj: Booking) -> str:
        return get_booking_lifecycle_state(obj, now=self.context.get("now") or timezone.now())

    def _start_eligibility(self, obj: Booking) -> dict:
        cache = getattr(self, "_start_eligibility_cache", None)
        if cache is None:
            cache = {}
            self._start_eligibility_cache = cache
        if obj.id not in cache:
            cache[obj.id] = evaluate_start_eligibility(
                obj,
                actor=self.context.get("actor"),
                now=self.context.get("now") or timezone.now(),
            )
        return cache[obj.id]

    def get_can_start(self, obj: Booking) -> bool:
        return self._start_eligibility(obj)["can_start"]

    def get_is_early_start(self, obj: Booking) -> bool:
        return self._start_eligibility(obj)["is_early_start"]

    def get_start_blocked_reason(self, obj: Booking):
        return self._start_eligibility(obj)["start_blocked_reason"]

    def get_started_by(self, obj: Booking):
        if obj.started_by_id is None:
            return None
        return _serialize_actor(obj.started_by)

    def get_finished_by(self, obj: Booking):
        if obj.finished_by_id is None:
            return None
        return _serialize_actor(obj.finished_by)

    def get_latest_extension_requested_by(self, obj: Booking):
        ext = _get_latest_extension(obj)
        if ext is None:
            return None
        if ext.requester is None:
            return {
                "id": None,
                "username": "Deleted User",
                "full_name": "Deleted User",
            }
        return _serialize_actor(ext.requester)

    def get_pending_extension(self, obj: Booking):
        ext = _get_pending_extension(obj)
        if ext is None:
            return None
        return MeetingExtensionSerializer(ext).data

    def get_my_attendance_status(self, obj: Booking):
        actor = self.context.get("actor")
        if actor is None or not getattr(actor, "is_authenticated", False):
            return None
        prefetched = getattr(obj, "_prefetched_objects_cache", {})
        if "attendances" in prefetched:
            for att in prefetched["attendances"]:
                if att.user_id == actor.id:
                    return att.status
            return None
        return (
            obj.attendances.filter(user_id=actor.id)
            .values_list("status", flat=True)
            .first()
        )

    def get_latest_extension(self, obj: Booking):
        ext = _get_latest_extension(obj)
        if ext is None:
            return None
        return MeetingExtensionSerializer(ext).data

    def get_pending_reschedule(self, obj: Booking):
        req = _get_pending_reschedule(obj)
        if req is None:
            return None
        return MeetingRescheduleRequestSerializer(req).data

    def get_latest_reschedule(self, obj: Booking):
        req = _get_latest_reschedule(obj)
        if req is None:
            return None
        return MeetingRescheduleRequestSerializer(req).data


class AdminBookingListSerializer(LifecycleTrackingFieldsMixin, serializers.ModelSerializer):
    team_id = serializers.IntegerField(source="team.id", read_only=True)
    team_name = serializers.CharField(source="team.name", read_only=True)
    requester = serializers.SerializerMethodField()
    lifecycle_state = serializers.SerializerMethodField()
    pending_extension = serializers.SerializerMethodField()
    pending_reschedule = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            "id",
            "team_id",
            "team_name",
            "requester",
            "purpose",
            "start_time",
            "end_time",
            "original_start_time",
            "original_end_time",
            "actual_start_time",
            "actual_finish_time",
            "released_early",
            "scheduled_start_before_early_start",
            "scheduled_end_before_early_finish",
            "cumulative_extension_minutes",
            "rescheduled_count",
            "lifecycle_state",
            "lifecycle_status",
            "effective_scheduled_start_time",
            "effective_scheduled_end_time",
            "effective_completion_time",
            "completion_time_source",
            "actual_duration_minutes",
            "time_saved_minutes",
            "started_early_minutes",
            "pending_extension",
            "pending_reschedule",
            "expired_at",
            "status",
            "notes",
            "decision_note",
            "created_at",
            "updated_at",
        ]

    def get_requester(self, obj):
        if obj.requester is None:
            return {
                "id": None,
                "username": "Deleted User",
                "email": None,
                "first_name": "Deleted",
                "last_name": "User",
            }
        return {
            "id": obj.requester.id,
            "username": obj.requester.username,
            "email": obj.requester.email,
            "first_name": obj.requester.first_name,
            "last_name": obj.requester.last_name,
        }

    def get_lifecycle_state(self, obj: Booking) -> str:
        return get_booking_lifecycle_state(obj, now=self.context.get("now") or timezone.now())

    def _start_eligibility(self, obj: Booking) -> dict:
        cache = getattr(self, "_start_eligibility_cache", None)
        if cache is None:
            cache = {}
            self._start_eligibility_cache = cache
        if obj.id not in cache:
            cache[obj.id] = evaluate_start_eligibility(
                obj,
                actor=self.context.get("actor"),
                now=self.context.get("now") or timezone.now(),
            )
        return cache[obj.id]

    def get_can_start(self, obj: Booking) -> bool:
        return self._start_eligibility(obj)["can_start"]

    def get_is_early_start(self, obj: Booking) -> bool:
        return self._start_eligibility(obj)["is_early_start"]

    def get_start_blocked_reason(self, obj: Booking):
        return self._start_eligibility(obj)["start_blocked_reason"]

    def get_pending_extension(self, obj: Booking):
        ext = _get_pending_extension(obj)
        if ext is None:
            return None
        return MeetingExtensionSerializer(ext).data

    def get_pending_reschedule(self, obj: Booking):
        req = _get_pending_reschedule(obj)
        if req is None:
            return None
        return MeetingRescheduleRequestSerializer(req).data


class AdminDecisionSerializer(serializers.Serializer):
    decision_note = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
    )


class AdminCancelSerializer(serializers.Serializer):
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
    )


class AdminReassignSerializer(serializers.Serializer):
    target_booking_id = serializers.IntegerField(min_value=1)
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
    )
    decision_note = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
    )


class AdminPendingRescheduleSerializer(serializers.Serializer):
    new_start_time = serializers.DateTimeField(required=True)
    new_end_time = serializers.DateTimeField(required=True)
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )
    decision_note = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=500,
    )


class MeetingExtensionCreateSerializer(serializers.Serializer):
    requested_minutes = serializers.IntegerField(min_value=1, max_value=120)
    note = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=500,
    )


class MeetingExtensionModifySerializer(serializers.Serializer):
    requested_minutes = serializers.IntegerField(min_value=1, max_value=120)
    note = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=500,
    )


class AdminExtensionApproveSerializer(serializers.Serializer):
    decision_note = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=500,
    )
    preview_hash = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=128,
    )


class AdminExtensionRejectSerializer(serializers.Serializer):
    decision_note = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )


class AdminExtensionRequestSerializer(serializers.ModelSerializer):
    booking = AdminBookingListSerializer(read_only=True)
    requested_by = serializers.SerializerMethodField()
    decided_by = serializers.SerializerMethodField()
    auto_approved = serializers.SerializerMethodField()

    class Meta:
        model = MeetingExtensionRequest
        fields = (
            "id",
            "booking_id",
            "booking",
            "requested_by",
            "requested_minutes",
            "note",
            "status",
            "approval_mode",
            "auto_approved",
            "previous_end_time",
            "proposed_end_time",
            "decided_by",
            "decision_note",
            "decided_at",
            "created_at",
            "updated_at",
        )

    def get_auto_approved(self, obj: MeetingExtensionRequest) -> bool:
        return obj.approval_mode == MeetingExtensionRequest.ApprovalMode.AUTO

    def get_requested_by(self, obj: MeetingExtensionRequest):
        user = obj.requester
        return {
            "id": user.id,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
        }

    def get_decided_by(self, obj: MeetingExtensionRequest):
        user = obj.decided_by
        if user is None:
            return None
        return {
            "id": user.id,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
        }


class RescheduleAvailabilitySerializer(serializers.Serializer):
    start_time = serializers.DateTimeField(required=True)
    end_time = serializers.DateTimeField(required=True)


class RescheduleRequestCreateSerializer(serializers.Serializer):
    requested_start_time = serializers.DateTimeField(required=True)
    requested_end_time = serializers.DateTimeField(required=True)
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )
    priority_requested = serializers.BooleanField(required=False, default=False)


class RescheduleRequestModifySerializer(serializers.Serializer):
    requested_start_time = serializers.DateTimeField(required=True)
    requested_end_time = serializers.DateTimeField(required=True)
    reason = serializers.CharField(
        required=False,
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )
    priority_requested = serializers.BooleanField(required=False)


class ConflictResolutionItemSerializer(serializers.Serializer):
    booking_id = serializers.IntegerField(min_value=1)
    action = serializers.ChoiceField(choices=["SHIFT", "CANCEL", "POSTPONE"])
    new_start_time = serializers.DateTimeField(required=False, allow_null=True)
    new_end_time = serializers.DateTimeField(required=False, allow_null=True)
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=500,
    )


class AdminReschedulePreviewSerializer(serializers.Serializer):
    target_start_time = serializers.DateTimeField(required=False, allow_null=True)
    target_end_time = serializers.DateTimeField(required=False, allow_null=True)


class AdminRescheduleApproveSerializer(serializers.Serializer):
    target_start_time = serializers.DateTimeField(required=False, allow_null=True)
    target_end_time = serializers.DateTimeField(required=False, allow_null=True)
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=500,
    )
    preview_hash = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=128,
    )
    expected_version = serializers.IntegerField(
        required=False,
        allow_null=True,
        default=None,
        min_value=1,
    )
    resolutions = ConflictResolutionItemSerializer(
        many=True,
        required=False,
        default=list,
    )


class AdminRescheduleRejectSerializer(serializers.Serializer):
    decision_note = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )


class AdminDirectRescheduleSerializer(serializers.Serializer):
    target_start_time = serializers.DateTimeField(required=True)
    target_end_time = serializers.DateTimeField(required=True)
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )
    preview_hash = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=128,
    )
    resolutions = ConflictResolutionItemSerializer(
        many=True,
        required=False,
        default=list,
    )


class AdminAssignSlotSerializer(serializers.Serializer):
    new_start_time = serializers.DateTimeField(required=True)
    new_end_time = serializers.DateTimeField(required=True)
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )


class AdminCancelAwaitingSerializer(serializers.Serializer):
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
    )


class AdminRescheduleRequestSerializer(serializers.ModelSerializer):
    booking = AdminBookingListSerializer(read_only=True)
    requested_by = serializers.SerializerMethodField()
    decided_by = serializers.SerializerMethodField()

    class Meta:
        model = MeetingRescheduleRequest
        fields = (
            "id",
            "booking_id",
            "booking",
            "requested_by",
            "original_start_time",
            "original_end_time",
            "requested_start_time",
            "requested_end_time",
            "reason",
            "priority_requested",
            "version",
            "status",
            "approved_start_time",
            "approved_end_time",
            "decided_by",
            "decision_note",
            "decided_at",
            "created_at",
            "updated_at",
        )

    def get_requested_by(self, obj: MeetingRescheduleRequest):
        user = obj.requester
        return {
            "id": user.id,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
        }

    def get_decided_by(self, obj: MeetingRescheduleRequest):
        user = obj.decided_by
        if user is None:
            return None
        return {
            "id": user.id,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
        }