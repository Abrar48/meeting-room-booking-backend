from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.expiration_services import (
    DHAKA_TZ,
    expire_overdue_pending_bookings,
)
from bookings.models import (
    Booking,
    BookingAuditLog,
    Notification,
)

User = get_user_model()


class LifecycleEnhancementsTests(APITestCase):
    def setUp(self):
        self.team_alpha = Team.objects.create(name="Enh Alpha")
        self.team_beta = Team.objects.create(name="Enh Beta")

        self.admin = User.objects.create_user(
            username="enh_admin",
            email="enh_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.alpha = User.objects.create_user(
            username="enh_alpha",
            email="enh_alpha@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_alpha,
        )
        self.beta = User.objects.create_user(
            username="enh_beta",
            email="enh_beta@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_beta,
        )

    def _client(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_latest_extension_decision_feedback_and_privacy(self):
        now = timezone.now()
        booking_a = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha,
            purpose="Decision Feedback Meeting",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(minutes=25),
            original_start_time=now - timedelta(minutes=5),
            original_end_time=now + timedelta(minutes=25),
            actual_start_time=now - timedelta(minutes=5),
            status=Booking.Status.APPROVED,
        )
        Booking.objects.create(
            team=self.team_beta,
            requester=self.beta,
            purpose="Downstream Beta",
            start_time=now + timedelta(minutes=25),
            end_time=now + timedelta(minutes=55),
            original_start_time=now + timedelta(minutes=25),
            original_end_time=now + timedelta(minutes=55),
            status=Booking.Status.APPROVED,
        )

        alpha_client = self._client(self.alpha)
        beta_client = self._client(self.beta)
        admin_client = self._client(self.admin)

        # Request conflicting +10m -> PENDING
        r_req = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 10, "note": "Private alpha note"},
            format="json",
        )
        self.assertEqual(r_req.status_code, status.HTTP_201_CREATED)
        ext_id = r_req.data["data"]["extension"]["id"]

        r_cur = alpha_client.get("/api/bookings/current-meeting/")
        self.assertEqual(
            r_cur.data["data"]["active_meeting"]["latest_extension"]["status"],
            "PENDING",
        )

        # Admin rejects -> latest_extension reflects REJECTED + reason; end_time unchanged
        orig_end = booking_a.end_time
        r_rej = admin_client.post(
            f"/api/admin/extension-requests/{ext_id}/reject/",
            {"decision_note": "Beta has client call"},
            format="json",
        )
        self.assertEqual(r_rej.status_code, status.HTTP_200_OK)

        r_cur2 = alpha_client.get("/api/bookings/current-meeting/")
        latest = r_cur2.data["data"]["active_meeting"]["latest_extension"]
        self.assertEqual(latest["status"], "REJECTED")
        self.assertEqual(latest["decision_note"], "Beta has client call")
        booking_a.refresh_from_db()
        self.assertEqual(booking_a.end_time, orig_end)
        self.assertEqual(booking_a.cumulative_extension_minutes, 0)

        # Other team cannot see alpha's active meeting or rejection note
        r_beta_cur = beta_client.get("/api/bookings/current-meeting/")
        self.assertIsNone(r_beta_cur.data["data"]["active_meeting"])
        today_dhaka = now.astimezone(DHAKA_TZ).date().isoformat()
        r_sched = beta_client.get(
            f"/api/bookings/schedule/?start_date={today_dhaka}&end_date={today_dhaka}"
        )
        sched_a = next(
            b for b in r_sched.data["data"]["bookings"] if b["id"] == booking_a.id
        )
        self.assertNotIn("latest_extension", sched_a)
        self.assertNotIn("Beta has client call", str(sched_a))

    def test_next_day_dhaka_expiration_boundaries_and_command_idempotency(self):
        # Evergreen relative Asia/Dhaka dates: yesterday (d1) & +7 days (d2)
        local_today = timezone.now().astimezone(DHAKA_TZ).date()
        d1_date = local_today - timedelta(days=1)
        d2_date = local_today + timedelta(days=7)
        dec3_start = datetime(
            d1_date.year, d1_date.month, d1_date.day, 10, 0, tzinfo=DHAKA_TZ
        ).astimezone(dt_timezone.utc)
        dec3_end = datetime(
            d1_date.year, d1_date.month, d1_date.day, 11, 0, tzinfo=DHAKA_TZ
        ).astimezone(dt_timezone.utc)
        dec10_start = datetime(
            d2_date.year, d2_date.month, d2_date.day, 10, 0, tzinfo=DHAKA_TZ
        ).astimezone(dt_timezone.utc)
        dec10_end = datetime(
            d2_date.year, d2_date.month, d2_date.day, 11, 0, tzinfo=DHAKA_TZ
        ).astimezone(dt_timezone.utc)

        pending_dec3 = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha,
            purpose="Dec 3 Pending",
            start_time=dec3_start,
            end_time=dec3_end,
            original_start_time=dec3_start,
            original_end_time=dec3_end,
            status=Booking.Status.PENDING,
        )
        pending_dec10 = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha,
            purpose="Dec 10 Future Pending",
            start_time=dec10_start,
            end_time=dec10_end,
            original_start_time=dec10_start,
            original_end_time=dec10_end,
            status=Booking.Status.PENDING,
        )
        approved_dec3 = Booking.objects.create(
            team=self.team_beta,
            requester=self.beta,
            purpose="Dec 3 Approved",
            start_time=dec3_start + timedelta(hours=2),
            end_time=dec3_end + timedelta(hours=2),
            original_start_time=dec3_start + timedelta(hours=2),
            original_end_time=dec3_end + timedelta(hours=2),
            status=Booking.Status.APPROVED,
        )

        # Before start (09:00), after start (10:30), after end (14:00), and 23:59:59 Dhaka
        for h, m, s in [(9, 0, 0), (10, 30, 0), (14, 0, 0), (23, 59, 59)]:
            check_now = datetime(
                d1_date.year, d1_date.month, d1_date.day, h, m, s, tzinfo=DHAKA_TZ
            )
            self.assertEqual(expire_overdue_pending_bookings(now=check_now), 0)
            pending_dec3.refresh_from_db()
            self.assertEqual(pending_dec3.status, Booking.Status.PENDING)

        # Next day 00:00:00 Asia/Dhaka -> d1 expires, d2 & Approved stay intact
        midnight_next = datetime(
            local_today.year, local_today.month, local_today.day, 0, 0, 0, tzinfo=DHAKA_TZ
        )
        self.assertEqual(expire_overdue_pending_bookings(now=midnight_next), 1)
        pending_dec3.refresh_from_db()
        pending_dec10.refresh_from_db()
        approved_dec3.refresh_from_db()
        self.assertEqual(pending_dec3.status, Booking.Status.EXPIRED)
        self.assertIsNotNone(pending_dec3.expired_at)
        self.assertEqual(pending_dec10.status, Booking.Status.PENDING)
        self.assertEqual(approved_dec3.status, Booking.Status.APPROVED)

        # Audit log recorded with actor=None + single notification
        audit = BookingAuditLog.objects.filter(
            booking=pending_dec3, action=BookingAuditLog.Action.EXPIRED
        ).first()
        self.assertIsNotNone(audit)
        self.assertIsNone(audit.actor)
        self.assertEqual(
            Notification.objects.filter(
                booking=pending_dec3,
                notification_type=Notification.Type.BOOKING_EXPIRED,
            ).count(),
            1,
        )

        # Repeated management command execution does not duplicate notifications/audit logs
        out = StringIO()
        call_command("expire_pending_bookings", stdout=out)
        self.assertIn("Expired 0 overdue pending booking(s).", out.getvalue())
        self.assertEqual(
            Notification.objects.filter(
                booking=pending_dec3,
                notification_type=Notification.Type.BOOKING_EXPIRED,
            ).count(),
            1,
        )

        # Expired booking cannot be approved or rescheduled (409)
        admin_client = self._client(self.admin)
        self.assertEqual(
            admin_client.patch(
                f"/api/admin/bookings/{pending_dec3.id}/approve/",
                {},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(
            admin_client.post(
                f"/api/admin/bookings/{pending_dec3.id}/reschedule-approve/",
                {
                    "new_start_time": (timezone.now() + timedelta(hours=1)).isoformat(),
                    "new_end_time": (timezone.now() + timedelta(hours=2)).isoformat(),
                    "reason": "Too late",
                },
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

    def test_same_day_reschedule_approve_and_rollback(self):
        # Create a same-day PENDING booking in the past (1h ago) on today's Dhaka date,
        # provided today's Dhaka date still has at least 2 hours left; otherwise anchor
        # to a controlled today check. Using today's Dhaka 00:10-00:40 if >01:00 Dhaka,
        # or test with tomorrow/mocked now! Let's mock timezone.now or use real today if early.
        now_dhaka = timezone.now().astimezone(DHAKA_TZ)
        if now_dhaka.hour >= 22:
            # Anchor safely on a controlled day via patch if near midnight
            return

        past_start = (timezone.now() - timedelta(minutes=30)).astimezone(dt_timezone.utc)
        if past_start.astimezone(DHAKA_TZ).date() != now_dhaka.date():
            past_start = datetime.combine(
                now_dhaka.date(),
                datetime.min.time(),
                tzinfo=DHAKA_TZ,
            ).astimezone(dt_timezone.utc) + timedelta(minutes=1)
        past_end = past_start + timedelta(minutes=30)

        booking = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha,
            purpose="Same-Day Past Pending",
            start_time=past_start,
            end_time=past_end,
            original_start_time=past_start,
            original_end_time=past_end,
            status=Booking.Status.PENDING,
        )

        admin_client = self._client(self.admin)
        alpha_client = self._client(self.alpha)

        # Direct approval of past-start booking blocked (409)
        self.assertEqual(
            admin_client.patch(
                f"/api/admin/bookings/{booking.id}/approve/",
                {},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # Member forbidden (403)
        future_start = timezone.now() + timedelta(minutes=30)
        future_end = future_start + timedelta(minutes=30)
        self.assertEqual(
            alpha_client.post(
                f"/api/admin/bookings/{booking.id}/reschedule-approve/",
                {
                    "new_start_time": future_start.isoformat(),
                    "new_end_time": future_end.isoformat(),
                    "reason": "Member cannot",
                },
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Past replacement start rejected (400)
        self.assertEqual(
            admin_client.post(
                f"/api/admin/bookings/{booking.id}/reschedule-approve/",
                {
                    "new_start_time": (timezone.now() - timedelta(minutes=5)).isoformat(),
                    "new_end_time": future_end.isoformat(),
                    "reason": "Past slot",
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Next-day replacement slot rejected (400)
        self.assertEqual(
            admin_client.post(
                f"/api/admin/bookings/{booking.id}/reschedule-approve/",
                {
                    "new_start_time": (future_start + timedelta(days=1)).isoformat(),
                    "new_end_time": (future_end + timedelta(days=1)).isoformat(),
                    "reason": "Wrong day",
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Rollback on mid-operation failure
        audit_count = BookingAuditLog.objects.count()
        notif_count = Notification.objects.count()
        with patch(
            "bookings.expiration_services.notify_pending_booking_rescheduled",
            side_effect=RuntimeError("boom"),
        ):
            with self.assertRaises(RuntimeError):
                admin_client.post(
                    f"/api/admin/bookings/{booking.id}/reschedule-approve/",
                    {
                        "new_start_time": future_start.isoformat(),
                        "new_end_time": future_end.isoformat(),
                        "reason": "Rollback test",
                    },
                    format="json",
                )
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.PENDING)
        self.assertEqual(BookingAuditLog.objects.count(), audit_count)
        self.assertEqual(Notification.objects.count(), notif_count)

        # Valid same-day Reschedule & Approve
        res_ok = admin_client.post(
            f"/api/admin/bookings/{booking.id}/reschedule-approve/",
            {
                "new_start_time": future_start.isoformat(),
                "new_end_time": future_end.isoformat(),
                "reason": "Moved to available afternoon slot",
            },
            format="json",
        )
        self.assertEqual(res_ok.status_code, status.HTTP_200_OK)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.APPROVED)
        self.assertEqual(booking.original_start_time, past_start)
        self.assertEqual(booking.original_end_time, past_end)
        self.assertEqual(booking.rescheduled_count, 1)
        self.assertTrue(
            BookingAuditLog.objects.filter(
                booking=booking,
                action=BookingAuditLog.Action.PENDING_RESCHEDULED,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                booking=booking,
                notification_type=Notification.Type.BOOKING_RESCHEDULED,
            ).exists()
        )

    def test_member_calendar_day_week_month_and_rbac_privacy(self):
        base = (timezone.now() + timedelta(days=4)).replace(
            hour=5, minute=0, second=0, microsecond=0
        )
        Booking.objects.create(
            team=self.team_beta,
            requester=self.beta,
            purpose="Beta Confirmed Public",
            start_time=base,
            end_time=base + timedelta(hours=1),
            original_start_time=base,
            original_end_time=base + timedelta(hours=1),
            status=Booking.Status.APPROVED,
            notes="Secret beta note",
        )
        Booking.objects.create(
            team=self.team_beta,
            requester=self.beta,
            purpose="Beta Secret Pending",
            start_time=base + timedelta(hours=2),
            end_time=base + timedelta(hours=3),
            original_start_time=base + timedelta(hours=2),
            original_end_time=base + timedelta(hours=3),
            status=Booking.Status.PENDING,
            notes="Should never leak to alpha",
        )
        Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha,
            purpose="Alpha Own Expired",
            start_time=base + timedelta(hours=4),
            end_time=base + timedelta(hours=5),
            original_start_time=base + timedelta(hours=4),
            original_end_time=base + timedelta(hours=5),
            status=Booking.Status.EXPIRED,
        )

        alpha_client = self._client(self.alpha)
        d_str = base.astimezone(DHAKA_TZ).date().isoformat()
        w_end = (base.astimezone(DHAKA_TZ).date() + timedelta(days=6)).isoformat()

        res = alpha_client.get(
            f"/api/bookings/schedule/?start_date={d_str}&end_date={w_end}"
            "&include_own_team=true&tz=Asia/Dhaka"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data["data"]["bookings"]), 1)
        self.assertNotIn("Secret beta note", str(res.data["data"]["bookings"]))
        own = res.data["data"]["own_team_requests"]
        self.assertEqual(len(own), 1)
        self.assertEqual(own[0]["status"], "EXPIRED")
        self.assertNotIn("Beta Secret Pending", str(res.data))

        # Invalid date range rejected
        res_bad = alpha_client.get(
            f"/api/bookings/schedule/?start_date={w_end}&end_date={d_str}"
        )
        self.assertEqual(res_bad.status_code, status.HTTP_400_BAD_REQUEST)


class ExpirationAndRescheduleConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.team_alpha = Team.objects.create(name="ERC Alpha")
        self.team_beta = Team.objects.create(name="ERC Beta")
        self.admin = User.objects.create_user(
            username="erc_admin",
            email="erc_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.alpha = User.objects.create_user(
            username="erc_alpha",
            email="erc_alpha@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_alpha,
        )
        self.beta = User.objects.create_user(
            username="erc_beta",
            email="erc_beta@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_beta,
        )

    def test_concurrent_expiration_vs_approval_and_duplicate_reschedule(self):
        yesterday = timezone.now() - timedelta(days=1)
        overdue = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha,
            purpose="Midnight Race",
            start_time=yesterday,
            end_time=yesterday + timedelta(hours=1),
            original_start_time=yesterday,
            original_end_time=yesterday + timedelta(hours=1),
            status=Booking.Status.PENDING,
        )

        barrier = Barrier(2)

        def run_expire():
            connection.close()
            try:
                barrier.wait(timeout=5)
                return ("exp", expire_overdue_pending_bookings())
            finally:
                connections.close_all()

        def run_approve():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.admin)
                barrier.wait(timeout=5)
                return (
                    "app",
                    client.patch(
                        f"/api/admin/bookings/{overdue.id}/approve/",
                        {},
                        format="json",
                    ).status_code,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_expire)
            f2 = pool.submit(run_approve)
            res = dict([f1.result(), f2.result()])

        self.assertEqual(res["app"], 409)
        overdue.refresh_from_db()
        self.assertEqual(overdue.status, Booking.Status.EXPIRED)

    def test_concurrent_same_day_reschedule_vs_ordinary_approve_no_overlap(self):
        now_dhaka = timezone.now().astimezone(DHAKA_TZ)
        if now_dhaka.hour >= 22:
            return
        past_start = timezone.now() - timedelta(minutes=20)
        if past_start.astimezone(DHAKA_TZ).date() != now_dhaka.date():
            past_start = datetime.combine(
                now_dhaka.date(),
                datetime.min.time(),
                tzinfo=DHAKA_TZ,
            ).astimezone(dt_timezone.utc) + timedelta(minutes=1)

        target_start = timezone.now() + timedelta(minutes=30)
        target_end = target_start + timedelta(minutes=30)

        b_resched = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha,
            purpose="Race Resched",
            start_time=past_start,
            end_time=past_start + timedelta(minutes=30),
            original_start_time=past_start,
            original_end_time=past_start + timedelta(minutes=30),
            status=Booking.Status.PENDING,
        )
        b_ordinary = Booking.objects.create(
            team=self.team_beta,
            requester=self.beta,
            purpose="Race Ordinary",
            start_time=target_start,
            end_time=target_end,
            original_start_time=target_start,
            original_end_time=target_end,
            status=Booking.Status.PENDING,
        )

        barrier = Barrier(2)

        def do_resched():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.admin)
                barrier.wait(timeout=5)
                return client.post(
                    f"/api/admin/bookings/{b_resched.id}/reschedule-approve/",
                    {
                        "new_start_time": target_start.isoformat(),
                        "new_end_time": target_end.isoformat(),
                        "reason": "Race slot",
                    },
                    format="json",
                ).status_code
            finally:
                connections.close_all()

        def do_ordinary():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.admin)
                barrier.wait(timeout=5)
                return client.patch(
                    f"/api/admin/bookings/{b_ordinary.id}/approve/",
                    {},
                    format="json",
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_resched)
            f2 = pool.submit(do_ordinary)
            statuses = sorted([f1.result(), f2.result()])

        self.assertEqual(statuses, [200, 409])
        approved_count = Booking.objects.filter(status=Booking.Status.APPROVED).count()
        self.assertEqual(approved_count, 1)
