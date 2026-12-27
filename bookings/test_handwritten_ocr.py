import io
import json
import socket
import threading
import urllib.error
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from bookings.models import Booking, HandwrittenMeetingNote, MeetingNote
from bookings.ocr_services import (
    OCR_PROMPT_VERSION,
    OcrError,
    call_groq_vision_ocr,
    get_ocr_config,
)
from bookings.summary_services import PROVIDER_GROQ, collect_source_notes
from bookings.test_handwritten_notes import _HandwrittenBaseMixin, _make_image_bytes

User = get_user_model()

ENABLED_OCR_SETTINGS = {
    "MEETING_OCR_ENABLED": True,
    "GROQ_API_KEY": "test-fake-groq-key-do-not-use",
    "GROQ_MODEL": "qwen/qwen3.8-27b",
    "MEETING_OCR_MODEL": "",
    "MEETING_OCR_MAX_RETRIES": 1,
    "MEETING_OCR_TIMEOUT_SECONDS": 15,
    "MEETING_OCR_REQUEST_DEADLINE_SECONDS": 30,
    "MEETING_OCR_LEASE_SECONDS": 90,
}


def _fake_provider_success(**kwargs):
    return {
        "text": "আজকের মিটিং নোট: বাজেট অনুমোদিত হয়নি।\nAction: Prepare revised sheet [unclear]",
        "model": "qwen/qwen3.8-27b",
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "total_tokens": 165,
            "latency_ms": 12.5,
            "retries_used": 0,
            "rate_limit_headers": {},
        },
    }


def _create_handwritten_note(
    booking,
    author,
    *,
    page_number=1,
    reviewed_text="",
    review_status=HandwrittenMeetingNote.ReviewStatus.UNVERIFIED,
    confirmed_at=None,
    ocr_status=HandwrittenMeetingNote.OcrStatus.NOT_REQUESTED,
    ocr_draft_text="",
):
    img = _make_image_bytes("JPEG", size=(160, 120))
    return HandwrittenMeetingNote.objects.create(
        booking=booking,
        author=author,
        page_number=page_number,
        image_data=img,
        content_type="image/jpeg",
        original_filename=f"page-{page_number}.jpg",
        size_bytes=len(img),
        width=160,
        height=120,
        ocr_draft_text=ocr_draft_text,
        reviewed_text=reviewed_text,
        review_status=review_status,
        confirmed_at=confirmed_at,
        ocr_status=ocr_status,
    )


def _mock_urlopen_json(payload: dict, headers: dict | None = None):
    raw = json.dumps(payload).encode("utf-8")
    resp = MagicMock()
    resp.read.return_value = raw
    resp.headers.items.return_value = list((headers or {}).items())
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class HandwrittenOcrTests(_HandwrittenBaseMixin, APITestCase):
    def setUp(self):
        self._setup_users()
        self.client = APIClient()

    def _ocr_url(self, booking_id, note_id):
        return f"/api/bookings/{booking_id}/handwritten-notes/{note_id}/ocr/"

    @override_settings(**{**ENABLED_OCR_SETTINGS, "MEETING_OCR_ENABLED": False})
    def test_disabled_ocr_returns_503_with_no_store(self):
        booking = self._make_active_booking()
        note = _create_handwritten_note(booking, self.member_a1)
        self.client.force_authenticate(user=self.member_a1)

        res = self.client.post(self._ocr_url(booking.id, note.id))
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(res.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(res.data["data"]["error_code"], "OCR_DISABLED")

    @override_settings(**{**ENABLED_OCR_SETTINGS, "GROQ_API_KEY": ""})
    def test_missing_api_key_returns_503_with_no_store(self):
        booking = self._make_active_booking()
        note = _create_handwritten_note(booking, self.member_a1)
        self.client.force_authenticate(user=self.member_a1)

        res = self.client.post(self._ocr_url(booking.id, note.id))
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(res.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(res.data["data"]["error_code"], "OCR_NOT_CONFIGURED")

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_successful_ocr_populates_draft_metadata_and_keeps_unverified(self):
        booking = self._make_active_booking()
        note = _create_handwritten_note(booking, self.member_a1)
        self.client.force_authenticate(user=self.member_a1)

        with patch(
            "bookings.ocr_services.call_groq_vision_ocr", side_effect=_fake_provider_success
        ) as mock_call:
            res = self.client.post(self._ocr_url(booking.id, note.id))

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(mock_call.call_count, 1)

        meta = res.data["data"]["note"]
        self.assertNotIn("image_data", meta)
        self.assertEqual(meta["ocr_status"], "COMPLETED")
        self.assertEqual(meta["review_status"], "UNVERIFIED")
        self.assertIsNone(meta["confirmed_at"])
        self.assertEqual(meta["reviewed_text"], "")
        self.assertIn("বাজেট অনুমোদিত হয়নি", meta["ocr_draft_text"])
        self.assertEqual(meta["ocr_provider"], PROVIDER_GROQ)
        self.assertEqual(meta["ocr_model_name"], "qwen/qwen3.8-27b")
        self.assertEqual(meta["ocr_prompt_version"], OCR_PROMPT_VERSION)
        self.assertIsNotNone(meta["ocr_attempt_started_at"])
        self.assertIsNotNone(meta["ocr_attempt_completed_at"])
        self.assertIsNone(meta["ocr_last_error_code"])
        self.assertEqual(meta["ocr_usage_metadata"]["total_tokens"], 165)

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_ocr_never_overwrites_reviewed_text_or_confirmed_status(self):
        booking = self._make_active_booking()
        confirmed_ts = timezone.now() - timedelta(minutes=2)
        note = _create_handwritten_note(
            booking,
            self.member_a1,
            reviewed_text="Human verified note text",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=confirmed_ts,
        )
        self.client.force_authenticate(user=self.member_a1)

        with patch(
            "bookings.ocr_services.call_groq_vision_ocr", side_effect=_fake_provider_success
        ):
            res = self.client.post(self._ocr_url(booking.id, note.id))

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        note.refresh_from_db()
        self.assertEqual(note.ocr_status, HandwrittenMeetingNote.OcrStatus.COMPLETED)
        self.assertIn("বাজেট অনুমোদিত হয়নি", note.ocr_draft_text)
        self.assertEqual(note.reviewed_text, "Human verified note text")
        self.assertEqual(note.review_status, HandwrittenMeetingNote.ReviewStatus.CONFIRMED)
        self.assertEqual(note.confirmed_at, confirmed_ts)

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_authorization_and_cross_booking_guards(self):
        booking_a = self._make_active_booking(team=self.team_a, requester=self.member_a1)
        booking_b = self._make_active_booking(team=self.team_b, requester=self.member_b1)
        note_a = _create_handwritten_note(booking_a, self.member_a1)

        # Anonymous -> 401
        self.client.force_authenticate(user=None)
        r_anon = self.client.post(self._ocr_url(booking_a.id, note_a.id))
        self.assertEqual(r_anon.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(r_anon.headers.get("Cache-Control"), "private, no-store")

        # Cross-team member -> 403
        self.client.force_authenticate(user=self.member_b1)
        r_cross = self.client.post(self._ocr_url(booking_a.id, note_a.id))
        self.assertEqual(r_cross.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(r_cross.headers.get("Cache-Control"), "private, no-store")

        # Same-team peer -> 404 (cannot mutate author's note)
        self.client.force_authenticate(user=self.member_a2)
        r_peer = self.client.post(self._ocr_url(booking_a.id, note_a.id))
        self.assertEqual(r_peer.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(r_peer.headers.get("Cache-Control"), "private, no-store")

        # Cross-booking note ID substitution -> 404
        self.client.force_authenticate(user=self.member_b1)
        r_sub = self.client.post(self._ocr_url(booking_b.id, note_a.id))
        self.assertEqual(r_sub.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(r_sub.headers.get("Cache-Control"), "private, no-store")

        # Admin mutation blocked -> 403
        self.client.force_authenticate(user=self.admin)
        r_admin = self.client.post(self._ocr_url(booking_a.id, note_a.id))
        self.assertEqual(r_admin.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(r_admin.data["data"]["error_code"], "ADMIN_READ_ONLY")
        self.assertEqual(r_admin.headers.get("Cache-Control"), "private, no-store")

        # Inactive user -> 401
        self.member_a1.is_active = False
        self.member_a1.save(update_fields=["is_active"])
        self.client.force_authenticate(user=self.member_a1)
        r_inactive = self.client.post(self._ocr_url(booking_a.id, note_a.id))
        self.assertEqual(r_inactive.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(r_inactive.headers.get("Cache-Control"), "private, no-store")

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_eligibility_guards_reject_unstarted_cancelled_and_post_grace(self):
        now = timezone.now().replace(second=0, microsecond=0)
        self.client.force_authenticate(user=self.member_a1)

        # Unstarted booking
        unstarted = self._make_active_booking(started=False)
        n1 = _create_handwritten_note(unstarted, self.member_a1)
        r1 = self.client.post(self._ocr_url(unstarted.id, n1.id))
        self.assertEqual(r1.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r1.data["data"]["error_code"], "OCR_INELIGIBLE")

        # Cancelled booking
        cancelled = self._make_active_booking(started=True)
        cancelled.status = Booking.Status.CANCELLED
        cancelled.save(update_fields=["status"])
        n2 = _create_handwritten_note(cancelled, self.member_a1)
        r2 = self.client.post(self._ocr_url(cancelled.id, n2.id))
        self.assertEqual(r2.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r2.data["data"]["error_code"], "OCR_INELIGIBLE")

        # Post-grace ended booking (ended 3 hours ago)
        expired = Booking.objects.create(
            team=self.team_a,
            requester=self.member_a1,
            purpose="Past Meeting",
            start_time=now - timedelta(hours=4),
            end_time=now - timedelta(hours=3),
            original_start_time=now - timedelta(hours=4),
            original_end_time=now - timedelta(hours=3),
            status=Booking.Status.APPROVED,
            actual_start_time=now - timedelta(hours=4),
        )
        n3 = _create_handwritten_note(expired, self.member_a1)
        r3 = self.client.post(self._ocr_url(expired.id, n3.id))
        self.assertEqual(r3.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r3.data["data"]["error_code"], "OCR_INELIGIBLE")

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_provider_errors_record_failed_without_corrupting_reviewed_text_and_retry_succeeds(
        self,
    ):
        booking = self._make_active_booking()
        note = _create_handwritten_note(
            booking,
            self.member_a1,
            reviewed_text="Existing human text",
        )
        self.client.force_authenticate(user=self.member_a1)

        error_cases = [
            (
                OcrError("OCR_PROVIDER_TIMEOUT", "OCR provider request timed out.", 504),
                504,
                "OCR_PROVIDER_TIMEOUT",
            ),
            (
                OcrError("OCR_RATE_LIMITED", "OCR provider rate limit exceeded.", 429),
                429,
                "OCR_RATE_LIMITED",
            ),
            (
                OcrError("OCR_EMPTY_RESPONSE", "OCR provider returned empty text.", 502),
                502,
                "OCR_EMPTY_RESPONSE",
            ),
            (
                RuntimeError("sensitive-secret-not-to-leak"),
                502,
                "OCR_UNEXPECTED_ERROR",
            ),
        ]
        for err, expected_status, expected_code in error_cases:
            with patch("bookings.ocr_services.call_groq_vision_ocr", side_effect=err):
                res = self.client.post(self._ocr_url(booking.id, note.id))
            self.assertEqual(res.status_code, expected_status)
            self.assertEqual(res.headers.get("Cache-Control"), "private, no-store")
            self.assertEqual(res.data["data"]["error_code"], expected_code)
            self.assertNotIn("sensitive-secret-not-to-leak", str(res.data))
            note.refresh_from_db()
            self.assertEqual(note.ocr_status, HandwrittenMeetingNote.OcrStatus.FAILED)
            self.assertEqual(note.ocr_last_error_code, expected_code)
            self.assertEqual(note.reviewed_text, "Existing human text")

        # Deliberate retry after FAILED succeeds
        with patch(
            "bookings.ocr_services.call_groq_vision_ocr", side_effect=_fake_provider_success
        ):
            r_retry = self.client.post(self._ocr_url(booking.id, note.id))
        self.assertEqual(r_retry.status_code, status.HTTP_200_OK)
        note.refresh_from_db()
        self.assertEqual(note.ocr_status, HandwrittenMeetingNote.OcrStatus.COMPLETED)
        self.assertEqual(note.ocr_last_error_code, "")
        self.assertEqual(note.reviewed_text, "Existing human text")

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_call_groq_vision_ocr_handles_timeout_truncated_empty_and_rate_limit(self):
        cfg = get_ocr_config()
        img = _make_image_bytes("JPEG", size=(64, 64))

        # Timeout never retries
        with patch(
            "bookings.ocr_services.urllib.request.urlopen", side_effect=socket.timeout("timed out")
        ) as m_to:
            with self.assertRaises(OcrError) as ctx:
                call_groq_vision_ocr(image_bytes=img, content_type="image/jpeg", config=cfg)
        self.assertEqual(ctx.exception.http_status, 504)
        self.assertEqual(m_to.call_count, 1)

        # Truncated finish_reason == "length"
        trunc_resp = _mock_urlopen_json(
            {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}
        )
        with patch("bookings.ocr_services.urllib.request.urlopen", return_value=trunc_resp):
            with self.assertRaises(OcrError) as ctx:
                call_groq_vision_ocr(image_bytes=img, content_type="image/jpeg", config=cfg)
        self.assertEqual(ctx.exception.code, "OCR_OUTPUT_TRUNCATED")
        self.assertEqual(ctx.exception.http_status, 502)

        # Empty response
        empty_resp = _mock_urlopen_json(
            {"choices": [{"finish_reason": "stop", "message": {"content": "   "}}]}
        )
        with patch("bookings.ocr_services.urllib.request.urlopen", return_value=empty_resp):
            with self.assertRaises(OcrError) as ctx:
                call_groq_vision_ocr(image_bytes=img, content_type="image/jpeg", config=cfg)
        self.assertEqual(ctx.exception.code, "OCR_EMPTY_RESPONSE")
        self.assertEqual(ctx.exception.http_status, 502)

        # Malformed JSON
        bad_resp = MagicMock()
        bad_resp.read.return_value = b"{not json"
        bad_resp.headers.items.return_value = []
        bad_resp.__enter__.return_value = bad_resp
        bad_resp.__exit__.return_value = False
        with patch("bookings.ocr_services.urllib.request.urlopen", return_value=bad_resp):
            with self.assertRaises(OcrError) as ctx:
                call_groq_vision_ocr(image_bytes=img, content_type="image/jpeg", config=cfg)
        self.assertEqual(ctx.exception.code, "OCR_MALFORMED_RESPONSE")

        # HTTP 429 retries up to max_retries then raises 429
        http_429 = urllib.error.HTTPError(
            url="https://api.groq.com/openai/v1/chat/completions",
            code=429,
            msg="Too Many Requests",
            hdrs={"Retry-After": "0"},
            fp=io.BytesIO(b"{}"),
        )
        with patch("bookings.ocr_services.urllib.request.urlopen", side_effect=http_429) as m_429:
            with self.assertRaises(OcrError) as ctx:
                call_groq_vision_ocr(
                    image_bytes=img,
                    content_type="image/jpeg",
                    config=cfg,
                    sleep_fn=lambda _: None,
                )
        self.assertEqual(ctx.exception.http_status, 429)
        self.assertEqual(m_429.call_count, 2)

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_meeting_summary_excludes_ocr_and_unverified_but_includes_confirmed_handwritten(self):
        booking = self._make_active_booking()
        MeetingNote.objects.create(
            booking=booking,
            author=self.member_a1,
            content="Typed official meeting note.",
        )
        _create_handwritten_note(
            booking,
            self.member_a1,
            page_number=1,
            ocr_draft_text="SECRET_UNVERIFIED_OCR_TEXT",
            reviewed_text="CONFIRMED_REVIEWED_HANDWRITTEN_TEXT",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            ocr_status=HandwrittenMeetingNote.OcrStatus.COMPLETED,
        )
        _create_handwritten_note(
            booking,
            self.member_a1,
            page_number=2,
            ocr_draft_text="SECRET_PAGE2_OCR_DRAFT",
            reviewed_text="UNVERIFIED_PAGE2_REVIEWED_TEXT",
            review_status=HandwrittenMeetingNote.ReviewStatus.UNVERIFIED,
            confirmed_at=None,
            ocr_status=HandwrittenMeetingNote.OcrStatus.COMPLETED,
        )

        collected = collect_source_notes(booking)
        combined = collected["combined_text"]
        self.assertEqual(collected["count"], 2)
        self.assertIn("Typed official meeting note.", combined)
        self.assertIn("CONFIRMED_REVIEWED_HANDWRITTEN_TEXT", combined)
        self.assertNotIn("SECRET_UNVERIFIED_OCR_TEXT", combined)
        self.assertNotIn("SECRET_PAGE2_OCR_DRAFT", combined)
        self.assertNotIn("UNVERIFIED_PAGE2_REVIEWED_TEXT", combined)


class HandwrittenOcrConcurrencyTests(_HandwrittenBaseMixin, TransactionTestCase):
    def setUp(self):
        self._setup_users()

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_concurrent_duplicate_ocr_requests_return_200_and_409_single_provider_call(self):
        booking = self._make_active_booking()
        note = _create_handwritten_note(booking, self.member_a1)

        in_provider = threading.Event()
        release_provider = threading.Event()
        call_count = 0
        call_lock = threading.Lock()

        def slow_provider(**kwargs):
            nonlocal call_count
            with call_lock:
                call_count += 1
            in_provider.set()
            release_provider.wait(timeout=5)
            return _fake_provider_success(**kwargs)

        def call_api():
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=self.member_a1)
            res = client.post(f"/api/bookings/{booking.id}/handwritten-notes/{note.id}/ocr/")
            close_old_connections()
            return res.status_code

        with patch("bookings.ocr_services.call_groq_vision_ocr", side_effect=slow_provider):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(call_api)
                self.assertTrue(in_provider.wait(timeout=5))
                f2 = pool.submit(call_api)
                code2 = f2.result(timeout=5)
                release_provider.set()
                code1 = f1.result(timeout=5)

        self.assertEqual(sorted([code1, code2]), [200, 409])
        self.assertEqual(call_count, 1)

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_stale_ocr_attempt_cannot_overwrite_newer_completed_attempt(self):
        booking = self._make_active_booking()
        note = _create_handwritten_note(booking, self.member_a1)

        attempt_a_in_provider = threading.Event()
        release_attempt_a = threading.Event()

        def provider_dispatch(**kwargs):
            if not attempt_a_in_provider.is_set():
                attempt_a_in_provider.set()
                release_attempt_a.wait(timeout=5)
                return {
                    "text": "STALE_ATTEMPT_A_TEXT",
                    "model": "qwen/qwen3.8-27b",
                    "usage": {"total_tokens": 10},
                }
            return {
                "text": "NEWER_ATTEMPT_B_TEXT",
                "model": "qwen/qwen3.8-27b",
                "usage": {"total_tokens": 20},
            }

        def call_api():
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=self.member_a1)
            res = client.post(f"/api/bookings/{booking.id}/handwritten-notes/{note.id}/ocr/")
            close_old_connections()
            return res.status_code, res.data["data"].get("error_code")

        with patch("bookings.ocr_services.call_groq_vision_ocr", side_effect=provider_dispatch):
            with ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(call_api)
                self.assertTrue(attempt_a_in_provider.wait(timeout=5))

                # Expire attempt A's lease so attempt B legitimately takes over
                HandwrittenMeetingNote.objects.filter(pk=note.pk).update(
                    ocr_lease_expires_at=timezone.now() - timedelta(seconds=5),
                    ocr_attempt_id=uuid.uuid4(),
                )
                fb = pool.submit(call_api)
                res_b = fb.result(timeout=5)
                release_attempt_a.set()
                res_a = fa.result(timeout=5)

        self.assertEqual(res_b[0], 200)
        self.assertEqual(res_a[0], 409)
        self.assertEqual(res_a[1], "STALE_OCR_ATTEMPT")
        note.refresh_from_db()
        self.assertEqual(note.ocr_status, HandwrittenMeetingNote.OcrStatus.COMPLETED)
        self.assertEqual(note.ocr_draft_text, "NEWER_ATTEMPT_B_TEXT")

    @override_settings(**ENABLED_OCR_SETTINGS)
    def test_mid_flight_booking_cancellation_fails_phase_3_cleanly(self):
        booking = self._make_active_booking()
        note = _create_handwritten_note(booking, self.member_a1, reviewed_text="Keep me safe")

        def cancel_during_ocr(**kwargs):
            Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CANCELLED)
            return _fake_provider_success(**kwargs)

        client = APIClient()
        client.force_authenticate(user=self.member_a1)
        with patch("bookings.ocr_services.call_groq_vision_ocr", side_effect=cancel_during_ocr):
            res = client.post(f"/api/bookings/{booking.id}/handwritten-notes/{note.id}/ocr/")

        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["data"]["error_code"], "OCR_INELIGIBLE")
        note.refresh_from_db()
        self.assertEqual(note.ocr_status, HandwrittenMeetingNote.OcrStatus.FAILED)
        self.assertEqual(note.ocr_last_error_code, "OCR_INELIGIBLE")
        self.assertEqual(note.ocr_draft_text, "")
        self.assertEqual(note.reviewed_text, "Keep me safe")
