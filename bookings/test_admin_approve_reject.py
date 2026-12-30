from datetime import timedelta

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Team, User
from bookings.models import Booking


class AdminApproveRejectBookingTests(APITestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Approve Reject Team")
        self.admin = User.objects.create_user(
            username="ar_admin",
            email="ar_admin@example.com",
            password="StrongPassword123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.member = User.objects.create_user(
            username="ar_member",
            email="ar_member@example.com",
            password="StrongPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
        )
        now = timezone.now()
        self.pending_approve = Booking.objects.create(
            team=self.team,
            requester=self.member,
            purpose="Sprint Planning",
            start_time=now + timedelta(hours=2),
            end_time=now + timedelta(hours=3),
            original_start_time=now + timedelta(hours=2),
            original_end_time=now + timedelta(hours=3),
            status=Booking.Status.PENDING,
        )
        self.pending_reject = Booking.objects.create(
            team=self.team,
            requester=None,
            purpose="Orphaned Request",
            start_time=now + timedelta(hours=4),
            end_time=now + timedelta(hours=5),
            original_start_time=now + timedelta(hours=4),
            original_end_time=now + timedelta(hours=5),
            status=Booking.Status.PENDING,
        )
        self.client.force_authenticate(user=self.admin)

    def test_admin_can_approve_pending_booking(self):
        resp = self.client.patch(
            f"/api/admin/bookings/{self.pending_approve.id}/approve/",
            {"decision_note": "Approved for room use."},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.pending_approve.refresh_from_db()
        self.assertEqual(self.pending_approve.status, Booking.Status.APPROVED)

    def test_admin_can_reject_pending_booking_with_deleted_requester(self):
        resp = self.client.patch(
            f"/api/admin/bookings/{self.pending_reject.id}/reject/",
            {"decision_note": "Declined."},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.pending_reject.refresh_from_db()
        self.assertEqual(self.pending_reject.status, Booking.Status.REJECTED)
        self.assertEqual(
            resp.data["data"]["booking"]["requester"]["username"],
            "Deleted User",
        )

    def test_admin_can_reschedule_approve_normal_and_deleted_requester(self):
        from datetime import datetime, time
        from datetime import timezone as dt_timezone

        dhaka = dt_timezone(timedelta(hours=6))
        today_dhaka = timezone.now().astimezone(dhaka).date()
        # Use an early past slot and late future slot on today's Dhaka date.
        now = timezone.now()
        old_start = min(
            now - timedelta(minutes=30),
            datetime.combine(today_dhaka, time(0, 15), tzinfo=dhaka),
        )
        old_end = old_start + timedelta(hours=1)
        new_start = max(
            now + timedelta(minutes=30),
            datetime.combine(today_dhaka, time(21, 0), tzinfo=dhaka),
        )
        new_end = new_start + timedelta(hours=1)

        if new_end.astimezone(dhaka).date() != today_dhaka:
            new_start = datetime.combine(today_dhaka, time(22, 0), tzinfo=dhaka)
            new_end = datetime.combine(today_dhaka, time(23, 0), tzinfo=dhaka)

        for idx, req_user in enumerate((self.member, None)):
            booking = Booking.objects.create(
                team=self.team,
                requester=req_user,
                purpose=f"Reschedule Approve {idx}",
                start_time=old_start,
                end_time=old_end,
                original_start_time=old_start,
                original_end_time=old_end,
                status=Booking.Status.PENDING,
            )
            slot_offset = timedelta(hours=idx)
            resp = self.client.post(
                f"/api/admin/bookings/{booking.id}/reschedule-approve/",
                {
                    "new_start_time": (new_start + slot_offset).isoformat(),
                    "new_end_time": (new_end + slot_offset).isoformat(),
                    "reason": "Moving to available same-day slot.",
                    "decision_note": "Approved.",
                },
                format="json",
            )
            self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
            booking.refresh_from_db()
            self.assertEqual(booking.status, Booking.Status.APPROVED)
            if req_user is None:
                self.assertEqual(
                    resp.data["data"]["booking"]["requester"]["username"],
                    "Deleted User",
                )
