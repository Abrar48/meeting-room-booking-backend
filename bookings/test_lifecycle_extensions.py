from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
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
