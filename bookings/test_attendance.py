from datetime import timedelta

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Team, User
from bookings.models import Booking, BookingAuditLog, MeetingAttendance


class MeetingAttendanceTests(APITestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Attendance Team A")
        self.team_b = Team.objects.create(name="Attendance Team B")

        self.admin = User.objects.create_user(
            username="att_admin",
            email="att_admin@example.com",
            password="StrongPassword123!",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.member_starter = User.objects.create_user(
            username="att_starter",
            email="att_starter@example.com",
            password="StrongPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            first_name="Starter",
            last_name="One",
        )
        self.member_peer = User.objects.create_user(
            username="att_peer",
            email="att_peer@example.com",
            password="StrongPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            first_name="Peer",
            last_name="Two",
        )
        self.member_inactive = User.objects.create_user(
            username="att_inactive",
            email="att_inactive@example.com",
            password="StrongPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=False,
        )
        self.member_other_team = User.objects.create_user(
            username="att_other",
            email="att_other@example.com",
            password="StrongPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
        )

        now = timezone.now()
        self.booking = Booking.objects.create(
            team=self.team_a,
            requester=self.member_starter,
            purpose="Weekly Sync",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(minutes=55),
            original_start_time=now - timedelta(minutes=5),
            original_end_time=now + timedelta(minutes=55),
            status=Booking.Status.APPROVED,
        )

    def _start_meeting_as_starter(self):
        self.client.force_authenticate(user=self.member_starter)
        resp = self.client.post(f"/api/bookings/{self.booking.id}/start/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.booking.refresh_from_db()
        return resp

    def test_start_meeting_auto_seeds_active_team_members_and_marks_starter_present(self):
        # Before start, my_attendance_status is None
        self.client.force_authenticate(user=self.member_starter)
        before_resp = self.client.get("/api/bookings/my-requests/")
        self.assertEqual(before_resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(before_resp.data["data"]["requests"][0]["my_attendance_status"])

        self._start_meeting_as_starter()

        attendances = list(
            MeetingAttendance.objects.filter(booking=self.booking).order_by("user_id")
        )
        # Inactive user must NOT be seeded
        self.assertEqual(len(attendances), 2)
        by_user = {att.user_id: att for att in attendances}

        starter_att = by_user[self.member_starter.id]
        self.assertEqual(starter_att.status, MeetingAttendance.Status.PRESENT)
        self.assertIsNotNone(starter_att.checked_in_at)
        self.assertEqual(starter_att.marked_by_id, self.member_starter.id)

        peer_att = by_user[self.member_peer.id]
        self.assertEqual(peer_att.status, MeetingAttendance.Status.ABSENT)
        self.assertIsNone(peer_att.checked_in_at)

        self.assertNotIn(self.member_inactive.id, by_user)

        # my_attendance_status reflects each member's own status
        after_starter = self.client.get("/api/bookings/my-requests/")
        self.assertEqual(
            after_starter.data["data"]["requests"][0]["my_attendance_status"],
            "PRESENT",
        )
        self.client.force_authenticate(user=self.member_peer)
        after_peer = self.client.get("/api/bookings/my-requests/")
        self.assertEqual(
            after_peer.data["data"]["requests"][0]["my_attendance_status"],
            "ABSENT",
        )

    def test_self_check_in_flow_and_idempotency(self):
        # Cannot check in before meeting starts
        self.client.force_authenticate(user=self.member_peer)
        early_resp = self.client.post(f"/api/bookings/{self.booking.id}/check-in/")
        self.assertEqual(early_resp.status_code, status.HTTP_400_BAD_REQUEST)

        self._start_meeting_as_starter()

        # Cross-team member blocked
        self.client.force_authenticate(user=self.member_other_team)
        cross_resp = self.client.post(f"/api/bookings/{self.booking.id}/check-in/")
        self.assertEqual(cross_resp.status_code, status.HTTP_403_FORBIDDEN)

        # Peer checks in themselves
        self.client.force_authenticate(user=self.member_peer)
        checkin_resp = self.client.post(f"/api/bookings/{self.booking.id}/check-in/")
        self.assertEqual(checkin_resp.status_code, status.HTTP_200_OK)
        first_checked_in_at = checkin_resp.data["data"]["attendance"]["checked_in_at"]
        self.assertEqual(checkin_resp.data["data"]["attendance"]["status"], "PRESENT")
        self.assertIsNotNone(first_checked_in_at)

        # Idempotent repeat check-in keeps original checked_in_at
        repeat_resp = self.client.post(f"/api/bookings/{self.booking.id}/check-in/")
        self.assertEqual(repeat_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            repeat_resp.data["data"]["attendance"]["checked_in_at"],
            first_checked_in_at,
        )

        # Cannot check in after meeting finishes
        self.client.force_authenticate(user=self.member_starter)
        finish_resp = self.client.post(f"/api/bookings/{self.booking.id}/finish/")
        self.assertEqual(finish_resp.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(user=self.member_peer)
        after_finish_resp = self.client.post(
            f"/api/bookings/{self.booking.id}/check-in/"
        )
        self.assertEqual(after_finish_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_admin_starter_cannot_view_or_modify_other_member_attendance(self):
        self._start_meeting_as_starter()

        self.client.force_authenticate(user=self.member_starter)

        # Cannot spoof user_id on check-in endpoint
        spoof_resp = self.client.post(
            f"/api/bookings/{self.booking.id}/check-in/",
            {"user_id": self.member_peer.id},
            format="json",
        )
        self.assertEqual(spoof_resp.status_code, status.HTTP_403_FORBIDDEN)
        peer_att = MeetingAttendance.objects.get(
            booking=self.booking, user=self.member_peer
        )
        self.assertEqual(peer_att.status, MeetingAttendance.Status.ABSENT)

        # Cannot access admin attendance list
        list_resp = self.client.get(
            f"/api/admin/bookings/{self.booking.id}/attendance/"
        )
        self.assertEqual(list_resp.status_code, status.HTTP_403_FORBIDDEN)

        # Cannot modify peer attendance via admin PATCH endpoint
        patch_resp = self.client.patch(
            f"/api/admin/bookings/{self.booking.id}/attendance/{self.member_peer.id}/",
            {"status": "PRESENT"},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_list_and_override_attendance_post_meeting_with_audit_log(self):
        self._start_meeting_as_starter()

        # Finish early so status becomes EARLY_FINISHED
        self.client.force_authenticate(user=self.member_starter)
        finish_resp = self.client.post(f"/api/bookings/{self.booking.id}/finish/")
        self.assertEqual(finish_resp.status_code, status.HTTP_200_OK)

        # Admin lists attendance
        self.client.force_authenticate(user=self.admin)
        list_resp = self.client.get(
            f"/api/admin/bookings/{self.booking.id}/attendance/"
        )
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(list_resp.data["data"]["count"], 2)

        # Admin marks peer PRESENT after meeting finished early
        patch_present = self.client.patch(
            f"/api/admin/bookings/{self.booking.id}/attendance/{self.member_peer.id}/",
            {"status": "PRESENT"},
            format="json",
        )
        self.assertEqual(patch_present.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_present.data["data"]["attendance"]["status"], "PRESENT")
        self.assertIsNotNone(patch_present.data["data"]["attendance"]["checked_in_at"])
        self.assertEqual(
            patch_present.data["data"]["attendance"]["marked_by"]["id"],
            self.admin.id,
        )

        # Admin toggles peer back to ABSENT
        patch_absent = self.client.patch(
            f"/api/admin/bookings/{self.booking.id}/attendance/{self.member_peer.id}/",
            {"status": "ABSENT"},
            format="json",
        )
        self.assertEqual(patch_absent.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_absent.data["data"]["attendance"]["status"], "ABSENT")
        self.assertIsNone(patch_absent.data["data"]["attendance"]["checked_in_at"])

        # Audit logs recorded both admin updates
        audit_logs = BookingAuditLog.objects.filter(
            booking=self.booking,
            action=BookingAuditLog.Action.ATTENDANCE_UPDATED,
        )
        self.assertEqual(audit_logs.count(), 2)
        self.assertEqual(audit_logs.first().actor_id, self.admin.id)

        # Invalid status rejected
        bad_resp = self.client.patch(
            f"/api/admin/bookings/{self.booking.id}/attendance/{self.member_peer.id}/",
            {"status": "LATE"},
            format="json",
        )
        self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_deleted_user_attendance_history_preserved(self):
        self._start_meeting_as_starter()
        self.member_peer.delete()

        self.client.force_authenticate(user=self.admin)
        list_resp = self.client.get(
            f"/api/admin/bookings/{self.booking.id}/attendance/"
        )
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        usernames = [item["username"] for item in list_resp.data["data"]["attendances"]]
        self.assertIn("Deleted User", usernames)

    def test_same_team_non_requester_can_start_meeting_and_other_team_is_blocked(self):
        # Other team member blocked with 403 and updated message
        self.client.force_authenticate(user=self.member_other_team)
        blocked_resp = self.client.post(f"/api/bookings/{self.booking.id}/start/")
        self.assertEqual(blocked_resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            blocked_resp.data["message"],
            "Only a member of this team or an administrator can start this meeting.",
        )

        # Same-team non-requester sees can_start=True in current-meeting
        self.client.force_authenticate(user=self.member_peer)
        current_resp = self.client.get("/api/bookings/current-meeting/")
        self.assertEqual(current_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(current_resp.data["data"]["active_meeting"]["can_start"])

        # Same-team non-requester starts meeting successfully
        start_resp = self.client.post(f"/api/bookings/{self.booking.id}/start/")
        self.assertEqual(start_resp.status_code, status.HTTP_200_OK)

        # Peer (starter) is PRESENT, original requester is ABSENT
        peer_att = MeetingAttendance.objects.get(
            booking=self.booking, user=self.member_peer
        )
        starter_att = MeetingAttendance.objects.get(
            booking=self.booking, user=self.member_starter
        )
        self.assertEqual(peer_att.status, MeetingAttendance.Status.PRESENT)
        self.assertIsNotNone(peer_att.checked_in_at)
        self.assertEqual(peer_att.marked_by_id, self.member_peer.id)
        self.assertEqual(starter_att.status, MeetingAttendance.Status.ABSENT)

    def test_non_requester_teammate_can_extend_and_finish_with_actor_tracking(self):
        # Peer (not original requester) starts the meeting
        self.client.force_authenticate(user=self.member_peer)
        start_resp = self.client.post(f"/api/bookings/{self.booking.id}/start/")
        self.assertEqual(start_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            start_resp.data["data"]["booking"]["started_by"]["id"],
            self.member_peer.id,
        )

        # Other team is blocked (403) on extend and finish
        self.client.force_authenticate(user=self.member_other_team)
        ext_blocked = self.client.post(
            f"/api/bookings/{self.booking.id}/extensions/",
            {"requested_minutes": 10, "note": "Need more time"},
            format="json",
        )
        self.assertEqual(ext_blocked.status_code, status.HTTP_403_FORBIDDEN)
        fin_blocked = self.client.post(f"/api/bookings/{self.booking.id}/finish/")
        self.assertEqual(fin_blocked.status_code, status.HTTP_403_FORBIDDEN)

        # Peer requests extension (records requester = peer)
        self.client.force_authenticate(user=self.member_peer)
        ext_resp = self.client.post(
            f"/api/bookings/{self.booking.id}/extensions/",
            {"requested_minutes": 10, "note": "Wrap up discussion"},
            format="json",
        )
        self.assertEqual(ext_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            ext_resp.data["data"]["extension"]["requested_by_id"],
            self.member_peer.id,
        )
        self.assertEqual(
            ext_resp.data["data"]["booking"]["latest_extension_requested_by"]["id"],
            self.member_peer.id,
        )

        # Peer finishes meeting (records finished_by = peer)
        fin_resp = self.client.post(f"/api/bookings/{self.booking.id}/finish/")
        self.assertEqual(fin_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            fin_resp.data["data"]["booking"]["started_by"]["id"],
            self.member_peer.id,
        )
        self.assertEqual(
            fin_resp.data["data"]["booking"]["finished_by"]["id"],
            self.member_peer.id,
        )
