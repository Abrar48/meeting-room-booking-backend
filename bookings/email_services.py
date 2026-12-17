import html
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import User
from bookings.models import (
    Booking,
    EmailOutboxJob,
    EmailReminderSettings,
    MeetingExtensionRequest,
    MeetingRescheduleRequest,
)

logger = logging.getLogger(__name__)
DHAKA_TZ = ZoneInfo("Asia/Dhaka")
ALLOWED_REMINDER_LEADS = (1440, 60, 30, 10)
ABANDONED_LOCK_MINUTES = 5
RESERVED_FAKE_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "test.com",
    "localhost",
)


def _is_blocked_fake_email(addr: str) -> bool:
    domain = addr.rsplit("@", 1)[-1].strip().lower()
    return (
        domain in RESERVED_FAKE_DOMAINS
        or domain.endswith(".invalid")
        or domain.endswith(".local")
        or domain.endswith(".example")
    )


def _resolve_delivery_recipient(raw_email: str) -> tuple[str | None, str | None]:
    override = (getattr(settings, "EMAIL_TEST_RECIPIENT_OVERRIDE", "") or "").strip()
    target = override if (override and _is_valid_email(override)) else raw_email.strip()
    provider = (getattr(settings, "EMAIL_PROVIDER", "django") or "django").strip().lower()

    if not override and provider == "resend" and _is_blocked_fake_email(target):
        return None, "Skipped: reserved/fake recipient domain blocked."

    allowlist = [
        e.strip().lower()
        for e in (getattr(settings, "EMAIL_ALLOWED_RECIPIENTS", []) or [])
        if e.strip()
    ]
    if allowlist and target.lower() not in allowlist:
        return None, "Skipped: recipient not in EMAIL_ALLOWED_RECIPIENTS."
    return target, None


def _send_via_resend(
    *,
    from_email: str,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str,
    idempotency_key: str,
) -> str | None:
    api_key = (getattr(settings, "RESEND_API_KEY", "") or "").strip()
    if not api_key:
        raise RuntimeError("RESEND_API_KEY is not configured.")
    api_url = (
        getattr(settings, "RESEND_API_URL", "https://api.resend.com/emails")
        or "https://api.resend.com/emails"
    ).strip()
    timeout_sec = int(getattr(settings, "EMAIL_TIMEOUT_SECONDS", 10) or 10)

    payload = json.dumps(
        {
            "from": from_email,
            "to": [to_email],
            "subject": subject,
            "text": text_body,
            "html": html_body,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        api_url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key[:256],
            "User-Agent": "MeetingRoomBookingSystem/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            return str(data.get("id") or "") or None
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Resend HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Resend network error: {exc.reason}") from None


def get_or_create_email_reminder_settings() -> EmailReminderSettings:
    obj = EmailReminderSettings.objects.order_by("id").first()
    if obj is None:
        obj = EmailReminderSettings.objects.create(
            reminders_enabled=True,
            lead_minutes=[30, 10],
            catchup_window_minutes=15,
        )
    return obj


def _format_dhaka_range(start_dt: datetime, end_dt: datetime) -> str:
    s = start_dt.astimezone(DHAKA_TZ)
    e = end_dt.astimezone(DHAKA_TZ)
    if s.date() == e.date():
        return f"{s.strftime('%d %b %Y, %I:%M %p')} – {e.strftime('%I:%M %p')} (Asia/Dhaka)"
    return f"{s.strftime('%d %b %Y, %I:%M %p')} – {e.strftime('%d %b %Y, %I:%M %p')} (Asia/Dhaka)"


def _is_valid_email(addr: str | None) -> bool:
    if not addr or not isinstance(addr, str):
        return False
    try:
        validate_email(addr.strip())
        return True
    except ValidationError:
        return False


def render_booking_email(
    *,
    heading: str,
    summary_line: str,
    booking: Booking,
    status_label: str,
    reason: str = "",
    previous_range: str = "",
    updated_range: str = "",
    app_path: str = "/",
    include_team: bool = True,
) -> tuple[str, str]:
    base_url = getattr(settings, "APP_BASE_URL", "http://127.0.0.1:5173").rstrip("/")
    safe_url = f"{base_url}{app_path}"
    cur_range = updated_range or _format_dhaka_range(booking.start_time, booking.end_time)
    team_name = booking.team.name if (include_team and booking.team) else ""

    text_lines = [
        heading,
        "=" * len(heading),
        "",
        summary_line,
        "",
        f"Meeting: {booking.purpose}",
    ]
    if team_name:
        text_lines.append(f"Team: {team_name}")
    text_lines.append(f"Status: {status_label}")
    if previous_range:
        text_lines.append(f"Previous Schedule: {previous_range}")
    text_lines.append(f"Schedule: {cur_range}")
    if reason:
        text_lines.append(f"Note / Reason: {reason}")
    text_lines.extend(["", f"Open in Meeting Room System: {safe_url}"])
    text_body = "\n".join(text_lines)

    esc = html.escape
    prev_row = (
        f"<tr><td style='padding:6px 0;color:#9aa0b0;'>Previous Schedule</td>"
        f"<td style='padding:6px 0;color:#e4e6ef;'>{esc(previous_range)}</td></tr>"
        if previous_range
        else ""
    )
    team_row = (
        f"<tr><td style='padding:6px 0;color:#9aa0b0;'>Team</td>"
        f"<td style='padding:6px 0;color:#e4e6ef;'>{esc(team_name)}</td></tr>"
        if team_name
        else ""
    )
    reason_row = (
        f"<tr><td style='padding:6px 0;color:#9aa0b0;'>Reason / Note</td>"
        f"<td style='padding:6px 0;color:#e4e6ef;'>{esc(reason)}</td></tr>"
        if reason
        else ""
    )

    html_body = f"""<!doctype html>
<html>
<body style="margin:0;padding:24px;background:#14151a;font-family:Arial,sans-serif;color:#f5f6fa;">
  <div style="max-width:580px;margin:0 auto;background:#1e1f26;border:1px solid #323440;">
    <div style="background:#d62472;padding:16px 22px;color:#ffffff;font-weight:700;font-size:17px;">
      Meeting Room Booking System
    </div>
    <div style="padding:22px;">
      <h2 style="margin:0 0 10px;font-size:19px;color:#ffffff;">{esc(heading)}</h2>
      <p style="margin:0 0 16px;color:#cfd3e0;line-height:1.5;">{esc(summary_line)}</p>
      <table style="width:100%;border-collapse:collapse;font-size:14px;">
        <tr>
          <td style="padding:6px 0;color:#9aa0b0;width:150px;">Meeting</td>
          <td style="padding:6px 0;color:#ffffff;font-weight:600;">{esc(booking.purpose)}</td>
        </tr>
        {team_row}
        <tr>
          <td style="padding:6px 0;color:#9aa0b0;">Status</td>
          <td style="padding:6px 0;color:#f06292;font-weight:600;">{esc(status_label)}</td>
        </tr>
        {prev_row}
        <tr>
          <td style="padding:6px 0;color:#9aa0b0;">Schedule</td>
          <td style="padding:6px 0;color:#ffffff;">{esc(cur_range)}</td>
        </tr>
        {reason_row}
      </table>
      <div style="margin-top:20px;">
        <a href="{esc(safe_url)}"
           style="display:inline-block;background:#d62472;color:#fff;padding:10px 18px;">
          Open Application
        </a>
      </div>
    </div>
  </div>
</body>
</html>"""
    return text_body, html_body


def queue_email_job(
    *,
    event_key: str,
    event_type: str,
    recipient_user: User | None,
    recipient_email: str | None,
    subject: str,
    text_body: str,
    html_body: str,
    category: str = EmailOutboxJob.Category.DECISION,
    booking: Booking | None = None,
    reschedule_request: MeetingRescheduleRequest | None = None,
    scheduled_for_start_time: datetime | None = None,
    reminder_minutes: int | None = None,
) -> EmailOutboxJob | None:
    if not _is_valid_email(recipient_email):
        return None
    clean_email = recipient_email.strip()
    try:
        job, _created = EmailOutboxJob.objects.get_or_create(
            event_key=event_key[:180],
            defaults={
                "event_type": event_type,
                "category": category,
                "recipient_user": recipient_user,
                "recipient_email": clean_email,
                "booking": booking,
                "reschedule_request": reschedule_request,
                "scheduled_for_start_time": scheduled_for_start_time,
                "reminder_minutes": reminder_minutes,
                "subject": subject[:255],
                "text_body": text_body,
                "html_body": html_body,
                "status": EmailOutboxJob.Status.PENDING,
                "next_retry_at": timezone.now(),
            },
        )
        return job
    except IntegrityError:
        return EmailOutboxJob.objects.filter(event_key=event_key[:180]).first()


def invalidate_pending_reminders_for_booking(booking: Booking) -> int:
    return EmailOutboxJob.objects.filter(
        booking=booking,
        category=EmailOutboxJob.Category.REMINDER,
        status=EmailOutboxJob.Status.PENDING,
    ).update(
        status=EmailOutboxJob.Status.OBSOLETE,
        last_error="Invalidated due to booking status or schedule change.",
        updated_at=timezone.now(),
    )


def queue_booking_decision_email(booking: Booking, event_type: str, reason: str = "") -> None:
    if event_type in ("BOOKING_REJECTED", "BOOKING_CANCELLED"):
        invalidate_pending_reminders_for_booking(booking)

    labels = {
        "BOOKING_APPROVED": (
            "Booking Approved",
            "Your meeting room booking has been confirmed.",
            "CONFIRMED",
        ),
        "BOOKING_REJECTED": (
            "Booking Rejected",
            "Your meeting room booking request was rejected.",
            "REJECTED",
        ),
        "BOOKING_CANCELLED": (
            "Booking Cancelled",
            "Your meeting room booking has been cancelled.",
            "CANCELLED",
        ),
    }
    heading, summary, status_lbl = labels.get(
        event_type, ("Booking Update", "Your booking status was updated.", booking.status)
    )
    text_body, html_body = render_booking_email(
        heading=heading,
        summary_line=summary,
        booking=booking,
        status_label=status_lbl,
        reason=reason,
        app_path="/app/my-requests",
    )
    ts_key = int(booking.updated_at.timestamp()) if booking.updated_at else 0
    queue_email_job(
        event_key=f"{event_type.lower()}:{booking.id}:{ts_key}",
        event_type=event_type,
        recipient_user=booking.requester,
        recipient_email=booking.requester.email if booking.requester else None,
        subject=f"[{status_lbl}] {booking.purpose}",
        text_body=text_body,
        html_body=html_body,
        booking=booking,
    )


def queue_reschedule_submitted_email(res_req: MeetingRescheduleRequest) -> None:
    admins = User.objects.filter(role=User.Role.ADMIN, is_active=True)
    new_range = _format_dhaka_range(res_req.requested_start_time, res_req.requested_end_time)
    prev_range = _format_dhaka_range(res_req.original_start_time, res_req.original_end_time)
    text_body, html_body = render_booking_email(
        heading="Reschedule Request Submitted",
        summary_line=(
            f"{res_req.requester.username} requested a new time slot for an upcoming meeting."
        ),
        booking=res_req.booking,
        status_label="RESCHEDULE PENDING",
        reason=res_req.reason,
        previous_range=prev_range,
        updated_range=new_range,
        app_path="/admin/pending-queue",
    )
    for admin in admins:
        queue_email_job(
            event_key=f"reschedule_req_submitted:{res_req.id}:v{res_req.version}:admin:{admin.id}",
            event_type="RESCHEDULE_REQUESTED",
            recipient_user=admin,
            recipient_email=admin.email,
            subject=f"[Reschedule Request] {res_req.booking.purpose}",
            text_body=text_body,
            html_body=html_body,
            booking=res_req.booking,
            reschedule_request=res_req,
        )


def queue_reschedule_decision_email(
    res_req: MeetingRescheduleRequest, *, approved: bool, reason: str = ""
) -> None:
    if approved:
        invalidate_pending_reminders_for_booking(res_req.booking)
    prev_range = _format_dhaka_range(res_req.original_start_time, res_req.original_end_time)
    if approved:
        heading = "Reschedule Request Approved"
        summary = "Your meeting reschedule request was approved."
        status_lbl = "RESCHEDULED"
        upd_range = _format_dhaka_range(res_req.booking.start_time, res_req.booking.end_time)
    else:
        heading = "Reschedule Request Rejected"
        summary = (
            "Your reschedule request was rejected. Your original meeting slot remains unchanged."
        )
        status_lbl = "REJECTED (ORIGINAL PRESERVED)"
        upd_range = _format_dhaka_range(res_req.booking.start_time, res_req.booking.end_time)

    text_body, html_body = render_booking_email(
        heading=heading,
        summary_line=summary,
        booking=res_req.booking,
        status_label=status_lbl,
        reason=reason,
        previous_range=prev_range if approved else "",
        updated_range=upd_range,
        app_path="/app/my-requests",
    )
    queue_email_job(
        event_key=f"reschedule_decision:{res_req.id}:{'app' if approved else 'rej'}",
        event_type="RESCHEDULE_APPROVED" if approved else "RESCHEDULE_REJECTED",
        recipient_user=res_req.requester,
        recipient_email=res_req.requester.email if res_req.requester else None,
        subject=f"[{status_lbl}] {res_req.booking.purpose}",
        text_body=text_body,
        html_body=html_body,
        booking=res_req.booking,
        reschedule_request=res_req,
    )


def queue_direct_reschedule_email(
    booking: Booking, old_start: datetime, old_end: datetime, reason: str = ""
) -> None:
    invalidate_pending_reminders_for_booking(booking)
    prev_range = _format_dhaka_range(old_start, old_end)
    text_body, html_body = render_booking_email(
        heading="Meeting Rescheduled by Administrator",
        summary_line="An administrator updated the schedule for your meeting.",
        booking=booking,
        status_label="RESCHEDULED",
        reason=reason,
        previous_range=prev_range,
        app_path="/app/my-requests",
    )
    queue_email_job(
        event_key=f"direct_reschedule:{booking.id}:r{booking.rescheduled_count}",
        event_type="ADMIN_DIRECT_RESCHEDULED",
        recipient_user=booking.requester,
        recipient_email=booking.requester.email if booking.requester else None,
        subject=f"[Rescheduled] {booking.purpose}",
        text_body=text_body,
        html_body=html_body,
        booking=booking,
    )


def queue_conflict_displaced_email(
    booking: Booking,
    *,
    outcome: str,
    old_start: datetime,
    old_end: datetime,
    reason: str = "",
) -> None:
    """Queue email for displaced team without leaking another team's private justification."""
    invalidate_pending_reminders_for_booking(booking)
    prev_range = _format_dhaka_range(old_start, old_end)
    if outcome == "SHIFT":
        heading = "Meeting Shifted Due to Priority Conflict"
        summary = "Your meeting was moved to a new time slot to accommodate a priority booking."
        status_lbl = "SHIFTED"
        ev = "CONFLICT_SHIFTED"
    elif outcome == "CANCEL":
        heading = "Meeting Cancelled Due to Priority Conflict"
        summary = "Your meeting was cancelled due to a priority scheduling conflict."
        status_lbl = "CANCELLED"
        ev = "CONFLICT_CANCELLED"
    else:
        heading = "Meeting Postponed (Awaiting Reschedule)"
        summary = "Your meeting was postponed due to a priority conflict and awaits a new slot."
        status_lbl = "AWAITING RESCHEDULE"
        ev = "CONFLICT_POSTPONED"

    text_body, html_body = render_booking_email(
        heading=heading,
        summary_line=summary,
        booking=booking,
        status_label=status_lbl,
        reason=reason,
        previous_range=prev_range,
        app_path="/app/my-requests",
    )
    ts_ms = int(timezone.now().timestamp() * 1000)
    queue_email_job(
        event_key=f"conflict_{outcome.lower()}:{booking.id}:{ts_ms}",
        event_type=ev,
        recipient_user=booking.requester,
        recipient_email=booking.requester.email if booking.requester else None,
        subject=f"[{status_lbl}] {booking.purpose}",
        text_body=text_body,
        html_body=html_body,
        booking=booking,
    )


def queue_awaiting_assigned_email(booking: Booking, reason: str = "") -> None:
    invalidate_pending_reminders_for_booking(booking)
    text_body, html_body = render_booking_email(
        heading="Replacement Slot Assigned",
        summary_line="An administrator assigned a new confirmed slot for your postponed meeting.",
        booking=booking,
        status_label="CONFIRMED",
        reason=reason,
        app_path="/app/my-requests",
    )
    queue_email_job(
        event_key=f"awaiting_assigned:{booking.id}:r{booking.rescheduled_count}",
        event_type="AWAITING_RESCHEDULE_ASSIGNED",
        recipient_user=booking.requester,
        recipient_email=booking.requester.email if booking.requester else None,
        subject=f"[Slot Assigned] {booking.purpose}",
        text_body=text_body,
        html_body=html_body,
        booking=booking,
    )


def queue_extension_decision_email(
    ext_req: MeetingExtensionRequest, *, approved: bool, reason: str = ""
) -> None:
    status_lbl = "EXTENSION APPROVED" if approved else "EXTENSION REJECTED"
    heading = "Meeting Extension Approved" if approved else "Meeting Extension Rejected"
    summary = (
        f"Your {ext_req.requested_minutes}-minute extension request was approved."
        if approved
        else f"Your {ext_req.requested_minutes}-minute extension request was rejected."
    )
    text_body, html_body = render_booking_email(
        heading=heading,
        summary_line=summary,
        booking=ext_req.booking,
        status_label=status_lbl,
        reason=reason,
        app_path="/app/dashboard",
    )
    queue_email_job(
        event_key=f"ext_decision:{ext_req.id}:{'app' if approved else 'rej'}",
        event_type="EXTENSION_APPROVED" if approved else "EXTENSION_REJECTED",
        recipient_user=ext_req.requester,
        recipient_email=ext_req.requester.email if ext_req.requester else None,
        subject=f"[{status_lbl}] {ext_req.booking.purpose}",
        text_body=text_body,
        html_body=html_body,
        booking=ext_req.booking,
    )


def enqueue_due_reminders(*, now=None, batch_size: int = 200) -> int:
    """Queue upcoming confirmed meeting reminders within the bounded catch-up window."""
    current_time = now or timezone.now()
    cfg = get_or_create_email_reminder_settings()
    if not cfg.reminders_enabled:
        return 0

    leads = sorted(
        {int(m) for m in (cfg.lead_minutes or []) if int(m) in ALLOWED_REMINDER_LEADS}, reverse=True
    )
    if not leads:
        return 0

    max_lead = max(leads)
    catchup = timedelta(minutes=int(cfg.catchup_window_minutes or 15))
    bookings = (
        Booking.objects.select_related("team", "requester")
        .filter(
            status=Booking.Status.APPROVED,
            actual_start_time__isnull=True,
            actual_finish_time__isnull=True,
            start_time__gt=current_time,
            start_time__lte=current_time + timedelta(minutes=max_lead),
        )
        .order_by("start_time")[:batch_size]
    )

    queued = 0
    for booking in bookings:
        user = booking.requester
        if not user or not user.is_active or not user.email_reminders_enabled:
            continue
        if not _is_valid_email(user.email):
            continue

        for lead in leads:
            trigger_at = booking.start_time - timedelta(minutes=lead)
            if trigger_at <= current_time <= trigger_at + catchup:
                ev_key = f"reminder:{booking.id}:{lead}m:{booking.start_time.isoformat()}"
                if EmailOutboxJob.objects.filter(event_key=ev_key).exists():
                    continue
                label = "24 hours" if lead == 1440 else f"{lead} minutes"
                text_body, html_body = render_booking_email(
                    heading=f"Upcoming Meeting Reminder ({label})",
                    summary_line=f"Your confirmed meeting starts in approximately {label}.",
                    booking=booking,
                    status_label="CONFIRMED",
                    app_path="/app/dashboard",
                )
                job = queue_email_job(
                    event_key=ev_key,
                    event_type="MEETING_REMINDER",
                    category=EmailOutboxJob.Category.REMINDER,
                    recipient_user=user,
                    recipient_email=user.email,
                    subject=f"[Reminder: {label}] {booking.purpose}",
                    text_body=text_body,
                    html_body=html_body,
                    booking=booking,
                    scheduled_for_start_time=booking.start_time,
                    reminder_minutes=lead,
                )
                if (
                    job is not None
                    and job.attempts == 0
                    and job.status == EmailOutboxJob.Status.PENDING
                ):
                    queued += 1
    return queued


def process_email_outbox(*, batch_size: int = 50, now=None) -> dict:
    """Claim pending/abandoned jobs with SKIP LOCKED and deliver outside the claim transaction."""
    current_time = now or timezone.now()
    abandoned_before = current_time - timedelta(minutes=ABANDONED_LOCK_MINUTES)

    with transaction.atomic():
        claim_qs = (
            EmailOutboxJob.objects.select_for_update(skip_locked=True)
            .filter(
                Q(
                    status=EmailOutboxJob.Status.PENDING,
                    next_retry_at__isnull=True,
                )
                | Q(
                    status=EmailOutboxJob.Status.PENDING,
                    next_retry_at__lte=current_time,
                )
                | Q(
                    status=EmailOutboxJob.Status.PROCESSING,
                    locked_at__lte=abandoned_before,
                )
            )
            .order_by("created_at", "id")[:batch_size]
        )
        claimed_ids = list(claim_qs.values_list("id", flat=True))
        if claimed_ids:
            EmailOutboxJob.objects.filter(id__in=claimed_ids).update(
                status=EmailOutboxJob.Status.PROCESSING,
                locked_at=current_time,
                updated_at=current_time,
            )

    stats = {"claimed": len(claimed_ids), "sent": 0, "obsolete": 0, "retried": 0, "failed": 0}
    if not claimed_ids:
        return stats

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@meetingroom.local")
    provider = (getattr(settings, "EMAIL_PROVIDER", "django") or "django").strip().lower()
    min_created_raw = (getattr(settings, "EMAIL_MIN_CREATED_AT", "") or "").strip()
    min_created_dt = None
    if min_created_raw:
        try:
            min_created_dt = datetime.fromisoformat(min_created_raw.replace("Z", "+00:00"))
        except ValueError:
            min_created_dt = None

    for job_id in claimed_ids:
        job = EmailOutboxJob.objects.select_related("booking", "recipient_user").get(id=job_id)

        if min_created_dt is not None and job.created_at < min_created_dt:
            job.status = EmailOutboxJob.Status.OBSOLETE
            job.locked_at = None
            job.last_error = "Skipped: queued before EMAIL_MIN_CREATED_AT cutover."
            job.save(update_fields=["status", "locked_at", "last_error", "updated_at"])
            stats["obsolete"] += 1
            continue

        # Revalidate reminders against current booking state before sending
        if job.category == EmailOutboxJob.Category.REMINDER:
            b = job.booking
            is_valid = bool(
                b is not None
                and b.status == Booking.Status.APPROVED
                and b.actual_start_time is None
                and b.actual_finish_time is None
                and b.start_time > current_time
                and (
                    job.scheduled_for_start_time is None
                    or b.start_time == job.scheduled_for_start_time
                )
                and (job.recipient_user is None or job.recipient_user.email_reminders_enabled)
            )
            if not is_valid:
                job.status = EmailOutboxJob.Status.OBSOLETE
                job.locked_at = None
                job.last_error = "Obsolete: booking state or schedule changed before send."
                job.save(update_fields=["status", "locked_at", "last_error", "updated_at"])
                stats["obsolete"] += 1
                continue

        target_email, skip_reason = _resolve_delivery_recipient(job.recipient_email)
        if target_email is None:
            job.status = EmailOutboxJob.Status.OBSOLETE
            job.locked_at = None
            job.last_error = skip_reason or "Skipped by recipient policy."
            job.save(update_fields=["status", "locked_at", "last_error", "updated_at"])
            stats["obsolete"] += 1
            continue

        try:
            if provider == "resend":
                provider_id = _send_via_resend(
                    from_email=from_email,
                    to_email=target_email,
                    subject=job.subject,
                    text_body=job.text_body,
                    html_body=job.html_body,
                    idempotency_key=job.event_key,
                )
                note = (
                    f"Accepted by Resend (id={provider_id})"
                    if provider_id
                    else "Accepted by Resend"
                )
            else:
                msg = EmailMultiAlternatives(
                    subject=job.subject,
                    body=job.text_body,
                    from_email=from_email,
                    to=[target_email],
                )
                msg.attach_alternative(job.html_body, "text/html")
                msg.send(fail_silently=False)
                note = ""

            job.status = EmailOutboxJob.Status.SENT
            job.sent_at = timezone.now()
            job.locked_at = None
            job.last_error = note[:240]
            job.save(update_fields=["status", "sent_at", "locked_at", "last_error", "updated_at"])
            stats["sent"] += 1
        except Exception as exc:
            logger.warning("EmailOutboxJob #%s delivery failed: %s", job.id, str(exc))
            job.attempts += 1
            job.locked_at = None
            job.last_error = str(exc)[:240]
            if job.attempts >= job.max_attempts:
                job.status = EmailOutboxJob.Status.FAILED
                job.next_retry_at = None
                stats["failed"] += 1
            else:
                job.status = EmailOutboxJob.Status.PENDING
                job.next_retry_at = timezone.now() + timedelta(minutes=2**job.attempts)
                stats["retried"] += 1
            job.save(
                update_fields=[
                    "attempts",
                    "status",
                    "next_retry_at",
                    "locked_at",
                    "last_error",
                    "updated_at",
                ]
            )

    return stats


def queue_registration_decision_email(
    reg_req,
    *,
    approved: bool,
    reason: str = "",
) -> EmailOutboxJob | None:
    """Queue an outbox email for a registration approval/rejection decision."""
    from django.utils.html import escape

    user = reg_req.user
    team_name = (
        reg_req.approved_team.name
        if approved and reg_req.approved_team
        else reg_req.requested_team.name
    )
    status_label = "APPROVED" if approved else "NOT APPROVED"
    subject = (
        f"[Meeting Room] Account Registration Approved ({user.username})"
        if approved
        else f"[Meeting Room] Account Registration Update ({user.username})"
    )
    note_line = f"\nNote from Administrator: {reason.strip()}" if reason.strip() else ""
    if approved:
        text_body = (
            f"Hello {reg_req.full_name},\n\n"
            f"Your Meeting Room Booking System account registration ({user.username}) "
            f"has been approved.\n"
            f"Assigned Team: {team_name}\n"
            f"Role: Team Member{note_line}\n\n"
            f"You may now sign in at: {settings.APP_BASE_URL}/login\n"
        )
    else:
        text_body = (
            f"Hello {reg_req.full_name},\n\n"
            f"Your Meeting Room Booking System account registration ({user.username}) "
            f"was not approved.{note_line}\n\n"
            f"Please contact your administrator if you need assistance.\n"
        )

    html_body = (
        f"<p>Hello {escape(reg_req.full_name)},</p>"
        f"<p>Your Meeting Room Booking System account registration "
        f"(<strong>{escape(user.username)}</strong>) status: "
        f"<strong>{status_label}</strong>.</p>"
        + (f"<p>Assigned Team: <strong>{escape(team_name)}</strong></p>" if approved else "")
        + (f"<p>Administrator Note: {escape(reason.strip())}</p>" if reason.strip() else "")
        + (
            f'<p><a href="{escape(settings.APP_BASE_URL)}/login">Sign in to Workspace</a></p>'
            if approved
            else "<p>Please contact your administrator if you need assistance.</p>"
        )
    )
    return queue_email_job(
        event_key=f"registration_decision:{reg_req.id}:{reg_req.status}",
        event_type="REGISTRATION_APPROVED" if approved else "REGISTRATION_REJECTED",
        recipient_user=user,
        recipient_email=user.email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        category=EmailOutboxJob.Category.DECISION,
        booking=None,
    )
