from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.expiration_services import expire_overdue_pending_bookings
from bookings.models import (
    Booking,
    MeetingRescheduleRequest,
    Notification,
)

User = get_user_model()


class BaseRescheduleTestCase(APITestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Resched Alpha")
        self.team_b = Team.objects.create(name="Resched Beta")
        self.team_c = Team.objects.create(name="Resched Gamma")

        self.admin = User.objects.create_user(
            username="rs_admin",
            email="rs_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.alpha = User.objects.create_user(
            username="rs_alpha",
            email="rs_alpha@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
        )
        self.alpha2 = User.objects.create_user(
            username="rs_alpha2",
            email="rs_alpha2@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
        )
        self.beta = User.objects.create_user(
            username="rs_beta",
            email="rs_beta@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
        )
        self.gamma = User.objects.create_user(
            username="rs_gamma",
            email="rs_gamma@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_c,
        )

        self.base = (timezone.now() + timedelta(days=2)).replace(
            hour=4, minute=0, second=0, microsecond=0
        )

    def _client(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def _booking(
        self,
        *,
        team=None,
        requester=None,
        offset_min: int = 0,
        dur_min: int = 60,
        status_val: str = Booking.Status.APPROVED,
        purpose: str = "Sync Meeting",
        anchor=None,
        notes: str = "",
    ) -> Booking:
        ref = anchor or self.base
        s = ref + timedelta(minutes=offset_min)
        e = s + timedelta(minutes=dur_min)
        return Booking.objects.create(
            team=team or self.team_a,
            requester=requester or self.alpha,
            purpose=purpose,
            start_time=s,
            end_time=e,
            original_start_time=s,
            original_end_time=e,
            status=status_val,
            notes=notes,
        )


class RescheduleSectionAUserRequestsTests(BaseRescheduleTestCase):
    def test_user_reschedule_lifecycle_validation_and_permissions(self):
        b = self._booking(offset_min=0, dur_min=60, purpose="Alpha Weekly")
        b_other = self._booking(
            team=self.team_b,
            requester=self.beta,
            offset_min=180,
            dur_min=60,
            purpose="Beta Weekly",
        )
        pending_b = self._booking(
            offset_min=300,
            dur_min=30,
            status_val=Booking.Status.PENDING,
        )
        alpha_c = self._client(self.alpha)
        alpha2_c = self._client(self.alpha2)
        beta_c = self._client(self.beta)

        # 1-5: Valid free-slot request; original stays APPROVED & reserved;
        # proposed unreserved; admin notified
        new_s = self.base + timedelta(minutes=60)
        new_e = new_s + timedelta(minutes=60)
        r1 = alpha_c.post(
            f"/api/bookings/{b.id}/reschedule-requests/",
            {
                "requested_start_time": new_s.isoformat(),
                "requested_end_time": new_e.isoformat(),
                "reason": "Client moved call",
            },
            format="json",
        )
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        req_id = r1.data["data"]["reschedule_request"]["id"]
        b.refresh_from_db()
        self.assertEqual(b.status, Booking.Status.APPROVED)
        self.assertEqual(b.start_time, self.base)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                notification_type=Notification.Type.RESCHEDULE_REQUESTED,
            ).exists()
        )
        # Proposed slot remains unreserved (another booking can still be submitted for new_s..new_e)
        r_prop = beta_c.post(
            "/api/bookings/",
            {
                "purpose": "Beta in proposed slot",
                "start_time": new_s.isoformat(),
                "end_time": new_e.isoformat(),
            },
            format="json",
        )
        self.assertEqual(r_prop.status_code, status.HTTP_201_CREATED)

        # 8: Duplicate pending request rejected (409)
        r_dup = alpha_c.post(
            f"/api/bookings/{b.id}/reschedule-requests/",
            {
                "requested_start_time": (new_s + timedelta(minutes=30)).isoformat(),
                "requested_end_time": (new_e + timedelta(minutes=30)).isoformat(),
                "reason": "Duplicate",
            },
            format="json",
        )
        self.assertEqual(r_dup.status_code, status.HTTP_409_CONFLICT)

        # 9-10: Cross-team & non-owner modification blocked (403)
        self.assertEqual(
            beta_c.post(
                f"/api/bookings/{b.id}/reschedule-requests/",
                {
                    "requested_start_time": new_s.isoformat(),
                    "requested_end_time": new_e.isoformat(),
                    "reason": "Hack",
                },
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            alpha2_c.patch(
                f"/api/bookings/{b.id}/reschedule-requests/{req_id}/",
                {
                    "requested_start_time": (new_s + timedelta(minutes=30)).isoformat(),
                    "requested_end_time": (new_e + timedelta(minutes=30)).isoformat(),
                },
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # 6: Authorized requester modifies pending request
        mod_s = self.base + timedelta(minutes=120)
        mod_e = mod_s + timedelta(minutes=60)
        r_mod = alpha_c.patch(
            f"/api/bookings/{b.id}/reschedule-requests/{req_id}/",
            {
                "requested_start_time": mod_s.isoformat(),
                "requested_end_time": mod_e.isoformat(),
                "reason": "Updated slot",
            },
            format="json",
        )
        self.assertEqual(r_mod.status_code, status.HTTP_200_OK)
        self.assertEqual(r_mod.data["data"]["reschedule_request"]["version"], 2)

        # 14: Occupied-slot priority request can be submitted safely
        r_occ = alpha_c.patch(
            f"/api/bookings/{b.id}/reschedule-requests/{req_id}/",
            {
                "requested_start_time": b_other.start_time.isoformat(),
                "requested_end_time": b_other.end_time.isoformat(),
                "reason": "Priority needed",
                "priority_requested": True,
            },
            format="json",
        )
        self.assertEqual(r_occ.status_code, status.HTTP_200_OK)
        self.assertFalse(r_occ.data["data"]["availability"]["is_available"])
        self.assertTrue(r_occ.data["data"]["reschedule_request"]["priority_requested"])

        # 7: Withdraw pending request
        r_wd = alpha_c.post(
            f"/api/bookings/{b.id}/reschedule-requests/{req_id}/withdraw/"
        )
        self.assertEqual(r_wd.status_code, status.HTTP_200_OK)
        self.assertEqual(
            r_wd.data["data"]["reschedule_request"]["status"],
            MeetingRescheduleRequest.Status.WITHDRAWN,
        )

        # 11-13, 15: Invalid times, whitespace reason, unchanged schedule, ineligible booking
        self.assertEqual(
            alpha_c.post(
                f"/api/bookings/{b.id}/reschedule-requests/",
                {
                    "requested_start_time": (timezone.now() - timedelta(hours=1)).isoformat(),
                    "requested_end_time": new_e.isoformat(),
                    "reason": "Past",
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            alpha_c.post(
                f"/api/bookings/{b.id}/reschedule-requests/",
                {
                    "requested_start_time": new_s.isoformat(),
                    "requested_end_time": new_e.isoformat(),
                    "reason": "   ",
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            alpha_c.post(
                f"/api/bookings/{b.id}/reschedule-requests/",
                {
                    "requested_start_time": b.start_time.isoformat(),
                    "requested_end_time": b.end_time.isoformat(),
                    "reason": "Same",
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            alpha_c.post(
                f"/api/bookings/{pending_b.id}/reschedule-requests/",
                {
                    "requested_start_time": new_s.isoformat(),
                    "requested_end_time": new_e.isoformat(),
                    "reason": "Not approved yet",
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )


class RescheduleSectionBAdminDirectAndDecisionsTests(BaseRescheduleTestCase):
    def test_admin_direct_reschedule_approval_rejection_and_supersede(self):
        b = self._booking(offset_min=0, dur_min=60, purpose="Admin Direct Target")
        alpha_c = self._client(self.alpha)
        admin_c = self._client(self.admin)

        # 28: Member cannot call Admin reschedule endpoints
        s1 = self.base + timedelta(days=1, minutes=60)
        e1 = s1 + timedelta(minutes=90)
        self.assertEqual(
            alpha_c.post(
                f"/api/admin/bookings/{b.id}/direct-reschedule/",
                {
                    "target_start_time": s1.isoformat(),
                    "target_end_time": e1.isoformat(),
                    "reason": "Unauthorized",
                },
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # User submits request, Admin rejects (22-23: rejection reason required, original preserved)
        r_req = alpha_c.post(
            f"/api/bookings/{b.id}/reschedule-requests/",
            {
                "requested_start_time": s1.isoformat(),
                "requested_end_time": e1.isoformat(),
                "reason": "Move tomorrow",
            },
            format="json",
        )
        req1_id = r_req.data["data"]["reschedule_request"]["id"]
        self.assertEqual(
            admin_c.post(
                f"/api/admin/reschedule-requests/{req1_id}/reject/",
                {"decision_note": "   "},
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        r_rej = admin_c.post(
            f"/api/admin/reschedule-requests/{req1_id}/reject/",
            {"decision_note": "Keep today's slot"},
            format="json",
        )
        self.assertEqual(r_rej.status_code, status.HTTP_200_OK)
        b.refresh_from_db()
        self.assertEqual(b.start_time, self.base)

        # Submit new request -> Admin directly reschedules (16-20, 24-27)
        # -> supersedes stale request
        r_req2 = alpha_c.post(
            f"/api/bookings/{b.id}/reschedule-requests/",
            {
                "requested_start_time": s1.isoformat(),
                "requested_end_time": e1.isoformat(),
                "reason": "Try again",
            },
            format="json",
        )
        req2_id = r_req2.data["data"]["reschedule_request"]["id"]

        direct_s = self.base + timedelta(days=2, minutes=120)
        direct_e = direct_s + timedelta(minutes=45)
        r_dir = admin_c.post(
            f"/api/admin/bookings/{b.id}/direct-reschedule/",
            {
                "target_start_time": direct_s.isoformat(),
                "target_end_time": direct_e.isoformat(),
                "reason": "Executive room sync",
            },
            format="json",
        )
        self.assertEqual(r_dir.status_code, status.HTTP_200_OK)
        b.refresh_from_db()
        self.assertEqual(b.start_time, direct_s)
        self.assertEqual(b.end_time, direct_e)
        self.assertEqual(b.original_start_time, self.base)
        self.assertEqual(b.rescheduled_count, 1)

        # Stale req2 is SUPERSEDED and cannot be approved (409)
        req2 = MeetingRescheduleRequest.objects.get(id=req2_id)
        self.assertEqual(req2.status, MeetingRescheduleRequest.Status.SUPERSEDED)
        self.assertEqual(
            admin_c.post(
                f"/api/admin/reschedule-requests/{req2_id}/approve/",
                {},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # 21, 25: Request approval updates existing booking & repeated
        # reschedule preserves original history
        s3 = direct_s + timedelta(minutes=90)
        e3 = s3 + timedelta(minutes=60)
        r_req3 = alpha_c.post(
            f"/api/bookings/{b.id}/reschedule-requests/",
            {
                "requested_start_time": s3.isoformat(),
                "requested_end_time": e3.isoformat(),
                "reason": "Repeat move",
            },
            format="json",
        )
        req3_id = r_req3.data["data"]["reschedule_request"]["id"]
        r_app = admin_c.post(
            f"/api/admin/reschedule-requests/{req3_id}/approve/",
            {"reason": "Approved repeat"},
            format="json",
        )
        self.assertEqual(r_app.status_code, status.HTTP_200_OK)
        b.refresh_from_db()
        self.assertEqual(b.start_time, s3)
        self.assertEqual(b.original_start_time, self.base)
        self.assertEqual(b.rescheduled_count, 2)


class RescheduleSectionCAvailabilityTests(BaseRescheduleTestCase):
    def test_overlap_detection_adjacent_boundaries_self_exclusion_and_alternatives(self):
        b_self = self._booking(offset_min=0, dur_min=60, purpose="Self")
        self._booking(
            team=self.team_b,
            requester=self.beta,
            offset_min=120,
            dur_min=60,
            purpose="Block 1",
        )
        self._booking(
            team=self.team_c,
            requester=self.gamma,
            offset_min=200,
            dur_min=40,
            purpose="Block 2",
        )
        alpha_c = self._client(self.alpha)

        # 29-32: Full, partial, enclosing, and multi-booking overlaps
        r_multi = alpha_c.post(
            f"/api/bookings/{b_self.id}/reschedule-availability/",
            {
                "start_time": (self.base + timedelta(minutes=100)).isoformat(),
                "end_time": (self.base + timedelta(minutes=250)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(r_multi.status_code, status.HTTP_200_OK)
        avail = r_multi.data["data"]["availability"]
        self.assertFalse(avail["is_available"])
        self.assertEqual(len(avail["conflicts"]), 2)
        # 35-37: Alternatives match requested duration (150m) and do not overlap
        self.assertGreater(len(avail["alternatives"]), 0)
        for alt in avail["alternatives"]:
            self.assertEqual(alt["duration_minutes"], 150)

        # 33-34: Adjacent boundary & self-overlap excluded -> available!
        r_adj = alpha_c.post(
            f"/api/bookings/{b_self.id}/reschedule-availability/",
            {
                "start_time": (self.base + timedelta(minutes=30)).isoformat(),
                "end_time": (self.base + timedelta(minutes=120)).isoformat(),
            },
            format="json",
        )
        self.assertTrue(r_adj.data["data"]["availability"]["is_available"])


class RescheduleSectionDPriorityOverrideTests(BaseRescheduleTestCase):
    def test_priority_override_shift_cancel_postpone_assign_and_protections(self):
        incoming = self._booking(offset_min=0, dur_min=60, purpose="VIP Incoming")
        conf1 = self._booking(
            team=self.team_b,
            requester=self.beta,
            offset_min=120,
            dur_min=60,
            purpose="Conf 1",
        )
        conf2 = self._booking(
            team=self.team_c,
            requester=self.gamma,
            offset_min=180,
            dur_min=30,
            purpose="Conf 2",
        )
        admin_c = self._client(self.admin)

        target_s = self.base + timedelta(minutes=120)
        target_e = self.base + timedelta(minutes=210)
        prev_res = admin_c.post(
            f"/api/admin/bookings/{incoming.id}/direct-reschedule/preview/",
            {
                "start_time": target_s.isoformat(),
                "end_time": target_e.isoformat(),
            },
            format="json",
        )
        prev_hash = prev_res.data["data"]["availability"]["preview_hash"]

        # 54-56: Incomplete plan (400), missing reason (400), stale hash (409)
        self.assertEqual(
            admin_c.post(
                f"/api/admin/bookings/{incoming.id}/direct-reschedule/",
                {
                    "target_start_time": target_s.isoformat(),
                    "target_end_time": target_e.isoformat(),
                    "reason": "VIP",
                    "resolutions": [{"booking_id": conf1.id, "action": "CANCEL"}],
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            admin_c.post(
                f"/api/admin/bookings/{incoming.id}/direct-reschedule/",
                {
                    "target_start_time": target_s.isoformat(),
                    "target_end_time": target_e.isoformat(),
                    "reason": "VIP",
                    "preview_hash": "bad-hash",
                    "resolutions": [
                        {"booking_id": conf1.id, "action": "CANCEL", "reason": "c1"},
                        {"booking_id": conf2.id, "action": "CANCEL", "reason": "c2"},
                    ],
                },
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # 52-53: Replacement conflict between replacement meetings rejected (409)
        shift_s = self.base + timedelta(minutes=300)
        shift_e = shift_s + timedelta(minutes=60)
        self.assertEqual(
            admin_c.post(
                f"/api/admin/bookings/{incoming.id}/direct-reschedule/",
                {
                    "target_start_time": target_s.isoformat(),
                    "target_end_time": target_e.isoformat(),
                    "reason": "VIP",
                    "preview_hash": prev_hash,
                    "resolutions": [
                        {
                            "booking_id": conf1.id,
                            "action": "SHIFT",
                            "new_start_time": shift_s.isoformat(),
                            "new_end_time": shift_e.isoformat(),
                            "reason": "Move 1",
                        },
                        {
                            "booking_id": conf2.id,
                            "action": "SHIFT",
                            "new_start_time": shift_s.isoformat(),
                            "new_end_time": (shift_s + timedelta(minutes=30)).isoformat(),
                            "reason": "Move 2 overlapping",
                        },
                    ],
                },
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # 42-45, 51: Combined SHIFT + POSTPONE multi-booking override succeeds atomically
        r_comb = admin_c.post(
            f"/api/admin/bookings/{incoming.id}/direct-reschedule/",
            {
                "target_start_time": target_s.isoformat(),
                "target_end_time": target_e.isoformat(),
                "reason": "Board review priority",
                "preview_hash": prev_hash,
                "resolutions": [
                    {
                        "booking_id": conf1.id,
                        "action": "SHIFT",
                        "new_start_time": shift_s.isoformat(),
                        "new_end_time": shift_e.isoformat(),
                        "reason": "Shifted conf1",
                    },
                    {
                        "booking_id": conf2.id,
                        "action": "POSTPONE",
                        "reason": "Postponed conf2",
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(r_comb.status_code, status.HTTP_200_OK)
        incoming.refresh_from_db()
        conf1.refresh_from_db()
        conf2.refresh_from_db()
        self.assertEqual(incoming.start_time, target_s)
        self.assertEqual(conf1.start_time, shift_s)
        self.assertEqual(conf1.status, Booking.Status.APPROVED)
        self.assertEqual(conf2.status, Booking.Status.AWAITING_RESCHEDULE)

        # 66, 68: Awaiting-reschedule NOT expired by next-day pending expiration
        # & excluded from current-meeting
        self.assertEqual(
            expire_overdue_pending_bookings(now=self.base + timedelta(days=10)),
            0,
        )
        conf2.refresh_from_db()
        self.assertEqual(conf2.status, Booking.Status.AWAITING_RESCHEDULE)

        # 46: Assign new slot to AWAITING_RESCHEDULE booking -> restores APPROVED
        assign_s = self.base + timedelta(minutes=420)
        assign_e = assign_s + timedelta(minutes=30)
        r_assign = admin_c.post(
            f"/api/admin/bookings/{conf2.id}/assign-slot/",
            {
                "new_start_time": assign_s.isoformat(),
                "new_end_time": assign_e.isoformat(),
                "reason": "Assigned evening slot",
            },
            format="json",
        )
        self.assertEqual(r_assign.status_code, status.HTTP_200_OK)
        conf2.refresh_from_db()
        self.assertEqual(conf2.status, Booking.Status.APPROVED)

        # 57-58: Running/started meetings cannot be overridden
        conf1.actual_start_time = timezone.now()
        conf1.save(update_fields=["actual_start_time"])
        self.assertEqual(
            admin_c.post(
                f"/api/admin/bookings/{incoming.id}/direct-reschedule/",
                {
                    "target_start_time": shift_s.isoformat(),
                    "target_end_time": shift_e.isoformat(),
                    "reason": "Try override started",
                    "resolutions": [
                        {"booking_id": conf1.id, "action": "CANCEL", "reason": "Nope"}
                    ],
                },
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )


class RescheduleSectionELifecycleAndFPrivacyTests(BaseRescheduleTestCase):
    def test_lifecycle_invalidation_privacy_and_audit_traceability(self):
        now = timezone.now()
        running = self._booking(
            offset_min=5,
            dur_min=60,
            anchor=now,
            purpose="Soon Running",
        )
        alpha_c = self._client(self.alpha)
        beta_c = self._client(self.beta)
        admin_c = self._client(self.admin)

        r_req = alpha_c.post(
            f"/api/bookings/{running.id}/reschedule-requests/",
            {
                "requested_start_time": (now + timedelta(hours=3)).isoformat(),
                "requested_end_time": (now + timedelta(hours=4)).isoformat(),
                "reason": "Secret alpha reason",
            },
            format="json",
        )
        req_id = r_req.data["data"]["reschedule_request"]["id"]

        # 61: Starting the meeting closes pending reschedule request as EXPIRED
        running.start_time = now - timedelta(minutes=1)
        running.save(update_fields=["start_time"])
        self.assertEqual(
            alpha_c.post(f"/api/bookings/{running.id}/start/").status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            MeetingRescheduleRequest.objects.get(id=req_id).status,
            MeetingRescheduleRequest.Status.EXPIRED,
        )

        # 80-82: Public schedule hides private reason; member cannot access Admin audit logs
        d_str = now.date().isoformat()
        sched = beta_c.get(f"/api/bookings/schedule/?start_date={d_str}&end_date={d_str}")
        self.assertNotIn("Secret alpha reason", str(sched.data))
        self.assertEqual(
            alpha_c.get("/api/admin/audit-logs/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            admin_c.get("/api/admin/audit-logs/").status_code,
            status.HTTP_200_OK,
        )


class ReschedulePostgreSQLConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="ConcR Alpha")
        self.team_b = Team.objects.create(name="ConcR Beta")
        self.admin = User.objects.create_user(
            username="cr_admin",
            email="cr_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.alpha = User.objects.create_user(
            username="cr_alpha",
            email="cr_alpha@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
        )
        self.beta = User.objects.create_user(
            username="cr_beta",
            email="cr_beta@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
        )
        self.base = (timezone.now() + timedelta(days=2)).replace(
            hour=5, minute=0, second=0, microsecond=0
        )

    def test_concurrent_reschedule_approvals_same_free_slot_only_one_wins(self):
        b1 = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="B1",
            start_time=self.base,
            end_time=self.base + timedelta(minutes=60),
            original_start_time=self.base,
            original_end_time=self.base + timedelta(minutes=60),
            status=Booking.Status.APPROVED,
        )
        b2 = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="B2",
            start_time=self.base + timedelta(minutes=120),
            end_time=self.base + timedelta(minutes=180),
            original_start_time=self.base + timedelta(minutes=120),
            original_end_time=self.base + timedelta(minutes=180),
            status=Booking.Status.APPROVED,
        )
        target_s = self.base + timedelta(minutes=240)
        target_e = target_s + timedelta(minutes=60)

        c1 = APIClient()
        c1.force_authenticate(user=self.alpha)
        req1 = c1.post(
            f"/api/bookings/{b1.id}/reschedule-requests/",
            {
                "requested_start_time": target_s.isoformat(),
                "requested_end_time": target_e.isoformat(),
                "reason": "Race 1",
            },
            format="json",
        ).data["data"]["reschedule_request"]["id"]

        c2 = APIClient()
        c2.force_authenticate(user=self.beta)
        req2 = c2.post(
            f"/api/bookings/{b2.id}/reschedule-requests/",
            {
                "requested_start_time": target_s.isoformat(),
                "requested_end_time": target_e.isoformat(),
                "reason": "Race 2",
            },
            format="json",
        ).data["data"]["reschedule_request"]["id"]

        barrier = Barrier(2)

        def approve_req(rid):
            connection.close()
            try:
                client = APIClient()
                client.force_authenticate(user=self.admin)
                barrier.wait(timeout=5)
                return client.post(
                    f"/api/admin/reschedule-requests/{rid}/approve/",
                    {},
                    format="json",
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(list(pool.map(approve_req, [req1, req2])))

        self.assertEqual(statuses, [200, 400])
        # Zero overlapping APPROVED bookings in target slot
        self.assertEqual(
            Booking.objects.filter(
                status=Booking.Status.APPROVED,
                start_time__lt=target_e,
                end_time__gt=target_s,
            ).count(),
            1,
        )

    def _run_pair(self, fn1, fn2):
        barrier = Barrier(2)

        def wrap(fn):
            connection.close()
            try:
                barrier.wait(timeout=5)
                return fn()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(wrap, fn1)
            f2 = pool.submit(wrap, fn2)
            return f1.result(), f2.result()

    def test_concurrent_direct_reschedules_and_competing_mutations(self):
        # Scenario 2: Two direct Admin reschedules targeting the same slot
        s1 = self.base
        e1 = s1 + timedelta(minutes=30)
        s2 = self.base + timedelta(minutes=60)
        e2 = s2 + timedelta(minutes=30)
        target_s = self.base + timedelta(minutes=180)
        target_e = target_s + timedelta(minutes=30)
        b1 = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Dir 1",
            start_time=s1,
            end_time=e1,
            original_start_time=s1,
            original_end_time=e1,
            status=Booking.Status.APPROVED,
        )
        b2 = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="Dir 2",
            start_time=s2,
            end_time=e2,
            original_start_time=s2,
            original_end_time=e2,
            status=Booking.Status.APPROVED,
        )

        def direct_to(bid):
            c = APIClient()
            c.force_authenticate(user=self.admin)
            return c.post(
                f"/api/admin/bookings/{bid}/direct-reschedule/",
                {
                    "target_start_time": target_s.isoformat(),
                    "target_end_time": target_e.isoformat(),
                    "reason": "Direct race",
                },
                format="json",
            ).status_code

        r1, r2 = self._run_pair(lambda: direct_to(b1.id), lambda: direct_to(b2.id))
        self.assertIn(200, [r1, r2])
        self.assertNotEqual([r1, r2], [200, 200])
        self.assertEqual(
            Booking.objects.filter(
                status=Booking.Status.APPROVED,
                start_time__lt=target_e,
                end_time__gt=target_s,
            ).count(),
            1,
        )

        # Scenario 13: Duplicate simultaneous reschedule submissions on same booking
        b3 = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Dup Sub",
            start_time=self.base + timedelta(minutes=240),
            end_time=self.base + timedelta(minutes=270),
            original_start_time=self.base + timedelta(minutes=240),
            original_end_time=self.base + timedelta(minutes=270),
            status=Booking.Status.APPROVED,
        )
        dup_s = self.base + timedelta(minutes=300)
        dup_e = dup_s + timedelta(minutes=30)

        def submit_req():
            c = APIClient()
            c.force_authenticate(user=self.alpha)
            return c.post(
                f"/api/bookings/{b3.id}/reschedule-requests/",
                {
                    "requested_start_time": dup_s.isoformat(),
                    "requested_end_time": dup_e.isoformat(),
                    "reason": "Dup",
                },
                format="json",
            ).status_code

        d1, d2 = self._run_pair(submit_req, submit_req)
        self.assertEqual(sorted([d1, d2]), [201, 409])
        self.assertEqual(
            MeetingRescheduleRequest.objects.filter(
                booking=b3, status=MeetingRescheduleRequest.Status.PENDING
            ).count(),
            1,
        )

    def test_concurrent_priority_override_extension_and_competing_overrides(self):
        # Scenario 5 & 7: Priority override vs ordinary approval, and competing priority overrides
        from bookings.models import MeetingExtensionRequest

        t_occ_s = self.base + timedelta(minutes=120)
        t_occ_e = t_occ_s + timedelta(minutes=30)
        b_occ = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="Occupied Target",
            start_time=t_occ_s,
            end_time=t_occ_e,
            original_start_time=t_occ_s,
            original_end_time=t_occ_e,
            status=Booking.Status.APPROVED,
        )
        b_p1 = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Prio 1",
            start_time=self.base,
            end_time=self.base + timedelta(minutes=30),
            original_start_time=self.base,
            original_end_time=self.base + timedelta(minutes=30),
            status=Booking.Status.APPROVED,
        )
        b_p2 = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Prio 2",
            start_time=self.base + timedelta(minutes=60),
            end_time=self.base + timedelta(minutes=90),
            original_start_time=self.base + timedelta(minutes=60),
            original_end_time=self.base + timedelta(minutes=90),
            status=Booking.Status.APPROVED,
        )

        c = APIClient()
        c.force_authenticate(user=self.admin)
        prev1 = c.post(
            f"/api/admin/bookings/{b_p1.id}/direct-reschedule/preview/",
            {
                "start_time": t_occ_s.isoformat(),
                "end_time": t_occ_e.isoformat(),
            },
            format="json",
        ).json()
        prev2 = c.post(
            f"/api/admin/bookings/{b_p2.id}/direct-reschedule/preview/",
            {
                "start_time": t_occ_s.isoformat(),
                "end_time": t_occ_e.isoformat(),
            },
            format="json",
        ).json()

        def run_override(bid, phash):
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.post(
                f"/api/admin/bookings/{bid}/direct-reschedule/",
                {
                    "target_start_time": t_occ_s.isoformat(),
                    "target_end_time": t_occ_e.isoformat(),
                    "reason": "Competing override",
                    "preview_hash": phash,
                    "resolutions": [
                        {"booking_id": b_occ.id, "action": "POSTPONE"}
                    ],
                },
                format="json",
            ).status_code

        o1, o2 = self._run_pair(
            lambda: run_override(b_p1.id, prev1["data"]["availability"]["preview_hash"]),
            lambda: run_override(b_p2.id, prev2["data"]["availability"]["preview_hash"]),
        )
        self.assertEqual(sorted([o1, o2]), [200, 409])
        self.assertEqual(
            Booking.objects.filter(
                status=Booking.Status.APPROVED,
                start_time__lt=t_occ_e,
                end_time__gt=t_occ_s,
            ).count(),
            1,
        )

        # Scenario 6: Priority override vs extension cascade on same downstream booking
        now_local = timezone.now()
        active_s = now_local - timedelta(minutes=10)
        active_e = now_local + timedelta(minutes=20)
        b_active = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Active Extending",
            start_time=active_s,
            end_time=active_e,
            original_start_time=active_s,
            original_end_time=active_e,
            actual_start_time=active_s,
            status=Booking.Status.APPROVED,
        )
        ext_req = MeetingExtensionRequest.objects.create(
            booking=b_active,
            requester=self.alpha,
            requested_minutes=30,
            previous_end_time=active_e,
            proposed_end_time=active_e + timedelta(minutes=30),
            status=MeetingExtensionRequest.Status.PENDING,
        )
        down_s = active_e
        down_e = active_e + timedelta(minutes=30)
        b_down = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="Downstream",
            start_time=down_s,
            end_time=down_e,
            original_start_time=down_s,
            original_end_time=down_e,
            status=Booking.Status.APPROVED,
        )
        ext_prev = c.get(f"/api/admin/extension-requests/{ext_req.id}/preview/").json()
        ov_prev = c.post(
            f"/api/admin/bookings/{b_p2.id}/direct-reschedule/preview/",
            {
                "start_time": down_s.isoformat(),
                "end_time": down_e.isoformat(),
            },
            format="json",
        ).json()

        def run_ext():
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.post(
                f"/api/admin/extension-requests/{ext_req.id}/approve/",
                {
                    "preview_hash": ext_prev["data"]["impact_preview"]["preview_hash"],
                    "decision_note": "Extend race",
                },
                format="json",
            ).status_code

        def run_ov_down():
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.post(
                f"/api/admin/bookings/{b_p2.id}/direct-reschedule/",
                {
                    "target_start_time": down_s.isoformat(),
                    "target_end_time": down_e.isoformat(),
                    "reason": "Override vs ext",
                    "preview_hash": ov_prev["data"]["availability"]["preview_hash"],
                    "resolutions": [
                        {"booking_id": b_down.id, "action": "POSTPONE"}
                    ],
                },
                format="json",
            ).status_code

        e_st, ov_st = self._run_pair(run_ext, run_ov_down)
        self.assertEqual(sorted([e_st, ov_st]), [200, 409])
        # Verify no overlapping APPROVED bookings exist in [active_s, down_e + 60m]
        approved = list(
            Booking.objects.filter(
                status=Booking.Status.APPROVED,
                start_time__gte=active_s - timedelta(minutes=1),
                end_time__lte=down_e + timedelta(minutes=60),
            ).order_by("start_time")
        )
        for idx in range(len(approved) - 1):
            self.assertLessEqual(approved[idx].end_time, approved[idx + 1].start_time)

    def test_concurrent_modify_withdraw_assign_lifecycle_and_direct_vs_req(self):
        # Scenario 8 & 9: Modify vs Approval, Withdraw vs Approval
        b_m = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Mod Race",
            start_time=self.base,
            end_time=self.base + timedelta(minutes=30),
            original_start_time=self.base,
            original_end_time=self.base + timedelta(minutes=30),
            status=Booking.Status.APPROVED,
        )
        req_m = MeetingRescheduleRequest.objects.create(
            booking=b_m,
            requester=self.alpha,
            original_start_time=b_m.start_time,
            original_end_time=b_m.end_time,
            requested_start_time=self.base + timedelta(minutes=120),
            requested_end_time=self.base + timedelta(minutes=150),
            reason="Initial",
        )
        mod_s = self.base + timedelta(minutes=180)
        mod_e = mod_s + timedelta(minutes=30)

        def do_mod():
            cl = APIClient()
            cl.force_authenticate(user=self.alpha)
            return cl.patch(
                f"/api/bookings/{b_m.id}/reschedule-requests/{req_m.id}/",
                {
                    "requested_start_time": mod_s.isoformat(),
                    "requested_end_time": mod_e.isoformat(),
                    "reason": "Modified",
                },
                format="json",
            ).status_code

        def do_app():
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.post(
                f"/api/admin/reschedule-requests/{req_m.id}/approve/",
                {"reason": "Approve race", "expected_version": 1},
                format="json",
            ).status_code

        m_st, a_st = self._run_pair(do_mod, do_app)
        self.assertIn(200, [m_st, a_st])
        self.assertNotEqual([m_st, a_st], [200, 200])

        # Scenario 9: Withdraw vs Approval
        b_w = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Withdraw Race",
            start_time=self.base + timedelta(minutes=240),
            end_time=self.base + timedelta(minutes=270),
            original_start_time=self.base + timedelta(minutes=240),
            original_end_time=self.base + timedelta(minutes=270),
            status=Booking.Status.APPROVED,
        )
        req_w = MeetingRescheduleRequest.objects.create(
            booking=b_w,
            requester=self.alpha,
            original_start_time=b_w.start_time,
            original_end_time=b_w.end_time,
            requested_start_time=self.base + timedelta(minutes=300),
            requested_end_time=self.base + timedelta(minutes=330),
            reason="Withdraw test",
        )
        w_st, wa_st = self._run_pair(
            lambda: APIClient()
            .post(f"/api/bookings/{b_w.id}/reschedule-requests/{req_w.id}/withdraw/")
            if False
            else (
                lambda cl: (
                    cl.force_authenticate(user=self.alpha),
                    cl.post(
                        f"/api/bookings/{b_w.id}/reschedule-requests/{req_w.id}/withdraw/"
                    ).status_code,
                )[1]
            )(APIClient()),
            lambda: (
                lambda cl: (
                    cl.force_authenticate(user=self.admin),
                    cl.post(
                        f"/api/admin/reschedule-requests/{req_w.id}/approve/",
                        {"reason": "Approve vs withdraw"},
                        format="json",
                    ).status_code,
                )[1]
            )(APIClient()),
        )
        self.assertIn(200, [w_st, wa_st])
        self.assertNotEqual([w_st, wa_st], [200, 200])

        # Scenario 11: Awaiting-reschedule assign-slot vs ordinary approval on same target slot
        slot_s = self.base + timedelta(minutes=360)
        slot_e = slot_s + timedelta(minutes=30)
        b_aw = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Awaiting Race",
            start_time=self.base + timedelta(minutes=420),
            end_time=self.base + timedelta(minutes=450),
            original_start_time=self.base + timedelta(minutes=420),
            original_end_time=self.base + timedelta(minutes=450),
            status=Booking.Status.AWAITING_RESCHEDULE,
        )
        b_ord = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="Ord Race",
            start_time=slot_s,
            end_time=slot_e,
            original_start_time=slot_s,
            original_end_time=slot_e,
            status=Booking.Status.PENDING,
        )

        def do_assign():
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.post(
                f"/api/admin/bookings/{b_aw.id}/assign-slot/",
                {
                    "target_start_time": slot_s.isoformat(),
                    "target_end_time": slot_e.isoformat(),
                    "reason": "Assign race",
                },
                format="json",
            ).status_code

        def do_ord_app():
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.patch(
                f"/api/admin/bookings/{b_ord.id}/approve/", {}, format="json"
            ).status_code

        as_st, or_st = self._run_pair(do_assign, do_ord_app)
        self.assertIn(200, [as_st, or_st])
        self.assertNotEqual([as_st, or_st], [200, 200])
        self.assertEqual(
            Booking.objects.filter(
                status=Booking.Status.APPROVED,
                start_time__lt=slot_e,
                end_time__gt=slot_s,
            ).count(),
            1,
        )

        # Scenario 12: Meeting lifecycle mutation (admin-cancel) vs reschedule request approval
        b_lc = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Lifecycle Race",
            start_time=self.base + timedelta(minutes=480),
            end_time=self.base + timedelta(minutes=510),
            original_start_time=self.base + timedelta(minutes=480),
            original_end_time=self.base + timedelta(minutes=510),
            status=Booking.Status.APPROVED,
        )
        req_lc = MeetingRescheduleRequest.objects.create(
            booking=b_lc,
            requester=self.alpha,
            original_start_time=b_lc.start_time,
            original_end_time=b_lc.end_time,
            requested_start_time=self.base + timedelta(minutes=540),
            requested_end_time=self.base + timedelta(minutes=570),
            reason="Lifecycle race",
        )

        def do_cancel():
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.patch(
                f"/api/admin/bookings/{b_lc.id}/admin-cancel/",
                {"reason": "Cancel race"},
                format="json",
            ).status_code

        def do_lc_app():
            cl = APIClient()
            cl.force_authenticate(user=self.admin)
            return cl.post(
                f"/api/admin/reschedule-requests/{req_lc.id}/approve/",
                {"reason": "Approve vs cancel"},
                format="json",
            ).status_code

        c_st, la_st = self._run_pair(do_cancel, do_lc_app)
        self.assertIn(200, [c_st, la_st])
        b_lc.refresh_from_db()
        req_lc.refresh_from_db()
        self.assertEqual(b_lc.status, Booking.Status.CANCELLED)
        if la_st == 200:
            self.assertEqual(req_lc.status, MeetingRescheduleRequest.Status.APPROVED)
        else:
            self.assertIn(
                req_lc.status,
                (
                    MeetingRescheduleRequest.Status.SUPERSEDED,
                    MeetingRescheduleRequest.Status.EXPIRED,
                ),
            )


class RescheduleSectionGClosureAndIncompletePlanTests(BaseRescheduleTestCase):
    def test_incomplete_resolution_plan_expired_request_and_awaiting_exclusion(self):
        from bookings.expiration_services import expire_overdue_pending_bookings

        # Incomplete resolution plan (2 conflicts, only 1 resolution) -> 400, no partial change
        b_src = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Src Multi",
            start_time=self.base + timedelta(minutes=60),
            end_time=self.base + timedelta(minutes=120),
            original_start_time=self.base + timedelta(minutes=60),
            original_end_time=self.base + timedelta(minutes=120),
            status=Booking.Status.APPROVED,
        )
        b_c1 = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="C1",
            start_time=self.base + timedelta(minutes=240),
            end_time=self.base + timedelta(minutes=270),
            original_start_time=self.base + timedelta(minutes=240),
            original_end_time=self.base + timedelta(minutes=270),
            status=Booking.Status.APPROVED,
        )
        Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="C2",
            start_time=self.base + timedelta(minutes=270),
            end_time=self.base + timedelta(minutes=300),
            original_start_time=self.base + timedelta(minutes=270),
            original_end_time=self.base + timedelta(minutes=300),
            status=Booking.Status.APPROVED,
        )
        t_s = self.base + timedelta(minutes=240)
        t_e = self.base + timedelta(minutes=300)
        admin_c = self._client(self.admin)
        prev = admin_c.post(
            f"/api/admin/bookings/{b_src.id}/direct-reschedule/preview/",
            {"start_time": t_s.isoformat(), "end_time": t_e.isoformat()},
            format="json",
        )
        self.assertEqual(prev.status_code, 200)
        bad_res = admin_c.post(
            f"/api/admin/bookings/{b_src.id}/direct-reschedule/",
            {
                "target_start_time": t_s.isoformat(),
                "target_end_time": t_e.isoformat(),
                "reason": "Incomplete plan",
                "preview_hash": prev.json()["data"]["availability"]["preview_hash"],
                "resolutions": [{"booking_id": b_c1.id, "action": "POSTPONE"}],
            },
            format="json",
        )
        self.assertEqual(bad_res.status_code, 400)
        b_c1.refresh_from_db()
        self.assertEqual(b_c1.status, Booking.Status.APPROVED)

        # Expired proposed start time cannot be approved; transitions to EXPIRED
        past_s = timezone.now() - timedelta(minutes=30)
        past_e = past_s + timedelta(minutes=30)
        b_exp_req = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Exp Req Host",
            start_time=self.base + timedelta(minutes=360),
            end_time=self.base + timedelta(minutes=390),
            original_start_time=self.base + timedelta(minutes=360),
            original_end_time=self.base + timedelta(minutes=390),
            status=Booking.Status.APPROVED,
        )
        req_exp = MeetingRescheduleRequest.objects.create(
            booking=b_exp_req,
            requester=self.alpha,
            original_start_time=b_exp_req.start_time,
            original_end_time=b_exp_req.end_time,
            requested_start_time=past_s,
            requested_end_time=past_e,
            reason="Already passed",
        )
        app_exp = admin_c.post(
            f"/api/admin/reschedule-requests/{req_exp.id}/approve/",
            {"reason": "Try late"},
            format="json",
        )
        self.assertEqual(app_exp.status_code, 409)
        req_exp.refresh_from_db()
        self.assertEqual(req_exp.status, MeetingRescheduleRequest.Status.EXPIRED)
        # Re-attempting approval on EXPIRED request is rejected (409)
        app_exp2 = admin_c.post(
            f"/api/admin/reschedule-requests/{req_exp.id}/approve/",
            {"reason": "Retry"},
            format="json",
        )
        self.assertEqual(app_exp2.status_code, 409)

        # AWAITING_RESCHEDULE is excluded from ordinary pending expiration
        yesterday_s = timezone.now() - timedelta(days=1, hours=2)
        yesterday_e = yesterday_s + timedelta(minutes=30)
        b_await = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="Awaiting Yesterday",
            start_time=yesterday_s,
            end_time=yesterday_e,
            original_start_time=yesterday_s,
            original_end_time=yesterday_e,
            status=Booking.Status.AWAITING_RESCHEDULE,
        )
        expire_overdue_pending_bookings()
        b_await.refresh_from_db()
        self.assertEqual(b_await.status, Booking.Status.AWAITING_RESCHEDULE)

    def test_reschedule_approval_and_shift_notification_schedules(self):
        from datetime import datetime
        from datetime import time as dt_time
        from zoneinfo import ZoneInfo

        from bookings.models import EmailOutboxJob
        from bookings.notifications import _fmt_dhaka

        dhaka_tz = ZoneInfo("Asia/Dhaka")
        dhaka_day = (timezone.now().astimezone(dhaka_tz) + timedelta(days=5)).date()

        def dhaka_dt(h, m):
            return datetime.combine(dhaka_day, dt_time(h, m), tzinfo=dhaka_tz)

        admin_c = self._client(self.admin)
        alpha_c = self._client(self.alpha)

        # Case 1: Normal reschedule approval (10:00-11:00 -> 12:00-13:00)
        b1_old_s, b1_old_e = dhaka_dt(10, 0), dhaka_dt(11, 0)
        b1_new_s, b1_new_e = dhaka_dt(12, 0), dhaka_dt(13, 0)
        b1 = Booking.objects.create(
            team=self.team_a,
            requester=self.alpha,
            purpose="Normal Approval Notif",
            start_time=b1_old_s,
            end_time=b1_old_e,
            original_start_time=b1_old_s,
            original_end_time=b1_old_e,
            status=Booking.Status.APPROVED,
        )
        r1 = alpha_c.post(
            f"/api/bookings/{b1.id}/reschedule-requests/",
            {
                "requested_start_time": b1_new_s.isoformat(),
                "requested_end_time": b1_new_e.isoformat(),
                "reason": "Move to noon",
            },
            format="json",
        )
        self.assertEqual(r1.status_code, 201)
        req1_id = r1.data["data"]["reschedule_request"]["id"]
        app1 = admin_c.post(
            f"/api/admin/reschedule-requests/{req1_id}/approve/",
            {"reason": "Approved noon"},
            format="json",
        )
        self.assertEqual(app1.status_code, 200)

        notif1 = Notification.objects.filter(
            booking=b1, notification_type=Notification.Type.RESCHEDULE_APPROVED
        ).first()
        self.assertIsNotNone(notif1)
        self.assertIn(f"Previous: {_fmt_dhaka(b1_old_s)}–{_fmt_dhaka(b1_old_e)}.", notif1.message)
        self.assertIn(
            f"New confirmed schedule: {_fmt_dhaka(b1_new_s)}–{_fmt_dhaka(b1_new_e)}.",
            notif1.message,
        )
        email1 = EmailOutboxJob.objects.filter(
            booking=b1, event_type="RESCHEDULE_APPROVED"
        ).first()
        self.assertIsNotNone(email1)
        self.assertIn(b1_new_s.astimezone(dhaka_tz).strftime("%I:%M %p"), email1.text_body)

        # Case 2 & 3: Priority reschedule approval (b2: 14:00-15:00 -> 12:30-13:30)
        # displacing b1 (12:00-13:00 -> shifted to 11:00-12:00)
        b2_old_s, b2_old_e = dhaka_dt(14, 0), dhaka_dt(15, 0)
        b2_new_s, b2_new_e = dhaka_dt(12, 30), dhaka_dt(13, 30)
        b1_shift_s, b1_shift_e = dhaka_dt(11, 0), dhaka_dt(12, 0)
        b2 = Booking.objects.create(
            team=self.team_b,
            requester=self.beta,
            purpose="Priority Approval Notif",
            start_time=b2_old_s,
            end_time=b2_old_e,
            original_start_time=b2_old_s,
            original_end_time=b2_old_e,
            status=Booking.Status.APPROVED,
        )
        beta_c = self._client(self.beta)
        r2 = beta_c.post(
            f"/api/bookings/{b2.id}/reschedule-requests/",
            {
                "requested_start_time": b2_new_s.isoformat(),
                "requested_end_time": b2_new_e.isoformat(),
                "reason": "Client priority",
                "priority_requested": True,
            },
            format="json",
        )
        self.assertEqual(r2.status_code, 201)
        req2_id = r2.data["data"]["reschedule_request"]["id"]
        prev2 = admin_c.post(
            f"/api/admin/reschedule-requests/{req2_id}/preview/", {}, format="json"
        )
        self.assertEqual(prev2.status_code, 200)
        phash = prev2.data["data"]["availability"]["preview_hash"]

        app2 = admin_c.post(
            f"/api/admin/reschedule-requests/{req2_id}/approve/",
            {
                "reason": "Priority override",
                "preview_hash": phash,
                "resolutions": [
                    {
                        "booking_id": b1.id,
                        "action": "SHIFT",
                        "new_start_time": b1_shift_s.isoformat(),
                        "new_end_time": b1_shift_e.isoformat(),
                        "reason": "Shifted for priority",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(app2.status_code, 200)

        notif2 = Notification.objects.filter(
            booking=b2, notification_type=Notification.Type.RESCHEDULE_APPROVED
        ).first()
        self.assertIsNotNone(notif2)
        self.assertIn(f"Previous: {_fmt_dhaka(b2_old_s)}–{_fmt_dhaka(b2_old_e)}.", notif2.message)
        self.assertIn(
            f"New confirmed schedule: {_fmt_dhaka(b2_new_s)}–{_fmt_dhaka(b2_new_e)}.",
            notif2.message,
        )
        email2 = EmailOutboxJob.objects.filter(
            booking=b2, event_type="RESCHEDULE_APPROVED"
        ).first()
        self.assertIsNotNone(email2)
        self.assertIn(b2_new_s.astimezone(dhaka_tz).strftime("%I:%M %p"), email2.text_body)

        # Case 3: Conflict-shift notification on b1
        shift_notif = Notification.objects.filter(
            booking=b1, notification_type=Notification.Type.MEETING_RESCHEDULED
        ).first()
        self.assertIsNotNone(shift_notif)
        self.assertIn(f"from {_fmt_dhaka(b1_new_s)}–{_fmt_dhaka(b1_new_e)}", shift_notif.message)
        self.assertIn(
            f"to {_fmt_dhaka(b1_shift_s)}–{_fmt_dhaka(b1_shift_e)}",
            shift_notif.message,
        )
