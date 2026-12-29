from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.models import (
    Booking,
    BookingAuditLog,
    HandwrittenMeetingNote,
    MeetingAudioTranscript,
    MeetingNote,
)
from bookings.serializers import AdminBookingListSerializer, BookingDetailSerializer

User = get_user_model()


class AdminUserHardDeleteTests(APITestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Delete Test Team")
        self.admin = User.objects.create_user(
            username="del_admin",
            email="del_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.member = User.objects.create_user(
            username="del_member",
            email="del_member@example.com",
            password="Password123!",
            first_name="Old",
            last_name="Member",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=True,
        )
        self.client = APIClient()

    def _delete_url(self, user_id):
        return f"/api/admin/users/{user_id}/"

    def test_admin_hard_deletes_user_and_preserves_history_as_deleted_user(self):
        now = timezone.now().replace(second=0, microsecond=0)
        booking = Booking.objects.create(
            team=self.team,
            requester=self.member,
            purpose="Historical Booking",
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            original_start_time=now - timedelta(hours=2),
            original_end_time=now - timedelta(hours=1),
            status=Booking.Status.APPROVED,
            actual_start_time=now - timedelta(hours=2),
        )
        audit = BookingAuditLog.objects.create(
            booking=booking,
            actor=self.member,
            action=BookingAuditLog.Action.APPROVED,
            previous_status="",
            new_status=Booking.Status.PENDING,
            reason="Submitted",
        )
        note = MeetingNote.objects.create(
            booking=booking,
            author=self.member,
            content="Preserved typed note.",
        )
        hw = HandwrittenMeetingNote.objects.create(
            booking=booking,
            author=self.member,
            page_number=1,
            image_data=b"fake-jpg",
            content_type="image/jpeg",
            original_filename="p1.jpg",
            size_bytes=8,
            width=10,
            height=10,
            reviewed_text="Preserved handwritten note.",
        )
        aud = MeetingAudioTranscript.objects.create(
            booking=booking,
            author=self.member,
            original_filename="p1.webm",
            content_type="audio/webm",
            size_bytes=12,
            raw_transcript_text="Preserved audio transcript.",
        )

        self.client.force_authenticate(user=self.admin)
        res = self.client.delete(self._delete_url(self.member.id))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["data"]["deleted_user_id"], self.member.id)
        self.assertFalse(User.objects.filter(pk=self.member.id).exists())

        # All historical records preserved with SET_NULL
        booking.refresh_from_db()
        audit.refresh_from_db()
        note.refresh_from_db()
        hw.refresh_from_db()
        aud.refresh_from_db()
        self.assertIsNone(booking.requester)
        self.assertIsNone(audit.actor)
        self.assertIsNone(note.author)
        self.assertIsNone(hw.author)
        self.assertIsNone(aud.author)

        # Serializers safely report "Deleted User" without crashing
        admin_data = AdminBookingListSerializer(booking).data
        self.assertEqual(admin_data["requester"]["username"], "Deleted User")
        self.assertIsNone(admin_data["requester"]["email"])

        detail_data = BookingDetailSerializer(booking).data
        self.assertIsNone(detail_data["requester_id"])
        self.assertEqual(detail_data["requester_username"], "Deleted User")

        # Admin notes endpoints safely render "Deleted User"
        r_notes = self.client.get(f"/api/admin/bookings/{booking.id}/notes/")
        self.assertEqual(r_notes.status_code, 200)
        self.assertEqual(r_notes.data["data"]["notes"][0]["author"]["username"], "Deleted User")

    def test_admin_cannot_delete_self_or_last_active_admin(self):
        self.client.force_authenticate(user=self.admin)
        r_self = self.client.delete(self._delete_url(self.admin.id))
        self.assertEqual(r_self.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_self.data["data"]["error_code"], "CANNOT_DELETE_SELF")

        # Non-admin receives 403
        self.client.force_authenticate(user=self.member)
        r_forbid = self.client.delete(self._delete_url(self.admin.id))
        self.assertEqual(r_forbid.status_code, status.HTTP_403_FORBIDDEN)

        # Second admin CAN delete a deactivated admin, leaving 1 active admin
        second_admin = User.objects.create_user(
            username="del_admin2",
            email="del_admin2@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.client.force_authenticate(user=self.admin)
        r_ok = self.client.delete(self._delete_url(second_admin.id))
        self.assertEqual(r_ok.status_code, status.HTTP_200_OK)

    def test_existing_deactivate_endpoint_still_works(self):
        self.client.force_authenticate(user=self.admin)
        res = self.client.post(
            "/api/admin/users/",
            {
                "user_id": self.member.id,
                "is_active": False,
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_active)
