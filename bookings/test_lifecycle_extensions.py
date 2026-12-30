from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.lifecycle_services import (
    finish_meeting,
    request_meeting_extension,
    start_meeting,
)
from bookings.models import (
    Booking,
    BookingAuditLog,
    MeetingExtensionRequest,
    Notification,
)

User = get_user_model()


class MeetingLifecycleAndExtensionTests(APITestCase):
    def setUp(self):
        self.team_alpha = Team.objects.create(name="Lifecycle Alpha")
        self.team_beta = Team.objects.create(name="Lifecycle Beta")
        self.team_gamma = Team.objects.create(name="Lifecycle Gamma")

        self.admin = User.objects.create_user(
            username="lc_admin",
            email="lc_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.alpha_member = User.objects.create_user(
            username="lc_alpha",
            email="lc_alpha@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_alpha,
        )
        self.beta_member = User.objects.create_user(
            username="lc_beta",
            email="lc_beta@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_beta,
        )
        self.gamma_member = User.objects.create_user(
            username="lc_gamma",
            email="lc_gamma@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_gamma,
        )

        # Anchor to 04:00 UTC (10:00 Asia/Dhaka) on a future day so same-local-day
        # rescheduling has plenty of headroom.
        now = timezone.now()
        self.base_day = (now + timedelta(days=2)).replace(
            hour=4, minute=0, second=0, microsecond=0
        )

    def _auth_client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _create_booking(
        self,
        *,
        team,
        requester,
        start_offset_minutes: int,
        duration_minutes: int,
        status_val: str = Booking.Status.APPROVED,
        purpose: str = "Sprint Sync",
        anchor=None,
    ) -> Booking:
        ref = anchor or timezone.now()
        start = ref + timedelta(minutes=start_offset_minutes)
        end = start + timedelta(minutes=duration_minutes)
        return Booking.objects.create(
            team=team,
            requester=requester,
            purpose=purpose,
            start_time=start,
            end_time=end,
            original_start_time=start,
            original_end_time=end,
            status=status_val,
        )

    def test_start_finish_and_early_release_frees_slot(self):
        booking = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=-5,
            duration_minutes=60,
        )

        # Other team cannot start
        beta_client = self._auth_client(self.beta_member)
        res_forbidden = beta_client.post(f"/api/bookings/{booking.id}/start/")
        self.assertEqual(res_forbidden.status_code, status.HTTP_403_FORBIDDEN)

        # Alpha member starts meeting
        alpha_client = self._auth_client(self.alpha_member)
        res_start = alpha_client.post(f"/api/bookings/{booking.id}/start/")
        self.assertEqual(res_start.status_code, status.HTTP_200_OK)
        booking.refresh_from_db()
        self.assertIsNotNone(booking.actual_start_time)
        self.assertEqual(res_start.data["data"]["booking"]["lifecycle_state"], "IN_PROGRESS")

        # Current meeting endpoint returns it as active_meeting
        res_cur = alpha_client.get("/api/bookings/current-meeting/")
        self.assertEqual(res_cur.status_code, status.HTTP_200_OK)
        self.assertEqual(res_cur.data["data"]["active_meeting"]["id"], booking.id)
        self.assertIn("server_time", res_cur.data["data"])
        self.assertIn("policies", res_cur.data["data"])

        # Finish early -> releases remaining slot
        res_finish = alpha_client.post(f"/api/bookings/{booking.id}/finish/")
        self.assertEqual(res_finish.status_code, status.HTTP_200_OK)
        booking.refresh_from_db()
        self.assertIsNotNone(booking.actual_finish_time)
        self.assertTrue(booking.released_early)
        self.assertLessEqual(booking.end_time, booking.original_end_time)

        # Audit logs recorded
        actions = set(
            BookingAuditLog.objects.filter(booking=booking).values_list("action", flat=True)
        )
        self.assertIn(BookingAuditLog.Action.STARTED, actions)
        self.assertIn(BookingAuditLog.Action.EARLY_FINISHED, actions)

        # Another team can now book the freed slot (original end was +55m from now)
        freed_start = timezone.now() + timedelta(minutes=10)
        freed_end = freed_start + timedelta(minutes=30)
        res_book = beta_client.post(
            "/api/bookings/",
            {
                "purpose": "Quick Huddle in Freed Slot",
                "start_time": freed_start.isoformat(),
                "end_time": freed_end.isoformat(),
            },
            format="json",
        )
        self.assertEqual(res_book.status_code, status.HTTP_201_CREATED)

    def test_auto_approved_extension_without_conflict_and_cumulative_cap(self):
        booking = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=-10,
            duration_minutes=40,
        )
        alpha_client = self._auth_client(self.alpha_member)
        alpha_client.post(f"/api/bookings/{booking.id}/start/")

        res_ext = alpha_client.post(
            f"/api/bookings/{booking.id}/extensions/",
            {"requested_minutes": 15, "note": "Need 15 more mins"},
            format="json",
        )
        self.assertEqual(res_ext.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res_ext.data["data"]["auto_approved"])
        booking.refresh_from_db()
        self.assertEqual(booking.cumulative_extension_minutes, 15)
        self.assertEqual(
            booking.end_time,
            booking.original_end_time + timedelta(minutes=15),
        )

        # Requesting +20m more (total 35m > 30m cap) must fail
        res_over = alpha_client.post(
            f"/api/bookings/{booking.id}/extensions/",
            {"requested_minutes": 20},
            format="json",
        )
        self.assertEqual(res_over.status_code, status.HTTP_400_BAD_REQUEST)

    def test_conflicting_extension_modify_withdraw_and_cascading_reschedule(self):
        # Booking A: 10:00 - 11:00 Dhaka (04:00 - 05:00 UTC)
        # Booking B: 11:00 - 12:00 Dhaka
        # Booking C: 12:10 - 13:00 Dhaka
        booking_a = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=0,
            duration_minutes=60,
            anchor=self.base_day,
            purpose="Meeting A",
        )
        booking_a.actual_start_time = self.base_day
        booking_a.save(update_fields=["actual_start_time"])
        booking_b = self._create_booking(
            team=self.team_beta,
            requester=self.beta_member,
            start_offset_minutes=60,
            duration_minutes=60,
            anchor=self.base_day,
            purpose="Meeting B",
        )
        booking_c = self._create_booking(
            team=self.team_gamma,
            requester=self.gamma_member,
            start_offset_minutes=130,
            duration_minutes=50,
            anchor=self.base_day,
            purpose="Meeting C",
        )

        alpha_client = self._auth_client(self.alpha_member)
        beta_client = self._auth_client(self.beta_member)
        admin_client = self._auth_client(self.admin)

        # Request +25m -> conflicts with B -> PENDING
        res_req = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 25, "note": "Private alpha discussion"},
            format="json",
        )
        self.assertEqual(res_req.status_code, status.HTTP_201_CREATED)
        self.assertFalse(res_req.data["data"]["auto_approved"])
        ext_id = res_req.data["data"]["extension"]["id"]

        # Duplicate pending request blocked
        res_dup = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 10},
            format="json",
        )
        self.assertEqual(res_dup.status_code, status.HTTP_409_CONFLICT)

        # Public schedule shows has_pending_extension=True without leaking private note
        sched_res = beta_client.get(
            f"/api/bookings/schedule/?start_date={self.base_day.date().isoformat()}"
            f"&end_date={self.base_day.date().isoformat()}"
        )
        self.assertEqual(sched_res.status_code, status.HTTP_200_OK)
        sched_a = next(
            b for b in sched_res.data["data"]["bookings"] if b["id"] == booking_a.id
        )
        self.assertTrue(sched_a["has_pending_extension"])
        self.assertNotIn("Private alpha discussion", str(sched_a))

        # Modify pending extension from 25m -> 20m
        res_mod = alpha_client.patch(
            f"/api/bookings/{booking_a.id}/extensions/{ext_id}/",
            {"requested_minutes": 20, "note": "Updated 20m"},
            format="json",
        )
        self.assertEqual(res_mod.status_code, status.HTTP_200_OK)
        self.assertEqual(res_mod.data["data"]["extension"]["requested_minutes"], 20)

        # Admin previews impact
        res_preview = admin_client.get(
            f"/api/admin/extension-requests/{ext_id}/preview/"
        )
        self.assertEqual(res_preview.status_code, status.HTTP_200_OK)
        preview = res_preview.data["data"]["impact_preview"]
        self.assertEqual(preview["affected_count"], 2)
        self.assertEqual(preview["max_delay_minutes"], 20)
        preview_hash = preview["preview_hash"]

        # Stale preview hash returns 409 with refreshed_preview
        res_stale = admin_client.post(
            f"/api/admin/extension-requests/{ext_id}/approve/",
            {"decision_note": "Approve", "preview_hash": "stale-hash-000"},
            format="json",
        )
        self.assertEqual(res_stale.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("refreshed_preview", res_stale.data["data"])

        # Approve with matching preview_hash -> cascades B (+20m) and C (+10m)
        res_approve = admin_client.post(
            f"/api/admin/extension-requests/{ext_id}/approve/",
            {"decision_note": "Approved with cascade", "preview_hash": preview_hash},
            format="json",
        )
        self.assertEqual(res_approve.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res_approve.data["data"]["rescheduled_bookings"]), 2)

        booking_a.refresh_from_db()
        booking_b.refresh_from_db()
        booking_c.refresh_from_db()

        self.assertEqual(
            booking_a.end_time,
            booking_a.original_end_time + timedelta(minutes=20),
        )
        self.assertEqual(
            booking_b.start_time,
            booking_b.original_start_time + timedelta(minutes=20),
        )
        self.assertEqual(
            booking_b.end_time,
            booking_b.original_end_time + timedelta(minutes=20),
        )
        self.assertEqual(booking_b.rescheduled_count, 1)
        self.assertEqual(
            booking_c.start_time,
            booking_c.original_start_time + timedelta(minutes=10),
        )
        self.assertEqual(
            booking_c.end_time,
            booking_c.original_end_time + timedelta(minutes=10),
        )
        self.assertEqual(booking_c.rescheduled_count, 1)

        # Notifications sent to affected teams
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.beta_member,
                notification_type=Notification.Type.MEETING_RESCHEDULED,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.gamma_member,
                notification_type=Notification.Type.MEETING_RESCHEDULED,
            ).exists()
        )

        # Audit log contains immutable time-change snapshots
        reschedule_log = BookingAuditLog.objects.filter(
            booking=booking_b,
            action=BookingAuditLog.Action.RESCHEDULED,
        ).first()
        self.assertIsNotNone(reschedule_log)
        self.assertEqual(reschedule_log.previous_start_time, booking_b.original_start_time)
        self.assertEqual(reschedule_log.updated_start_time, booking_b.start_time)
        self.assertEqual(reschedule_log.duration_delta_minutes, 20)

    def test_withdraw_and_reject_extension_flows(self):
        booking_a = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=0,
            duration_minutes=60,
            anchor=self.base_day,
        )
        booking_a.actual_start_time = self.base_day
        booking_a.save(update_fields=["actual_start_time"])
        self._create_booking(
            team=self.team_beta,
            requester=self.beta_member,
            start_offset_minutes=60,
            duration_minutes=60,
            anchor=self.base_day,
        )
        alpha_client = self._auth_client(self.alpha_member)
        admin_client = self._auth_client(self.admin)

        res1 = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 15},
            format="json",
        )
        ext1_id = res1.data["data"]["extension"]["id"]

        # Withdraw
        res_withdraw = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/{ext1_id}/withdraw/"
        )
        self.assertEqual(res_withdraw.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res_withdraw.data["data"]["extension"]["status"],
            MeetingExtensionRequest.Status.WITHDRAWN,
        )

        # Submit another and admin rejects
        res2 = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 15},
            format="json",
        )
        ext2_id = res2.data["data"]["extension"]["id"]

        res_reject = admin_client.post(
            f"/api/admin/extension-requests/{ext2_id}/reject/",
            {"decision_note": "Next team has client demo"},
            format="json",
        )
        self.assertEqual(res_reject.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res_reject.data["data"]["extension_request"]["status"],
            MeetingExtensionRequest.Status.REJECTED,
        )

    def test_reschedule_exceeding_max_delay_is_blocked(self):
        # Test max delay > 30m: Booking B originally at +55m, already shifted to +80m.
        # Extending A by +10m would push B to +90m (35m total delay > 30m cap).
        booking_a = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=0,
            duration_minutes=60,
            anchor=self.base_day,
        )
        booking_b = self._create_booking(
            team=self.team_beta,
            requester=self.beta_member,
            start_offset_minutes=80,
            duration_minutes=60,
            anchor=self.base_day,
        )
        # Simulate B originally started at +60m and was already shifted +20m
        booking_b.original_start_time = self.base_day + timedelta(minutes=60)
        booking_b.original_end_time = self.base_day + timedelta(minutes=120)
        booking_b.save(update_fields=["original_start_time", "original_end_time"])

        # Adjust A's end_time to +80m (already extended +20m)
        booking_a.actual_start_time = self.base_day
        booking_a.end_time = self.base_day + timedelta(minutes=80)
        booking_a.cumulative_extension_minutes = 20
        booking_a.save(
            update_fields=[
                "actual_start_time",
                "end_time",
                "cumulative_extension_minutes",
            ]
        )

        alpha_client = self._auth_client(self.alpha_member)
        res_over_delay = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 10},
            format="json",
        )
        # Total delay on B would be 30m (80+10 - 60 = 30m) which is allowed,
        # so let's make booking_a ask for 10m when B's original was +55m (35m delay)
        self.assertEqual(res_over_delay.status_code, status.HTTP_201_CREATED)
        ext_id = res_over_delay.data["data"]["extension"]["id"]

        booking_b.original_start_time = self.base_day + timedelta(minutes=55)
        booking_b.save(update_fields=["original_start_time"])

        admin_client = self._auth_client(self.admin)
        res_preview = admin_client.get(
            f"/api/admin/extension-requests/{ext_id}/preview/"
        )
        self.assertEqual(res_preview.status_code, status.HTTP_200_OK)
        self.assertFalse(res_preview.data["data"]["impact_preview"]["is_feasible"])
        self.assertIn(
            "exceeding the 30-minute policy limit",
            res_preview.data["data"]["impact_preview"]["block_reason"],
        )

        res_approve = admin_client.post(
            f"/api/admin/extension-requests/{ext_id}/approve/",
            {"decision_note": "Try anyway"},
            format="json",
        )
        self.assertEqual(res_approve.status_code, status.HTTP_409_CONFLICT)

    def test_same_day_started_downstream_expired_and_rollback(self):
        # 1. Same-local-day (Asia/Dhaka) restriction:
        # 17:45 UTC = 23:45 Asia/Dhaka; +15m crosses 00:00 Dhaka!
        late_day = (timezone.now() + timedelta(days=3)).replace(
            hour=17, minute=0, second=0, microsecond=0
        )
        late_a = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=0,
            duration_minutes=45,
            anchor=late_day,
        )
        late_a.actual_start_time = late_day
        late_a.save(update_fields=["actual_start_time"])
        self._create_booking(
            team=self.team_beta,
            requester=self.beta_member,
            start_offset_minutes=45,
            duration_minutes=15,
            anchor=late_day,
        )
        alpha_client = self._auth_client(self.alpha_member)
        admin_client = self._auth_client(self.admin)

        res_late = alpha_client.post(
            f"/api/bookings/{late_a.id}/extensions/",
            {"requested_minutes": 15},
            format="json",
        )
        # Same-local-day (Asia/Dhaka) crossing is rejected immediately
        self.assertEqual(res_late.status_code, status.HTTP_409_CONFLICT)

        # 2. Started downstream meeting cannot be pushed, and unrelated later
        # meeting with a large gap remains unchanged on valid cascade.
        booking_a = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=0,
            duration_minutes=60,
            anchor=self.base_day,
        )
        booking_a.actual_start_time = self.base_day
        booking_a.save(update_fields=["actual_start_time"])

        booking_b = self._create_booking(
            team=self.team_beta,
            requester=self.beta_member,
            start_offset_minutes=60,
            duration_minutes=60,
            anchor=self.base_day,
        )
        booking_b.actual_start_time = self.base_day + timedelta(minutes=60)
        booking_b.save(update_fields=["actual_start_time"])

        unrelated_c = self._create_booking(
            team=self.team_gamma,
            requester=self.gamma_member,
            start_offset_minutes=240,
            duration_minutes=60,
            anchor=self.base_day,
        )

        # Request +15m when downstream booking_b is already started -> blocked (409)
        res_b_started = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 15},
            format="json",
        )
        self.assertEqual(res_b_started.status_code, status.HTTP_409_CONFLICT)

        # Un-start booking_b so request is queued as PENDING
        booking_b.actual_start_time = None
        booking_b.save(update_fields=["actual_start_time"])

        res_b = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 15},
            format="json",
        )
        self.assertEqual(res_b.status_code, status.HTTP_201_CREATED)
        ext_b_id = res_b.data["data"]["extension"]["id"]

        # Test transactional rollback on mid-approval failure

        audit_before = BookingAuditLog.objects.count()
        notif_before = Notification.objects.count()
        orig_a_end = booking_a.end_time
        orig_b_start = booking_b.start_time

        with patch(
            "bookings.lifecycle_services.notify_meeting_rescheduled",
            side_effect=RuntimeError("simulated notification failure"),
        ):
            with self.assertRaises(RuntimeError):
                admin_client.post(
                    f"/api/admin/extension-requests/{ext_b_id}/approve/",
                    {"decision_note": "Should roll back"},
                    format="json",
                )

        booking_a.refresh_from_db()
        booking_b.refresh_from_db()
        unrelated_c.refresh_from_db()
        self.assertEqual(booking_a.end_time, orig_a_end)
        self.assertEqual(booking_b.start_time, orig_b_start)
        self.assertEqual(BookingAuditLog.objects.count(), audit_before)
        self.assertEqual(Notification.objects.count(), notif_before)

        # Now approve normally -> unrelated_c remains unchanged
        res_ok = admin_client.post(
            f"/api/admin/extension-requests/{ext_b_id}/approve/",
            {"decision_note": "Approved cleanly"},
            format="json",
        )
        self.assertEqual(res_ok.status_code, status.HTTP_200_OK)
        unrelated_c.refresh_from_db()
        self.assertEqual(unrelated_c.rescheduled_count, 0)
        self.assertEqual(unrelated_c.start_time, unrelated_c.original_start_time)

        # 3. Pending extension on a finished meeting cannot be approved (409 -> EXPIRED)
        booking_d = self._create_booking(
            team=self.team_alpha,
            requester=self.alpha_member,
            start_offset_minutes=0,
            duration_minutes=60,
            anchor=self.base_day + timedelta(days=1),
        )
        booking_d.actual_start_time = self.base_day + timedelta(days=1)
        booking_d.save(update_fields=["actual_start_time"])
        self._create_booking(
            team=self.team_beta,
            requester=self.beta_member,
            start_offset_minutes=60,
            duration_minutes=60,
            anchor=self.base_day + timedelta(days=1),
        )
        res_d_ext = alpha_client.post(
            f"/api/bookings/{booking_d.id}/extensions/",
            {"requested_minutes": 10},
            format="json",
        )
        ext_d_id = res_d_ext.data["data"]["extension"]["id"]
        alpha_client.post(f"/api/bookings/{booking_d.id}/finish/")

        res_fin_approve = admin_client.post(
            f"/api/admin/extension-requests/{ext_d_id}/approve/",
            {},
            format="json",
        )
        self.assertEqual(res_fin_approve.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            MeetingExtensionRequest.objects.get(id=ext_d_id).status,
            MeetingExtensionRequest.Status.EXPIRED,
        )

        # Finished meeting cannot accept new extension requests
        res_fin_ext = alpha_client.post(
            f"/api/bookings/{booking_d.id}/extensions/",
            {"requested_minutes": 5},
            format="json",
        )
        self.assertEqual(res_fin_ext.status_code, status.HTTP_400_BAD_REQUEST)


class LifecycleConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.team_alpha = Team.objects.create(name="Conc Alpha")
        self.team_beta = Team.objects.create(name="Conc Beta")
        self.admin = User.objects.create_user(
            username="conc_admin",
            email="conc_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.admin2 = User.objects.create_user(
            username="conc_admin2",
            email="conc_admin2@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.alpha_member = User.objects.create_user(
            username="conc_alpha",
            email="conc_alpha@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_alpha,
        )
        self.beta_member = User.objects.create_user(
            username="conc_beta",
            email="conc_beta@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_beta,
        )

    def test_concurrent_extension_requests_on_same_booking_only_create_one_pending(self):
        now = timezone.now()
        start = now + timedelta(minutes=10)
        booking_a = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha_member,
            purpose="Concurrent Meeting",
            start_time=start,
            end_time=start + timedelta(minutes=60),
            original_start_time=start,
            original_end_time=start + timedelta(minutes=60),
            actual_start_time=now,
            status=Booking.Status.APPROVED,
        )
        Booking.objects.create(
            team=self.team_beta,
            requester=self.beta_member,
            purpose="Blocking Meeting",
            start_time=start + timedelta(minutes=60),
            end_time=start + timedelta(minutes=120),
            original_start_time=start + timedelta(minutes=60),
            original_end_time=start + timedelta(minutes=120),
            status=Booking.Status.APPROVED,
        )

        barrier = Barrier(2)

        def submit_ext():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.alpha_member)
                barrier.wait(timeout=5)
                return client.post(
                    f"/api/bookings/{booking_a.id}/extensions/",
                    {"requested_minutes": 15},
                    format="json",
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda _: submit_ext(), range(2)))

        self.assertEqual(sorted(statuses), [201, 409])
        self.assertEqual(
            MeetingExtensionRequest.objects.filter(
                booking=booking_a,
                status=MeetingExtensionRequest.Status.PENDING,
            ).count(),
            1,
        )

    def test_concurrent_admin_approvals_only_succeed_once(self):
        now = timezone.now()
        start = now + timedelta(minutes=10)
        booking_a = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha_member,
            purpose="Concurrent Approve A",
            start_time=start,
            end_time=start + timedelta(minutes=60),
            original_start_time=start,
            original_end_time=start + timedelta(minutes=60),
            actual_start_time=now,
            status=Booking.Status.APPROVED,
        )
        booking_b = Booking.objects.create(
            team=self.team_beta,
            requester=self.beta_member,
            purpose="Concurrent Approve B",
            start_time=start + timedelta(minutes=60),
            end_time=start + timedelta(minutes=120),
            original_start_time=start + timedelta(minutes=60),
            original_end_time=start + timedelta(minutes=120),
            status=Booking.Status.APPROVED,
        )
        alpha_client = APIClient()
        alpha_client.force_authenticate(user=self.alpha_member)
        ext_res = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 15},
            format="json",
        )
        ext_id = ext_res.data["data"]["extension"]["id"]

        barrier = Barrier(2)

        def approve_as(admin_user):
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=admin_user)
                barrier.wait(timeout=5)
                return client.post(
                    f"/api/admin/extension-requests/{ext_id}/approve/",
                    {"decision_note": "Concurrent approve"},
                    format="json",
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(approve_as, [self.admin, self.admin2]))

        self.assertEqual(sorted(statuses), [200, 409])
        booking_a.refresh_from_db()
        booking_b.refresh_from_db()
        self.assertEqual(booking_a.cumulative_extension_minutes, 15)
        self.assertEqual(booking_b.rescheduled_count, 1)

    def test_concurrent_extension_auto_approve_vs_ordinary_booking_approve(self):
        now = timezone.now()
        start = now + timedelta(minutes=10)
        booking_a = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha_member,
            purpose="Active A",
            start_time=start,
            end_time=start + timedelta(minutes=60),
            original_start_time=start,
            original_end_time=start + timedelta(minutes=60),
            actual_start_time=now,
            status=Booking.Status.APPROVED,
        )
        pending_b = Booking.objects.create(
            team=self.team_beta,
            requester=self.beta_member,
            purpose="Pending B",
            start_time=start + timedelta(minutes=60),
            end_time=start + timedelta(minutes=120),
            original_start_time=start + timedelta(minutes=60),
            original_end_time=start + timedelta(minutes=120),
            status=Booking.Status.PENDING,
        )

        barrier = Barrier(2)

        def extend_a():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.alpha_member)
                barrier.wait(timeout=5)
                return (
                    "ext",
                    client.post(
                        f"/api/bookings/{booking_a.id}/extensions/",
                        {"requested_minutes": 15},
                        format="json",
                    ).status_code,
                )
            finally:
                connections.close_all()

        def approve_b():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.admin)
                barrier.wait(timeout=5)
                return (
                    "app",
                    client.patch(
                        f"/api/admin/bookings/{pending_b.id}/approve/",
                        {"decision_note": "Approve B"},
                        format="json",
                    ).status_code,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(extend_a)
            f2 = pool.submit(approve_b)
            results = dict([f1.result(), f2.result()])

        booking_a.refresh_from_db()
        pending_b.refresh_from_db()
        # Either ext auto-approved (201) and approve_b hit 409 overlap, OR
        # approve_b succeeded (200) and ext became PENDING (201, auto_approved=False)
        if pending_b.status == Booking.Status.APPROVED:
            # Must NOT overlap!
            self.assertFalse(
                booking_a.start_time < pending_b.end_time
                and booking_a.end_time > pending_b.start_time
            )
        else:
            self.assertEqual(results["app"], 409)

    def test_concurrent_finish_vs_extension_approval(self):
        now = timezone.now()
        start = now - timedelta(minutes=10)
        booking_a = Booking.objects.create(
            team=self.team_alpha,
            requester=self.alpha_member,
            purpose="Finish vs Approve A",
            start_time=start,
            end_time=start + timedelta(minutes=60),
            original_start_time=start,
            original_end_time=start + timedelta(minutes=60),
            actual_start_time=start,
            status=Booking.Status.APPROVED,
        )
        Booking.objects.create(
            team=self.team_beta,
            requester=self.beta_member,
            purpose="Downstream B",
            start_time=start + timedelta(minutes=60),
            end_time=start + timedelta(minutes=120),
            original_start_time=start + timedelta(minutes=60),
            original_end_time=start + timedelta(minutes=120),
            status=Booking.Status.APPROVED,
        )
        alpha_client = APIClient()
        alpha_client.force_authenticate(user=self.alpha_member)
        ext_res = alpha_client.post(
            f"/api/bookings/{booking_a.id}/extensions/",
            {"requested_minutes": 15},
            format="json",
        )
        ext_id = ext_res.data["data"]["extension"]["id"]

        barrier = Barrier(2)

        def do_finish():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.alpha_member)
                barrier.wait(timeout=5)
                return client.post(
                    f"/api/bookings/{booking_a.id}/finish/"
                ).status_code
            finally:
                connections.close_all()

        def do_approve():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.admin)
                barrier.wait(timeout=5)
                return client.post(
                    f"/api/admin/extension-requests/{ext_id}/approve/",
                    {"decision_note": "Approve race"},
                    format="json",
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_finish)
            f2 = pool.submit(do_approve)
            r_fin, r_app = f1.result(), f2.result()

        # Either finish ran first (200 finish, 409 approve -> EXPIRED), OR
        # approve ran first (200 approve, 200 finish -> decided_at <= actual_finish_time)
        self.assertEqual(r_fin, 200)
        self.assertIn(r_app, [200, 409])
        booking_a.refresh_from_db()
        ext_obj = MeetingExtensionRequest.objects.get(id=ext_id)
        self.assertIsNotNone(booking_a.actual_finish_time)
        self.assertLess(booking_a.start_time, booking_a.end_time)
        if r_app == 409:
            self.assertEqual(ext_obj.status, MeetingExtensionRequest.Status.EXPIRED)
        else:
            self.assertEqual(ext_obj.status, MeetingExtensionRequest.Status.APPROVED)
            self.assertLessEqual(ext_obj.decided_at, booking_a.actual_finish_time)


class MeetingLifecycleStatusAndTimeTrackingTests(APITestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Tracking Team")
        self.other_team = Team.objects.create(name="Observer Team")
        self.admin = User.objects.create_user(
            username="tracking_admin",
            email="tracking_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
        )
        self.member = User.objects.create_user(
            username="tracking_member",
            email="tracking_member@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
        )
        self.other_member = User.objects.create_user(
            username="tracking_other",
            email="tracking_other@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.other_team,
        )

    def _make_booking(self, *, start, end, status_val=Booking.Status.APPROVED, **kwargs):
        return Booking.objects.create(
            team=self.team,
            requester=self.member,
            purpose="Tracking Verification Meeting",
            start_time=start,
            end_time=end,
            original_start_time=start,
            original_end_time=end,
            status=status_val,
            **kwargs,
        )

    def test_lifecycle_statuses_and_time_tracking_transitions(self):
        from bookings.lifecycle_services import compute_booking_lifecycle_summary

        now = timezone.now()
        # 1. Upcoming / started-window unstarted -> CONFIRMED (even if start_time passed!)
        active_window_unstarted = self._make_booking(
            start=now - timedelta(minutes=15),
            end=now + timedelta(minutes=45),
        )
        s1 = compute_booking_lifecycle_summary(active_window_unstarted, now=now)
        self.assertEqual(s1["lifecycle_status"], "CONFIRMED")
        self.assertIsNone(s1["effective_completion_time"])
        self.assertIsNone(s1["time_saved_minutes"])

        # 2. Past end_time without start -> NOT_ATTENDED
        past_unstarted = self._make_booking(
            start=now - timedelta(hours=2),
            end=now - timedelta(hours=1),
        )
        s2 = compute_booking_lifecycle_summary(past_unstarted, now=now)
        self.assertEqual(s2["lifecycle_status"], "NOT_ATTENDED")
        self.assertIsNone(s2["effective_completion_time"])
        self.assertIsNone(s2["actual_duration_minutes"])

        # 3. Started and within window -> IN_PROGRESS
        in_progress = self._make_booking(
            start=now - timedelta(minutes=20),
            end=now + timedelta(minutes=40),
            actual_start_time=now - timedelta(minutes=18),
        )
        s3 = compute_booking_lifecycle_summary(in_progress, now=now)
        self.assertEqual(s3["lifecycle_status"], "IN_PROGRESS")
        self.assertIsNone(s3["effective_completion_time"])

        # 4. Started and scheduled end reached without early finish -> FINISHED
        natural_finished = self._make_booking(
            start=now - timedelta(minutes=90),
            end=now - timedelta(minutes=30),
            actual_start_time=now - timedelta(minutes=85),
        )
        s4 = compute_booking_lifecycle_summary(natural_finished, now=now)
        self.assertEqual(s4["lifecycle_status"], "FINISHED")
        self.assertEqual(s4["completion_time_source"], "SCHEDULED_END")
        self.assertEqual(s4["effective_completion_time"], natural_finished.end_time)
        self.assertEqual(s4["actual_duration_minutes"], 55)
        self.assertIsNone(s4["time_saved_minutes"])

        # 5. Early finish preserves scheduled_end_before_early_finish & remains EARLY_FINISHED
        early = self._make_booking(
            start=now - timedelta(minutes=60),
            end=now - timedelta(minutes=35),
            actual_start_time=now - timedelta(minutes=58),
            actual_finish_time=now - timedelta(minutes=35),
            scheduled_end_before_early_finish=now - timedelta(minutes=10),
            released_early=True,
        )
        s5 = compute_booking_lifecycle_summary(early, now=now)
        self.assertEqual(s5["lifecycle_status"], "EARLY_FINISHED")
        self.assertEqual(s5["completion_time_source"], "RECORDED")
        self.assertEqual(s5["actual_duration_minutes"], 23)
        self.assertEqual(s5["time_saved_minutes"], 25)

    def test_finish_early_persists_previous_end_and_prevents_duplicate_mutations(self):
        now = timezone.now()
        booking = self._make_booking(
            start=now - timedelta(minutes=25),
            end=now + timedelta(minutes=35),
        )
        scheduled_end = booking.end_time

        client = APIClient()
        client.force_authenticate(user=self.member)

        # Start meeting
        r_start = client.post(f"/api/bookings/{booking.id}/start/")
        self.assertEqual(r_start.status_code, status.HTTP_200_OK)

        # Duplicate start rejected
        r_start2 = client.post(f"/api/bookings/{booking.id}/start/")
        self.assertEqual(r_start2.status_code, status.HTTP_400_BAD_REQUEST)

        # Finish early
        r_finish = client.post(f"/api/bookings/{booking.id}/finish/")
        self.assertEqual(r_finish.status_code, status.HTTP_200_OK)

        # Duplicate finish rejected
        r_finish2 = client.post(f"/api/bookings/{booking.id}/finish/")
        self.assertEqual(r_finish2.status_code, status.HTTP_400_BAD_REQUEST)

        booking.refresh_from_db()
        self.assertTrue(booking.released_early)
        self.assertEqual(booking.scheduled_end_before_early_finish, scheduled_end)
        self.assertLess(booking.end_time, scheduled_end)

        # Verify serializer fields on schedule & booking endpoints for both member & admin
        r_sched = client.get("/api/bookings/schedule/")
        self.assertEqual(r_sched.status_code, status.HTTP_200_OK)
        item = next(b for b in r_sched.data["data"]["bookings"] if b["id"] == booking.id)
        self.assertEqual(item["lifecycle_status"], "EARLY_FINISHED")
        self.assertIsNotNone(item["time_saved_minutes"])
        self.assertGreaterEqual(item["time_saved_minutes"], 30)

        admin_client = APIClient()
        admin_client.force_authenticate(user=self.admin)
        r_admin = admin_client.get("/api/admin/bookings/")
        self.assertEqual(r_admin.status_code, status.HTTP_200_OK)
        admin_item = next(b for b in r_admin.data["data"]["bookings"] if b["id"] == booking.id)
        self.assertEqual(admin_item["lifecycle_status"], "EARLY_FINISHED")
        self.assertEqual(admin_item["completion_time_source"], "RECORDED")

    def test_historical_early_finish_audit_fallback_and_analytics_distribution(self):
        now = timezone.now()
        # Historical early finish without scheduled_end_before_early_finish, backed by audit log
        hist_early = self._make_booking(
            start=now - timedelta(hours=3),
            end=now - timedelta(hours=2, minutes=30),
            actual_start_time=now - timedelta(hours=3),
            actual_finish_time=now - timedelta(hours=2, minutes=30),
            released_early=True,
        )
        BookingAuditLog.objects.create(
            booking=hist_early,
            actor=self.member,
            action=BookingAuditLog.Action.EARLY_FINISHED,
            reason="Finished early",
            previous_end_time=now - timedelta(hours=2),
            updated_end_time=hist_early.end_time,
        )
        # Historical not attended
        self._make_booking(
            start=now - timedelta(hours=5),
            end=now - timedelta(hours=4),
        )

        admin_client = APIClient()
        admin_client.force_authenticate(user=self.admin)
        r_analytics = admin_client.get("/api/admin/analytics/?preset=today")
        self.assertEqual(r_analytics.status_code, status.HTTP_200_OK)
        data = r_analytics.data["data"]
        dist = {row["status"]: row["count"] for row in data["lifecycle_distribution"]}
        self.assertEqual(dist["EARLY_FINISHED"], 1)
        self.assertEqual(dist["NOT_ATTENDED"], 1)
        self.assertEqual(data["summary"]["early_finish_count"], 1)
        self.assertEqual(data["summary"]["released_minutes"], 30)

        # Exports include lifecycle distribution / no errors
        for fmt in ("csv", "xlsx", "pdf"):
            r_exp = admin_client.get(
                f"/api/admin/analytics/export/?preset=today&export_format={fmt}"
            )
            self.assertEqual(r_exp.status_code, status.HTTP_200_OK)
            if fmt == "csv":
                csv_text = r_exp.content.decode("utf-8")
                self.assertIn("Lifecycle Status (Approved Bookings)", csv_text)
                self.assertIn("EARLY_FINISHED", csv_text)
                self.assertIn("NOT_ATTENDED", csv_text)
            elif fmt == "pdf":
                import base64
                import re
                import zlib

                pdf_bytes = r_exp.content
                self.assertTrue(pdf_bytes.startswith(b"%PDF"))
                extracted = []
                for m in re.finditer(rb"stream[\r\n]+(.*?)endstream", pdf_bytes, re.S):
                    chunk = m.group(1).strip(b"\r\n")
                    if chunk.endswith(b"~>"):
                        chunk = base64.a85decode(chunk[:-2], adobe=False)
                    try:
                        chunk = zlib.decompress(chunk)
                    except Exception:
                        pass
                    extracted.append(chunk.decode("latin-1", errors="ignore"))
                pdf_text = "\n".join(extracted)
                self.assertIn("Meeting Lifecycle Distribution", pdf_text)
                self.assertIn("EARLY FINISHED", pdf_text)
                self.assertIn("NOT ATTENDED", pdf_text)

    def test_current_meeting_prioritizes_in_progress_over_older_time_expired(self):
        now = timezone.now()
        # Older started meeting whose scheduled end has already passed (TIME_EXPIRED / FINISHED)
        expired_started = self._make_booking(
            start=now - timedelta(hours=2),
            end=now - timedelta(hours=1),
            actual_start_time=now - timedelta(hours=2),
        )
        # Newer genuinely active IN_PROGRESS meeting
        active_in_progress = self._make_booking(
            start=now - timedelta(minutes=15),
            end=now + timedelta(minutes=45),
            actual_start_time=now - timedelta(minutes=10),
        )

        client = APIClient()
        client.force_authenticate(user=self.member)
        r_cur = client.get("/api/bookings/current-meeting/")
        self.assertEqual(r_cur.status_code, status.HTTP_200_OK)
        active = r_cur.data["data"]["active_meeting"]
        self.assertIsNotNone(active)
        self.assertEqual(active["id"], active_in_progress.id)
        self.assertEqual(active["lifecycle_status"], "IN_PROGRESS")

        # Finish the active meeting early; older TIME_EXPIRED meeting becomes fallback
        # so legitimate finish/release remains accessible.
        r_fin = client.post(f"/api/bookings/{active_in_progress.id}/finish/")
        self.assertEqual(r_fin.status_code, status.HTTP_200_OK)
        r_cur2 = client.get("/api/bookings/current-meeting/")
        self.assertEqual(r_cur2.status_code, status.HTTP_200_OK)
        fallback = r_cur2.data["data"]["active_meeting"]
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback["id"], expired_started.id)
        self.assertEqual(fallback["lifecycle_status"], "FINISHED")

    def test_extension_then_early_finish_and_historical_null_timestamps(self):
        from bookings.lifecycle_services import compute_booking_lifecycle_summary

        now = timezone.now()
        # Approved extension pushes end_time out, then early finish saves time against extended end
        b = self._make_booking(
            start=now - timedelta(minutes=30),
            end=now + timedelta(minutes=30),
            actual_start_time=now - timedelta(minutes=25),
        )
        client = APIClient()
        client.force_authenticate(user=self.member)
        r_ext = client.post(
            f"/api/bookings/{b.id}/extensions/",
            {"requested_minutes": 15, "note": "Free slot extension"},
            format="json",
        )
        self.assertEqual(r_ext.status_code, status.HTTP_201_CREATED)
        b.refresh_from_db()
        extended_end = b.end_time

        r_fin = client.post(f"/api/bookings/{b.id}/finish/")
        self.assertEqual(r_fin.status_code, status.HTTP_200_OK)
        b.refresh_from_db()
        self.assertEqual(b.scheduled_end_before_early_finish, extended_end)
        summary = compute_booking_lifecycle_summary(b, now=now + timedelta(hours=3))
        self.assertEqual(summary["lifecycle_status"], "EARLY_FINISHED")
        self.assertGreaterEqual(summary["time_saved_minutes"], 44)

        # Historical early finish without recorded actual timestamps does not fabricate them
        hist = self._make_booking(
            start=now - timedelta(days=2, hours=2),
            end=now - timedelta(days=2, hours=1, minutes=30),
            released_early=True,
        )
        hist_summary = compute_booking_lifecycle_summary(hist, now=now)
        self.assertEqual(hist_summary["lifecycle_status"], "EARLY_FINISHED")
        self.assertIsNone(hist_summary["actual_duration_minutes"])
        self.assertIsNone(hist_summary["effective_completion_time"])


class SmartEarlyStartTests(APITestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Early Alpha")
        self.team_b = Team.objects.create(name="Early Beta")
        self.admin = User.objects.create_user(
            username="early_admin",
            email="early_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
        )
        self.member_a = User.objects.create_user(
            username="early_member_a",
            email="early_member_a@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
        )
        self.member_b = User.objects.create_user(
            username="early_member_b",
            email="early_member_b@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
        )

    def _make(self, *, team=None, requester=None, start, end, st=Booking.Status.APPROVED, **kw):
        t = team or self.team_a
        r = requester or self.member_a
        return Booking.objects.create(
            team=t,
            requester=r,
            purpose="Early Start Test Meeting",
            start_time=start,
            end_time=end,
            original_start_time=start,
            original_end_time=end,
            status=st,
            **kw,
        )

    def test_unrestricted_early_start_5m_30m_hours_and_multi_day(self):
        from bookings.lifecycle_services import compute_booking_lifecycle_summary, start_meeting

        now = timezone.now()
        for delta in (
            timedelta(minutes=5),
            timedelta(minutes=30),
            timedelta(hours=4),
            timedelta(days=1, hours=3),
        ):
            Booking.objects.all().delete()
            sched_start = now + delta
            sched_end = sched_start + timedelta(hours=1)
            b = self._make(start=sched_start, end=sched_end)

            client = APIClient()
            client.force_authenticate(user=self.member_a)
            r_cur = client.get("/api/bookings/current-meeting/")
            self.assertEqual(r_cur.status_code, status.HTTP_200_OK)
            up = r_cur.data["data"]["upcoming_meeting"]
            self.assertTrue(up["can_start"])
            self.assertTrue(up["is_early_start"])

            started = start_meeting(booking_id=b.id, actor=self.member_a, now=now)
            self.assertEqual(started.actual_start_time, now)
            self.assertEqual(started.start_time, now)
            self.assertEqual(started.end_time, sched_end)
            self.assertEqual(started.original_start_time, sched_start)
            self.assertEqual(started.original_end_time, sched_end)
            self.assertEqual(started.scheduled_start_before_early_start, sched_start)

            summary = compute_booking_lifecycle_summary(started, now=now + timedelta(minutes=1))
            self.assertEqual(summary["lifecycle_status"], "IN_PROGRESS")
            self.assertEqual(
                summary["started_early_minutes"],
                int(delta.total_seconds() // 60),
            )
            self.assertTrue(
                BookingAuditLog.objects.filter(
                    booking=started, action=BookingAuditLog.Action.EARLY_STARTED
                ).exists()
            )

    def test_conflict_blocking_pending_allowed_and_release_unblocks(self):
        from bookings.lifecycle_services import evaluate_start_eligibility, start_meeting

        now = timezone.now()
        target = self._make(
            start=now + timedelta(hours=3),
            end=now + timedelta(hours=4),
        )
        # Pending request in between must NOT block early start
        self._make(
            team=self.team_b,
            requester=self.member_b,
            start=now + timedelta(minutes=30),
            end=now + timedelta(hours=1),
            st=Booking.Status.PENDING,
        )
        elig = evaluate_start_eligibility(target, actor=self.member_a, now=now)
        self.assertTrue(elig["can_start"])

        # Intervening confirmed reservation blocks early start even though room is currently empty
        intervening = self._make(
            team=self.team_b,
            requester=self.member_b,
            start=now + timedelta(minutes=40),
            end=now + timedelta(minutes=50),
        )
        elig2 = evaluate_start_eligibility(target, actor=self.member_a, now=now)
        self.assertFalse(elig2["can_start"])
        self.assertIn("conflicting reservation", elig2["start_blocked_reason"].lower())
        with self.assertRaises(Exception):
            start_meeting(booking_id=target.id, actor=self.member_a, now=now)

        # Cancel intervening and add an active meeting currently occupying the room
        intervening.status = Booking.Status.CANCELLED
        intervening.save(update_fields=["status"])
        occupying = self._make(
            team=self.team_b,
            requester=self.member_b,
            start=now - timedelta(minutes=20),
            end=now + timedelta(minutes=40),
            actual_start_time=now - timedelta(minutes=15),
        )
        elig3 = evaluate_start_eligibility(target, actor=self.member_a, now=now)
        self.assertFalse(elig3["can_start"])

        # Finish occupying meeting early -> releases room -> target can now start early
        b_client = APIClient()
        b_client.force_authenticate(user=self.member_b)
        self.assertEqual(
            b_client.post(f"/api/bookings/{occupying.id}/finish/").status_code,
            status.HTTP_200_OK,
        )
        a_client = APIClient()
        a_client.force_authenticate(user=self.member_a)
        r_start = a_client.post(f"/api/bookings/{target.id}/start/")
        self.assertEqual(r_start.status_code, status.HTTP_200_OK)
        self.assertEqual(r_start.data["data"]["booking"]["lifecycle_status"], "IN_PROGRESS")

    def test_permissions_invalid_statuses_duplicates_and_early_finish_after_early_start(self):
        from bookings.lifecycle_services import compute_booking_lifecycle_summary, start_meeting

        now = timezone.now()
        sched_start = now + timedelta(minutes=90)
        sched_end = now + timedelta(minutes=150)
        b = self._make(start=sched_start, end=sched_end)
        pending_b = self._make(
            start=now + timedelta(hours=5),
            end=now + timedelta(hours=6),
            st=Booking.Status.PENDING,
        )

        # Unauthorized other team cannot start
        b_client = APIClient()
        b_client.force_authenticate(user=self.member_b)
        self.assertEqual(
            b_client.post(f"/api/bookings/{b.id}/start/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Invalid status (PENDING) cannot start
        a_client = APIClient()
        a_client.force_authenticate(user=self.member_a)
        self.assertEqual(
            a_client.post(f"/api/bookings/{pending_b.id}/start/").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Start early at `now`
        started = start_meeting(booking_id=b.id, actor=self.member_a, now=now)
        # Duplicate start rejected
        with self.assertRaises(Exception):
            start_meeting(booking_id=b.id, actor=self.member_a, now=now + timedelta(minutes=1))

        # Occupied interval blocks another booking approval in [now, sched_end)
        competing = self._make(
            team=self.team_b,
            requester=self.member_b,
            start=now + timedelta(minutes=20),
            end=now + timedelta(minutes=50),
            st=Booking.Status.PENDING,
        )
        admin_client = APIClient()
        admin_client.force_authenticate(user=self.admin)
        self.assertEqual(
            admin_client.patch(f"/api/admin/bookings/{competing.id}/approve/").status_code,
            status.HTTP_409_CONFLICT,
        )

        # Natural completion after early start
        nat_summary = compute_booking_lifecycle_summary(
            started, now=sched_end + timedelta(minutes=1)
        )
        self.assertEqual(nat_summary["lifecycle_status"], "FINISHED")
        self.assertEqual(nat_summary["actual_duration_minutes"], 150)

        # Early finish after early start releases room and preserves minutes saved
        from bookings.lifecycle_services import finish_meeting

        finish_at = sched_end - timedelta(minutes=20)
        finished = finish_meeting(booking_id=b.id, actor=self.member_a, now=finish_at)
        fin_summary = compute_booking_lifecycle_summary(finished, now=finish_at)
        self.assertEqual(fin_summary["lifecycle_status"], "EARLY_FINISHED")
        self.assertEqual(fin_summary["time_saved_minutes"], 20)
        self.assertEqual(fin_summary["started_early_minutes"], 90)
        self.assertEqual(fin_summary["actual_duration_minutes"], 130)

        # Competing slot after finish_at is now free for approval
        competing2 = self._make(
            team=self.team_b,
            requester=self.member_b,
            start=finish_at + timedelta(minutes=5),
            end=sched_end,
            st=Booking.Status.PENDING,
        )
        self.assertEqual(
            admin_client.patch(f"/api/admin/bookings/{competing2.id}/approve/").status_code,
            status.HTTP_200_OK,
        )

    def test_analytics_and_reminders_compatible_with_early_start(self):
        from bookings.email_services import enqueue_due_reminders
        from bookings.lifecycle_services import start_meeting

        now = timezone.now()
        sched_start = now + timedelta(minutes=20)
        sched_end = now + timedelta(minutes=80)
        b = self._make(start=sched_start, end=sched_end)

        # Start early 20m before scheduled start -> reminder must NOT queue
        start_meeting(booking_id=b.id, actor=self.member_a, now=now)
        self.assertEqual(enqueue_due_reminders(now=now + timedelta(minutes=10)), 0)

        # Reservation-based analytics preserves scheduled duration (60m = 1.0h), not 80m
        admin_client = APIClient()
        admin_client.force_authenticate(user=self.admin)
        r_analytics = admin_client.get("/api/admin/analytics/?preset=today")
        self.assertEqual(r_analytics.status_code, status.HTTP_200_OK)
        self.assertEqual(r_analytics.data["data"]["summary"]["scheduled_reserved_hours"], 1.0)


class SmartEarlyStartConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Conc Early A")
        self.team_b = Team.objects.create(name="Conc Early B")
        self.admin = User.objects.create_user(
            username="conc_early_admin",
            email="conc_early_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
        )
        self.member_a = User.objects.create_user(
            username="conc_early_a",
            email="conc_early_a@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
        )
        self.member_b = User.objects.create_user(
            username="conc_early_b",
            email="conc_early_b@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
        )

    def test_concurrent_early_start_and_approval_race(self):
        now = timezone.now()
        b1 = Booking.objects.create(
            team=self.team_a,
            requester=self.member_a,
            purpose="Conc Early 1",
            start_time=now + timedelta(hours=2),
            end_time=now + timedelta(hours=3),
            original_start_time=now + timedelta(hours=2),
            original_end_time=now + timedelta(hours=3),
            status=Booking.Status.APPROVED,
        )
        pending_gap = Booking.objects.create(
            team=self.team_b,
            requester=self.member_b,
            purpose="Conc Gap Approval",
            start_time=now + timedelta(minutes=30),
            end_time=now + timedelta(minutes=90),
            original_start_time=now + timedelta(minutes=30),
            original_end_time=now + timedelta(minutes=90),
            status=Booking.Status.PENDING,
        )
        barrier = Barrier(2)

        def do_early_start():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.member_a)
                barrier.wait(timeout=5)
                return client.post(f"/api/bookings/{b1.id}/start/").status_code
            finally:
                connections.close_all()

        def do_approve_gap():
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.admin)
                barrier.wait(timeout=5)
                return client.patch(f"/api/admin/bookings/{pending_gap.id}/approve/").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_early_start)
            f2 = pool.submit(do_approve_gap)
            r_start = f1.result()
            r_app = f2.result()

        self.assertEqual(sorted([r_start, r_app]), [200, 409])


class PublicRoomAvailabilityTests(APITestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Public Alpha Team")
        self.team_b = Team.objects.create(name="Public Beta Team")
        self.admin = User.objects.create_user(
            username="pub_avail_admin",
            email="pub_avail_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
        )
        self.member_a = User.objects.create_user(
            username="pub_avail_member",
            email="pub_avail_member@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
        )
        self.anon = APIClient()

    def _make(self, *, start, end, st=Booking.Status.APPROVED, purpose="Secret Board Topic", **kw):
        return Booking.objects.create(
            team=self.team_a,
            requester=self.member_a,
            purpose=purpose,
            notes="Confidential internal note",
            decision_note="Confidential decision",
            start_time=start,
            end_time=end,
            original_start_time=start,
            original_end_time=end,
            status=st,
            **kw,
        )

    def test_anonymous_access_readonly_and_privacy_sanitization(self):
        now = timezone.now()
        from datetime import timezone as dt_timezone

        from bookings.expiration_services import DHAKA_TZ

        local_now = now.astimezone(DHAKA_TZ)
        day_start = local_now.replace(hour=9, minute=0, second=0, microsecond=0)
        self._make(
            start=day_start,
            end=day_start + timedelta(hours=1),
            actual_start_time=day_start,
            purpose="Confidential M&A Discussion",
        )
        self._make(
            start=day_start + timedelta(hours=2),
            end=day_start + timedelta(hours=3),
            purpose="Private Budget Sync",
        )

        # POST/PUT/PATCH/DELETE must be rejected (read-only)
        self.assertEqual(
            self.anon.post("/api/public/room-availability/", {}).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertEqual(
            self.anon.patch("/api/public/room-availability/", {}).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

        # Protected endpoints remain protected anonymously
        self.assertEqual(
            self.anon.get("/api/bookings/current-meeting/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.anon.get("/api/admin/bookings/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        fake_now = (day_start + timedelta(minutes=20)).astimezone(dt_timezone.utc)
        with patch("django.utils.timezone.now", return_value=fake_now):
            res = self.anon.get("/api/public/room-availability/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.data["data"]
        serialized_dump = str(res.data)
        for key in (
            "id",
            "booking_id",
            "purpose",
            "notes",
            "decision_note",
            "team_id",
            "team_name",
            "requester",
            "requester_id",
            "requester_username",
        ):
            self.assertNotIn(key, data["current_meeting"])
            self.assertNotIn(key, data["next_meeting"])
        for forbidden in (
            "Confidential",
            "Private Budget",
            "Public Alpha Team",
            "pub_avail_member",
            "pub_avail_member@example.com",
            "team_id",
            "requester",
        ):
            self.assertNotIn(forbidden, serialized_dump)

        self.assertEqual(data["room_status"], "IN_PROGRESS")
        self.assertIsNotNone(data["current_meeting"])
        self.assertIsNotNone(data["next_meeting"])
        self.assertTrue(data["has_meetings_today"])
        self.assertEqual(data["timezone"], "Asia/Dhaka")

    def test_empty_reserved_finished_not_attended_pending_and_rejected_states(self):
        from datetime import datetime, time
        from datetime import timezone as dt_timezone

        from bookings.expiration_services import DHAKA_TZ
        from bookings.lifecycle_services import get_public_room_availability

        base_day = datetime(2030, 5, 15, 10, 0, tzinfo=DHAKA_TZ).astimezone(dt_timezone.utc)

        # 1. Empty day
        empty_data = get_public_room_availability(now=base_day)
        self.assertEqual(empty_data["room_status"], "AVAILABLE")
        self.assertIsNone(empty_data["current_meeting"])
        self.assertIsNone(empty_data["next_meeting"])
        self.assertFalse(empty_data["has_meetings_today"])
        self.assertEqual(len(empty_data["available_slots"]), 1)
        self.assertEqual(empty_data["available_slots"][0]["duration_minutes"], 14 * 60)

        # 2. Pending & Rejected must NOT occupy or appear as meetings today
        self._make(
            start=base_day - timedelta(minutes=15),
            end=base_day + timedelta(minutes=45),
            st=Booking.Status.PENDING,
        )
        self._make(
            start=base_day + timedelta(hours=1),
            end=base_day + timedelta(hours=2),
            st=Booking.Status.REJECTED,
        )
        non_approved = get_public_room_availability(now=base_day)
        self.assertEqual(non_approved["room_status"], "AVAILABLE")
        self.assertFalse(non_approved["has_meetings_today"])
        self.assertEqual(non_approved["available_slots"][0]["duration_minutes"], 14 * 60)

        # 3. Reserved but not started must report RESERVED (not IN_PROGRESS, no remaining_seconds)
        reserved = self._make(
            start=base_day - timedelta(minutes=10),
            end=base_day + timedelta(minutes=50),
        )
        res_state = get_public_room_availability(now=base_day)
        self.assertEqual(res_state["room_status"], "RESERVED")
        self.assertEqual(res_state["current_meeting"]["lifecycle_status"], "RESERVED")
        self.assertIsNone(res_state["current_meeting"]["remaining_seconds"])
        # Reserved slot [10:00..10:50] must NOT appear as available!
        self.assertEqual(len(res_state["available_slots"]), 1)
        self.assertEqual(
            res_state["available_slots"][0]["start_time"],
            (base_day + timedelta(minutes=50)).isoformat(),
        )

        # 4. After scheduled end passes without start (NOT_ATTENDED) -> room available
        after_end = base_day + timedelta(hours=1)
        done_state = get_public_room_availability(now=after_end)
        self.assertEqual(done_state["room_status"], "AVAILABLE")
        self.assertIsNone(done_state["current_meeting"])
        self.assertIsNone(done_state["next_meeting"])
        self.assertTrue(done_state["has_meetings_today"])

        # 5. Cancellation removes reservation immediately
        reserved.status = Booking.Status.CANCELLED
        reserved.save(update_fields=["status"])
        cancelled_state = get_public_room_availability(now=base_day)
        self.assertEqual(cancelled_state["room_status"], "AVAILABLE")
        self.assertFalse(cancelled_state["has_meetings_today"])

        # 6. Midnight-spanning booking clips cleanly to Asia/Dhaka boundaries
        dhaka_day_end = datetime.combine(
            datetime(2030, 5, 16, tzinfo=DHAKA_TZ).date(), time.min, tzinfo=DHAKA_TZ
        ).astimezone(dt_timezone.utc)
        self._make(
            start=dhaka_day_end - timedelta(minutes=30),
            end=dhaka_day_end + timedelta(minutes=45),
        )
        late_check = get_public_room_availability(now=dhaka_day_end - timedelta(minutes=40))
        self.assertEqual(len(late_check["available_slots"]), 1)
        self.assertEqual(late_check["available_slots"][0]["duration_minutes"], 10)
        no_slots_left = get_public_room_availability(now=dhaka_day_end - timedelta(minutes=20))
        self.assertEqual(no_slots_left["room_status"], "RESERVED")
        self.assertEqual(no_slots_left["available_slots"], [])

    def test_early_start_extension_reschedule_and_early_finish_reflect_in_availability(self):
        from datetime import datetime
        from datetime import timezone as dt_timezone

        from bookings.expiration_services import DHAKA_TZ
        from bookings.lifecycle_services import (
            finish_meeting,
            get_public_room_availability,
            request_meeting_extension,
            start_meeting,
        )

        t0 = datetime(2030, 6, 1, 10, 0, tzinfo=DHAKA_TZ).astimezone(dt_timezone.utc)
        sched_start = t0 + timedelta(hours=1)
        sched_end = t0 + timedelta(hours=2)
        b = self._make(start=sched_start, end=sched_end)

        # Upcoming before early start
        s0 = get_public_room_availability(now=t0)
        self.assertEqual(s0["room_status"], "AVAILABLE")
        self.assertEqual(s0["next_meeting"]["start_time"], sched_start.isoformat())

        # Smart Early Start -> immediately IN_PROGRESS with full occupied end_time
        start_meeting(booking_id=b.id, actor=self.member_a, now=t0)
        s1 = get_public_room_availability(now=t0)
        self.assertEqual(s1["room_status"], "IN_PROGRESS")
        self.assertEqual(s1["current_meeting"]["remaining_seconds"], 2 * 3600)
        self.assertGreater(s1["current_meeting"]["started_early_minutes"], 55)

        # Free-slot extension auto-approves -> remaining_seconds increases
        request_meeting_extension(
            booking_id=b.id,
            actor=self.member_a,
            requested_minutes=15,
            note="More time needed",
            now=t0 + timedelta(minutes=30),
        )
        s2 = get_public_room_availability(now=t0 + timedelta(minutes=30))
        self.assertEqual(s2["current_meeting"]["remaining_seconds"], (90 + 15) * 60)

        # Early Finish -> room immediately becomes AVAILABLE and remaining slot opens
        fin_at = t0 + timedelta(minutes=45)
        finish_meeting(booking_id=b.id, actor=self.member_a, now=fin_at)
        s3 = get_public_room_availability(now=fin_at)
        self.assertEqual(s3["room_status"], "AVAILABLE")
        self.assertIsNone(s3["current_meeting"])
        self.assertEqual(s3["available_slots"][0]["start_time"], fin_at.isoformat())

        # Rescheduled meeting & AWAITING_RESCHEDULE updates availability cleanly
        b2 = self._make(start=t0 + timedelta(hours=3), end=t0 + timedelta(hours=4))
        s4 = get_public_room_availability(now=fin_at)
        self.assertEqual(s4["next_meeting"]["start_time"], (t0 + timedelta(hours=3)).isoformat())

        b2.start_time = t0 + timedelta(hours=5)
        b2.end_time = t0 + timedelta(hours=6)
        b2.save(update_fields=["start_time", "end_time"])
        s5 = get_public_room_availability(now=fin_at)
        self.assertEqual(s5["next_meeting"]["start_time"], (t0 + timedelta(hours=5)).isoformat())

        # Postponed (AWAITING_RESCHEDULE) frees slot & disappears from next_meeting
        b2.status = Booking.Status.AWAITING_RESCHEDULE
        b2.save(update_fields=["status"])
        s6 = get_public_room_availability(now=fin_at)
        self.assertIsNone(s6["next_meeting"])


class GlobalRoomStatusCurrentMeetingTests(TestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Staging Test Team")
        self.team_b = Team.objects.create(name="Staging Priority Team")
        self.member_a = User.objects.create_user(
            username="global_mem_a",
            email="global_mem_a@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=True,
        )
        self.member_b = User.objects.create_user(
            username="global_mem_b",
            email="global_mem_b@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
            is_active=True,
        )
        self.admin = User.objects.create_user(
            username="global_admin",
            email="global_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.no_team_user = User.objects.create_user(
            username="global_noteam",
            email="global_noteam@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=None,
            is_active=True,
        )
        self.client = APIClient()

    def _today_dhaka_midday(self):
        dhaka = dt_timezone(timedelta(hours=6))
        today = timezone.now().astimezone(dhaka).date()
        return datetime.combine(today, time(12, 0), tzinfo=dhaka).astimezone(dt_timezone.utc)

    def _make_booking(
        self,
        *,
        team,
        requester,
        start,
        end,
        status_val=Booking.Status.APPROVED,
        purpose="Confidential Project Sync",
        notes="Secret executive notes",
    ):
        return Booking.objects.create(
            team=team,
            requester=requester,
            purpose=purpose,
            notes=notes,
            decision_note="Internal admin note",
            start_time=start,
            end_time=end,
            original_start_time=start,
            original_end_time=end,
            status=status_val,
        )

    def test_anonymous_cannot_access_current_meeting(self):
        res = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_empty_room_and_non_occupying_statuses_return_available(self):
        t0 = self._today_dhaka_midday()
        for idx, st in enumerate(
            [
                Booking.Status.PENDING,
                Booking.Status.REJECTED,
                Booking.Status.CANCELLED,
                Booking.Status.EXPIRED,
                Booking.Status.AWAITING_RESCHEDULE,
            ]
        ):
            self._make_booking(
                team=self.team_a,
                requester=self.member_a,
                start=t0 - timedelta(minutes=10),
                end=t0 + timedelta(minutes=50),
                status_val=st,
                purpose=f"Ignored {idx}",
            )

        # Naturally expired approved booking must not occupy room
        self._make_booking(
            team=self.team_a,
            requester=self.member_a,
            start=t0 - timedelta(hours=2),
            end=t0 - timedelta(hours=1),
            status_val=Booking.Status.APPROVED,
            purpose="Elapsed Meeting",
        )

        self.client.force_authenticate(user=self.member_b)
        with patch("bookings.lifecycle_views.timezone.now", return_value=t0):
            res = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        rs = res.data["data"]["room_status"]
        self.assertEqual(rs["status"], "AVAILABLE")
        self.assertFalse(rs["is_occupied"])
        self.assertIsNone(rs["team_name"])
        self.assertFalse(rs["is_own_team"])
        self.assertIsNone(rs["remaining_seconds"])

        # User with no team also receives room_status safely
        self.client.force_authenticate(user=self.no_team_user)
        with patch("bookings.lifecycle_views.timezone.now", return_value=t0):
            res_nt = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res_nt.status_code, status.HTTP_200_OK)
        self.assertEqual(res_nt.data["data"]["room_status"]["status"], "AVAILABLE")

    def test_cross_team_active_reserved_extension_finish_privacy_and_own_upcoming(self):
        t0 = self._today_dhaka_midday()
        b_a = self._make_booking(
            team=self.team_a,
            requester=self.member_a,
            start=t0 - timedelta(minutes=10),
            end=t0 + timedelta(minutes=50),
            purpose="Top Secret Board Strategy",
            notes="Confidential budget numbers",
        )
        b_b_upcoming = self._make_booking(
            team=self.team_b,
            requester=self.member_b,
            start=t0 + timedelta(hours=2),
            end=t0 + timedelta(hours=3),
            purpose="Priority Team Sync",
        )

        # 1. Reserved but unstarted -> Team B sees RESERVED + own upcoming preserved
        self.client.force_authenticate(user=self.member_b)
        with patch("bookings.lifecycle_views.timezone.now", return_value=t0):
            res_reserved = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res_reserved.status_code, status.HTTP_200_OK)
        data_res = res_reserved.data["data"]
        self.assertIsNone(data_res["active_meeting"])
        self.assertEqual(data_res["upcoming_meeting"]["id"], b_b_upcoming.id)
        rs = data_res["room_status"]
        self.assertEqual(rs["status"], "RESERVED")
        self.assertTrue(rs["is_occupied"])
        self.assertEqual(rs["team_name"], "Staging Test Team")
        self.assertFalse(rs["is_own_team"])
        self.assertIsNone(rs["remaining_seconds"])

        # 2. Team A starts meeting -> Team B sees IN_PROGRESS, Team A sees active_meeting
        start_meeting(booking_id=b_a.id, actor=self.member_a, now=t0)
        with patch("bookings.lifecycle_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            res_b = self.client.get("/api/bookings/current-meeting/")
        rs_b = res_b.data["data"]["room_status"]
        self.assertEqual(rs_b["status"], "IN_PROGRESS")
        self.assertEqual(rs_b["team_name"], "Staging Test Team")
        self.assertFalse(rs_b["is_own_team"])
        self.assertEqual(rs_b["remaining_seconds"], 45 * 60)
        self.assertIsNone(res_b.data["data"]["active_meeting"])
        self.assertEqual(res_b.data["data"]["upcoming_meeting"]["id"], b_b_upcoming.id)

        # Cross-team confidential fields strictly absent
        self.assertEqual(
            set(rs_b.keys()),
            {
                "status",
                "is_occupied",
                "team_name",
                "is_own_team",
                "start_time",
                "end_time",
                "lifecycle_status",
                "remaining_seconds",
            },
        )
        serialized_rs = str(rs_b)
        self.assertNotIn("Top Secret Board Strategy", serialized_rs)
        self.assertNotIn("Confidential budget numbers", serialized_rs)
        self.assertNotIn("global_mem_a", serialized_rs)
        self.assertNotIn("booking_id", rs_b)
        self.assertNotIn("id", rs_b)

        # Unauthorized cross-team lifecycle mutations remain forbidden
        self.assertEqual(
            self.client.post(f"/api/bookings/{b_a.id}/start/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.post(f"/api/bookings/{b_a.id}/finish/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.post(
                f"/api/bookings/{b_a.id}/extensions/",
                {"requested_minutes": 10},
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Cross-team member cannot finish or extend another team's meeting
        other_team = Team.objects.create(name="Other Unrelated Team")
        other_member = User.objects.create_user(
            username="global_other_team",
            email="global_other_team@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=other_team,
            is_active=True,
        )
        self.client.force_authenticate(user=other_member)
        for path, body in (
            (f"/api/bookings/{b_a.id}/finish/", None),
            (f"/api/bookings/{b_a.id}/extensions/", {"requested_minutes": 10}),
        ):
            self.assertEqual(
                self.client.post(path, body, format="json").status_code,
                status.HTTP_403_FORBIDDEN,
            )
        self.client.force_authenticate(user=self.member_b)

        # Public availability still omits team names
        pub = self.client.get("/api/public/room-availability/")
        self.assertEqual(pub.status_code, status.HTTP_200_OK)
        self.assertNotIn("Staging Test Team", str(pub.data))

        # 3. Team A sees own active_meeting and is_own_team=True
        self.client.force_authenticate(user=self.member_a)
        with patch("bookings.lifecycle_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            res_a = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res_a.data["data"]["active_meeting"]["id"], b_a.id)
        self.assertTrue(res_a.data["data"]["room_status"]["is_own_team"])

        # 4. Extension updates effective end time & remaining_seconds
        request_meeting_extension(
            booking_id=b_a.id,
            actor=self.member_a,
            requested_minutes=15,
            note="Need extra 15m",
            now=t0 + timedelta(minutes=10),
        )
        self.client.force_authenticate(user=self.member_b)
        with patch(
            "bookings.lifecycle_views.timezone.now",
            return_value=t0 + timedelta(minutes=10),
        ):
            res_ext = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res_ext.data["data"]["room_status"]["remaining_seconds"], 55 * 60)

        # 5. Early finish immediately releases room -> AVAILABLE
        finish_meeting(booking_id=b_a.id, actor=self.member_a, now=t0 + timedelta(minutes=15))
        with patch(
            "bookings.lifecycle_views.timezone.now",
            return_value=t0 + timedelta(minutes=15),
        ):
            res_fin = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res_fin.data["data"]["room_status"]["status"], "AVAILABLE")
        self.assertFalse(res_fin.data["data"]["room_status"]["is_occupied"])

    def test_early_start_updates_global_room_status_and_dhaka_day_boundary(self):
        t0 = self._today_dhaka_midday()
        b_future = self._make_booking(
            team=self.team_a,
            requester=self.member_a,
            start=t0 + timedelta(hours=1),
            end=t0 + timedelta(hours=2),
        )
        start_meeting(booking_id=b_future.id, actor=self.member_a, now=t0)
        self.client.force_authenticate(user=self.member_b)
        with patch("bookings.lifecycle_views.timezone.now", return_value=t0 + timedelta(minutes=1)):
            res = self.client.get("/api/bookings/current-meeting/")
        rs = res.data["data"]["room_status"]
        self.assertEqual(rs["status"], "IN_PROGRESS")
        self.assertEqual(rs["team_name"], "Staging Test Team")
        self.assertGreater(rs["remaining_seconds"], 100 * 60)

        # Asia/Dhaka midnight boundary (17:59 UTC == 23:59 Asia/Dhaka)
        dhaka = dt_timezone(timedelta(hours=6))
        today = timezone.now().astimezone(dhaka).date()
        late_start = datetime.combine(today, time(23, 30), tzinfo=dhaka).astimezone(
            dt_timezone.utc
        )
        late_end = late_start + timedelta(hours=1)
        b_late = self._make_booking(
            team=self.team_b,
            requester=self.member_b,
            start=late_start,
            end=late_end,
        )
        finish_meeting(booking_id=b_future.id, actor=self.member_a, now=late_start)
        with patch(
            "bookings.lifecycle_views.timezone.now",
            return_value=late_start + timedelta(minutes=10),
        ):
            res_late = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(res_late.data["data"]["room_status"]["status"], "RESERVED")
        self.assertEqual(res_late.data["data"]["room_status"]["team_name"], "Staging Priority Team")
        self.assertEqual(
            res_late.data["data"]["room_status"]["start_time"],
            b_late.start_time.isoformat(),
        )


