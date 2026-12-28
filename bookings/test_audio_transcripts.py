from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Team
from bookings.models import Booking, MeetingAudioTranscript

User = get_user_model()

ENABLED_AUDIO_SETTINGS = {
    "MEETING_AUDIO_ENABLED": True,
    "GROQ_API_KEY": "test-fake-groq-key-audio",
    "MEETING_AUDIO_MODEL": "whisper-large-v3-turbo",
    "MEETING_AUDIO_PROVIDER": "groq",
    "MEETING_AUDIO_MAX_UPLOAD_BYTES": 25 * 1024 * 1024,
    "MEETING_AUDIO_MAX_PER_BOOKING_PER_MEMBER": 3,
}


class AudioTranscriptTests(APITestCase):
    def setUp(self):
        self.team_a = Team.objects.create(name="Audio Team Alpha")
        self.team_b = Team.objects.create(name="Audio Team Beta")
        self.admin = User.objects.create_user(
            username="aud_admin",
            email="aud_admin@example.com",
            password="Password123!",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.member_a1 = User.objects.create_user(
            username="aud_a1",
            email="aud_a1@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=True,
        )
        self.member_a2 = User.objects.create_user(
            username="aud_a2",
            email="aud_a2@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_a,
            is_active=True,
        )
        self.member_b1 = User.objects.create_user(
            username="aud_b1",
            email="aud_b1@example.com",
            password="Password123!",
            role=User.Role.TEAM_MEMBER,
            team=self.team_b,
            is_active=True,
        )
        self.client = APIClient()

    def _make_active_booking(self, *, team=None, requester=None, started=True):
        now = timezone.now().replace(second=0, microsecond=0)
        return Booking.objects.create(
            team=team or self.team_a,
            requester=requester or self.member_a1,
            purpose="Audio Transcription Test",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(minutes=50),
            original_start_time=now - timedelta(minutes=10),
            original_end_time=now + timedelta(minutes=50),
            status=Booking.Status.APPROVED,
            actual_start_time=(now - timedelta(minutes=10)) if started else None,
        )

    def _list_url(self, booking_id):
        return f"/api/bookings/{booking_id}/audio-transcripts/"

    def _transcribe_url(self, booking_id):
        return f"/api/bookings/{booking_id}/audio-transcripts/transcribe/"

    def _review_url(self, booking_id, transcript_id):
        return f"/api/bookings/{booking_id}/audio-transcripts/{transcript_id}/review/"

    def _detail_url(self, booking_id, transcript_id):
        return f"/api/bookings/{booking_id}/audio-transcripts/{transcript_id}/"

    def _admin_url(self, booking_id):
        return f"/api/admin/bookings/{booking_id}/audio-transcripts/"

    def _sample_audio(self, name="meeting.webm", data=b"fake-webm-bytes", mime="audio/webm"):
        return SimpleUploadedFile(name, data, content_type=mime)

    @override_settings(**ENABLED_AUDIO_SETTINGS)
    def test_transcribe_saves_unverified_draft_and_no_audio_bytes_or_consent_fields(self):
        booking = self._make_active_booking()
        self.client.force_authenticate(user=self.member_a1)

        with patch(
            "bookings.audio_views.transcribe_audio_with_groq",
            return_value=(
                "আজকের মিটিংয়ে আমরা বাজেট নিয়ে আলোচনা করেছি। Action: send proposal.",
                {"provider": "groq", "model": "whisper-large-v3-turbo", "latency_ms": 22.0},
            ),
        ) as mock_call:
            res = self.client.post(
                self._transcribe_url(booking.id),
                {
                    "audio": self._sample_audio(),
                    "title": "Part 1",
                    "duration_seconds": "125",
                    "recording_source": "TAB_AND_MIC",
                },
                format="multipart",
            )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(mock_call.call_count, 1)

        t = res.data["data"]["transcript"]
        self.assertEqual(t["title"], "Part 1")
        self.assertEqual(t["duration_seconds"], 125)
        self.assertEqual(t["recording_source"], "TAB_AND_MIC")
        self.assertEqual(t["transcription_status"], "SUCCEEDED")
        self.assertEqual(t["review_status"], "UNVERIFIED")
        self.assertIsNone(t["confirmed_at"])
        self.assertEqual(t["reviewed_text"], "")
        self.assertIn("বাজেট", t["raw_transcript_text"])
        self.assertNotIn("audio_data", t)
        self.assertNotIn("consent", str(t).lower())

        # Confirm model has no binary audio or consent fields
        field_names = {f.name for f in MeetingAudioTranscript._meta.get_fields()}
        self.assertNotIn("audio_data", field_names)
        self.assertFalse(any("consent" in f for f in field_names))

    @override_settings(**ENABLED_AUDIO_SETTINGS)
    def test_invalid_file_type_empty_and_oversized_rejected(self):
        booking = self._make_active_booking()
        self.client.force_authenticate(user=self.member_a1)

        r_ext = self.client.post(
            self._transcribe_url(booking.id),
            {"audio": self._sample_audio("note.txt", b"hello", "text/plain")},
            format="multipart",
        )
        self.assertEqual(r_ext.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_ext.headers.get("Cache-Control"), "private, no-store")

        r_empty = self.client.post(
            self._transcribe_url(booking.id),
            {"audio": self._sample_audio("empty.webm", b"", "audio/webm")},
            format="multipart",
        )
        self.assertEqual(r_empty.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_empty.data["data"]["error_code"], "AUDIO_EMPTY_FILE")

        with override_settings(MEETING_AUDIO_MAX_UPLOAD_BYTES=10):
            r_big = self.client.post(
                self._transcribe_url(booking.id),
                {"audio": self._sample_audio("big.mp3", b"x" * 11, "audio/mpeg")},
                format="multipart",
            )
        self.assertEqual(r_big.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_big.data["data"]["error_code"], "AUDIO_FILE_TOO_LARGE")

    @override_settings(**{**ENABLED_AUDIO_SETTINGS, "MEETING_AUDIO_ENABLED": False})
    def test_disabled_or_missing_key_returns_503(self):
        booking = self._make_active_booking()
        self.client.force_authenticate(user=self.member_a1)

        r_dis = self.client.post(
            self._transcribe_url(booking.id),
            {"audio": self._sample_audio()},
            format="multipart",
        )
        self.assertEqual(r_dis.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(r_dis.data["data"]["error_code"], "AUDIO_TRANSCRIPTION_DISABLED")

        with override_settings(MEETING_AUDIO_ENABLED=True, GROQ_API_KEY=""):
            r_key = self.client.post(
                self._transcribe_url(booking.id),
                {"audio": self._sample_audio()},
                format="multipart",
            )
        self.assertEqual(r_key.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(r_key.data["data"]["error_code"], "AUDIO_PROVIDER_NOT_CONFIGURED")

    @override_settings(**ENABLED_AUDIO_SETTINGS)
    def test_review_confirm_empty_block_stale_revision_and_delete(self):
        booking = self._make_active_booking()
        item = MeetingAudioTranscript.objects.create(
            booking=booking,
            author=self.member_a1,
            original_filename="part1.webm",
            content_type="audio/webm",
            size_bytes=50,
            transcription_status=MeetingAudioTranscript.TranscriptionStatus.SUCCEEDED,
            raw_transcript_text="Draft transcript text",
            revision=1,
        )
        self.client.force_authenticate(user=self.member_a1)

        # Empty confirm blocked
        r_empty = self.client.patch(
            self._review_url(booking.id, item.id),
            {"reviewed_text": "   ", "confirm": True, "expected_revision": 1},
            format="json",
        )
        self.assertEqual(r_empty.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid confirm succeeds
        r_ok = self.client.patch(
            self._review_url(booking.id, item.id),
            {"reviewed_text": "Verified transcript", "confirm": True, "expected_revision": 1},
            format="json",
        )
        self.assertEqual(r_ok.status_code, status.HTTP_200_OK)
        t = r_ok.data["data"]["transcript"]
        self.assertEqual(t["review_status"], "CONFIRMED")
        self.assertIsNotNone(t["confirmed_at"])
        self.assertEqual(t["revision"], 2)

        # Stale expected_revision rejected
        r_stale = self.client.patch(
            self._review_url(booking.id, item.id),
            {"reviewed_text": "Stale edit", "confirm": False, "expected_revision": 1},
            format="json",
        )
        self.assertEqual(r_stale.status_code, status.HTTP_409_CONFLICT)

        # Delete removes cleanly
        r_del = self.client.delete(self._detail_url(booking.id, item.id))
        self.assertEqual(r_del.status_code, status.HTTP_200_OK)
        self.assertEqual(r_del.headers.get("Cache-Control"), "private, no-store")
        self.assertFalse(MeetingAudioTranscript.objects.filter(pk=item.id).exists())

    @override_settings(**ENABLED_AUDIO_SETTINGS)
    def test_auth_rbac_cross_booking_admin_readonly_and_closed_booking_guards(self):
        b1 = self._make_active_booking(team=self.team_a, requester=self.member_a1)
        b2 = self._make_active_booking(team=self.team_b, requester=self.member_b1)
        item = MeetingAudioTranscript.objects.create(
            booking=b1,
            author=self.member_a1,
            original_filename="guard.webm",
            content_type="audio/webm",
            size_bytes=20,
            transcription_status=MeetingAudioTranscript.TranscriptionStatus.SUCCEEDED,
            raw_transcript_text="Private transcript",
            revision=1,
        )

        # Anonymous -> 401
        self.client.force_authenticate(user=None)
        r_anon = self.client.get(self._list_url(b1.id))
        self.assertEqual(r_anon.status_code, 401)
        self.assertEqual(r_anon.headers.get("Cache-Control"), "private, no-store")

        # Cross-team -> 403
        self.client.force_authenticate(user=self.member_b1)
        self.assertEqual(self.client.get(self._list_url(b1.id)).status_code, 403)
        self.assertEqual(self.client.delete(self._detail_url(b1.id, item.id)).status_code, 403)

        # Same-team peer -> 404 on mutate, empty list on GET
        self.client.force_authenticate(user=self.member_a2)
        self.assertEqual(self.client.get(self._list_url(b1.id)).data["data"]["count"], 0)
        self.assertEqual(self.client.delete(self._detail_url(b1.id, item.id)).status_code, 404)

        # Cross-booking ID substitution -> 404
        self.client.force_authenticate(user=self.member_b1)
        self.assertEqual(self.client.delete(self._detail_url(b2.id, item.id)).status_code, 404)

        # Admin read-only: GET allowed, mutations blocked
        self.client.force_authenticate(user=self.admin)
        r_adm = self.client.get(self._admin_url(b1.id))
        self.assertEqual(r_adm.status_code, 200)
        self.assertEqual(r_adm.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(r_adm.data["data"]["total_count"], 1)
        self.assertEqual(
            self.client.post(
                self._transcribe_url(b1.id), {"audio": self._sample_audio()}, format="multipart"
            ).status_code,
            403,
        )
        self.assertEqual(self.client.delete(self._detail_url(b1.id, item.id)).status_code, 403)
        self.assertEqual(
            self.client.post(self._admin_url(b1.id), {}, format="json").status_code, 405
        )

        # Closed post-grace booking -> 409
        now = timezone.now().replace(second=0, microsecond=0)
        b_closed = Booking.objects.create(
            team=self.team_a,
            requester=self.member_a1,
            purpose="Closed Audio Booking",
            start_time=now - timedelta(hours=5),
            end_time=now - timedelta(hours=4),
            original_start_time=now - timedelta(hours=5),
            original_end_time=now - timedelta(hours=4),
            status=Booking.Status.APPROVED,
            actual_start_time=now - timedelta(hours=5),
        )
        self.client.force_authenticate(user=self.member_a1)
        r_closed = self.client.post(
            self._transcribe_url(b_closed.id),
            {"audio": self._sample_audio()},
            format="multipart",
        )
        self.assertEqual(r_closed.status_code, 409)
