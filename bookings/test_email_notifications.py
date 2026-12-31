from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import RegistrationRequest, Team
from bookings.models import Booking
from core.email_services import (
    send_account_status_email,
    send_booking_requested_email,
    send_booking_status_email,
    send_registration_pending_emails,
)

User = get_user_model()


class _SyncThread:
    """Runs threaded email worker synchronously inside unit tests for determinism."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=True):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)


LOCMEM_ENABLED = {
    "EMAIL_ENABLED": True,
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
    "DEFAULT_FROM_EMAIL": "noreply@meetingroom.test",
    "FRONTEND_APP_URL": "https://meeting-room-booking-9z6j.onrender.com",
}


@patch("core.email_services.threading.Thread", _SyncThread)
class TransactionalEmailNotificationTests(APITestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Email Test Team")
        self.admin = User.objects.create_user(
            username="email_admin",
            email="admin@company.test",
            password="Password123!",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.member = User.objects.create_user(
            username="email_member",
            email="member@company.test",
            password="Password123!",
            first_name="Amina",
            last_name="Rahman",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=True,
        )
        self.client = APIClient()
        mail.outbox.clear()

    def _make_booking(self, *, status_val=Booking.Status.PENDING):
        now = timezone.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=1)
        return Booking.objects.create(
            team=self.team,
            requester=self.member,
            purpose="Quarterly Sync",
            start_time=now,
            end_time=now + timedelta(hours=1),
            original_start_time=now,
            original_end_time=now + timedelta(hours=1),
            status=status_val,
        )

    @override_settings(
        EMAIL_ENABLED=False,
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    )
    def test_email_disabled_sends_nothing_and_succeeds(self):
        booking = self._make_booking()
        send_registration_pending_emails(self.member)
        send_account_status_email(self.member, "APPROVED")
        send_booking_requested_email(booking)
        send_booking_status_email(booking, "APPROVED")
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(**LOCMEM_ENABLED)
    def test_registration_pending_and_account_status_emails(self):
        pending_user = User.objects.create_user(
            username="new_reg",
            email="new_reg@company.test",
            password="Password123!",
            first_name="New",
            last_name="User",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=False,
        )
        send_registration_pending_emails(pending_user)
        self.assertEqual(len(mail.outbox), 2)
        subjects = [m.subject for m in mail.outbox]
        self.assertTrue(any("pending approval" in s.lower() for s in subjects))
        self.assertTrue(any("new_reg" in s for s in subjects))
        self.assertEqual(mail.outbox[0].to, ["new_reg@company.test"])
        self.assertIn("admin@company.test", mail.outbox[1].to)
        # HTML alternative attached
        self.assertEqual(mail.outbox[0].alternatives[0][1], "text/html")

        mail.outbox.clear()
        send_account_status_email(pending_user, "APPROVED")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("approved", mail.outbox[0].subject.lower())
        self.assertEqual(mail.outbox[0].to, ["new_reg@company.test"])

        mail.outbox.clear()
        send_account_status_email(pending_user, "REJECTED", reason="Incomplete profile")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Incomplete profile", mail.outbox[0].body)

    @override_settings(**LOCMEM_ENABLED)
    def test_booking_requested_and_status_emails(self):
        booking = self._make_booking()
        send_booking_requested_email(booking)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("admin@company.test", mail.outbox[0].to)
        self.assertIn("Quarterly Sync", mail.outbox[0].subject)

        mail.outbox.clear()
        send_booking_status_email(booking, "APPROVED", note="Confirmed by admin")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["member@company.test"])
        self.assertIn("Approved", mail.outbox[0].subject)
        self.assertIn("Confirmed by admin", mail.outbox[0].body)
        self.assertIn("Asia/Dhaka", mail.outbox[0].body)

        mail.outbox.clear()
        send_booking_status_email(booking, "REJECTED", note="Room unavailable")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Rejected", mail.outbox[0].subject)

    @override_settings(**LOCMEM_ENABLED)
    def test_approval_and_reschedule_email_sent_to_all_active_team_members(self):
        other_team = Team.objects.create(name="Other Email Team")
        # Second active member in same team
        User.objects.create_user(
            username="email_peer",
            email="peer@company.test",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=True,
        )
        # Duplicate email (different casing) in same team — must be deduplicated
        User.objects.create_user(
            username="email_dup",
            email="PEER@COMPANY.TEST",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=True,
        )
        # Active member with blank email — skipped
        User.objects.create_user(
            username="email_blank",
            email="",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=True,
        )
        # Inactive member in same team — excluded
        User.objects.create_user(
            username="email_inactive",
            email="inactive@company.test",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=False,
        )
        # Active member in another team — excluded
        User.objects.create_user(
            username="email_other",
            email="other@company.test",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=other_team,
            is_active=True,
        )

        # 1. Approve booking via API
        booking = self._make_booking(status_val=Booking.Status.PENDING)
        self.client.force_authenticate(user=self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.patch(
                f"/api/admin/bookings/{booking.id}/approve/",
                {"decision_note": "Approved for whole team"},
                format="json",
            )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        lower_to = [addr.lower() for addr in mail.outbox[0].to]
        self.assertCountEqual(lower_to, ["member@company.test", "peer@company.test"])

        # 2. Works safely for RESCHEDULED when booking.requester is None
        mail.outbox.clear()
        orphan_booking = self._make_booking(status_val=Booking.Status.APPROVED)
        orphan_booking.requester = None
        orphan_booking.save(update_fields=["requester"])
        send_booking_status_email(orphan_booking, "RESCHEDULED", note="Moved slot")
        self.assertEqual(len(mail.outbox), 1)
        lower_to_orphan = [addr.lower() for addr in mail.outbox[0].to]
        self.assertCountEqual(lower_to_orphan, ["member@company.test", "peer@company.test"])

    @override_settings(**LOCMEM_ENABLED)
    def test_smtp_exception_never_breaks_booking_approval_endpoint(self):
        booking = self._make_booking(status_val=Booking.Status.PENDING)
        self.client.force_authenticate(user=self.admin)

        with (
            patch(
                "core.email_services.EmailMultiAlternatives.send",
                side_effect=RuntimeError("SMTP connection refused"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            res = self.client.patch(
                f"/api/admin/bookings/{booking.id}/approve/",
                {"decision_note": "Go ahead"},
                format="json",
            )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.APPROVED)

    @override_settings(**LOCMEM_ENABLED)
    def test_account_approval_endpoint_schedules_email_safely(self):
        pending_user = User.objects.create_user(
            username="pending_api",
            email="pending_api@company.test",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=False,
        )
        reg_req = RegistrationRequest.objects.create(
            user=pending_user,
            full_name="Pending API User",
            requested_team=self.team,
            status=RegistrationRequest.Status.PENDING,
        )
        self.client.force_authenticate(user=self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                f"/api/admin/registration-requests/{reg_req.id}/approve/",
                {"decision_note": "Welcome"},
                format="json",
            )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(any("pending_api@company.test" in m.to for m in mail.outbox))

    def test_smtp_mailer_options_define_host_and_connect_cleanly(self):
        import importlib
        import os

        from django.core.mail import get_connection

        import core.settings as app_settings

        # Reload with blank EMAIL_HOST to confirm fallback to smtp.gmail.com
        with patch.dict(os.environ, {"EMAIL_HOST": "", "EMAIL_PORT": "587"}, clear=False):
            importlib.reload(app_settings)
            opts = app_settings.MAILERS["default"]["OPTIONS"]
            self.assertEqual(opts["host"], "smtp.gmail.com")
            for key in ("host", "port", "username", "password", "use_tls", "use_ssl", "timeout"):
                self.assertIn(key, opts)

        # Reload with explicit EMAIL_HOST
        with patch.dict(os.environ, {"EMAIL_HOST": "smtp.resend.com"}, clear=False):
            importlib.reload(app_settings)
            self.assertEqual(app_settings.MAILERS["default"]["OPTIONS"]["host"], "smtp.resend.com")

        # Confirm Django 6.1 get_connection() succeeds with OPTIONS
        with override_settings(
            MAILERS={
                "default": {
                    "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                    "OPTIONS": {
                        "host": "smtp.gmail.com",
                        "port": 587,
                        "username": "sender@gmail.com",
                        "password": "app-password",
                        "use_tls": True,
                        "use_ssl": False,
                        "timeout": 10,
                    },
                }
            }
        ):
            conn = get_connection(fail_silently=False)
            self.assertEqual(conn.host, "smtp.gmail.com")
            self.assertEqual(conn.port, 587)
            self.assertEqual(conn.timeout, 10)

    @override_settings(
        EMAIL_ENABLED=True,
        RESEND_API_KEY="re_test_fake_key_123",
        RESEND_API_URL="https://api.resend.com/emails",
        DEFAULT_FROM_EMAIL="Meeting Room <onboarding@resend.dev>",
    )
    def test_deliver_email_sync_uses_resend_http_api_when_key_set(self):
        import json
        from unittest.mock import MagicMock

        from core.email_services import _deliver_email_sync

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"id":"email_123"}'
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch("core.email_services.urllib.request.urlopen", return_value=mock_resp) as m_open:
            _deliver_email_sync(
                subject="Booking Approved",
                plain_body="Your booking is approved.",
                recipients=["member@company.test"],
                html_body="<p>Approved</p>",
            )

        self.assertEqual(m_open.call_count, 1)
        req = m_open.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.resend.com/emails")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer re_test_fake_key_123")
        sent = json.loads(req.data.decode("utf-8"))
        self.assertEqual(sent["from"], "Meeting Room <onboarding@resend.dev>")
        self.assertEqual(sent["to"], ["member@company.test"])
        self.assertEqual(sent["subject"], "Booking Approved")
        self.assertEqual(sent["text"], "Your booking is approved.")
        self.assertEqual(sent["html"], "<p>Approved</p>")

    @override_settings(
        EMAIL_ENABLED=True,
        BREVO_API_KEY="xkeysib_test_fake_key_456",
        RESEND_API_KEY="re_should_not_be_used",
        DEFAULT_FROM_EMAIL="gameuser48055@gmail.com",
    )
    def test_deliver_email_sync_prefers_brevo_http_api_when_key_set(self):
        import json
        from unittest.mock import MagicMock

        from core.email_services import _deliver_email_sync

        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_resp.read.return_value = b'{"messageId":"<msg@brevo>"}'
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch("core.email_services.urllib.request.urlopen", return_value=mock_resp) as m_open:
            _deliver_email_sync(
                subject="Booking Approved",
                plain_body="Your booking is approved.",
                recipients=["member@company.test"],
                html_body="<p>Approved</p>",
            )

        self.assertEqual(m_open.call_count, 1)
        req = m_open.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Api-key"), "xkeysib_test_fake_key_456")
        sent = json.loads(req.data.decode("utf-8"))
        self.assertEqual(
            sent["sender"],
            {"name": "Meeting Room Booking", "email": "gameuser48055@gmail.com"},
        )
        self.assertEqual(sent["to"], [{"email": "member@company.test"}])
        self.assertEqual(sent["subject"], "Booking Approved")
        self.assertEqual(sent["textContent"], "Your booking is approved.")
        self.assertEqual(sent["htmlContent"], "<p>Approved</p>")
