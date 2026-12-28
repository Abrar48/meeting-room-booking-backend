"""Groq Whisper audio transcription service (raw audio is NEVER stored in DB)."""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any

from django.conf import settings

from bookings.note_services import get_notes_max_length

ALLOWED_AUDIO_EXTENSIONS = (
    ".webm",
    ".mp3",
    ".m4a",
    ".wav",
    ".ogg",
    ".mp4",
    ".mpeg",
    ".mpga",
)

ALLOWED_AUDIO_MIME_TYPES = frozenset(
    {
        "audio/webm",
        "video/webm",
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/x-m4a",
        "audio/m4a",
        "video/mp4",
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/ogg",
        "application/ogg",
        "audio/mpga",
    }
)

_EXT_DEFAULT_MIME = {
    ".webm": "audio/webm",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".mp4": "audio/mp4",
    ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg",
}


class AudioTranscriptionError(Exception):
    """Safe domain error without raw audio bytes, API keys, or upstream secrets."""

    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass(frozen=True)
class ValidatedAudioUpload:
    data: bytes
    safe_filename: str
    content_type: str
    size_bytes: int


def get_audio_config() -> dict[str, Any]:
    return {
        "enabled": bool(getattr(settings, "MEETING_AUDIO_ENABLED", False)),
        "provider": (getattr(settings, "MEETING_AUDIO_PROVIDER", "groq") or "groq").strip(),
        "model": (
            getattr(settings, "MEETING_AUDIO_MODEL", "whisper-large-v3-turbo")
            or "whisper-large-v3-turbo"
        ).strip(),
        "api_key": (getattr(settings, "GROQ_API_KEY", "") or "").strip(),
        "base_url": (
            getattr(settings, "GROQ_API_BASE_URL", "https://api.groq.com/openai/v1")
            or "https://api.groq.com/openai/v1"
        )
        .strip()
        .rstrip("/"),
        "max_upload_bytes": int(
            getattr(settings, "MEETING_AUDIO_MAX_UPLOAD_BYTES", 25 * 1024 * 1024)
        ),
        "max_per_member": int(getattr(settings, "MEETING_AUDIO_MAX_PER_BOOKING_PER_MEMBER", 3)),
        "timeout_seconds": max(5, int(getattr(settings, "MEETING_AUDIO_TIMEOUT_SECONDS", 90))),
    }


def get_audio_limits() -> dict[str, Any]:
    cfg = get_audio_config()
    return {
        "enabled": cfg["enabled"],
        "provider": cfg["provider"],
        "model": cfg["model"],
        "max_upload_bytes": cfg["max_upload_bytes"],
        "max_per_booking_per_member": cfg["max_per_member"],
        "allowed_extensions": list(ALLOWED_AUDIO_EXTENSIONS),
        "allowed_mime_types": sorted(ALLOWED_AUDIO_MIME_TYPES),
        "max_reviewed_text_length": get_notes_max_length(),
    }


def sanitize_audio_filename(raw_name: str | None) -> str:
    if not raw_name:
        return "recording.webm"
    base = os.path.basename(str(raw_name).replace("\\", "/")).strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not cleaned:
        return "recording.webm"
    return cleaned[:200]


def validate_audio_upload(uploaded_file) -> ValidatedAudioUpload:
    if uploaded_file is None:
        raise AudioTranscriptionError(
            "AUDIO_FILE_REQUIRED",
            "An audio file upload ('audio') is required.",
            400,
        )

    cfg = get_audio_config()
    max_bytes = cfg["max_upload_bytes"]
    safe_name = sanitize_audio_filename(getattr(uploaded_file, "name", None))
    _, ext = os.path.splitext(safe_name.lower())

    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        allowed_str = ", ".join(ALLOWED_AUDIO_EXTENSIONS)
        raise AudioTranscriptionError(
            "AUDIO_UNSUPPORTED_FORMAT",
            f"Unsupported audio file extension. Allowed formats: {allowed_str}.",
            400,
        )

    raw_mime = (getattr(uploaded_file, "content_type", "") or "").split(";")[0].strip().lower()
    if raw_mime and raw_mime not in ALLOWED_AUDIO_MIME_TYPES:
        raise AudioTranscriptionError(
            "AUDIO_UNSUPPORTED_MIME",
            f"Unsupported audio MIME type ({raw_mime}).",
            400,
        )

    reported_size = getattr(uploaded_file, "size", None)
    if reported_size is not None and reported_size <= 0:
        raise AudioTranscriptionError(
            "AUDIO_EMPTY_FILE",
            "The uploaded audio file is empty.",
            400,
        )
    if reported_size is not None and reported_size > max_bytes:
        max_mb = max_bytes // (1024 * 1024)
        raise AudioTranscriptionError(
            "AUDIO_FILE_TOO_LARGE",
            f"Audio file exceeds the maximum upload size of {max_mb} MB.",
            400,
        )

    raw_bytes = uploaded_file.read(max_bytes + 1)
    if not raw_bytes:
        raise AudioTranscriptionError(
            "AUDIO_EMPTY_FILE",
            "The uploaded audio file is empty.",
            400,
        )
    if len(raw_bytes) > max_bytes:
        max_mb = max_bytes // (1024 * 1024)
        raise AudioTranscriptionError(
            "AUDIO_FILE_TOO_LARGE",
            f"Audio file exceeds the maximum upload size of {max_mb} MB.",
            400,
        )

    content_type = raw_mime or _EXT_DEFAULT_MIME.get(ext, "audio/webm")
    return ValidatedAudioUpload(
        data=raw_bytes,
        safe_filename=safe_name,
        content_type=content_type,
        size_bytes=len(raw_bytes),
    )


def _build_multipart_body(
    *,
    fields: dict[str, str],
    file_field: str,
    filename: str,
    content_type: str,
    file_bytes: bytes,
) -> tuple[bytes, str]:
    boundary = f"----MeetingRoomAudio{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        parts.append(f"{value}\r\n".encode("utf-8"))

    safe_file = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
    parts.append(f"--{boundary}\r\n".encode("utf-8"))
    parts.append(
        (
            f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_file}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcribe_audio_with_groq(
    audio_bytes: bytes,
    filename: str,
    content_type: str,
    *,
    config: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """POST audio directly to Groq Whisper API via stdlib urllib (zero raw audio persisted)."""
    cfg = config or get_audio_config()
    if not cfg["enabled"]:
        raise AudioTranscriptionError(
            "AUDIO_TRANSCRIPTION_DISABLED",
            "Audio transcription is currently disabled.",
            503,
        )
    if not cfg["api_key"]:
        raise AudioTranscriptionError(
            "AUDIO_PROVIDER_NOT_CONFIGURED",
            "Audio transcription provider API key is not configured.",
            503,
        )

    url = f"{cfg['base_url']}/audio/transcriptions"
    body, multipart_content_type = _build_multipart_body(
        fields={
            "model": cfg["model"],
            "response_format": "json",
        },
        file_field="file",
        filename=filename,
        content_type=content_type,
        file_bytes=audio_bytes,
    )
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": multipart_content_type,
            "Accept": "application/json",
            "User-Agent": "MeetingRoomBooking/1.0",
        },
        method="POST",
    )

    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=float(cfg["timeout_seconds"])) as resp:
            raw_resp = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        code = exc.code
        if code in (401, 403):
            raise AudioTranscriptionError(
                "AUDIO_PROVIDER_AUTH_FAILED",
                "Audio transcription provider rejected credentials.",
                502,
            ) from exc
        if code == 429:
            raise AudioTranscriptionError(
                "AUDIO_RATE_LIMITED",
                "Audio transcription rate limit exceeded. Please try again later.",
                429,
            ) from exc
        if code in (500, 502, 503):
            raise AudioTranscriptionError(
                "AUDIO_PROVIDER_UNAVAILABLE",
                "Audio transcription provider is temporarily unavailable.",
                503,
            ) from exc
        raise AudioTranscriptionError(
            "AUDIO_PROVIDER_ERROR",
            "Audio transcription provider returned an unexpected error.",
            502,
        ) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise AudioTranscriptionError(
            "AUDIO_PROVIDER_TIMEOUT",
            "Audio transcription request timed out.",
            504,
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise AudioTranscriptionError(
                "AUDIO_PROVIDER_TIMEOUT",
                "Audio transcription request timed out.",
                504,
            ) from exc
        raise AudioTranscriptionError(
            "AUDIO_CONNECTION_ERROR",
            "Unable to connect to the audio transcription provider.",
            503,
        ) from exc
    except OSError as exc:
        raise AudioTranscriptionError(
            "AUDIO_CONNECTION_ERROR",
            "Unable to reach the audio transcription provider.",
            503,
        ) from exc

    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    try:
        parsed = json.loads(raw_resp)
    except json.JSONDecodeError as exc:
        raise AudioTranscriptionError(
            "AUDIO_MALFORMED_RESPONSE",
            "Audio transcription provider returned an unreadable response.",
            502,
        ) from exc

    text = parsed.get("text") if isinstance(parsed, dict) else None
    if not isinstance(text, str):
        raise AudioTranscriptionError(
            "AUDIO_MALFORMED_RESPONSE",
            "Audio transcription response did not include transcript text.",
            502,
        )

    cleaned_text = text.strip()
    if not cleaned_text:
        raise AudioTranscriptionError(
            "AUDIO_EMPTY_TRANSCRIPT",
            "No speech text could be detected in the uploaded audio.",
            502,
        )

    return cleaned_text, {
        "provider": cfg["provider"],
        "model": str(parsed.get("model") or cfg["model"]),
        "latency_ms": latency_ms,
    }
