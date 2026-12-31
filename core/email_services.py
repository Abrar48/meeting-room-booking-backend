"""Fail-safe asynchronous transactional email service (Gmail SMTP / Resend-swappable)."""

from __future__ import annotations

import html
import json
import logging
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime
from email.utils import parseaddr
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.db import transaction

logger = logging.getLogger(__name__)
DHAKA_TZ = ZoneInfo("Asia/Dhaka")


def _is_valid_email(addr: str | None) -> bool:
    if not addr or not isinstance(addr, str):
        return False
    try:
        validate_email(addr.strip())
        return True
    except ValidationError:
        return False


def _clean_recipients(recipients: Iterable[str | None]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in recipients:
        if not _is_valid_email(raw):
            continue
        addr = raw.strip()  # type: ignore[union-attr]
        key = addr.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(addr)
    return cleaned


def _get_admin_recipients() -> list[str]:
    from django.contrib.auth import get_user_model

    User = get_user_model()
    emails = list(
        User.objects.filter(role=User.Role.ADMIN, is_active=True)
        .exclude(email="")
        .values_list("email", flat=True)
    )
    fallback = (getattr(settings, "ADMIN_NOTIFICATION_EMAIL", "") or "").strip()
    if fallback:
        emails.append(fallback)
    return _clean_recipients(emails)


def _format_dhaka_range(start_dt: datetime, end_dt: datetime) -> str:
    s = start_dt.astimezone(DHAKA_TZ)
    e = end_dt.astimezone(DHAKA_TZ)
    if s.date() == e.date():
        return f"{s.strftime('%d %b %Y, %I:%M %p')} – {e.strftime('%I:%M %p')} (Asia/Dhaka)"
    return f"{s.strftime('%d %b %Y, %I:%M %p')} – {e.strftime('%d %b %Y, %I:%M %p')} (Asia/Dhaka)"


def _frontend_url(path: str = "/login") -> str:
    base = (
        getattr(settings, "FRONTEND_APP_URL", "")
        or getattr(settings, "APP_BASE_URL", "")
        or "https://meeting-room-booking-9z6j.onrender.com"
    ).rstrip("/")
    suffix = path if path.startswith("/") else f"/{path}"
    return f"{base}{suffix}"


def _build_html_email(
    *,
    heading: str,
    body_lines: list[str],
    status_badge: str = "",
    cta_label: str = "Open Workspace",
    cta_path: str = "/login",
) -> str:
    safe_heading = html.escape(heading)
    safe_badge = html.escape(status_badge)
    safe_cta = html.escape(cta_label)
    safe_url = html.escape(_frontend_url(cta_path))
    badge_html = (
        f'<span style="display:inline-block;padding:4px 12px;border-radius:999px;'
        f"background:#fce4ec;color:#ad1457;font-size:12px;font-weight:700;"
        f'margin-bottom:14px;">{safe_badge}</span>'
        if safe_badge
        else ""
    )
    paragraphs = "".join(
        f'<p style="margin:0 0 12px;color:#27272a;font-size:14px;line-height:1.55;">'
        f"{html.escape(line)}</p>"
        for line in body_lines
        if line
    )
    return (
        '<!doctype html><html><body style="margin:0;padding:24px;background:#f4f4f5;'
        'font-family:Arial,Helvetica,sans-serif;">'
        '<div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:14px;'
        'overflow:hidden;border:1px solid #e4e4e7;">'
        '<div style="background:#242426;padding:20px 24px;border-bottom:3px solid #d81b60;">'
        '<span style="color:#ffffff;font-size:17px;font-weight:700;">'
        "Meeting Room Booking System</span></div>"
        '<div style="padding:24px;">'
        f"{badge_html}"
        f'<h2 style="margin:0 0 14px;color:#18181b;font-size:20px;">{safe_heading}</h2>'
        f"{paragraphs}"
        f'<div style="margin-top:20px;">'
        f'<a href="{safe_url}" style="display:inline-block;padding:10px 20px;'
        f"border-radius:8px;background:#d81b60;color:#ffffff;text-decoration:none;"
        f'font-size:14px;font-weight:600;">{safe_cta}</a></div></div>'
        '<div style="padding:14px 24px;background:#fafafa;border-top:1px solid #e4e4e7;'
        'color:#71717a;font-size:12px;">Automated workspace notification · Do not reply.'
        "</div></div></body></html>"
    )


def _send_via_brevo_http(
    *,
    api_key: str,
    from_email: str,
    recipients: list[str],
    subject: str,
    plain_body: str,
    html_body: str | None = None,
    timeout: int = 10,
) -> None:
    api_url = (
        getattr(settings, "BREVO_API_URL", "")
        or os.environ.get("BREVO_API_URL", "")
        or "https://api.brevo.com/v3/smtp/email"
    ).strip()
    sender_name, sender_addr = parseaddr(from_email)
    payload: dict[str, object] = {
        "sender": {
            "name": sender_name or "Meeting Room Booking",
            "email": sender_addr or from_email,
        },
        "to": [{"email": addr} for addr in recipients],
        "subject": subject,
        "textContent": plain_body,
    }
    if html_body:
        payload["htmlContent"] = html_body

    req = urllib.request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "api-key": api_key,
            "content-type": "application/json",
            "accept": "application/json",
            "User-Agent": "MeetingRoomBookingSystem/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                body = resp.read().decode("utf-8", errors="replace")[:500]
                logger.error(
                    "Brevo API returned non-2xx status=%s body=%s (subject=%r).",
                    resp.status,
                    body,
                    subject,
                )
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            err_body = ""
        logger.error(
            "Brevo API HTTPError status=%s body=%s (subject=%r).",
            exc.code,
            err_body,
            subject,
        )


def _send_via_resend_http(
    *,
    api_key: str,
    from_email: str,
    recipients: list[str],
    subject: str,
    plain_body: str,
    html_body: str | None = None,
    timeout: int = 10,
) -> None:
    api_url = (
        getattr(settings, "RESEND_API_URL", "https://api.resend.com/emails")
        or "https://api.resend.com/emails"
    ).strip()
    payload: dict[str, object] = {
        "from": from_email,
        "to": recipients,
        "subject": subject,
        "text": plain_body,
    }
    if html_body:
        payload["html"] = html_body

    req = urllib.request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "MeetingRoomBookingSystem/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                body = resp.read().decode("utf-8", errors="replace")[:500]
                logger.error(
                    "Resend API returned non-2xx status=%s body=%s (subject=%r).",
                    resp.status,
                    body,
                    subject,
                )
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            err_body = ""
        logger.error(
            "Resend API HTTPError status=%s body=%s (subject=%r).",
            exc.code,
            err_body,
            subject,
        )


def _deliver_email_sync(
    *,
    subject: str,
    plain_body: str,
    recipients: list[str],
    html_body: str | None = None,
) -> None:
    try:
        from_email = (
            getattr(settings, "DEFAULT_FROM_EMAIL", "")
            or getattr(settings, "EMAIL_HOST_USER", "")
            or "noreply@meetingroom.local"
        )
        timeout = int(getattr(settings, "EMAIL_TIMEOUT_SECONDS", 10) or 10)
        brevo_api_key = (
            getattr(settings, "BREVO_API_KEY", "") or os.environ.get("BREVO_API_KEY", "")
        ).strip()
        if brevo_api_key:
            _send_via_brevo_http(
                api_key=brevo_api_key,
                from_email=from_email,
                recipients=recipients,
                subject=subject,
                plain_body=plain_body,
                html_body=html_body,
                timeout=timeout,
            )
            return

        resend_api_key = (getattr(settings, "RESEND_API_KEY", "") or "").strip()
        if resend_api_key:
            _send_via_resend_http(
                api_key=resend_api_key,
                from_email=from_email,
                recipients=recipients,
                subject=subject,
                plain_body=plain_body,
                html_body=html_body,
                timeout=timeout,
            )
            return

        backend_override = getattr(settings, "EMAIL_BACKEND", None)
        connection = (
            get_connection(backend=backend_override, fail_silently=False)
            if backend_override
            else get_connection(fail_silently=False)
        )
        if hasattr(connection, "timeout") and getattr(connection, "timeout", None) is None:
            connection.timeout = timeout

        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_body,
            from_email=from_email,
            to=recipients,
            connection=connection,
        )
        if html_body:
            msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
    except Exception:
        logger.exception("Failed to send transactional email (subject=%r).", subject)


def send_email_async(
    subject: str,
    plain_body: str,
    recipient_list: Iterable[str | None],
    html_body: str | None = None,
) -> bool:
    """Send an email on a daemon thread without blocking or raising into API views."""
    if not bool(getattr(settings, "EMAIL_ENABLED", False)):
        logger.debug("EMAIL_ENABLED is False; skipping email (subject=%r).", subject)
        return False

    recipients = _clean_recipients(recipient_list)
    if not recipients:
        logger.debug("No valid recipients; skipping email (subject=%r).", subject)
        return False

    worker = threading.Thread(
        target=_deliver_email_sync,
        kwargs={
            "subject": subject,
            "plain_body": plain_body,
            "recipients": recipients,
            "html_body": html_body,
        },
        daemon=True,
    )
    worker.start()
    return True


def schedule_email_after_commit(func: Callable[..., object], *args, **kwargs) -> None:
    """Schedule an email helper to run strictly after the DB transaction commits."""

    def _runner() -> None:
        try:
            func(*args, **kwargs)
        except Exception:
            logger.exception("Unexpected error in post-commit email hook %r.", func)

    transaction.on_commit(_runner)


def send_registration_pending_emails(user) -> None:
    """Notify both the registering member (pending) and active admins."""
    display_name = f"{user.first_name} {user.last_name}".strip() or user.username
    team_name = user.team.name if getattr(user, "team", None) else "Unassigned"

    # Member confirmation
    member_subject = "Account registration received — pending approval"
    member_lines = [
        f"Hello {display_name},",
        "Your account registration request for the Meeting Room Booking System has been received.",
        f"Username: {user.username}",
        f"Requested Team: {team_name}",
        "An administrator will review your request and notify you once it is approved or rejected.",
    ]
    send_email_async(
        member_subject,
        "\n\n".join(member_lines),
        [user.email],
        html_body=_build_html_email(
            heading="Registration Pending Approval",
            status_badge="PENDING",
            body_lines=member_lines,
            cta_label="Visit Login Page",
            cta_path="/login",
        ),
    )

    # Admin alert
    admin_emails = _get_admin_recipients()
    if admin_emails:
        admin_subject = f"New account registration pending: {user.username}"
        admin_lines = [
            "A new employee has submitted a self-registration request.",
            f"Name: {display_name} (@{user.username})",
            f"Email: {user.email}",
            f"Requested Team: {team_name}",
            "Please review and approve or reject this request in the Admin panel.",
        ]
        send_email_async(
            admin_subject,
            "\n\n".join(admin_lines),
            admin_emails,
            html_body=_build_html_email(
                heading="New Registration Request",
                status_badge="ACTION REQUIRED",
                body_lines=admin_lines,
                cta_label="Review Requests",
                cta_path="/admin/registration-requests",
            ),
        )


def send_account_status_email(user, status: str, reason: str = "") -> None:
    """Notify a member when their registration is APPROVED or REJECTED."""
    display_name = f"{user.first_name} {user.last_name}".strip() or user.username
    norm_status = status.strip().upper()
    team_name = user.team.name if getattr(user, "team", None) else "Unassigned"

    if norm_status == "APPROVED":
        subject = "Your Meeting Room Booking account is approved"
        heading = "Account Approved"
        lines = [
            f"Hello {display_name},",
            "Good news! Your account has been approved by an administrator.",
            f"Username: {user.username}",
            f"Assigned Team: {team_name}",
            "You can now sign in and request meeting room bookings.",
        ]
        cta_label = "Sign In"
        cta_path = "/login"
    else:
        subject = "Update on your Meeting Room Booking account request"
        heading = "Registration Rejected"
        lines = [
            f"Hello {display_name},",
            "Your registration request for the Meeting Room Booking System was not approved.",
        ]
        if reason.strip():
            lines.append(f"Reason: {reason.strip()}")
        cta_label = "Open Portal"
        cta_path = "/"

    send_email_async(
        subject,
        "\n\n".join(lines),
        [user.email],
        html_body=_build_html_email(
            heading=heading,
            status_badge=norm_status,
            body_lines=lines,
            cta_label=cta_label,
            cta_path=cta_path,
        ),
    )


def send_booking_requested_email(booking) -> None:
    """Alert active admins when a new booking request is submitted."""
    admin_emails = _get_admin_recipients()
    if not admin_emails:
        return
    slot_text = _format_dhaka_range(booking.start_time, booking.end_time)
    team_name = booking.team.name if getattr(booking, "team", None) else "Unknown Team"
    requester = booking.requester.username if getattr(booking, "requester", None) else "Unknown"
    subject = f"New booking request: {booking.purpose}"
    lines = [
        "A new meeting room booking request is awaiting administrator review.",
        f"Purpose: {booking.purpose}",
        f"Team: {team_name} (Requested by @{requester})",
        f"Requested Slot: {slot_text}",
    ]
    send_email_async(
        subject,
        "\n\n".join(lines),
        admin_emails,
        html_body=_build_html_email(
            heading="New Booking Request",
            status_badge="PENDING",
            body_lines=lines,
            cta_label="Open Pending Queue",
            cta_path="/admin/pending",
        ),
    )


def _get_team_booking_recipients(booking) -> list[str]:
    """Return deduplicated (case-insensitive) non-empty emails for all active team members."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    seen: set[str] = set()
    recipients: list[str] = []

    def _add(raw_email: str | None) -> None:
        if not raw_email:
            return
        cleaned = raw_email.strip()
        if not cleaned:
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            recipients.append(cleaned)

    team_id = getattr(booking, "team_id", None)
    if team_id is not None:
        qs = (
            User.objects.filter(team_id=team_id, is_active=True)
            .exclude(email="")
            .values_list("email", flat=True)
        )
        for email in qs:
            _add(email)

    requester = getattr(booking, "requester", None)
    if requester is not None and getattr(requester, "is_active", False):
        _add(getattr(requester, "email", None))

    return recipients


def send_booking_status_email(booking, status: str, note: str = "") -> None:
    """Notify team (for APPROVED/RESCHEDULED) or requester (for REJECTED/CANCELLED)."""
    norm_status = status.strip().upper()
    if norm_status in ("APPROVED", "RESCHEDULED"):
        recipients = _get_team_booking_recipients(booking)
    else:
        requester = getattr(booking, "requester", None)
        if requester is None or not requester.email:
            return
        recipients = [requester.email]

    if not recipients:
        return

    slot_text = _format_dhaka_range(booking.start_time, booking.end_time)
    team_name = booking.team.name if getattr(booking, "team", None) else ""
    subject = f"Booking {norm_status.title()}: {booking.purpose}"
    lines = [
        f"Your meeting room booking status has been updated to {norm_status}.",
        f"Purpose: {booking.purpose}",
        f"Schedule: {slot_text}",
    ]
    if team_name:
        lines.append(f"Team: {team_name}")
    if note.strip():
        lines.append(f"Note: {note.strip()}")

    send_email_async(
        subject,
        "\n\n".join(lines),
        recipients,
        html_body=_build_html_email(
            heading=f"Booking {norm_status.title()}",
            status_badge=norm_status,
            body_lines=lines,
            cta_label="View My Team Requests",
            cta_path="/app/requests",
        ),
    )
