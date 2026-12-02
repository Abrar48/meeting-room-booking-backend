from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Team, User
from bookings.models import Booking, BookingAuditLog


class AdminAuditLogTests(APITestCase):
    URL = "/api/admin/audit-logs/"

    @classmethod
    def setUpTestData(cls):
        cls.eng_team = Team.objects.create(name="Audit Eng Team")
        cls.mkt_team = Team.objects.create(name="Audit Mkt Team")

        cls.admin1 = User.objects.create_user(
            username="audit_admin1",
            email="audit_admin1@example.com",
            password="AdminPassword123!",
            first_name="System",
            last_name="Admin",
            role=User.Role.ADMIN,
        )
        cls.admin2 = User.objects.create_user(
            username="audit_admin2",
            email="audit_admin2@example.com",
            password="AdminPassword123!",
            first_name="Second",
            last_name="Admin",
            role=User.Role.ADMIN,
        )
        cls.member = User.objects.create_user(
            username="audit_member",
            email="audit_member@example.com",
            password="MemberPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=cls.eng_team,
        )

    def authenticate(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _create_booking(self, hours_ahead: int, purpose: str, team=None):
        start = timezone.now().replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=hours_ahead,
        )
        end = start + timedelta(hours=1)
        return Booking.objects.create(
            team=team or self.eng_team,
            requester=self.member,
            purpose=purpose,
            start_time=start,
            end_time=end,
            status=Booking.Status.PENDING,
        )

    def test_permissions_and_read_only_enforcement(self):
        self.client.credentials()
        self.assertEqual(self.client.get(self.URL).status_code, 401)

        self.authenticate(self.member)
        self.assertEqual(self.client.get(self.URL).status_code, 403)

        self.authenticate(self.admin1)
        self.assertEqual(self.client.get(self.URL).status_code, 200)
        self.assertEqual(self.client.post(self.URL, {}, format="json").status_code, 405)
        self.assertEqual(self.client.patch(self.URL, {}, format="json").status_code, 405)
        self.assertEqual(self.client.delete(self.URL).status_code, 405)

    def test_empty_results(self):
        self.authenticate(self.admin1)
        res = self.client.get(self.URL)
        self.assertEqual(res.status_code, 200)
        data = res.json()["data"]
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["total_count"], 0)
        self.assertEqual(data["audit_logs"], [])

    def test_booking_decisions_create_audit_logs_and_failed_409_does_not(self):
        b1 = self._create_booking(24, "Alpha Sync")
        b2 = self._create_booking(24, "Conflicting Sync", team=self.mkt_team)
        b3 = self._create_booking(30, "Rejected Sync")

        self.authenticate(self.admin1)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/bookings/{b1.id}/approve/",
                {"decision_note": "Approved alpha"},
                format="json",
            ).status_code,
            200,
        )
        # Conflicting 409 must not create an audit log
        self.assertEqual(
            self.client.patch(
                f"/api/admin/bookings/{b2.id}/approve/",
                {"decision_note": "Should fail"},
                format="json",
            ).status_code,
            409,
        )

        self.authenticate(self.admin2)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/bookings/{b3.id}/reject/",
                {"decision_note": "Room reserved"},
                format="json",
            ).status_code,
            200,
        )

        res = self.client.get(self.URL)
        self.assertEqual(res.status_code, 200)
        data = res.json()["data"]
        self.assertEqual(data["total_count"], 2)
        logs = data["audit_logs"]
        # Newest first: b3 rejected then b1 approved
        self.assertEqual(logs[0]["booking_id"], b3.id)
        self.assertEqual(logs[0]["action"], "REJECTED")
        self.assertEqual(logs[0]["actor"]["username"], "audit_admin2")
        self.assertEqual(logs[1]["booking_id"], b1.id)
        self.assertEqual(logs[1]["action"], "APPROVED")
        self.assertEqual(logs[1]["actor"]["username"], "audit_admin1")

        # No sensitive fields exposed
        for item in logs:
            self.assertNotIn("password", item["actor"])
            self.assertNotIn("email", item["actor"])

    def test_pagination_and_combined_filters_with_dhaka_boundaries(self):
        b1 = self._create_booking(24, "Morning Planning")
        b2 = self._create_booking(28, "Evening Review", team=self.mkt_team)

        # 2026-12-01 23:30 UTC == 2026-12-02 05:30 Asia/Dhaka
        dhaka_next_day_utc = datetime(2026, 12, 1, 23, 30, tzinfo=dt_timezone.utc)
        prev_day_utc = datetime(2026, 12, 1, 10, 0, tzinfo=dt_timezone.utc)

        log1 = BookingAuditLog.objects.create(
            booking=b1,
            actor=self.admin1,
            action=BookingAuditLog.Action.APPROVED,
            previous_status=Booking.Status.PENDING,
            new_status=Booking.Status.APPROVED,
            reason="Day 1",
        )
        BookingAuditLog.objects.filter(id=log1.id).update(created_at=prev_day_utc)

        log2 = BookingAuditLog.objects.create(
            booking=b2,
            actor=None,  # Nullable actor test
            action=BookingAuditLog.Action.CANCELLED,
            previous_status=Booking.Status.APPROVED,
            new_status=Booking.Status.CANCELLED,
            reason="Dhaka boundary test",
        )
        BookingAuditLog.objects.filter(id=log2.id).update(
            created_at=dhaka_next_day_utc,
        )

        self.authenticate(self.admin1)
        # Pagination: limit=1, offset=0 then offset=1
        p1 = self.client.get(f"{self.URL}?limit=1&offset=0").json()["data"]
        p2 = self.client.get(f"{self.URL}?limit=1&offset=1").json()["data"]
        self.assertEqual(p1["total_count"], 2)
        self.assertEqual(p1["count"], 1)
        self.assertEqual(p1["audit_logs"][0]["id"], log2.id)
        self.assertIsNone(p1["audit_logs"][0]["actor"])
        self.assertEqual(p2["audit_logs"][0]["id"], log1.id)

        # Dhaka date boundary filter for 2026-12-02 must include log2 (23:30 UTC on Dec 1)
        dhaka_res = self.client.get(
            f"{self.URL}?start_date=2026-12-02&end_date=2026-12-02&action=CANCELLED&search=Evening",
        )
        self.assertEqual(dhaka_res.status_code, 200)
        dhaka_data = dhaka_res.json()["data"]
        self.assertEqual(dhaka_data["total_count"], 1)
        self.assertEqual(dhaka_data["audit_logs"][0]["id"], log2.id)

        # Combined actor_id + booking_id filter
        act_res = self.client.get(
            f"{self.URL}?actor_id={self.admin1.id}&booking_id={b1.id}",
        )
        self.assertEqual(act_res.status_code, 200)
        self.assertEqual(act_res.json()["data"]["total_count"], 1)
        self.assertEqual(act_res.json()["data"]["audit_logs"][0]["id"], log1.id)

    def test_invalid_filter_parameters_return_400(self):
        self.authenticate(self.admin1)
        for bad_query in [
            "?action=INVALID",
            "?booking_id=abc",
            "?actor_id=0",
            "?start_date=2026-13-40",
            "?end_date=bad-date",
            "?start_date=2026-12-10&end_date=2026-12-01",
            "?limit=999",
            "?offset=-1",
        ]:
            res = self.client.get(f"{self.URL}{bad_query}")
            self.assertEqual(res.status_code, 400, msg=bad_query)
