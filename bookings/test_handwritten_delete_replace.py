import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from bookings.models import Booking, HandwrittenMeetingNote, MeetingSummary
from bookings.summary_services import PROMPT_VERSION, SCHEMA_VERSION, collect_source_notes
from bookings.test_handwritten_notes import _HandwrittenBaseMixin, _make_image_bytes

User = get_user_model()


class HandwrittenDeleteReplaceTests(_HandwrittenBaseMixin, APITestCase):
    def setUp(self):
        self._setup_users()
        self.client = APIClient()

    def _list_url(self, booking_id):
        return f"/api/bookings/{booking_id}/handwritten-notes/"

    def _detail_url(self, booking_id, note_id):
        return f"/api/bookings/{booking_id}/handwritten-notes/{note_id}/"

    def _image_url(self, booking_id, note_id):
        return f"/api/bookings/{booking_id}/handwritten-notes/{note_id}/image/"

    def _upload_sample(self, booking, user, name="p.jpg", fmt="JPEG", color=(255, 255, 255)):
        self.client.force_authenticate(user=user)
        raw = _make_image_bytes(fmt, size=(160, 100), color=color)
        res = self.client.post(
            self._list_url(booking.id),
            {"image": SimpleUploadedFile(name, raw, content_type=f"image/{fmt.lower()}")},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        return res.data["data"]["note"]

    def test_delete_frees_slot_and_reuses_page_number_without_collision(self):
        booking = self._make_active_booking()
        n1 = self._upload_sample(booking, self.member_a1, "p1.jpg")
        self._upload_sample(booking, self.member_a1, "p2.jpg")
        self._upload_sample(booking, self.member_a1, "p3.jpg")

        # Max 3 reached
        raw = _make_image_bytes("JPEG")
        r_full = self.client.post(
            self._list_url(booking.id),
            {"image": SimpleUploadedFile("p4.jpg", raw, content_type="image/jpeg")},
            format="multipart",
        )
        self.assertEqual(r_full.status_code, status.HTTP_409_CONFLICT)

        # Delete page 1 (non-final page!)
        r_del = self.client.delete(self._detail_url(booking.id, n1["id"]))
        self.assertEqual(r_del.status_code, status.HTTP_200_OK)
        self.assertEqual(r_del.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(r_del.data["data"]["deleted_note_id"], n1["id"])
        self.assertEqual(r_del.data["data"]["page_number"], 1)
        self.assertFalse(HandwrittenMeetingNote.objects.filter(pk=n1["id"]).exists())

        # Re-upload succeeds and allocates freed slot 1 cleanly
        n_new = self._upload_sample(booking, self.member_a1, "p1-new.jpg")
        self.assertEqual(n_new["page_number"], 1)
        self.assertEqual(
            HandwrittenMeetingNote.objects.filter(booking=booking, author=self.member_a1).count(),
            3,
        )

    def test_deleting_confirmed_page_marks_existing_summary_stale(self):
        booking = self._make_active_booking()
        n1 = self._upload_sample(booking, self.member_a1, "confirmed.jpg")
        HandwrittenMeetingNote.objects.filter(pk=n1["id"]).update(
            reviewed_text="Confirmed note content.",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
        )

        src_before = collect_source_notes(booking)
        MeetingSummary.objects.create(
            booking=booking,
            requested_by=self.admin,
            completed_by=self.admin,
            status=MeetingSummary.Status.COMPLETED,
            bengali_summary={"overview": "সারাংশ"},
            english_summary={"overview": "Summary"},
            provider="groq",
            model_name="qwen/qwen3.8-27b",
            prompt_version=PROMPT_VERSION,
            schema_version=SCHEMA_VERSION,
            source_note_count=src_before["count"],
            source_fingerprint=src_before["fingerprint"],
            source_manifest=src_before["manifest"],
            completed_at=timezone.now(),
        )

        r_del = self.client.delete(self._detail_url(booking.id, n1["id"]))
        self.assertEqual(r_del.status_code, status.HTTP_200_OK)

        # Admin summary GET reports is_stale == True
        self.client.force_authenticate(user=self.admin)
        r_sum = self.client.get(f"/api/admin/bookings/{booking.id}/summary/")
        self.assertEqual(r_sum.status_code, status.HTTP_200_OK)
        self.assertTrue(r_sum.data["data"]["is_stale"])

    def test_replace_image_resets_ocr_and_review_state_and_increments_revision(self):
        booking = self._make_active_booking()
        n1 = self._upload_sample(booking, self.member_a1, "old.jpg", "JPEG", (255, 255, 255))
        orig_bytes = bytes(HandwrittenMeetingNote.objects.get(pk=n1["id"]).image_data)
        confirmed_ts = timezone.now()

        HandwrittenMeetingNote.objects.filter(pk=n1["id"]).update(
            ocr_draft_text="Old OCR draft",
            ocr_status=HandwrittenMeetingNote.OcrStatus.COMPLETED,
            ocr_attempt_id=uuid.uuid4(),
            ocr_attempt_started_at=confirmed_ts,
            ocr_attempt_completed_at=confirmed_ts,
            ocr_provider="groq",
            ocr_model_name="qwen/qwen3.8-27b",
            ocr_prompt_version="ocr-v1",
            ocr_usage_metadata={"total_tokens": 50},
            ocr_last_error_code="ERR",
            ocr_last_error_message="Old error",
            reviewed_text="Old confirmed text",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=confirmed_ts,
            revision=3,
        )

        new_png = _make_image_bytes("PNG", size=(200, 120), color=(200, 220, 255))
        r_rep = self.client.put(
            self._image_url(booking.id, n1["id"]),
            {
                "image": SimpleUploadedFile("new-page.png", new_png, content_type="image/png"),
                "expected_revision": "3",
            },
            format="multipart",
        )
        self.assertEqual(r_rep.status_code, status.HTTP_200_OK)
        self.assertEqual(r_rep.headers.get("Cache-Control"), "private, no-store")
        meta = r_rep.data["data"]["note"]
        self.assertNotIn("image_data", meta)
        self.assertEqual(meta["content_type"], "image/png")
        self.assertEqual(meta["revision"], 4)
        self.assertEqual(meta["ocr_status"], "NOT_REQUESTED")
        self.assertEqual(meta["ocr_draft_text"], "")
        self.assertEqual(meta["ocr_provider"], "")
        self.assertEqual(meta["ocr_model_name"], "")
        self.assertEqual(meta["ocr_prompt_version"], "")
        self.assertEqual(meta["ocr_usage_metadata"], {})
        self.assertIsNone(meta["ocr_last_error_code"])
        self.assertIsNone(meta["ocr_last_error_message"])
        self.assertEqual(meta["reviewed_text"], "")
        self.assertEqual(meta["review_status"], "UNVERIFIED")
        self.assertIsNone(meta["confirmed_at"])

        stored = HandwrittenMeetingNote.objects.get(pk=n1["id"])
        self.assertNotEqual(bytes(stored.image_data), orig_bytes)
        self.assertIsNone(stored.ocr_attempt_id)
        self.assertIsNone(stored.ocr_attempt_started_at)
        self.assertIsNone(stored.ocr_attempt_completed_at)
        self.assertIsNone(stored.ocr_lease_expires_at)

    def test_replace_rejects_invalid_file_without_modifying_existing_note(self):
        booking = self._make_active_booking()
        n1 = self._upload_sample(booking, self.member_a1, "keep.jpg")
        HandwrittenMeetingNote.objects.filter(pk=n1["id"]).update(
            reviewed_text="Keep this confirmed text",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
        )
        orig_bytes = bytes(HandwrittenMeetingNote.objects.get(pk=n1["id"]).image_data)

        r_bad = self.client.put(
            self._image_url(booking.id, n1["id"]),
            {"image": SimpleUploadedFile("bad.svg", b"<svg></svg>", content_type="image/svg+xml")},
            format="multipart",
        )
        self.assertEqual(r_bad.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_bad.headers.get("Cache-Control"), "private, no-store")

        stored = HandwrittenMeetingNote.objects.get(pk=n1["id"])
        self.assertEqual(bytes(stored.image_data), orig_bytes)
        self.assertEqual(stored.reviewed_text, "Keep this confirmed text")
        self.assertEqual(stored.review_status, HandwrittenMeetingNote.ReviewStatus.CONFIRMED)

    def test_delete_and_replace_guards_eligibility_ocr_stale_rev_and_auth(self):
        booking_a = self._make_active_booking(team=self.team_a, requester=self.member_a1)
        booking_b = self._make_active_booking(team=self.team_b, requester=self.member_b1)
        note_a = self._upload_sample(booking_a, self.member_a1, "guard.jpg")
        raw_png = _make_image_bytes("PNG")

        # Anonymous -> 401
        self.client.force_authenticate(user=None)
        self.assertEqual(
            self.client.delete(self._detail_url(booking_a.id, note_a["id"])).status_code, 401
        )
        self.assertEqual(
            self.client.put(
                self._image_url(booking_a.id, note_a["id"]),
                {"image": SimpleUploadedFile("x.png", raw_png, "image/png")},
                format="multipart",
            ).status_code,
            401,
        )

        # Cross-team -> 403
        self.client.force_authenticate(user=self.member_b1)
        r_del_cross = self.client.delete(self._detail_url(booking_a.id, note_a["id"]))
        self.assertEqual(r_del_cross.status_code, 403)
        self.assertEqual(r_del_cross.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(
            self.client.put(
                self._image_url(booking_a.id, note_a["id"]),
                {"image": SimpleUploadedFile("x.png", raw_png, "image/png")},
                format="multipart",
            ).status_code,
            403,
        )

        # Same-team peer -> 404
        self.client.force_authenticate(user=self.member_a2)
        self.assertEqual(
            self.client.delete(self._detail_url(booking_a.id, note_a["id"])).status_code, 404
        )
        self.assertEqual(
            self.client.put(
                self._image_url(booking_a.id, note_a["id"]),
                {"image": SimpleUploadedFile("x.png", raw_png, "image/png")},
                format="multipart",
            ).status_code,
            404,
        )

        # Cross-booking note ID substitution -> 404
        self.client.force_authenticate(user=self.member_b1)
        self.assertEqual(
            self.client.delete(self._detail_url(booking_b.id, note_a["id"])).status_code, 404
        )
        self.assertEqual(
            self.client.put(
                self._image_url(booking_b.id, note_a["id"]),
                {"image": SimpleUploadedFile("x.png", raw_png, "image/png")},
                format="multipart",
            ).status_code,
            404,
        )

        # Admin -> 403
        self.client.force_authenticate(user=self.admin)
        self.assertEqual(
            self.client.delete(self._detail_url(booking_a.id, note_a["id"])).status_code, 403
        )
        self.assertEqual(
            self.client.put(
                self._image_url(booking_a.id, note_a["id"]),
                {"image": SimpleUploadedFile("x.png", raw_png, "image/png")},
                format="multipart",
            ).status_code,
            403,
        )

        # Stale expected_revision on Replace -> 409
        self.client.force_authenticate(user=self.member_a1)
        r_stale = self.client.put(
            self._image_url(booking_a.id, note_a["id"]),
            {
                "image": SimpleUploadedFile("x.png", raw_png, "image/png"),
                "expected_revision": "99",
            },
            format="multipart",
        )
        self.assertEqual(r_stale.status_code, 409)
        self.assertEqual(r_stale.data["data"]["current_revision"], 1)

        # Active OCR_IN_PROGRESS -> 409 on both Delete and Replace
        HandwrittenMeetingNote.objects.filter(pk=note_a["id"]).update(
            ocr_status=HandwrittenMeetingNote.OcrStatus.PROCESSING,
            ocr_lease_expires_at=timezone.now() + timedelta(seconds=60),
        )
        r_del_ocr = self.client.delete(self._detail_url(booking_a.id, note_a["id"]))
        self.assertEqual(r_del_ocr.status_code, 409)
        self.assertEqual(r_del_ocr.data["data"]["error_code"], "OCR_IN_PROGRESS")
        r_rep_ocr = self.client.put(
            self._image_url(booking_a.id, note_a["id"]),
            {"image": SimpleUploadedFile("x.png", raw_png, "image/png")},
            format="multipart",
        )
        self.assertEqual(r_rep_ocr.status_code, 409)
        self.assertEqual(r_rep_ocr.data["data"]["error_code"], "OCR_IN_PROGRESS")

        # Cancelled booking -> 409 on both Delete and Replace
        HandwrittenMeetingNote.objects.filter(pk=note_a["id"]).update(
            ocr_status=HandwrittenMeetingNote.OcrStatus.NOT_REQUESTED,
            ocr_lease_expires_at=None,
        )
        booking_a.status = Booking.Status.CANCELLED
        booking_a.save(update_fields=["status"])
        self.assertEqual(
            self.client.delete(self._detail_url(booking_a.id, note_a["id"])).status_code, 409
        )
        self.assertEqual(
            self.client.put(
                self._image_url(booking_a.id, note_a["id"]),
                {"image": SimpleUploadedFile("x.png", raw_png, "image/png")},
                format="multipart",
            ).status_code,
            409,
        )
