import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.models import (
    Booking,
    HandwrittenMeetingNote,
    MeetingAudioTranscript,
    MeetingNote,
    MeetingSummary,
)
from bookings.summary_services import (
    PROMPT_VERSION,
    SummaryError,
    collect_source_notes,
)
from bookings.test_handwritten_notes import _make_image_bytes

User = get_user_model()

ENABLED_AI_SETTINGS = {
    "MEETING_AI_ENABLED": True,
    "GROQ_API_KEY": "test-fake-groq-key-task8",
    "GROQ_MODEL": "qwen/qwen3.8-27b",
    "MEETING_AI_MAX_INPUT_TOKENS": 4000,
    "MEETING_AI_MAX_OUTPUT_TOKENS": 2048,
    "MEETING_AI_TIMEOUT_SECONDS": 15,
    "MEETING_AI_REQUEST_DEADLINE_SECONDS": 30,
    "MEETING_AI_LEASE_SECONDS": 90,
}


def _fake_summary_payload(overview_en="Combined summary overview.", overview_bn="সম্মিলিত সারাংশ।"):
    return {
        "content": json.dumps(
            {
                "bengali": {
                    "overview": overview_bn,
                    "key_decisions": ["বাজেট নিয়ে সিদ্ধান্ত পর্যালোচনাধীন।"],
                    "action_items": [
                        {
                            "id": "A1",
                            "task": "সংশোধিত প্রস্তাব জমা দিন।",
                            "owner": "উল্লেখ নেই",
                            "deadline": "উল্লেখ নেই",
                        }
                    ],
                    "unresolved_issues": [],
                    "next_meeting": "উল্লেখ নেই",
                    "conflicts_needing_review": ["টাইপড ও হাতে লেখা নোটের তথ্যে ভিন্নতা আছে।"],
                },
                "english": {
                    "overview": overview_en,
                    "key_decisions": ["Budget decision under review."],
                    "action_items": [
                        {
                            "id": "A1",
                            "task": "Submit revised proposal.",
                            "owner": "Not specified",
                            "deadline": "Not specified",
                        }
                    ],
                    "unresolved_issues": [],
                    "next_meeting": "Not specified",
                    "conflicts_needing_review": ["Conflict between typed and handwritten notes."],
                },
            },
            ensure_ascii=False,
        ),
        "model": "qwen/qwen3.8-27b",
        "usage": {
            "prompt_tokens": 180,
            "completion_tokens": 120,
            "total_tokens": 300,
            "latency_ms": 18.0,
            "retries_used": 0,
        },
        "rate_limit_headers": {},
    }


class CombinedSummaryGenerationTests(APITestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Task8 Combined Team")
        self.admin = User.objects.create_user(
            username="t8_admin",
            email="t8_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.member = User.objects.create_user(
            username="t8_member_secret",
            email="t8_member_secret@example.com",
            password="Password123!",
            first_name="SecretFirst",
            last_name="SecretLast",
            role=User.Role.TEAM_MEMBER,
            team=self.team,
            is_active=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def _make_closed_booking(self):
        now = timezone.now().replace(second=0, microsecond=0)
        return Booking.objects.create(
            team=self.team,
            requester=self.member,
            purpose="Task8 Closed Meeting",
            start_time=now - timedelta(hours=5),
            end_time=now - timedelta(hours=4),
            original_start_time=now - timedelta(hours=5),
            original_end_time=now - timedelta(hours=4),
            status=Booking.Status.APPROVED,
            actual_start_time=now - timedelta(hours=5),
            notes="INTERNAL_BOOKING_NOTES_MUST_NOT_LEAK",
        )

    def _create_hw(
        self,
        booking,
        *,
        page_number=1,
        ocr_draft_text="RAW_OCR_DRAFT_MUST_NOT_LEAK",
        reviewed_text="",
        review_status=HandwrittenMeetingNote.ReviewStatus.UNVERIFIED,
        confirmed_at=None,
        revision=1,
    ):
        img = _make_image_bytes("JPEG", size=(80, 60))
        return HandwrittenMeetingNote.objects.create(
            booking=booking,
            author=self.member,
            page_number=page_number,
            image_data=img,
            content_type="image/jpeg",
            original_filename=f"p{page_number}.jpg",
            size_bytes=len(img),
            width=80,
            height=60,
            ocr_draft_text=ocr_draft_text,
            reviewed_text=reviewed_text,
            review_status=review_status,
            confirmed_at=confirmed_at,
            revision=revision,
        )

    def _gen_url(self, booking_id):
        return f"/api/admin/bookings/{booking_id}/summary/generate/"

    def _get_url(self, booking_id):
        return f"/api/admin/bookings/{booking_id}/summary/"

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_combined_summary_includes_typed_and_confirmed_handwritten_only(self):
        booking = self._make_closed_booking()
        typed = MeetingNote.objects.create(
            booking=booking,
            author=self.member,
            content="Budget approved: 50,000 BDT.",
            revision=1,
        )
        hw_confirmed = self._create_hw(
            booking,
            page_number=1,
            ocr_draft_text="UNVERIFIED_OCR_HALLUCINATION_9999",
            reviewed_text="Correction: Budget NOT approved yet (বাজেট অনুমোদিত হয়নি)।",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            revision=2,
        )
        self._create_hw(
            booking,
            page_number=2,
            ocr_draft_text="PAGE2_OCR_SECRET",
            reviewed_text="PAGE2_UNVERIFIED_REVIEWED_SECRET",
            review_status=HandwrittenMeetingNote.ReviewStatus.UNVERIFIED,
            confirmed_at=None,
            revision=1,
        )

        captured = {}

        def fake_groq(*, system_prompt, user_prompt, config):
            captured["system_prompt"] = system_prompt
            captured["user_prompt"] = user_prompt
            return _fake_summary_payload()

        with patch("bookings.summary_services.call_groq_chat", side_effect=fake_groq):
            res = self.client.post(self._gen_url(booking.id))

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        user_prompt = captured["user_prompt"]

        # Included with neutral labels
        self.assertIn("Source 1 (typed)", user_prompt)
        self.assertIn("Source 2 (handwritten)", user_prompt)
        self.assertIn("Budget approved: 50,000 BDT.", user_prompt)
        self.assertIn("Correction: Budget NOT approved yet", user_prompt)

        # Excluded sensitive/unverified sources & author PII
        self.assertNotIn("UNVERIFIED_OCR_HALLUCINATION_9999", user_prompt)
        self.assertNotIn("PAGE2_OCR_SECRET", user_prompt)
        self.assertNotIn("PAGE2_UNVERIFIED_REVIEWED_SECRET", user_prompt)
        self.assertNotIn("INTERNAL_BOOKING_NOTES_MUST_NOT_LEAK", user_prompt)
        self.assertNotIn("t8_member_secret", user_prompt)
        self.assertNotIn("SecretFirst", user_prompt)
        self.assertNotIn("SecretLast", user_prompt)

        metadata = res.data["data"]["metadata"]
        self.assertEqual(metadata["prompt_version"], PROMPT_VERSION)
        self.assertEqual(metadata["source_note_count"], 2)
        manifest = metadata["source_manifest"]
        self.assertEqual(len(manifest), 2)
        self.assertEqual(manifest[0]["source_type"], "typed")
        self.assertEqual(manifest[0]["note_id"], typed.id)
        self.assertEqual(manifest[1]["source_type"], "handwritten")
        self.assertEqual(manifest[1]["handwritten_note_id"], hw_confirmed.id)
        self.assertEqual(manifest[1]["page_number"], 1)

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_only_confirmed_handwritten_note_is_eligible_without_typed_notes(self):
        booking = self._make_closed_booking()
        self._create_hw(
            booking,
            page_number=1,
            reviewed_text="Only handwritten confirmed note.",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
        )
        with patch(
            "bookings.summary_services.call_groq_chat",
            return_value=_fake_summary_payload(),
        ):
            res = self.client.post(self._gen_url(booking.id))
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["data"]["metadata"]["source_note_count"], 1)

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_only_unverified_handwritten_note_is_ineligible(self):
        booking = self._make_closed_booking()
        self._create_hw(
            booking,
            page_number=1,
            ocr_draft_text="Some OCR text",
            reviewed_text="Unverified draft text",
            review_status=HandwrittenMeetingNote.ReviewStatus.UNVERIFIED,
        )
        with patch("bookings.summary_services.call_groq_chat") as mock_call:
            res = self.client.post(self._gen_url(booking.id))
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["data"]["error_code"], "NO_NON_EMPTY_NOTES")
        self.assertEqual(mock_call.call_count, 0)

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_stale_detection_ocr_draft_ignored_but_confirmed_changes_mark_stale(self):
        booking = self._make_closed_booking()
        hw = self._create_hw(
            booking,
            page_number=1,
            ocr_draft_text="Initial OCR draft",
            reviewed_text="Initial confirmed text.",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            revision=1,
        )

        with patch(
            "bookings.summary_services.call_groq_chat",
            return_value=_fake_summary_payload(overview_en="Original valid summary."),
        ):
            r_gen = self.client.post(self._gen_url(booking.id))
        self.assertEqual(r_gen.status_code, status.HTTP_201_CREATED)
        orig_fp = r_gen.data["data"]["metadata"]["source_fingerprint"]

        # 1. Updating ONLY ocr_draft_text must NOT change fingerprint or mark stale
        hw.ocr_draft_text = "Completely new OCR draft text 12345"
        hw.save(update_fields=["ocr_draft_text"])
        r_get_ocr = self.client.get(self._get_url(booking.id))
        self.assertEqual(r_get_ocr.status_code, 200)
        self.assertFalse(r_get_ocr.data["data"]["is_stale"])
        self.assertEqual(collect_source_notes(booking)["fingerprint"], orig_fp)

        # 2. Confirming a NEW handwritten page DOES mark stale
        hw2 = self._create_hw(
            booking,
            page_number=2,
            reviewed_text="Second confirmed handwritten page.",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            revision=1,
        )
        r_get_new = self.client.get(self._get_url(booking.id))
        self.assertTrue(r_get_new.data["data"]["is_stale"])

        # 3. Failed regeneration preserves prior valid completed summary
        with patch(
            "bookings.summary_services.call_groq_chat",
            side_effect=SummaryError("PROVIDER_TIMEOUT", "Timed out", 504),
        ):
            r_fail = self.client.post(self._gen_url(booking.id))
        self.assertEqual(r_fail.status_code, 504)
        summary = MeetingSummary.objects.get(booking=booking)
        self.assertEqual(summary.english_summary["overview"], "Original valid summary.")
        self.assertEqual(summary.source_fingerprint, orig_fp)

        # 4. Successful regeneration updates summary cleanly
        with patch(
            "bookings.summary_services.call_groq_chat",
            return_value=_fake_summary_payload(overview_en="Regenerated combined summary."),
        ):
            r_regen = self.client.post(self._gen_url(booking.id))
        self.assertEqual(r_regen.status_code, status.HTTP_200_OK)
        self.assertEqual(
            r_regen.data["data"]["summary"]["english"]["overview"],
            "Regenerated combined summary.",
        )
        self.assertEqual(r_regen.data["data"]["metadata"]["source_note_count"], 2)
        self.assertFalse(r_regen.data["data"]["is_stale"])

        # 5. Unconfirming (resetting to UNVERIFIED) an existing confirmed note marks stale
        hw2.review_status = HandwrittenMeetingNote.ReviewStatus.UNVERIFIED
        hw2.confirmed_at = None
        hw2.revision += 1
        hw2.save(update_fields=["review_status", "confirmed_at", "revision"])
        r_get_unconf = self.client.get(self._get_url(booking.id))
        self.assertTrue(r_get_unconf.data["data"]["is_stale"])

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_mid_flight_confirmed_handwritten_change_fails_phase_3_safely(self):
        booking = self._make_closed_booking()
        hw = self._create_hw(
            booking,
            page_number=1,
            reviewed_text="Initial confirmed text.",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            revision=1,
        )

        # Seed a prior valid summary first
        with patch(
            "bookings.summary_services.call_groq_chat",
            return_value=_fake_summary_payload(overview_en="Prior safe summary."),
        ):
            self.assertEqual(self.client.post(self._gen_url(booking.id)).status_code, 201)

        # Trigger change so regeneration actually runs
        hw.reviewed_text = "Updated confirmed text v2."
        hw.revision = 2
        hw.save(update_fields=["reviewed_text", "revision"])

        def mutate_during_ai(*, system_prompt, user_prompt, config):
            HandwrittenMeetingNote.objects.filter(pk=hw.pk).update(
                reviewed_text="Mid-flight concurrent edit v3.",
                revision=3,
            )
            return _fake_summary_payload(overview_en="Should NOT be persisted.")

        with patch("bookings.summary_services.call_groq_chat", side_effect=mutate_during_ai):
            res = self.client.post(self._gen_url(booking.id))

        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["data"]["error_code"], "SOURCE_CHANGED_DURING_GENERATION")
        summary = MeetingSummary.objects.get(booking=booking)
        self.assertEqual(summary.english_summary["overview"], "Prior safe summary.")

    def test_collect_source_notes_defers_image_data(self):
        booking = self._make_closed_booking()
        self._create_hw(
            booking,
            page_number=1,
            reviewed_text="Confirmed text with deferred image.",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
        )
        with self.assertNumQueries(3):
            src = collect_source_notes(booking)
        self.assertEqual(src["count"], 1)
        # Ensure image bytes are not referenced anywhere in serialized manifest or combined_text
        self.assertNotIn("image_data", json.dumps(src["manifest"]))

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_only_confirmed_audio_transcript_generates_summary(self):
        booking = self._make_closed_booking()
        MeetingAudioTranscript.objects.create(
            booking=booking,
            author=self.member,
            title="Online Part 1",
            original_filename="part1.webm",
            content_type="audio/webm",
            size_bytes=512,
            recording_source=MeetingAudioTranscript.RecordingSource.TAB_AND_MIC,
            transcription_status=MeetingAudioTranscript.TranscriptionStatus.SUCCEEDED,
            raw_transcript_text="RAW_WHISPER_DRAFT_MUST_NOT_LEAK",
            reviewed_text="Confirmed speech note: launch postponed to next week.",
            review_status=MeetingAudioTranscript.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            revision=2,
        )

        captured = {}

        def fake_groq(*, system_prompt, user_prompt, config):
            captured["user_prompt"] = user_prompt
            return _fake_summary_payload(overview_en="Audio-only combined summary.")

        with patch("bookings.summary_services.call_groq_chat", side_effect=fake_groq):
            res = self.client.post(self._gen_url(booking.id))

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["data"]["metadata"]["source_note_count"], 1)
        self.assertEqual(res.data["data"]["metadata"]["source_manifest"][0]["source_type"], "audio")
        self.assertIn("Source 1 (audio transcript)", captured["user_prompt"])
        self.assertIn("launch postponed to next week", captured["user_prompt"])
        self.assertNotIn("RAW_WHISPER_DRAFT_MUST_NOT_LEAK", captured["user_prompt"])

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_unverified_audio_transcript_strictly_excluded(self):
        booking = self._make_closed_booking()
        MeetingAudioTranscript.objects.create(
            booking=booking,
            author=self.member,
            original_filename="unverified.webm",
            content_type="audio/webm",
            size_bytes=256,
            transcription_status=MeetingAudioTranscript.TranscriptionStatus.SUCCEEDED,
            raw_transcript_text="UNVERIFIED_RAW_AUDIO_TEXT",
            reviewed_text="UNVERIFIED_EDITED_AUDIO_TEXT",
            review_status=MeetingAudioTranscript.ReviewStatus.UNVERIFIED,
            revision=1,
        )
        src = collect_source_notes(booking)
        self.assertEqual(src["count"], 0)
        self.assertEqual(src["confirmed_audio_count"], 0)
        self.assertNotIn("UNVERIFIED_RAW_AUDIO_TEXT", src["combined_text"])
        self.assertNotIn("UNVERIFIED_EDITED_AUDIO_TEXT", src["combined_text"])

        with patch("bookings.summary_services.call_groq_chat") as mock_call:
            res = self.client.post(self._gen_url(booking.id))
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["data"]["error_code"], "NO_NON_EMPTY_NOTES")
        self.assertEqual(mock_call.call_count, 0)

    @override_settings(**ENABLED_AI_SETTINGS)
    def test_typed_plus_handwritten_plus_confirmed_audio_and_staleness(self):
        booking = self._make_closed_booking()
        MeetingNote.objects.create(
            booking=booking,
            author=self.member,
            content="Typed note: Q1 budget review.",
            revision=1,
        )
        self._create_hw(
            booking,
            page_number=1,
            reviewed_text="Confirmed handwritten: hire 2 engineers.",
            review_status=HandwrittenMeetingNote.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            revision=2,
        )
        aud = MeetingAudioTranscript.objects.create(
            booking=booking,
            author=self.member,
            original_filename="meet.webm",
            content_type="audio/webm",
            size_bytes=1024,
            recording_source=MeetingAudioTranscript.RecordingSource.TAB_AND_MIC,
            transcription_status=MeetingAudioTranscript.TranscriptionStatus.SUCCEEDED,
            raw_transcript_text="RAW_AUDIO_IGNORED",
            reviewed_text="Confirmed audio: deploy staging on Monday.",
            review_status=MeetingAudioTranscript.ReviewStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            revision=2,
        )

        src = collect_source_notes(booking)
        self.assertEqual(src["count"], 3)
        self.assertEqual(src["typed_count"], 1)
        self.assertEqual(src["confirmed_handwritten_count"], 1)
        self.assertEqual(src["confirmed_audio_count"], 1)
        self.assertIn("Source 1 (typed)", src["combined_text"])
        self.assertIn("Source 2 (handwritten)", src["combined_text"])
        self.assertIn("Source 3 (audio transcript)", src["combined_text"])
        self.assertNotIn("RAW_AUDIO_IGNORED", src["combined_text"])

        with patch(
            "bookings.summary_services.call_groq_chat",
            return_value=_fake_summary_payload(),
        ):
            r_gen = self.client.post(self._gen_url(booking.id))
        self.assertEqual(r_gen.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r_gen.data["data"]["metadata"]["source_note_count"], 3)

        # Updating only raw_transcript_text must NOT mark stale
        aud.raw_transcript_text = "Different raw whisper output"
        aud.save(update_fields=["raw_transcript_text"])
        self.assertFalse(self.client.get(self._get_url(booking.id)).data["data"]["is_stale"])

        # Deleting the confirmed audio transcript DOES mark summary stale
        aud.delete()
        self.assertTrue(self.client.get(self._get_url(booking.id)).data["data"]["is_stale"])
