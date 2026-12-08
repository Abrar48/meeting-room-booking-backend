import io
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Barrier
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.email_services import enqueue_due_reminders, process_email_outbox
from bookings.models import (
    Booking,
    BookingAuditLog,
    EmailOutboxJob,
    MeetingExtensionRequest,
)

User = get_user_model()
DHAKA_TZ = ZoneInfo("Asia/Dhaka")
LOCMEM_MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.locmem.EmailBackend",
        "HOST": "localhost",
        "PORT": 587,
        "USER": "",
        "PASSWORD": "",
        "USE_TLS": False,
        "USE_SSL": False,
    }
}


class AnalyticsAndReportsTests(APITestCase):
    def setUp(self):
        self.team_eng = Team.objects.create(name="=SUM(1,1) Eng")
        self.team_mkt = Team.objects.create(name="Marketing")
        self.admin = User.objects.create_user(
            username="ana_admin",
            email="ana_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
        )
        self.member = User.objects.create_user(
            username="ana_member",
            email="ana_member@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_eng,
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.member_client = APIClient()
        self.member_client.force_authenticate(user=self.member)

    def test_permissions_empty_dataset_and_invalid_filters(self):
        unauth = APIClient()
        self.assertEqual(
            unauth.get("/api/admin/analytics/").status_code, status.HTTP_401_UNAUTHORIZED
        )
        self.assertEqual(
            self.member_client.get("/api/admin/analytics/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.member_client.get("/api/admin/analytics/policy/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.member_client.get("/api/admin/analytics/export/?export_format=csv").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        res = self.admin_client.get("/api/admin/analytics/?preset=today")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.data["data"]
        self.assertEqual(data["summary"]["total_booking_requests"], 0)
        self.assertIsNone(data["summary"]["recorded_actual_hours"])
        self.assertFalse(data["utilization"]["configured"])
        self.assertIsNone(data["utilization"]["reserved_utilization_pct"])

        bad = self.admin_client.get(
            "/api/admin/analytics/?preset=custom&start_date=2026-12-10&end_date=2026-12-01"
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

    def test_metrics_utilization_clipping_and_exports_with_injection_protection(self):
        # Controlled Monday 2026-12-07 and Tuesday 2026-12-08 in Asia/Dhaka
        d1 = date(2026, 12, 7)
        d2 = date(2026, 12, 8)

        # 1. Confirmed booking with actual usage + early finish (sched 2h, actual 1h -> 60m)
        b1 = Booking.objects.create(
            team=self.team_eng,
            requester=self.member,
            purpose='=HYPERLINK("http://bad","Sprint")',
            start_time=datetime.combine(d1, time(9, 0), tzinfo=DHAKA_TZ),
            end_time=datetime.combine(d1, time(11, 0), tzinfo=DHAKA_TZ),
            actual_start_time=datetime.combine(d1, time(9, 0), tzinfo=DHAKA_TZ),
            actual_finish_time=datetime.combine(d1, time(10, 0), tzinfo=DHAKA_TZ),
            released_early=True,
            status=Booking.Status.APPROVED,
        )
        # 2. Confirmed booking WITHOUT actual timestamps (must NOT invent actual hours)
        Booking.objects.create(
            team=self.team_mkt,
            requester=self.admin,
            purpose="Marketing Sync",
            start_time=datetime.combine(d1, time(13, 0), tzinfo=DHAKA_TZ),
            end_time=datetime.combine(d1, time(14, 0), tzinfo=DHAKA_TZ),
            status=Booking.Status.APPROVED,
        )
        # 3. Cancelled & Awaiting Reschedule (excluded from scheduled_reserved_hours)
        Booking.objects.create(
            team=self.team_mkt,
            requester=self.admin,
            purpose="Cancelled Sync",
            start_time=datetime.combine(d1, time(15, 0), tzinfo=DHAKA_TZ),
            end_time=datetime.combine(d1, time(17, 0), tzinfo=DHAKA_TZ),
            status=Booking.Status.CANCELLED,
        )
        Booking.objects.create(
            team=self.team_eng,
            requester=self.member,
            purpose="Postponed Sync",
            start_time=datetime.combine(d1, time(16, 0), tzinfo=DHAKA_TZ),
            end_time=datetime.combine(d1, time(17, 0), tzinfo=DHAKA_TZ),
            status=Booking.Status.AWAITING_RESCHEDULE,
        )
        # 4. Approved extension (+30m) & multiple reschedule audit logs on same booking b1
        ext = MeetingExtensionRequest.objects.create(
            booking=b1,
            requester=self.member,
            requested_minutes=30,
            previous_end_time=b1.end_time,
            proposed_end_time=b1.end_time + timedelta(minutes=30),
            status=MeetingExtensionRequest.Status.APPROVED,
            decided_at=datetime.combine(d1, time(10, 0), tzinfo=DHAKA_TZ),
        )
        self.assertIsNotNone(ext.id)
        for act in (
            BookingAuditLog.Action.RESCHEDULE_APPROVED,
            BookingAuditLog.Action.ADMIN_DIRECT_RESCHEDULED,
            BookingAuditLog.Action.PRIORITY_OVERRIDE,
        ):
            log = BookingAuditLog.objects.create(
                booking=b1,
                actor=self.admin,
                action=act,
                previous_status=Booking.Status.APPROVED,
                new_status=Booking.Status.APPROVED,
            )
            BookingAuditLog.objects.filter(id=log.id).update(
                created_at=datetime.combine(d1, time(12, 0), tzinfo=DHAKA_TZ)
            )

        # Configure office hours: 09:00-18:00 (9h/day), Mon-Fri, d2 holiday -> 9.0h cap
        pol_res = self.admin_client.put(
            "/api/admin/analytics/policy/",
            {
                "office_open_time": "09:00",
                "office_close_time": "18:00",
                "working_days": [0, 1, 2, 3, 4],
                "holidays": [d2.isoformat()],
            },
            format="json",
        )
        self.assertEqual(pol_res.status_code, status.HTTP_200_OK)

        url = (
            f"/api/admin/analytics/?preset=custom"
            f"&start_date={d1.isoformat()}&end_date={d2.isoformat()}"
        )
        res = self.admin_client.get(url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        s = res.data["data"]["summary"]
        u = res.data["data"]["utilization"]

        self.assertEqual(s["total_booking_requests"], 4)
        self.assertEqual(s["confirmed_bookings"], 2)
        self.assertEqual(s["cancelled_bookings"], 1)
        self.assertEqual(s["awaiting_reschedule_bookings"], 1)
        self.assertEqual(s["scheduled_reserved_hours"], 3.0)
        self.assertEqual(s["recorded_actual_hours"], 1.0)
        self.assertEqual(s["bookings_with_actual_usage"], 1)
        self.assertEqual(s["confirmed_missing_actual_data"], 1)
        self.assertEqual(s["early_finish_count"], 1)
        self.assertEqual(s["released_minutes"], 60)
        self.assertEqual(s["extension_count"], 1)
        self.assertEqual(s["extension_minutes"], 30)
        self.assertEqual(s["unique_rescheduled_bookings"], 1)
        self.assertEqual(s["reschedule_events"], 2)
        self.assertEqual(s["priority_override_count"], 1)

        self.assertTrue(u["configured"])
        self.assertEqual(u["available_capacity_hours"], 9.0)
        self.assertEqual(u["reserved_utilization_pct"], 33.3)
        self.assertEqual(u["actual_utilization_pct"], 11.1)

        # Exports: CSV, XLSX, PDF + formula injection protection
        csv_resp = self.admin_client.get(
            f"/api/admin/analytics/export/?preset=custom&start_date={d1.isoformat()}&end_date={d2.isoformat()}&export_format=csv"
        )
        self.assertEqual(csv_resp.status_code, status.HTTP_200_OK)
        csv_text = csv_resp.content.decode("utf-8-sig")
        self.assertIn("'=SUM(1,1) Eng", csv_text)

        xlsx_resp = self.admin_client.get(
            f"/api/admin/analytics/export/?preset=custom&start_date={d1.isoformat()}&end_date={d2.isoformat()}&export_format=xlsx"
        )
        self.assertEqual(xlsx_resp.status_code, status.HTTP_200_OK)
        wb = load_workbook(io.BytesIO(xlsx_resp.content))
        self.assertIn("Team Breakdown", wb.sheetnames)
        team_vals = [row[0] for row in wb["Team Breakdown"].iter_rows(values_only=True)]
        self.assertIn("'=SUM(1,1) Eng", team_vals)

        pdf_resp = self.admin_client.get(
            f"/api/admin/analytics/export/?preset=custom&start_date={d1.isoformat()}&end_date={d2.isoformat()}&export_format=pdf"
        )
        self.assertEqual(pdf_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(pdf_resp.content.startswith(b"%PDF"))


@override_settings(MAILERS=LOCMEM_MAILERS, APP_BASE_URL="https://rooms.example.com")
class EmailOutboxAndRemindersTests(APITestCase):
    def setUp(self):
        mail.outbox = []
        self.team = Team.objects.create(name="Engineering")
        self.admin = User.objects.create_user(
            username="em_admin",
            email="em_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
        )
        self.member = User.objects.create_user(
            username="em_member",
            email="em_member@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.member_client = APIClient()
        self.member_client.force_authenticate(user=self.member)

    def test_event_emails_reminders_invalidation_preferences_and_retry(self):
        # RBAC on email settings & status
        self.assertEqual(
            self.member_client.get("/api/admin/email-settings/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.member_client.get("/api/admin/email-status/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Create booking and approve via API -> queues BOOKING_APPROVED email
        s = timezone.now() + timedelta(hours=3)
        e = s + timedelta(minutes=30)
        cr = self.member_client.post(
            "/api/bookings/",
            {
                "purpose": "<script>alert(1)</script> Design Sync",
                "start_time": s.isoformat(),
                "end_time": e.isoformat(),
            },
            format="json",
        )
        self.assertEqual(cr.status_code, status.HTTP_201_CREATED)
        bid = cr.data["data"]["booking"]["id"]

        ap = self.admin_client.patch(
            f"/api/admin/bookings/{bid}/approve/",
            {"decision_note": "Approved for room"},
            format="json",
        )
        self.assertEqual(ap.status_code, status.HTTP_200_OK)
        self.assertTrue(
            EmailOutboxJob.objects.filter(booking_id=bid, event_type="BOOKING_APPROVED").exists()
        )

        # Process outbox via management command -> sends HTML + plain text, escapes script
        call_command("process_email_outbox")
        self.assertEqual(len(mail.outbox), 1)
        sent_msg = mail.outbox[0]
        self.assertEqual(sent_msg.to, ["em_member@example.com"])
        self.assertIn("https://rooms.example.com/app/my-requests", sent_msg.body)
        html_alt = sent_msg.alternatives[0][0]
        self.assertNotIn("<script>alert(1)</script>", html_alt)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_alt)

        # Reminders: trigger at T-30m
        mail.outbox = []
        b = Booking.objects.get(id=bid)
        t_minus_30 = b.start_time - timedelta(minutes=25)
        queued = enqueue_due_reminders(now=t_minus_30)
        self.assertEqual(queued, 1)
        # Duplicate call at same time must NOT create duplicate reminder
        self.assertEqual(enqueue_due_reminders(now=t_minus_30), 0)

        # Catch-up check & reschedule -> old pending reminder becomes OBSOLETE
        new_s = b.start_time + timedelta(hours=2)
        new_e = new_s + timedelta(minutes=30)
        dr = self.admin_client.post(
            f"/api/admin/bookings/{bid}/direct-reschedule/",
            {
                "target_start_time": new_s.isoformat(),
                "target_end_time": new_e.isoformat(),
                "reason": "Moved later",
            },
            format="json",
        )
        self.assertEqual(dr.status_code, status.HTTP_200_OK)
        old_rem = EmailOutboxJob.objects.filter(
            booking_id=bid,
            category=EmailOutboxJob.Category.REMINDER,
            scheduled_for_start_time=b.start_time,
        ).first()
        self.assertEqual(old_rem.status, EmailOutboxJob.Status.OBSOLETE)

        # Deliver direct-reschedule email, then verify new reminder queues for new_s
        call_command("process_email_outbox")
        self.assertTrue(any("Rescheduled" in m.subject for m in mail.outbox))
        self.assertEqual(enqueue_due_reminders(now=new_s - timedelta(minutes=25)), 1)
        call_command("process_email_outbox")
        self.assertTrue(any("Reminder" in m.subject for m in mail.outbox))

        # User reminder preference opt-out
        pref = self.member_client.patch(
            "/api/auth/email-preferences/",
            {"email_reminders_enabled": False},
            format="json",
        )
        self.assertEqual(pref.status_code, status.HTTP_200_OK)
        self.assertEqual(enqueue_due_reminders(now=new_s - timedelta(minutes=5)), 0)

        # SMTP failure isolation + bounded retry -> FAILED after max_attempts
        job = EmailOutboxJob.objects.create(
            event_key="smtp_fail_test",
            event_type="BOOKING_APPROVED",
            recipient_user=self.member,
            recipient_email="em_member@example.com",
            subject="Retry test",
            text_body="txt",
            html_body="<p>html</p>",
            max_attempts=2,
        )
        with patch(
            "bookings.email_services.EmailMultiAlternatives.send",
            side_effect=RuntimeError("SMTP down"),
        ):
            st1 = process_email_outbox(now=timezone.now())
            self.assertEqual(st1["retried"], 1)
            job.refresh_from_db()
            self.assertEqual(job.status, EmailOutboxJob.Status.PENDING)
            st2 = process_email_outbox(now=timezone.now() + timedelta(minutes=10))
            self.assertEqual(st2["failed"], 1)
            job.refresh_from_db()
            self.assertEqual(job.status, EmailOutboxJob.Status.FAILED)

        # Admin email status endpoint
        st_res = self.admin_client.get("/api/admin/email-status/")
        self.assertEqual(st_res.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(st_res.data["data"]["counts"]["FAILED"], 1)
        self.assertGreaterEqual(st_res.data["data"]["counts"]["SENT"], 1)


@override_settings(MAILERS=LOCMEM_MAILERS)
class EmailOutboxPostgreSQLConcurrencyTests(TransactionTestCase):
    def setUp(self):
        mail.outbox = []
        self.team = Team.objects.create(name="ConcTeam")
        self.admin = User.objects.create_user(
            username="conc_admin",
            email="conc_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
        )
        self.member = User.objects.create_user(
            username="conc_member",
            email="conc_member@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
        )

    def test_rollback_does_not_queue_email_and_concurrent_workers_send_once(self):
        s = timezone.now() + timedelta(hours=4)
        e = s + timedelta(minutes=30)
        b = Booking.objects.create(
            team=self.team,
            requester=self.member,
            purpose="Rollback Email Test",
            start_time=s,
            end_time=e,
            status=Booking.Status.PENDING,
        )
        admin_c = APIClient()
        admin_c.force_authenticate(user=self.admin)
        with patch(
            "bookings.notifications.queue_booking_decision_email", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                admin_c.patch(f"/api/admin/bookings/{b.id}/approve/", {}, format="json")
        self.assertEqual(EmailOutboxJob.objects.count(), 0)

        # Concurrent SKIP LOCKED worker claiming: only 1 worker sends the job
        EmailOutboxJob.objects.create(
            event_key="conc_job_1",
            event_type="BOOKING_APPROVED",
            recipient_user=self.member,
            recipient_email="conc_member@example.com",
            subject="Concurrent Outbox",
            text_body="hello",
            html_body="<p>hello</p>",
        )
        barrier = Barrier(2)

        def worker():
            connection.close()
            try:
                barrier.wait(timeout=5)
                return process_email_outbox(batch_size=10)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(worker)
            f2 = pool.submit(worker)
            r1 = f1.result()
            r2 = f2.result()

        self.assertEqual(r1["sent"] + r2["sent"], 1)
        self.assertEqual(r1["claimed"] + r2["claimed"], 1)
        self.assertEqual(len(mail.outbox), 1)


class ResendAndSchedulerTests(APITestCase):
    def setUp(self):
        self.team = Team.objects.create(name="ResendTeam")
        self.member = User.objects.create_user(
            username="rs_member",
            email="real.user@company.io",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
        )

    @override_settings(
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY="re_test_secret_key",
        DEFAULT_FROM_EMAIL="bookings@company.io",
        EMAIL_ALLOWED_RECIPIENTS=["real.user@company.io"],
        EMAIL_TEST_RECIPIENT_OVERRIDE="",
        EMAIL_MIN_CREATED_AT="",
    )
    def test_resend_provider_allowlist_fake_block_cutover_and_retry(self):
        import json as _json
        import urllib.error
        from unittest.mock import MagicMock

        # 1. Fake domain blocked even before allowlist / HTTP call
        fake_job = EmailOutboxJob.objects.create(
            event_key="fake_1",
            event_type="BOOKING_APPROVED",
            recipient_email="fake@example.com",
            subject="Fake",
            text_body="txt",
            html_body="<p>html</p>",
        )
        # 2. Unlisted real domain blocked by allowlist
        unlisted_job = EmailOutboxJob.objects.create(
            event_key="unlisted_1",
            event_type="BOOKING_APPROVED",
            recipient_email="other@company.io",
            subject="Unlisted",
            text_body="txt",
            html_body="<p>html</p>",
        )
        # 3. Allowed recipient succeeds via mocked Resend HTTPS POST
        good_job = EmailOutboxJob.objects.create(
            event_key="good_resend_1",
            event_type="BOOKING_APPROVED",
            recipient_user=self.member,
            recipient_email="real.user@company.io",
            subject="Confirmed",
            text_body="txt",
            html_body="<p>html</p>",
        )

        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"id":"re_msg_999"}'
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            stats = process_email_outbox(batch_size=10)

        self.assertEqual(stats["sent"], 1)
        self.assertEqual(stats["obsolete"], 2)
        self.assertEqual(mock_open.call_count, 1)
        req_obj = mock_open.call_args[0][0]
        self.assertEqual(req_obj.headers["Idempotency-key"], "good_resend_1")
        self.assertEqual(_json.loads(req_obj.data.decode("utf-8"))["to"], ["real.user@company.io"])

        fake_job.refresh_from_db()
        unlisted_job.refresh_from_db()
        good_job.refresh_from_db()
        self.assertEqual(fake_job.status, EmailOutboxJob.Status.OBSOLETE)
        self.assertEqual(unlisted_job.status, EmailOutboxJob.Status.OBSOLETE)
        self.assertEqual(good_job.status, EmailOutboxJob.Status.SENT)
        self.assertIn("re_msg_999", good_job.last_error)

        # 4. Pre-cutover historical job skipped when EMAIL_MIN_CREATED_AT is future
        hist_job = EmailOutboxJob.objects.create(
            event_key="hist_1",
            event_type="BOOKING_APPROVED",
            recipient_email="real.user@company.io",
            subject="Old",
            text_body="txt",
            html_body="<p>html</p>",
        )
        future_cutover = (timezone.now() + timedelta(minutes=5)).isoformat()
        with override_settings(EMAIL_MIN_CREATED_AT=future_cutover):
            with patch("urllib.request.urlopen") as mock_open2:
                st_hist = process_email_outbox(batch_size=10)
            self.assertEqual(st_hist["obsolete"], 1)
            self.assertEqual(mock_open2.call_count, 0)
        hist_job.refresh_from_db()
        self.assertEqual(hist_job.status, EmailOutboxJob.Status.OBSOLETE)

        # 5. Provider HTTPError retries safely without leaking API key
        err_job = EmailOutboxJob.objects.create(
            event_key="err_resend_1",
            event_type="BOOKING_APPROVED",
            recipient_email="real.user@company.io",
            subject="Retry",
            text_body="txt",
            html_body="<p>html</p>",
        )
        http_err = urllib.error.HTTPError(
            "https://api.resend.com/emails", 502, "Bad Gateway", {}, None
        )
        with patch("urllib.request.urlopen", side_effect=http_err):
            st_err = process_email_outbox(batch_size=10)
        self.assertEqual(st_err["retried"], 1)
        err_job.refresh_from_db()
        self.assertEqual(err_job.status, EmailOutboxJob.Status.PENDING)
        self.assertNotIn("re_test_secret_key", err_job.last_error)

    @override_settings(MAILERS=LOCMEM_MAILERS)
    def test_run_scheduled_tasks_command(self):
        mail.outbox = []
        call_command("run_scheduled_tasks")
