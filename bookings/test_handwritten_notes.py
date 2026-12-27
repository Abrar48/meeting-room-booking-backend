import io
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.models import Booking, HandwrittenMeetingNote
from bookings.summary_services import collect_source_notes

User = get_user_model()


def _make_image_bytes(fmt="JPEG", size=(240, 160), color=(255, 255, 255), exif_orient=None):
    mode = "RGBA" if fmt == "PNG" else "RGB"
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    if fmt == "JPEG" and exif_orient is not None:
        exif = img.getexif()
        exif[274] = exif_orient  # Orientation tag
        img.save(buf, format="JPEG", exif=exif.tobytes(), quality=85)
    else:
        img.save(buf, format=fmt)
    return buf.getvalue()


class _HandwrittenBaseMixin:
    def _setup_users(self):
        self.team_a = Team.objects.create(name="HW Team Alpha")
        self.team_b = Team.objects.create(name="HW Team Beta")
        self.admin = User.objects.create_user(
            username="hw_admin",
            email="hw_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.member_a1 = User.objects.create_user(
            username="hw_a1",
            email="hw_a1@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=True,
        )
        self.member_a2 = User.objects.create_user(
            username="hw_a2",
            email="hw_a2@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=True,
        )
        self.member_b1 = User.objects.create_user(
            username="hw_b1",
            email="hw_b1@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
            is_active=True,
        )

    def _make_active_booking(self, *, team=None, requester=None, started=True):
        now = timezone.now().replace(second=0, microsecond=0)
        return Booking.objects.create(
            team=team or self.team_a,
            requester=requester or self.member_a1,
            purpose="Handwritten Notes Test",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(minutes=50),
            original_start_time=now - timedelta(minutes=10),
            original_end_time=now + timedelta(minutes=50),
            status=Booking.Status.APPROVED,
            actual_start_time=(now - timedelta(minutes=10)) if started else None,
        )


class HandwrittenMeetingNotesTests(_HandwrittenBaseMixin, APITestCase):
    def setUp(self):
        self._setup_users()
        self.client = APIClient()

    def test_upload_jpeg_png_exif_normalization_and_no_image_bytes_in_json(self):
        booking = self._make_active_booking()
        self.client.force_authenticate(user=self.member_a1)

        # JPEG with EXIF Orientation=6 (90 deg rotated -> should transpose w/h and strip EXIF)
        jpg_bytes = _make_image_bytes("JPEG", size=(200, 120), exif_orient=6)
        r_jpg = self.client.post(
            f"/api/bookings/{booking.id}/handwritten-notes/",
            {
                "image": SimpleUploadedFile(
                    "../weird/note.jpg", jpg_bytes, content_type="image/jpeg"
                )
            },
            format="multipart",
        )
        self.assertEqual(r_jpg.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r_jpg.headers.get("Cache-Control"), "private, no-store")
        meta = r_jpg.data["data"]["note"]
        self.assertEqual(meta["page_number"], 1)
        self.assertEqual(meta["content_type"], "image/jpeg")
        self.assertEqual(meta["review_status"], "UNVERIFIED")
        self.assertEqual(meta["ocr_draft_text"], "")
        self.assertEqual(meta["reviewed_text"], "")
        self.assertNotIn("image_data", meta)
        # Orientation 6 swaps 200x120 -> 120x200
        self.assertEqual((meta["width"], meta["height"]), (120, 200))
        self.assertNotIn("/", meta["original_filename"])

        # Stored image has EXIF stripped
        stored = HandwrittenMeetingNote.objects.get(pk=meta["id"])
        with Image.open(io.BytesIO(bytes(stored.image_data))) as saved_img:
            self.assertEqual(len(saved_img.getexif()), 0)

        # PNG upload succeeds
        png_bytes = _make_image_bytes("PNG", size=(150, 100), color=(255, 255, 255, 255))
        r_png = self.client.post(
            f"/api/bookings/{booking.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("page2.png", png_bytes, content_type="image/png")},
            format="multipart",
        )
        self.assertEqual(r_png.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r_png.data["data"]["note"]["page_number"], 2)

        # Image endpoint serves private bytes with safe headers
        r_img = self.client.get(f"/api/bookings/{booking.id}/handwritten-notes/{meta['id']}/image/")
        self.assertEqual(r_img.status_code, 200)
        self.assertEqual(r_img.headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(r_img.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(r_img.headers.get("X-Content-Type-Options"), "nosniff")

    def test_invalid_files_mass_assignment_and_pixel_limit_rejected(self):
        booking = self._make_active_booking()
        self.client.force_authenticate(user=self.member_a1)

        bad_files = [
            SimpleUploadedFile(
                "x.svg", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', "image/svg+xml"
            ),
            SimpleUploadedFile("fake.jpg", b"not an image at all", "image/jpeg"),
            SimpleUploadedFile("evil.jpg", b"<html><script>alert(1)</script></html>", "image/jpeg"),
            SimpleUploadedFile("empty.png", b"", "image/png"),
        ]
        for f in bad_files:
            res = self.client.post(
                f"/api/bookings/{booking.id}/handwritten-notes/",
                {"image": f},
                format="multipart",
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Mass assignment rejected
        jpg = _make_image_bytes("JPEG")
        r_mass = self.client.post(
            f"/api/bookings/{booking.id}/handwritten-notes/",
            {
                "image": SimpleUploadedFile("ok.jpg", jpg, "image/jpeg"),
                "author": self.member_a2.id,
                "review_status": "CONFIRMED",
            },
            format="multipart",
        )
        self.assertEqual(r_mass.status_code, status.HTTP_400_BAD_REQUEST)

        # Oversized pixel limit rejected
        with override_settings(HANDWRITTEN_NOTE_MAX_PIXELS=1000):
            r_px = self.client.post(
                f"/api/bookings/{booking.id}/handwritten-notes/",
                {"image": SimpleUploadedFile("big.jpg", jpg, "image/jpeg")},
                format="multipart",
            )
            self.assertEqual(r_px.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(r_px.data["data"]["error_code"], "IMAGE_TOO_MANY_PIXELS")

        # Max incoming byte limit rejected
        with override_settings(HANDWRITTEN_NOTE_MAX_UPLOAD_BYTES=50):
            r_sz = self.client.post(
                f"/api/bookings/{booking.id}/handwritten-notes/",
                {"image": SimpleUploadedFile("heavy.jpg", jpg, "image/jpeg")},
                format="multipart",
            )
            self.assertEqual(r_sz.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(r_sz.data["data"]["error_code"], "IMAGE_UPLOAD_TOO_LARGE")

        # Default limit is 10 MB; >10 MB rejected with 10 MB message, ~6 MB valid JPEG accepted
        r_list = self.client.get(f"/api/bookings/{booking.id}/handwritten-notes/")
        self.assertEqual(r_list.data["data"]["limits"]["max_upload_bytes"], 10 * 1024 * 1024)
        over_10mb = b"x" * (10 * 1024 * 1024 + 1)
        r_over = self.client.post(
            f"/api/bookings/{booking.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("over10.jpg", over_10mb, "image/jpeg")},
            format="multipart",
        )
        self.assertEqual(r_over.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_over.data["data"]["error_code"], "IMAGE_UPLOAD_TOO_LARGE")
        self.assertIn("10 MB", r_over.data["message"])

        self.assertEqual(HandwrittenMeetingNote.objects.count(), 0)

        # Valid JPEG padded with benign trailing bytes to ~6 MB (>5 MB, <10 MB) is accepted
        jpg_6mb = jpg + (b"\x00" * (6 * 1024 * 1024 - len(jpg)))
        r_6mb = self.client.post(
            f"/api/bookings/{booking.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("six_mb.jpg", jpg_6mb, "image/jpeg")},
            format="multipart",
        )
        self.assertEqual(r_6mb.status_code, status.HTTP_201_CREATED)
        self.assertLessEqual(r_6mb.data["data"]["note"]["size_bytes"], 1 * 1024 * 1024)

    def test_max_pages_enforced_and_eligibility_windows(self):
        # Unstarted booking rejected
        b_unstarted = self._make_active_booking(started=False)
        self.client.force_authenticate(user=self.member_a1)
        jpg = _make_image_bytes("JPEG")
        r_unstarted = self.client.post(
            f"/api/bookings/{b_unstarted.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("p.jpg", jpg, "image/jpeg")},
            format="multipart",
        )
        self.assertEqual(r_unstarted.status_code, status.HTTP_409_CONFLICT)

        # Active booking allows up to 3 pages
        booking = self._make_active_booking()
        for i in range(3):
            res = self.client.post(
                f"/api/bookings/{booking.id}/handwritten-notes/",
                {"image": SimpleUploadedFile(f"p{i}.jpg", jpg, "image/jpeg")},
                format="multipart",
            )
            self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        r_4th = self.client.post(
            f"/api/bookings/{booking.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("p4.jpg", jpg, "image/jpeg")},
            format="multipart",
        )
        self.assertEqual(r_4th.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r_4th.data["data"]["error_code"], "MAX_PAGES_REACHED")

        # After grace period closes -> writes blocked (409), reads allowed (200)
        later = booking.end_time + timedelta(minutes=35)
        with patch("bookings.handwritten_views.timezone.now", return_value=later):
            r_closed_post = self.client.post(
                f"/api/bookings/{booking.id}/handwritten-notes/",
                {"image": SimpleUploadedFile("late.jpg", jpg, "image/jpeg")},
                format="multipart",
            )
            r_closed_get = self.client.get(f"/api/bookings/{booking.id}/handwritten-notes/")
        self.assertEqual(r_closed_post.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r_closed_get.status_code, status.HTTP_200_OK)
        self.assertEqual(r_closed_get.data["data"]["count"], 3)

    def test_manual_review_confirmation_invalidation_revision_and_summary_exclusion(self):
        booking = self._make_active_booking()
        self.client.force_authenticate(user=self.member_a1)
        jpg = _make_image_bytes("JPEG")
        r_up = self.client.post(
            f"/api/bookings/{booking.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("p1.jpg", jpg, "image/jpeg")},
            format="multipart",
        )
        note_id = r_up.data["data"]["note"]["id"]

        # Empty confirmation rejected
        r_empty = self.client.put(
            f"/api/bookings/{booking.id}/handwritten-notes/{note_id}/review/",
            {"reviewed_text": "   ", "confirm": True, "expected_revision": 1},
            format="json",
        )
        self.assertEqual(r_empty.status_code, status.HTTP_400_BAD_REQUEST)

        # Save draft (UNVERIFIED, rev 2)
        r_draft = self.client.put(
            f"/api/bookings/{booking.id}/handwritten-notes/{note_id}/review/",
            {"reviewed_text": "বাংলা draft text", "confirm": False, "expected_revision": 1},
            format="json",
        )
        self.assertEqual(r_draft.status_code, 200)
        self.assertEqual(r_draft.data["data"]["note"]["review_status"], "UNVERIFIED")
        self.assertEqual(r_draft.data["data"]["note"]["revision"], 2)

        # Stale revision conflict (409)
        r_stale = self.client.put(
            f"/api/bookings/{booking.id}/handwritten-notes/{note_id}/review/",
            {"reviewed_text": "stale", "confirm": False, "expected_revision": 1},
            format="json",
        )
        self.assertEqual(r_stale.status_code, 409)

        # Explicit confirmation (CONFIRMED, rev 3)
        r_conf = self.client.put(
            f"/api/bookings/{booking.id}/handwritten-notes/{note_id}/review/",
            {
                "reviewed_text": "বাংলা verified decision.",
                "confirm": True,
                "expected_revision": 2,
            },
            format="json",
        )
        self.assertEqual(r_conf.status_code, 200)
        self.assertEqual(r_conf.data["data"]["note"]["review_status"], "CONFIRMED")
        self.assertIsNotNone(r_conf.data["data"]["note"]["confirmed_at"])
        self.assertEqual(r_conf.data["data"]["note"]["revision"], 3)

        # Subsequent unconfirmed edit INVALIDATES confirmation
        r_edit = self.client.put(
            f"/api/bookings/{booking.id}/handwritten-notes/{note_id}/review/",
            {
                "reviewed_text": "বাংলা modified again.",
                "confirm": False,
                "expected_revision": 3,
            },
            format="json",
        )
        self.assertEqual(r_edit.status_code, 200)
        self.assertEqual(r_edit.data["data"]["note"]["review_status"], "UNVERIFIED")
        self.assertIsNone(r_edit.data["data"]["note"]["confirmed_at"])

        # Existing typed summary source collector does NOT include handwritten notes
        src = collect_source_notes(booking)
        self.assertEqual(src["count"], 0)
        self.assertNotIn("বাংলা", src["combined_text"])

    def test_auth_peer_cross_team_cross_booking_and_admin_readonly(self):
        b1 = self._make_active_booking()
        b2 = self._make_active_booking()
        self.client.force_authenticate(user=self.member_a1)
        r_up = self.client.post(
            f"/api/bookings/{b1.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("p1.jpg", _make_image_bytes("JPEG"), "image/jpeg")},
            format="multipart",
        )
        note_id = r_up.data["data"]["note"]["id"]

        # Anonymous blocked
        self.client.force_authenticate(user=None)
        self.assertEqual(
            self.client.get(f"/api/bookings/{b1.id}/handwritten-notes/").status_code, 401
        )
        self.assertEqual(
            self.client.get(f"/api/admin/bookings/{b1.id}/handwritten-notes/").status_code, 401
        )

        # Same-team peer cannot see or fetch A1's handwritten note/image
        self.client.force_authenticate(user=self.member_a2)
        self.assertEqual(
            self.client.get(f"/api/bookings/{b1.id}/handwritten-notes/").data["data"]["count"], 0
        )
        self.assertEqual(
            self.client.get(
                f"/api/bookings/{b1.id}/handwritten-notes/{note_id}/image/"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.put(
                f"/api/bookings/{b1.id}/handwritten-notes/{note_id}/review/",
                {"reviewed_text": "hijack", "confirm": False, "expected_revision": 1},
                format="json",
            ).status_code,
            404,
        )

        # Cross-team member blocked (403)
        self.client.force_authenticate(user=self.member_b1)
        self.assertEqual(
            self.client.get(f"/api/bookings/{b1.id}/handwritten-notes/").status_code, 403
        )
        self.assertEqual(
            self.client.get(f"/api/admin/bookings/{b1.id}/handwritten-notes/").status_code, 403
        )

        # Admin read-only access + cross-booking ID substitution blocked
        self.client.force_authenticate(user=self.admin)
        r_adm = self.client.get(f"/api/admin/bookings/{b1.id}/handwritten-notes/")
        self.assertEqual(r_adm.status_code, 200)
        self.assertEqual(r_adm.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(r_adm.data["data"]["total_count"], 1)
        self.assertNotIn("image_data", r_adm.data["data"]["notes"][0])
        self.assertEqual(
            self.client.get(
                f"/api/admin/bookings/{b1.id}/handwritten-notes/{note_id}/image/"
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                f"/api/admin/bookings/{b2.id}/handwritten-notes/{note_id}/image/"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/admin/bookings/{b1.id}/handwritten-notes/", {}, format="json"
            ).status_code,
            405,
        )


class HandwrittenUploadConcurrencyTests(_HandwrittenBaseMixin, TransactionTestCase):
    def setUp(self):
        self._setup_users()
        self.booking = self._make_active_booking()
        self.jpg_bytes = _make_image_bytes("JPEG")

    def test_concurrent_uploads_enforce_max_three_pages(self):
        def upload(idx):
            close_old_connections()
            c = APIClient()
            c.force_authenticate(user=self.member_a1)
            try:
                res = c.post(
                    f"/api/bookings/{self.booking.id}/handwritten-notes/",
                    {"image": SimpleUploadedFile(f"c{idx}.jpg", self.jpg_bytes, "image/jpeg")},
                    format="multipart",
                )
                return res.status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=4) as pool:
            statuses = sorted(pool.map(upload, range(4)))

        self.assertEqual(statuses, [201, 201, 201, 409])
        self.assertEqual(
            HandwrittenMeetingNote.objects.filter(
                booking=self.booking, author=self.member_a1
            ).count(),
            3,
        )

    def test_no_store_headers_on_error_responses(self):
        c = APIClient()
        # 401 anonymous
        r401 = c.get(f"/api/bookings/{self.booking.id}/handwritten-notes/")
        self.assertEqual(r401.status_code, 401)
        self.assertEqual(r401.headers.get("Cache-Control"), "private, no-store")

        # 403 cross-team
        c.force_authenticate(user=self.member_b1)
        r403 = c.get(f"/api/bookings/{self.booking.id}/handwritten-notes/")
        self.assertEqual(r403.status_code, 403)
        self.assertEqual(r403.headers.get("Cache-Control"), "private, no-store")

        # 404 nonexistent booking
        c.force_authenticate(user=self.admin)
        r404 = c.get("/api/admin/bookings/99999/handwritten-notes/")
        self.assertEqual(r404.status_code, 404)
        self.assertEqual(r404.headers.get("Cache-Control"), "private, no-store")

        # 405 admin mutation rejected
        r405 = c.post(
            f"/api/admin/bookings/{self.booking.id}/handwritten-notes/", {}, format="json"
        )
        self.assertEqual(r405.status_code, 405)
        self.assertEqual(r405.headers.get("Cache-Control"), "private, no-store")

    def test_concurrent_upload_during_booking_cancellation_respects_lifecycle(self):
        def upload_note():
            close_old_connections()
            c = APIClient()
            c.force_authenticate(user=self.member_a1)
            try:
                return c.post(
                    f"/api/bookings/{self.booking.id}/handwritten-notes/",
                    {"image": SimpleUploadedFile("race.jpg", self.jpg_bytes, "image/jpeg")},
                    format="multipart",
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
            f_up = pool.submit(upload_note)
            f_cancel = pool.submit(cancel_booking)
            up_status = f_up.result()
            cancel_status = f_cancel.result()

        self.assertEqual(cancel_status, 200)
        self.assertIn(up_status, (201, 409))
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.Status.CANCELLED)
        self.assertIn(HandwrittenMeetingNote.objects.filter(booking=self.booking).count(), (0, 1))

        # Subsequent upload & review MUST be rejected (409)
        c = APIClient()
        c.force_authenticate(user=self.member_a1)
        r_after = c.post(
            f"/api/bookings/{self.booking.id}/handwritten-notes/",
            {"image": SimpleUploadedFile("after.jpg", self.jpg_bytes, "image/jpeg")},
            format="multipart",
        )
        self.assertEqual(r_after.status_code, status.HTTP_409_CONFLICT)
