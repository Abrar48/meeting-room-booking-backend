from datetime import timedelta

from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Team, User
from bookings.models import Booking, Notification


class NotificationSystemTests(APITestCase):
    NOTIFICATIONS_URL = "/api/notifications/"
    READ_ALL_URL = "/api/notifications/read-all/"

    @classmethod
    def setUpTestData(cls):
        cls.eng_team = Team.objects.create(name="Notif Eng Team")
        cls.mkt_team = Team.objects.create(name="Notif Mkt Team")

        cls.admin_one = User.objects.create_user(
            username="notif_admin1",
            email="notif_admin1@example.com",
            password="AdminPassword123!",
            role=User.Role.ADMIN,
        )
        cls.admin_two = User.objects.create_user(
            username="notif_admin2",
            email="notif_admin2@example.com",
            password="AdminPassword123!",
            role=User.Role.ADMIN,
        )
        cls.inactive_admin = User.objects.create_user(
            username="notif_admin_inactive",
            email="notif_admin_inactive@example.com",
            password="AdminPassword123!",
            role=User.Role.ADMIN,
            is_active=False,
        )
        cls.eng_member = User.objects.create_user(
            username="notif_eng_member",
            email="notif_eng@example.com",
            password="MemberPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=cls.eng_team,
        )
        cls.mkt_member = User.objects.create_user(
            username="notif_mkt_member",
            email="notif_mkt@example.com",
            password="MemberPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=cls.mkt_team,
        )

    def authenticate(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _slot(self, hours_ahead: int, duration_hours: int = 1):
        start = timezone.now().replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=hours_ahead,
        )
        end = start + timedelta(hours=duration_hours)
        return start.isoformat(), end.isoformat()

    def _create_booking(self, user, purpose: str, hours_ahead: int):
        self.authenticate(user)
        start_iso, end_iso = self._slot(hours_ahead)
        res = self.client.post(
            "/api/bookings/",
            {
                "purpose": purpose,
                "start_time": start_iso,
                "end_time": end_iso,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        return res.json()["data"]["booking"]["id"]

    def test_booking_submitted_notifies_only_active_admins(self):
        booking_id = self._create_booking(self.eng_member, "Sprint Review", 24)

        self.assertEqual(
            Notification.objects.filter(
                recipient=self.admin_one,
                booking_id=booking_id,
                notification_type=Notification.Type.BOOKING_SUBMITTED,
            ).count(),
            1,
        )
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.admin_two,
                booking_id=booking_id,
                notification_type=Notification.Type.BOOKING_SUBMITTED,
            ).count(),
            1,
        )
        self.assertEqual(
            Notification.objects.filter(recipient=self.inactive_admin).count(),
            0,
        )
        self.assertEqual(
            Notification.objects.filter(recipient=self.eng_member).count(),
            0,
        )

    def test_approve_and_reject_notify_requester(self):
        b1 = self._create_booking(self.eng_member, "Design Sync", 30)
        b2 = self._create_booking(self.mkt_member, "Budget Review", 34)

        self.authenticate(self.admin_one)
        approve_res = self.client.patch(
            f"/api/admin/bookings/{b1}/approve/",
            {"decision_note": "Approved for room A"},
            format="json",
        )
        self.assertEqual(approve_res.status_code, 200)

        reject_res = self.client.patch(
            f"/api/admin/bookings/{b2}/reject/",
            {"decision_note": "Executive hold"},
            format="json",
        )
        self.assertEqual(reject_res.status_code, 200)

        n1 = Notification.objects.get(recipient=self.eng_member, booking_id=b1)
        self.assertEqual(n1.notification_type, Notification.Type.BOOKING_APPROVED)
        self.assertIn("Approved for room A", n1.message)

        n2 = Notification.objects.get(recipient=self.mkt_member, booking_id=b2)
        self.assertEqual(n2.notification_type, Notification.Type.BOOKING_REJECTED)
        self.assertIn("Executive hold", n2.message)

    def test_failed_conflicting_approval_creates_no_false_notification(self):
        b1 = self._create_booking(self.eng_member, "Slot 1", 40)
        b2 = self._create_booking(self.mkt_member, "Conflicting Slot 2", 40)

        self.authenticate(self.admin_one)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/bookings/{b1}/approve/",
                {"decision_note": ""},
                format="json",
            ).status_code,
            200,
        )

        # Conflicting approval must return 409 and create NO notification for mkt_member
        conflict_res = self.client.patch(
            f"/api/admin/bookings/{b2}/approve/",
            {"decision_note": ""},
            format="json",
        )
        self.assertEqual(conflict_res.status_code, 409)
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.mkt_member,
                booking_id=b2,
                notification_type=Notification.Type.BOOKING_APPROVED,
            ).count(),
            0,
        )

        # Repeated invalid approval on already-approved b1 must not duplicate notification
        repeat_res = self.client.patch(
            f"/api/admin/bookings/{b1}/approve/",
            {"decision_note": ""},
            format="json",
        )
        self.assertEqual(repeat_res.status_code, 400)
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.eng_member,
                booking_id=b1,
                notification_type=Notification.Type.BOOKING_APPROVED,
            ).count(),
            1,
        )

    def test_member_cancel_and_admin_cancel_notifications(self):
        b_member = self._create_booking(self.eng_member, "Member Cancel Test", 48)
        self.authenticate(self.eng_member)
        res1 = self.client.patch(f"/api/bookings/{b_member}/cancel/")
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.admin_one,
                booking_id=b_member,
                notification_type=Notification.Type.BOOKING_CANCELLED,
            ).count(),
            1,
        )

        b_admin = self._create_booking(self.mkt_member, "Admin Cancel Test", 52)
        self.authenticate(self.admin_one)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/bookings/{b_admin}/approve/",
                {"decision_note": ""},
                format="json",
            ).status_code,
            200,
        )
        res2 = self.client.patch(
            f"/api/admin/bookings/{b_admin}/admin-cancel/",
            {"reason": "Maintenance"},
            format="json",
        )
        self.assertEqual(res2.status_code, 200)
        notif = Notification.objects.get(
            recipient=self.mkt_member,
            booking_id=b_admin,
            notification_type=Notification.Type.BOOKING_CANCELLED,
        )
        self.assertIn("Maintenance", notif.message)

    def test_reassign_notifies_both_affected_requesters(self):
        source_id = self._create_booking(self.eng_member, "Original Eng", 60)
        target_id = self._create_booking(self.mkt_member, "Target Mkt", 60)

        self.authenticate(self.admin_one)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/bookings/{source_id}/approve/",
                {"decision_note": ""},
                format="json",
            ).status_code,
            200,
        )

        reassign_res = self.client.post(
            f"/api/admin/bookings/{source_id}/reassign/",
            {
                "target_booking_id": target_id,
                "reason": "Priority launch",
                "decision_note": "Promoted to confirmed",
            },
            format="json",
        )
        self.assertEqual(reassign_res.status_code, 200)

        eng_notif = Notification.objects.get(
            recipient=self.eng_member,
            booking_id=source_id,
            notification_type=Notification.Type.BOOKING_REASSIGNED,
        )
        self.assertIn("Priority launch", eng_notif.message)
        self.assertNotIn("Target Mkt", eng_notif.message)

        mkt_notif = Notification.objects.get(
            recipient=self.mkt_member,
            booking_id=target_id,
            notification_type=Notification.Type.BOOKING_REASSIGNED,
        )
        self.assertIn("Promoted to confirmed", mkt_notif.message)
        self.assertNotIn("Original Eng", mkt_notif.message)

    def test_list_ordering_pagination_read_isolation_and_read_all(self):
        b1 = self._create_booking(self.eng_member, "First Item", 70)
        b2 = self._create_booking(self.eng_member, "Second Item", 74)

        self.authenticate(self.admin_one)
        res = self.client.get(f"{self.NOTIFICATIONS_URL}?limit=1&offset=0")
        self.assertEqual(res.status_code, 200)
        data = res.json()["data"]
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["total_count"], 2)
        self.assertEqual(data["unread_count"], 2)
        first_notif_id = data["notifications"][0]["id"]
        self.assertEqual(data["notifications"][0]["booking_id"], b2)

        # Other user cannot mark admin_one's notification as read
        self.authenticate(self.eng_member)
        iso_res = self.client.patch(
            f"{self.NOTIFICATIONS_URL}{first_notif_id}/read/",
        )
        self.assertEqual(iso_res.status_code, 404)

        # Idempotent mark-as-read by owner does not alter booking
        self.authenticate(self.admin_one)
        read_res = self.client.patch(
            f"{self.NOTIFICATIONS_URL}{first_notif_id}/read/",
        )
        self.assertEqual(read_res.status_code, 200)
        self.assertTrue(read_res.json()["data"]["notification"]["is_read"])
        self.assertEqual(read_res.json()["data"]["unread_count"], 1)

        repeat_read = self.client.patch(
            f"{self.NOTIFICATIONS_URL}{first_notif_id}/read/",
        )
        self.assertEqual(repeat_read.status_code, 200)
        self.assertEqual(repeat_read.json()["data"]["unread_count"], 1)
        self.assertEqual(Booking.objects.get(id=b2).status, Booking.Status.PENDING)
        self.assertEqual(Booking.objects.get(id=b1).status, Booking.Status.PENDING)

        # Mark all read affects only admin_one
        all_res = self.client.patch(self.READ_ALL_URL)
        self.assertEqual(all_res.status_code, 200)
        self.assertEqual(all_res.json()["data"]["updated_count"], 1)
        self.assertEqual(all_res.json()["data"]["unread_count"], 0)
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.admin_two,
                is_read=False,
            ).count(),
            2,
        )

    def test_unauthenticated_access_rejected(self):
        self.client.credentials()
        self.assertEqual(self.client.get(self.NOTIFICATIONS_URL).status_code, 401)
        self.assertEqual(self.client.patch(self.READ_ALL_URL).status_code, 401)
        self.assertEqual(
            self.client.patch(f"{self.NOTIFICATIONS_URL}1/read/").status_code,
            401,
        )
