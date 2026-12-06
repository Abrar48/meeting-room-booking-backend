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
        on_delete=models.CASCADE,
        related_name="booking_requests",
    )
    purpose = models.CharField(max_length=255)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    original_start_time = models.DateTimeField(null=True, blank=True)
    original_end_time = models.DateTimeField(null=True, blank=True)
    actual_start_time = models.DateTimeField(null=True, blank=True)
    actual_finish_time = models.DateTimeField(null=True, blank=True)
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
        on_delete=models.CASCADE,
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
        on_delete=models.CASCADE,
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
        return (
            f"Reschedule #{self.id} for Booking #{self.booking_id} ({self.status})"
        )


class BookingAuditLog(models.Model):
    class Action(models.TextChoices):
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        CANCELLED = "CANCELLED", "Cancelled"
        REASSIGNED = "REASSIGNED", "Reassigned"
        STARTED = "STARTED", "Started"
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
        RESCHEDULE_SUPERSEDED = "RESCHEDULE_SUPERSEDED", "Reschedule Superseded"
        RESCHEDULE_EXPIRED = "RESCHEDULE_EXPIRED", "Reschedule Expired"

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
        return (
            f"Notification #{self.id} -> {self.recipient_id} "
            f"({self.notification_type})"
        )