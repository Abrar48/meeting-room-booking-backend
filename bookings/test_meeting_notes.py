from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, close_old_connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.lifecycle_services import (
    finish_meeting,
    request_meeting_extension,
    start_meeting,
)
from bookings.models import Booking, MeetingNote

User = get_user_model()


class MeetingNotesTests(APITestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Notes Team Alpha")
        self.team_b = Team.objects.create(name="Notes Team Beta")

        self.member_a1 = User.objects.create_user(
            username="notes_a1",
            email="notes_a1@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=True,
            first_name="Alice",
            last_name="Rahman",
        )
        self.member_a2 = User.objects.create_user(
            username="notes_a2",
            email="notes_a2@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=True,
            first_name="Bob",
            last_name="Khan",
        )
        self.member_b1 = User.objects.create_user(
            username="notes_b1",
            email="notes_b1@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
            is_active=True,
        )
        self.inactive_a = User.objects.create_user(
            username="notes_inactive",
            email="notes_inactive@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=False,
        )
        self.admin = User.objects.create_user(
            username="notes_admin",
            email="notes_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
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
        team=None,
        requester=None,
        start=None,
        end=None,
        status_val=Booking.Status.APPROVED,
        actual_start=None,
        actual_finish=None,
        released_early=False,
        purpose="Quarterly Review",
    ):
        t0 = start or self._today_dhaka_midday()
        t1 = end or (t0 + timedelta(hours=1))
        return Booking.objects.create(
            team=team or self.team_a,
            requester=requester or self.member_a1,
            purpose=purpose,
            notes="Separate booking notes field",
            start_time=t0,
            end_time=t1,
            original_start_time=t0,
            original_end_time=t1,
            status=status_val,
            actual_start_time=actual_start,
            actual_finish_time=actual_finish,
            released_early=released_early,
        )

    def _auth(self, user):
        self.client.force_authenticate(user=user)

    def test_create_unicode_independent_notes_autosave_clear_and_db_uniqueness(self):
        t0 = self._today_dhaka_midday()
        booking = self._make_booking(start=t0, end=t0 + timedelta(hours=1))
        start_meeting(booking_id=booking.id, actor=self.member_a1, now=t0)

        # GET empty state first
        self._auth(self.member_a1)
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            r_empty = self.client.get(f"/api/bookings/{booking.id}/notes/me/")
        self.assertEqual(r_empty.status_code, status.HTTP_200_OK)
        self.assertEqual(r_empty.headers.get("Cache-Control"), "private, no-store")
        self.assertIsNone(r_empty.data["data"]["note"])
        self.assertTrue(r_empty.data["data"]["eligibility"]["can_edit"])
        self.assertEqual(r_empty.data["data"]["eligibility"]["phase"], "IN_PROGRESS")

        # PUT creates Bengali + English note (rev 1) without altering Booking.notes
        bn_en_text = "Backend API testing বৃহস্পতিবার শেষ করতে হবে।\nNo schema changes required."
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            r_create = self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": bn_en_text, "expected_revision": 0},
                format="json",
            )
        self.assertEqual(r_create.status_code, status.HTTP_201_CREATED)
        note_a1 = r_create.data["data"]["note"]
        self.assertEqual(note_a1["content"], bn_en_text)
        self.assertEqual(note_a1["revision"], 1)
        booking.refresh_from_db()
        self.assertEqual(booking.notes, "Separate booking notes field")

        # Same-team peer sees empty own note (isolated!) and saves independent note
        self._auth(self.member_a2)
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=6)):
            r_peer_get = self.client.get(f"/api/bookings/{booking.id}/notes/me/")
            self.assertIsNone(r_peer_get.data["data"]["note"])
            r_peer_put = self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": "Peer private draft: UI review ready."},
                format="json",
            )
        self.assertEqual(r_peer_put.status_code, status.HTTP_201_CREATED)
        self.assertEqual(MeetingNote.objects.filter(booking=booking).count(), 2)

        # Repeated autosave update increments revision without duplicates
        self._auth(self.member_a1)
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=8)):
            r_upd = self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": bn_en_text + "\nUpdated line.", "expected_revision": 1},
                format="json",
            )
        self.assertEqual(r_upd.status_code, status.HTTP_200_OK)
        self.assertEqual(r_upd.data["data"]["note"]["revision"], 2)

        # Stale revision returns 409 Conflict instead of overwriting
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=9)):
            r_stale = self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": "Stale overwrite attempt", "expected_revision": 1},
                format="json",
            )
        self.assertEqual(r_stale.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r_stale.data["data"]["current_revision"], 2)
        self.assertIn("Updated line.", MeetingNote.objects.get(id=note_a1["id"]).content)

        # Empty-note clearing preserves row & authorship while incrementing revision
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=10)):
            r_clear = self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": "", "expected_revision": 2},
                format="json",
            )
        self.assertEqual(r_clear.status_code, status.HTTP_200_OK)
        self.assertEqual(r_clear.data["data"]["note"]["content"], "")
        self.assertEqual(r_clear.data["data"]["note"]["revision"], 3)
        self.assertEqual(
            MeetingNote.objects.filter(booking=booking, author=self.member_a1).count(),
            1,
        )

        # Database unique constraint prevents duplicate (booking, author)
        with self.assertRaises(IntegrityError):
            MeetingNote.objects.create(booking=booking, author=self.member_a1, content="dup")

    @override_settings(MEETING_NOTES_MAX_LENGTH=50)
    def test_validation_oversized_content_and_mass_assignment_blocked(self):
        t0 = self._today_dhaka_midday()
        booking = self._make_booking(start=t0, end=t0 + timedelta(hours=1), actual_start=t0)
        self._auth(self.member_a1)

        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            r_big = self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": "x" * 51},
                format="json",
            )
            self.assertEqual(r_big.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertFalse(MeetingNote.objects.filter(booking=booking).exists())

            r_mass = self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {
                    "content": "Valid note",
                    "author": self.member_a2.id,
                    "author_id": self.member_a2.id,
                    "booking": booking.id,
                    "booking_id": booking.id,
                    "team": self.team_b.id,
                    "team_id": self.team_b.id,
                    "created_at": t0.isoformat(),
                    "updated_at": t0.isoformat(),
                },
                format="json",
            )
            self.assertEqual(r_mass.status_code, status.HTTP_400_BAD_REQUEST)
            for key in (
                "author",
                "author_id",
                "booking",
                "booking_id",
                "team",
                "team_id",
                "created_at",
                "updated_at",
            ):
                self.assertIn(key, r_mass.data["data"])

    def test_lifecycle_eligibility_early_start_extension_grace_period_and_read_only_after(self):
        t0 = self._today_dhaka_midday()
        # Pending, Rejected, Cancelled, Expired, Unstarted, NOT_ATTENDED -> rejected
        for st in (
            Booking.Status.PENDING,
            Booking.Status.REJECTED,
            Booking.Status.CANCELLED,
            Booking.Status.EXPIRED,
        ):
            b = self._make_booking(start=t0, end=t0 + timedelta(hours=1), status_val=st)
            self._auth(self.member_a1)
            r = self.client.put(
                f"/api/bookings/{b.id}/notes/me/",
                {"content": "Blocked"},
                format="json",
            )
            self.assertEqual(r.status_code, status.HTTP_409_CONFLICT)

        # Approved unstarted
        b_unstarted = self._make_booking(start=t0, end=t0 + timedelta(hours=1))
        self._auth(self.member_a1)
        r_unstarted = self.client.put(
            f"/api/bookings/{b_unstarted.id}/notes/me/",
            {"content": "Too early"},
            format="json",
        )
        self.assertEqual(r_unstarted.status_code, status.HTTP_409_CONFLICT)

        # NOT_ATTENDED (past end, never started)
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(hours=2)):
            r_na = self.client.put(
                f"/api/bookings/{b_unstarted.id}/notes/me/",
                {"content": "Never attended"},
                format="json",
            )
        self.assertEqual(r_na.status_code, status.HTTP_409_CONFLICT)

        # Smart Early Start allows notes immediately once started
        b_early = self._make_booking(start=t0 + timedelta(hours=3), end=t0 + timedelta(hours=4))
        start_meeting(booking_id=b_early.id, actor=self.member_a1, now=t0 + timedelta(hours=2))
        with patch(
            "bookings.note_views.timezone.now",
            return_value=t0 + timedelta(hours=2, minutes=5),
        ):
            r_early = self.client.put(
                f"/api/bookings/{b_early.id}/notes/me/",
                {"content": "Started early note"},
                format="json",
            )
        self.assertEqual(r_early.status_code, status.HTTP_201_CREATED)

        # Extension pushes natural completion grace period forward
        request_meeting_extension(
            booking_id=b_early.id,
            actor=self.member_a1,
            requested_minutes=15,
            note="More time",
            now=t0 + timedelta(hours=3, minutes=50),
        )
        b_early.refresh_from_db()
        with patch(
            "bookings.note_views.timezone.now",
            return_value=t0 + timedelta(hours=4, minutes=30),
        ):
            r_ext_grace = self.client.put(
                f"/api/bookings/{b_early.id}/notes/me/",
                {"content": "Still in grace period after extension", "expected_revision": 1},
                format="json",
            )
        self.assertEqual(r_ext_grace.status_code, status.HTTP_200_OK)
        self.assertEqual(r_ext_grace.data["data"]["eligibility"]["phase"], "GRACE_PERIOD")

        # After natural grace period (end + 30m) closes -> write blocked, read still allowed!
        with patch(
            "bookings.note_views.timezone.now",
            return_value=t0 + timedelta(hours=4, minutes=46),
        ):
            r_closed_put = self.client.put(
                f"/api/bookings/{b_early.id}/notes/me/",
                {"content": "Too late", "expected_revision": 2},
                format="json",
            )
            r_closed_get = self.client.get(f"/api/bookings/{b_early.id}/notes/me/")
        self.assertEqual(r_closed_put.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r_closed_get.status_code, status.HTTP_200_OK)
        self.assertFalse(r_closed_get.data["data"]["eligibility"]["can_edit"])
        self.assertEqual(
            r_closed_get.data["data"]["note"]["content"],
            "Still in grace period after extension",
        )

        # Early finish starts grace period from actual_finish_time
        b_ef = self._make_booking(start=t0 + timedelta(hours=6), end=t0 + timedelta(hours=7))
        start_meeting(booking_id=b_ef.id, actor=self.member_a1, now=t0 + timedelta(hours=6))
        finish_at = t0 + timedelta(hours=6, minutes=15)
        finish_meeting(booking_id=b_ef.id, actor=self.member_a1, now=finish_at)
        with patch(
            "bookings.note_views.timezone.now",
            return_value=finish_at + timedelta(minutes=25),
        ):
            self.assertEqual(
                self.client.put(
                    f"/api/bookings/{b_ef.id}/notes/me/",
                    {"content": "Saved during early-finish grace"},
                    format="json",
                ).status_code,
                status.HTTP_201_CREATED,
            )
        with patch(
            "bookings.note_views.timezone.now",
            return_value=finish_at + timedelta(minutes=31),
        ):
            self.assertEqual(
                self.client.put(
                    f"/api/bookings/{b_ef.id}/notes/me/",
                    {"content": "Past early-finish grace", "expected_revision": 1},
                    format="json",
                ).status_code,
                status.HTTP_409_CONFLICT,
            )

    def test_security_rbac_inactive_team_change_admin_readonly_and_no_leakage(self):
        t0 = self._today_dhaka_midday()
        booking = self._make_booking(start=t0, end=t0 + timedelta(hours=1), actual_start=t0)

        # Anonymous blocked
        self.client.force_authenticate(user=None)
        self.assertEqual(
            self.client.get(f"/api/bookings/{booking.id}/notes/me/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.get(f"/api/admin/bookings/{booking.id}/notes/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Inactive user JWT blocked (token issued before deactivation)
        self.inactive_a.is_active = True
        self.inactive_a.save(update_fields=["is_active"])
        login_res = self.client.post(
            "/api/auth/login/",
            {"username": "notes_inactive", "password": "Password123!"},
            format="json",
        )
        access = login_res.data["data"]["access_token"]
        self.inactive_a.is_active = False
        self.inactive_a.save(update_fields=["is_active"])
        jwt_client = APIClient()
        jwt_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(
            jwt_client.get(f"/api/bookings/{booking.id}/notes/me/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Team A members save notes
        self._auth(self.member_a1)
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": "Alpha secret note A1"},
                format="json",
            )
        self._auth(self.member_a2)
        with patch("bookings.note_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": "Alpha secret note A2"},
                format="json",
            )

        # Cross-team member blocked on member & admin endpoints
        self._auth(self.member_b1)
        self.assertEqual(
            self.client.get(f"/api/bookings/{booking.id}/notes/me/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.put(
                f"/api/bookings/{booking.id}/notes/me/",
                {"content": "Cross team hijack"},
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.get(f"/api/admin/bookings/{booking.id}/notes/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Team membership change immediately revokes historical access
        self.member_a2.team = self.team_b
        self.member_a2.save(update_fields=["team"])
        self._auth(self.member_a2)
        self.assertEqual(
            self.client.get(f"/api/bookings/{booking.id}/notes/me/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Notes never leak through public availability or global live meeting status
        with patch("bookings.lifecycle_views.timezone.now", return_value=t0 + timedelta(minutes=5)):
            self._auth(self.member_b1)
            cm = self.client.get("/api/bookings/current-meeting/")
            pub = self.client.get("/api/public/room-availability/")
        self.assertNotIn("Alpha secret note", str(cm.data))
        self.assertNotIn("Alpha secret note", str(pub.data))

        # Admin read-only endpoint returns all notes with authorship & count
        self._auth(self.admin)
        r_admin = self.client.get(f"/api/admin/bookings/{booking.id}/notes/")
        self.assertEqual(r_admin.status_code, status.HTTP_200_OK)
        self.assertEqual(r_admin.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(r_admin.data["data"]["total_count"], 2)
        self.assertEqual(r_admin.data["data"]["count"], 2)
        # Admin endpoint is read-only
        self.assertEqual(
            self.client.put(
                f"/api/admin/bookings/{booking.id}/notes/",
                {},
                format="json",
            ).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )


class MeetingNotesConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Notes Concurrent Team")
        self.member = User.objects.create_user(
            username="notes_conc_user",
            email="notes_conc_user@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=True,
        )
        now = timezone.now().replace(second=0, microsecond=0)
        self.booking = Booking.objects.create(
            team=self.team,
            requester=self.member,
            purpose="Concurrent Notes Test",
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(minutes=55),
            original_start_time=now - timedelta(minutes=5),
            original_end_time=now + timedelta(minutes=55),
            status=Booking.Status.APPROVED,
            actual_start_time=now - timedelta(minutes=5),
        )

    def test_concurrent_initial_puts_create_single_row_and_reject_second(self):
        def save(label):
            close_old_connections()
            c = APIClient()
            c.force_authenticate(user=self.member)
            try:
                return c.put(
                    f"/api/bookings/{self.booking.id}/notes/me/",
                    {"content": f"Note from {label}", "expected_revision": 0},
                    format="json",
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(save, ["tab1", "tab2"]))

        self.assertEqual(statuses, [201, 409])
        self.assertEqual(
            MeetingNote.objects.filter(booking=self.booking, author=self.member).count(),
            1,
        )

    def test_concurrent_note_write_during_booking_cancellation(self):
        def write_note():
            close_old_connections()
            c = APIClient()
            c.force_authenticate(user=self.member)
            try:
                return c.put(
                    f"/api/bookings/{self.booking.id}/notes/me/",
                    {"content": "During cancel race", "expected_revision": 0},
                    format="json",
                ).status_code
            finally:
                close_old_connections()

        def cancel_booking():
            close_old_connections()
            from django.db import transaction

            try:
                with transaction.atomic():
                    b = Booking.objects.select_for_update().get(pk=self.booking.id)
                    b.status = Booking.Status.CANCELLED
                    b.save(update_fields=["status"])
                return 200
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_note = pool.submit(write_note)
            f_cancel = pool.submit(cancel_booking)
            note_status = f_note.result()
            cancel_status = f_cancel.result()

        self.assertEqual(cancel_status, 200)
        self.assertIn(note_status, (201, 409))
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.Status.CANCELLED)
        # Either note committed before cancel (1 row) or blocked cleanly after cancel (0 rows)
        self.assertIn(MeetingNote.objects.filter(booking=self.booking).count(), (0, 1))
        # Subsequent write MUST be rejected now that booking is CANCELLED
        c = APIClient()
        c.force_authenticate(user=self.member)
        r_after = c.put(
            f"/api/bookings/{self.booking.id}/notes/me/",
            {"content": "After cancel", "expected_revision": 0},
            format="json",
        )
        self.assertEqual(r_after.status_code, status.HTTP_409_CONFLICT)
