from django.conf import settings
from django.db import models
from django.db.models import Q

from accounts.models import Team


class Booking(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        CANCELLED = "CANCELLED", "Cancelled"
        EXPIRED = "EXPIRED", "Expired"
        AWAITING_RESCHEDULE = "AWAITING_RESCHEDULE", "Awaiting Reschedule"

    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        related_name="bookings",
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="booking_requests",
    )
    purpose = models.CharField(max_length=255)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    original_start_time = models.DateTimeField(null=True, blank=True)
    original_end_time = models.DateTimeField(null=True, blank=True)
    actual_start_time = models.DateTimeField(null=True, blank=True)
    actual_finish_time = models.DateTimeField(null=True, blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="started_bookings",
    )
    finished_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="finished_bookings",
    )
    scheduled_start_before_early_start = models.DateTimeField(null=True, blank=True)
    scheduled_end_before_early_finish = models.DateTimeField(null=True, blank=True)
    released_early = models.BooleanField(default=False)
    cumulative_extension_minutes = models.PositiveIntegerField(default=0)
    rescheduled_count = models.PositiveIntegerField(default=0)
    expired_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    notes = models.TextField(blank=True, default="")
    decision_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "bookings"
        ordering = ["start_time"]
        indexes = [
            models.Index(fields=["status", "start_time", "end_time"]),
        ]

    def __str__(self):
        return f"{self.purpose} - {self.team.name} ({self.status})"


class MeetingExtensionRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        WITHDRAWN = "WITHDRAWN", "Withdrawn"
        EXPIRED = "EXPIRED", "Expired"

    class ApprovalMode(models.TextChoices):
        NONE = "NONE", "None"
        AUTO = "AUTO", "Automatic"
        ADMIN = "ADMIN", "Admin"

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name="extension_requests",
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_extensions",
    )
    requested_minutes = models.PositiveIntegerField()
    note = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    approval_mode = models.CharField(
        max_length=16,
        choices=ApprovalMode.choices,
        default=ApprovalMode.NONE,
    )
    previous_end_time = models.DateTimeField()
    proposed_end_time = models.DateTimeField()
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decided_extensions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "meeting_extension_requests"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "-created_at"]),
            models.Index(fields=["booking", "status"]),
        ]

    def __str__(self):
        return (
            f"Extension #{self.id} for Booking #{self.booking_id} "
            f"(+{self.requested_minutes}m, {self.status})"
        )


class MeetingRescheduleRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        WITHDRAWN = "WITHDRAWN", "Withdrawn"
        SUPERSEDED = "SUPERSEDED", "Superseded"
        EXPIRED = "EXPIRED", "Expired"

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name="reschedule_requests",
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_reschedules",
    )
    original_start_time = models.DateTimeField()
    original_end_time = models.DateTimeField()
    requested_start_time = models.DateTimeField()
    requested_end_time = models.DateTimeField()
    reason = models.TextField()
    priority_requested = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    approved_start_time = models.DateTimeField(null=True, blank=True)
    approved_end_time = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decided_reschedules",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "meeting_reschedule_requests"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "-created_at"]),
            models.Index(fields=["booking", "status"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["booking"],
                condition=Q(status="PENDING"),
                name="unique_pending_reschedule_per_booking",
            ),
        ]

    def __str__(self):
        return f"Reschedule #{self.id} for Booking #{self.booking_id} ({self.status})"


class BookingAuditLog(models.Model):
    class Action(models.TextChoices):
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        CANCELLED = "CANCELLED", "Cancelled"
        REASSIGNED = "REASSIGNED", "Reassigned"
        STARTED = "STARTED", "Started"
        EARLY_STARTED = "EARLY_STARTED", "Early Started"
        FINISHED = "FINISHED", "Finished"
        EARLY_FINISHED = "EARLY_FINISHED", "Early Finished"
        EXTENSION_REQUESTED = "EXTENSION_REQUESTED", "Extension Requested"
        EXTENSION_AUTO_APPROVED = (
            "EXTENSION_AUTO_APPROVED",
            "Extension Auto Approved",
        )
        EXTENSION_ADMIN_APPROVED = (
            "EXTENSION_ADMIN_APPROVED",
            "Extension Admin Approved",
        )
        EXTENSION_REJECTED = "EXTENSION_REJECTED", "Extension Rejected"
        EXTENSION_WITHDRAWN = "EXTENSION_WITHDRAWN", "Extension Withdrawn"
        RESCHEDULED = "RESCHEDULED", "Rescheduled"
        EXPIRED = "EXPIRED", "Expired"
        PENDING_RESCHEDULED = "PENDING_RESCHEDULED", "Pending Rescheduled"
        RESCHEDULE_REQUESTED = "RESCHEDULE_REQUESTED", "Reschedule Requested"
        RESCHEDULE_MODIFIED = "RESCHEDULE_MODIFIED", "Reschedule Modified"
        RESCHEDULE_WITHDRAWN = "RESCHEDULE_WITHDRAWN", "Reschedule Withdrawn"
        RESCHEDULE_APPROVED = "RESCHEDULE_APPROVED", "Reschedule Approved"
        RESCHEDULE_REJECTED = "RESCHEDULE_REJECTED", "Reschedule Rejected"
        ADMIN_DIRECT_RESCHEDULED = "ADMIN_DIRECT_RESCHEDULED", "Admin Direct Rescheduled"
        PRIORITY_OVERRIDE = "PRIORITY_OVERRIDE", "Priority Override"
        CONFLICT_SHIFTED = "CONFLICT_SHIFTED", "Conflict Shifted"
        CONFLICT_CANCELLED = "CONFLICT_CANCELLED", "Conflict Cancelled"
        CONFLICT_POSTPONED = "CONFLICT_POSTPONED", "Conflict Postponed"
        AWAITING_RESCHEDULE_ASSIGNED = (
            "AWAITING_RESCHEDULE_ASSIGNED",
            "Awaiting Reschedule Assigned",
        )
        REGISTRATION_SUBMITTED = "REGISTRATION_SUBMITTED", "Registration Submitted"
        REGISTRATION_APPROVED = "REGISTRATION_APPROVED", "Registration Approved"
        REGISTRATION_REJECTED = "REGISTRATION_REJECTED", "Registration Rejected"
        RESCHEDULE_SUPERSEDED = "RESCHEDULE_SUPERSEDED", "Reschedule Superseded"
        RESCHEDULE_EXPIRED = "RESCHEDULE_EXPIRED", "Reschedule Expired"
        ATTENDANCE_UPDATED = "ATTENDANCE_UPDATED", "Attendance Updated"

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name="audit_logs",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="performed_booking_actions",
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    previous_status = models.CharField(
        max_length=20,
        choices=Booking.Status.choices,
        blank=True,
        default="",
    )
    new_status = models.CharField(
        max_length=20,
        choices=Booking.Status.choices,
    )
    reason = models.TextField(blank=True, default="")
    previous_start_time = models.DateTimeField(null=True, blank=True)
    previous_end_time = models.DateTimeField(null=True, blank=True)
    updated_start_time = models.DateTimeField(null=True, blank=True)
    updated_end_time = models.DateTimeField(null=True, blank=True)
    original_start_time = models.DateTimeField(null=True, blank=True)
    original_end_time = models.DateTimeField(null=True, blank=True)
    duration_delta_minutes = models.IntegerField(null=True, blank=True)
    extension_request = models.ForeignKey(
        MeetingExtensionRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    reschedule_request = models.ForeignKey(
        MeetingRescheduleRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    related_booking_id = models.PositiveIntegerField(null=True, blank=True)
    correlation_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "booking_audit_logs"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Booking #{self.booking_id} - {self.action}"


class Notification(models.Model):
    class Type(models.TextChoices):
        BOOKING_SUBMITTED = "BOOKING_SUBMITTED", "Booking Submitted"
        BOOKING_APPROVED = "BOOKING_APPROVED", "Booking Approved"
        BOOKING_REJECTED = "BOOKING_REJECTED", "Booking Rejected"
        BOOKING_CANCELLED = "BOOKING_CANCELLED", "Booking Cancelled"
        BOOKING_REASSIGNED = "BOOKING_REASSIGNED", "Booking Reassigned"
        EXTENSION_REQUESTED = "EXTENSION_REQUESTED", "Extension Requested"
        EXTENSION_APPROVED = "EXTENSION_APPROVED", "Extension Approved"
        EXTENSION_REJECTED = "EXTENSION_REJECTED", "Extension Rejected"
        EXTENSION_WITHDRAWN = "EXTENSION_WITHDRAWN", "Extension Withdrawn"
        MEETING_RESCHEDULED = "MEETING_RESCHEDULED", "Meeting Rescheduled"
        BOOKING_EXPIRED = "BOOKING_EXPIRED", "Booking Expired"
        BOOKING_RESCHEDULED = "BOOKING_RESCHEDULED", "Booking Rescheduled"
        RESCHEDULE_REQUESTED = "RESCHEDULE_REQUESTED", "Reschedule Requested"
        RESCHEDULE_MODIFIED = "RESCHEDULE_MODIFIED", "Reschedule Modified"
        RESCHEDULE_WITHDRAWN = "RESCHEDULE_WITHDRAWN", "Reschedule Withdrawn"
        RESCHEDULE_APPROVED = "RESCHEDULE_APPROVED", "Reschedule Approved"
        RESCHEDULE_REJECTED = "RESCHEDULE_REJECTED", "Reschedule Rejected"
        RESCHEDULE_SUPERSEDED = "RESCHEDULE_SUPERSEDED", "Reschedule Superseded"
        RESCHEDULE_EXPIRED = "RESCHEDULE_EXPIRED", "Reschedule Expired"
        BOOKING_DIRECT_RESCHEDULED = (
            "BOOKING_DIRECT_RESCHEDULED",
            "Booking Direct Rescheduled",
        )
        BOOKING_POSTPONED = "BOOKING_POSTPONED", "Booking Postponed"
        AWAITING_RESCHEDULE_ASSIGNED = (
            "AWAITING_RESCHEDULE_ASSIGNED",
            "Awaiting Reschedule Assigned",
        )
        REGISTRATION_SUBMITTED = "REGISTRATION_SUBMITTED", "Registration Submitted"
        REGISTRATION_APPROVED = "REGISTRATION_APPROVED", "Registration Approved"
        REGISTRATION_REJECTED = "REGISTRATION_REJECTED", "Registration Rejected"

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    booking = models.ForeignKey(
        Booking,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notifications",
    )
    registration_request = models.ForeignKey(
        "accounts.RegistrationRequest",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notifications",
    )
    notification_type = models.CharField(
        max_length=32,
        choices=Type.choices,
    )
    title = models.CharField(max_length=160)
    message = models.TextField()
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "notifications"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["recipient", "is_read", "-created_at"],
            ),
            models.Index(
                fields=["recipient", "-created_at"],
            ),
        ]

    def __str__(self):
        return f"Notification #{self.id} -> {self.recipient_id} ({self.notification_type})"


def default_reminder_lead_minutes() -> list[int]:
    return [30, 10]


class ReportingPolicy(models.Model):
    """Admin-configurable office operating hours used exclusively for utilization analytics."""

    is_configured = models.BooleanField(default=False)
    office_open_time = models.TimeField(null=True, blank=True)
    office_close_time = models.TimeField(null=True, blank=True)
    working_days = models.JSONField(default=list, blank=True)
    holidays = models.JSONField(default=list, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_reporting_policies",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "reporting_policies"

    def __str__(self):
        return f"ReportingPolicy (configured={self.is_configured})"


class EmailReminderSettings(models.Model):
    """Admin-configurable meeting reminder timing & catch-up policy."""

    reminders_enabled = models.BooleanField(default=True)
    lead_minutes = models.JSONField(default=default_reminder_lead_minutes)
    catchup_window_minutes = models.PositiveIntegerField(default=15)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_email_reminder_settings",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "email_reminder_settings"

    def __str__(self):
        return (
            f"EmailReminderSettings (enabled={self.reminders_enabled}, leads={self.lead_minutes})"
        )


class EmailOutboxJob(models.Model):
    """Durable PostgreSQL-backed outbox for transactional email notifications & reminders."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PROCESSING = "PROCESSING", "Processing"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        OBSOLETE = "OBSOLETE", "Obsolete"

    class Category(models.TextChoices):
        DECISION = "DECISION", "Decision / Lifecycle"
        REMINDER = "REMINDER", "Meeting Reminder"

    event_key = models.CharField(max_length=180, unique=True)
    event_type = models.CharField(max_length=64, db_index=True)
    category = models.CharField(
        max_length=20,
        choices=Category.choices,
        default=Category.DECISION,
    )
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_jobs",
    )
    recipient_email = models.EmailField()
    booking = models.ForeignKey(
        Booking,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_jobs",
    )
    reschedule_request = models.ForeignKey(
        MeetingRescheduleRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_jobs",
    )
    scheduled_for_start_time = models.DateTimeField(null=True, blank=True)
    reminder_minutes = models.PositiveIntegerField(null=True, blank=True)
    subject = models.CharField(max_length=255)
    text_body = models.TextField()
    html_body = models.TextField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=3)
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    locked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "email_outbox_jobs"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "next_retry_at"]),
            models.Index(fields=["booking", "category", "status"]),
        ]

    def __str__(self):
        return f"EmailOutboxJob #{self.id} [{self.status}] {self.event_type}"


class MeetingNote(models.Model):
    """Individual typed meeting note per booking and author (kept separate from Booking.notes)."""

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name="member_notes",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meeting_notes",
    )
    content = models.TextField(blank=True, default="")
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "meeting_notes"
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["booking", "author"],
                name="unique_meeting_note_per_booking_author",
            ),
        ]
        indexes = [
            models.Index(fields=["booking", "updated_at"]),
        ]

    def __str__(self):
        return f"MeetingNote #{self.id} (booking={self.booking_id}, author={self.author_id})"


class MeetingSummary(models.Model):
    """Stores the current structured bilingual AI summary per booking.

    Attempt fields are kept separate from completed summary fields so a failed
    regeneration never overwrites the last valid saved summary.
    """

    class Status(models.TextChoices):
        GENERATING = "GENERATING", "Generating"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    booking = models.OneToOneField(
        Booking,
        on_delete=models.CASCADE,
        related_name="ai_summary",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_meeting_summaries",
    )
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="completed_meeting_summaries",
    )

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.GENERATING,
        db_index=True,
    )
    attempt_id = models.UUIDField(null=True, blank=True)
    attempt_started_at = models.DateTimeField(null=True, blank=True)
    attempt_completed_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    attempt_source_fingerprint = models.CharField(max_length=64, blank=True, default="")
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    last_error_message = models.CharField(max_length=255, blank=True, default="")

    bengali_summary = models.JSONField(null=True, blank=True)
    english_summary = models.JSONField(null=True, blank=True)
    provider = models.CharField(max_length=32, default="groq")
    model_name = models.CharField(max_length=128, blank=True, default="")
    prompt_version = models.CharField(max_length=32, blank=True, default="")
    schema_version = models.CharField(max_length=32, blank=True, default="")
    source_note_count = models.PositiveIntegerField(default=0)
    source_fingerprint = models.CharField(max_length=64, blank=True, default="")
    source_manifest = models.JSONField(default=list, blank=True)
    usage_metadata = models.JSONField(default=dict, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "meeting_summaries"
        indexes = [
            models.Index(fields=["status", "lease_expires_at"]),
        ]

    @property
    def has_completed_summary(self) -> bool:
        return (
            self.completed_at is not None
            and isinstance(self.bengali_summary, dict)
            and isinstance(self.english_summary, dict)
        )

    def __str__(self):
        return f"MeetingSummary #{self.id} (booking={self.booking_id}, status={self.status})"


class HandwrittenMeetingNote(models.Model):
    """Stores a private normalized handwritten meeting note page per booking and author.

    Kept strictly separate from typed MeetingNote and excluded from MeetingSummary
    until human-reviewed text is explicitly confirmed and integrated in a later task.
    """

    class ReviewStatus(models.TextChoices):
        UNVERIFIED = "UNVERIFIED", "Unverified"
        CONFIRMED = "CONFIRMED", "Confirmed"

    class OcrStatus(models.TextChoices):
        NOT_REQUESTED = "NOT_REQUESTED", "Not Requested"
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name="handwritten_notes",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handwritten_meeting_notes",
    )
    page_number = models.PositiveSmallIntegerField(default=1)

    # Private compressed binary storage (never included in JSON list/detail serializers)
    image_data = models.BinaryField()
    content_type = models.CharField(max_length=32)
    original_filename = models.CharField(max_length=120, blank=True, default="")
    size_bytes = models.PositiveIntegerField()
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()

    ocr_draft_text = models.TextField(blank=True, default="")
    reviewed_text = models.TextField(blank=True, default="")
    review_status = models.CharField(
        max_length=20,
        choices=ReviewStatus.choices,
        default=ReviewStatus.UNVERIFIED,
        db_index=True,
    )
    revision = models.PositiveIntegerField(default=1)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    # AI OCR tracking (kept strictly separate from human-reviewed text & confirmation)
    ocr_status = models.CharField(
        max_length=20,
        choices=OcrStatus.choices,
        default=OcrStatus.NOT_REQUESTED,
        db_index=True,
    )
    ocr_attempt_id = models.UUIDField(null=True, blank=True)
    ocr_attempt_started_at = models.DateTimeField(null=True, blank=True)
    ocr_attempt_completed_at = models.DateTimeField(null=True, blank=True)
    ocr_lease_expires_at = models.DateTimeField(null=True, blank=True)
    ocr_provider = models.CharField(max_length=32, blank=True, default="")
    ocr_model_name = models.CharField(max_length=128, blank=True, default="")
    ocr_prompt_version = models.CharField(max_length=32, blank=True, default="")
    ocr_usage_metadata = models.JSONField(default=dict, blank=True)
    ocr_last_error_code = models.CharField(max_length=64, blank=True, default="")
    ocr_last_error_message = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "handwritten_meeting_notes"
        ordering = ["page_number", "created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["booking", "author", "page_number"],
                name="unique_handwritten_page_per_booking_author",
            ),
        ]
        indexes = [
            models.Index(fields=["booking", "author", "created_at"]),
            models.Index(fields=["ocr_status", "ocr_lease_expires_at"]),
        ]

    def __str__(self):
        return (
            f"HandwrittenMeetingNote #{self.id} "
            f"(booking={self.booking_id}, author={self.author_id}, page={self.page_number})"
        )


class MeetingAudioTranscript(models.Model):
    """Whisper audio transcription record (raw audio bytes are NEVER stored in PostgreSQL)."""

    class RecordingSource(models.TextChoices):
        TAB_AND_MIC = "TAB_AND_MIC", "Tab and Microphone"
        MICROPHONE = "MICROPHONE", "Microphone"
        UPLOAD = "UPLOAD", "Audio Upload"

    class TranscriptionStatus(models.TextChoices):
        NOT_REQUESTED = "NOT_REQUESTED", "Not Requested"
        PROCESSING = "PROCESSING", "Processing"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        FAILED = "FAILED", "Failed"

    class ReviewStatus(models.TextChoices):
        UNVERIFIED = "UNVERIFIED", "Unverified"
        CONFIRMED = "CONFIRMED", "Confirmed"

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name="audio_transcripts",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audio_transcripts",
    )
    title = models.CharField(max_length=120, blank=True, default="")
    original_filename = models.CharField(max_length=255, blank=True, default="")
    content_type = models.CharField(max_length=100, blank=True, default="")
    size_bytes = models.PositiveIntegerField(default=0)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    recording_source = models.CharField(
        max_length=20,
        choices=RecordingSource.choices,
        default=RecordingSource.UPLOAD,
    )
    transcription_status = models.CharField(
        max_length=20,
        choices=TranscriptionStatus.choices,
        default=TranscriptionStatus.NOT_REQUESTED,
        db_index=True,
    )
    provider = models.CharField(max_length=40, blank=True, default="")
    model_name = models.CharField(max_length=80, blank=True, default="")
    raw_transcript_text = models.TextField(blank=True, default="")
    reviewed_text = models.TextField(blank=True, default="")
    review_status = models.CharField(
        max_length=20,
        choices=ReviewStatus.choices,
        default=ReviewStatus.UNVERIFIED,
        db_index=True,
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=1)
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    last_error_message = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "meeting_audio_transcripts"
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["booking", "author", "created_at"]),
            models.Index(fields=["booking", "review_status"]),
        ]

    def __str__(self):
        return (
            f"MeetingAudioTranscript #{self.id} "
            f"(booking={self.booking_id}, author={self.author_id}, "
            f"status={self.transcription_status})"
        )


class MeetingAttendance(models.Model):
    class Status(models.TextChoices):
        PRESENT = "PRESENT", "Present"
        ABSENT = "ABSENT", "Absent"

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name="attendances",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meeting_attendances",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ABSENT,
        db_index=True,
    )
    checked_in_at = models.DateTimeField(null=True, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="marked_attendances",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "meeting_attendances"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["booking", "user"],
                condition=Q(user__isnull=False),
                name="unique_attendance_per_booking_user",
            ),
        ]
        indexes = [
            models.Index(fields=["booking", "status"]),
        ]

    def __str__(self):
        user_label = self.user.username if self.user else "Deleted User"
        return (
            f"MeetingAttendance #{self.id} "
            f"(booking={self.booking_id}, user={user_label}, status={self.status})"
        )
