"""Safe image validation, normalization, and limits for handwritten meeting notes."""

from __future__ import annotations

import io
import os
import re
import warnings
from dataclasses import dataclass

from django.conf import settings
from PIL import Image, ImageOps, UnidentifiedImageError

ALLOWED_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png"}
_DISALLOWED_TEXT_SIGNATURES = (
    b"<svg",
    b"<?xml",
    b"<!doctype html",
    b"<html",
    b"<script",
    b"MZ",
    b"\x7fELF",
)


class HandwrittenImageError(Exception):
    """Safe domain error for invalid or oversized uploaded images."""

    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass(frozen=True)
class NormalizedImageResult:
    data: bytes
    content_type: str
    width: int
    height: int
    size_bytes: int
    safe_filename: str


def get_handwritten_limits() -> dict[str, int]:
    return {
        "max_upload_bytes": int(
            getattr(settings, "HANDWRITTEN_NOTE_MAX_UPLOAD_BYTES", 10 * 1024 * 1024)
        ),
        "max_stored_bytes": int(
            getattr(settings, "HANDWRITTEN_NOTE_MAX_STORED_BYTES", 1 * 1024 * 1024)
        ),
        "max_pixels": int(getattr(settings, "HANDWRITTEN_NOTE_MAX_PIXELS", 16_000_000)),
        "max_pages_per_member": int(getattr(settings, "HANDWRITTEN_NOTE_MAX_PAGES_PER_MEMBER", 3)),
        "max_dimension": int(getattr(settings, "HANDWRITTEN_NOTE_MAX_DIMENSION", 2048)),
    }


def sanitize_filename(raw_name: str | None) -> str:
    if not raw_name:
        return "page.jpg"
    base = os.path.basename(str(raw_name).replace("\\", "/")).strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not cleaned:
        return "page.jpg"
    return cleaned[:120]


def validate_and_normalize_image(uploaded_file) -> NormalizedImageResult:
    """Validate uploaded image bytes, strip metadata, orient, and compress safely.

    Never trusts client-provided Content-Type or filename extension.
    Never crops notebook text; downscales proportionally if needed to fit stored cap.
    """
    limits = get_handwritten_limits()
    max_upload = limits["max_upload_bytes"]
    max_stored = limits["max_stored_bytes"]
    max_pixels = limits["max_pixels"]
    max_dim = limits["max_dimension"]

    if uploaded_file is None:
        raise HandwrittenImageError("MISSING_IMAGE", "An image file is required.", 400)

    reported_size = getattr(uploaded_file, "size", 0) or 0
    if reported_size <= 0:
        raise HandwrittenImageError("EMPTY_IMAGE", "Uploaded image file is empty.", 400)
    if reported_size > max_upload:
        raise HandwrittenImageError(
            "IMAGE_UPLOAD_TOO_LARGE",
            f"Image exceeds maximum upload size of {max_upload // (1024 * 1024)} MB.",
            400,
        )

    raw_bytes = uploaded_file.read(max_upload + 1)
    if not raw_bytes:
        raise HandwrittenImageError("EMPTY_IMAGE", "Uploaded image file is empty.", 400)
    if len(raw_bytes) > max_upload:
        raise HandwrittenImageError(
            "IMAGE_UPLOAD_TOO_LARGE",
            f"Image exceeds maximum upload size of {max_upload // (1024 * 1024)} MB.",
            400,
        )

    head = raw_bytes[:512].lstrip().lower()
    for sig in _DISALLOWED_TEXT_SIGNATURES:
        if head.startswith(sig.lower()):
            raise HandwrittenImageError(
                "UNSUPPORTED_IMAGE_TYPE",
                "Only JPEG and PNG image files are supported.",
                400,
            )

    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw_bytes)) as probe:
                detected_format = (probe.format or "").upper()
                if detected_format not in ALLOWED_FORMATS:
                    raise HandwrittenImageError(
                        "UNSUPPORTED_IMAGE_TYPE",
                        "Only JPEG and PNG image files are supported.",
                        400,
                    )
                w, h = probe.size
                if w <= 0 or h <= 0 or (w * h) > max_pixels:
                    raise HandwrittenImageError(
                        "IMAGE_TOO_MANY_PIXELS",
                        (
                            f"Image exceeds the maximum allowed {max_pixels // 1_000_000} "
                            "megapixel limit."
                        ),
                        400,
                    )
                probe.verify()

            with Image.open(io.BytesIO(raw_bytes)) as img:
                img = ImageOps.exif_transpose(img)
                if img.width <= 0 or img.height <= 0 or (img.width * img.height) > max_pixels:
                    raise HandwrittenImageError(
                        "IMAGE_TOO_MANY_PIXELS",
                        (
                            f"Image exceeds the maximum allowed {max_pixels // 1_000_000} "
                            "megapixel limit."
                        ),
                        400,
                    )
                # Strip all EXIF / GPS / ICC / comments by copying pixels into a fresh Image
                if detected_format == "PNG" and img.mode in ("RGBA", "LA", "P"):
                    base_img = img.convert("RGBA")
                    out_format = "PNG"
                else:
                    base_img = img.convert("RGB")
                    out_format = "JPEG"

                if max(base_img.width, base_img.height) > max_dim:
                    base_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

                encoded = _encode_within_limit(
                    base_img,
                    out_format=out_format,
                    max_stored_bytes=max_stored,
                )
                final_bytes, final_w, final_h, final_ct = encoded
    except HandwrittenImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise HandwrittenImageError(
            "IMAGE_TOO_MANY_PIXELS",
            f"Image exceeds the maximum allowed {max_pixels // 1_000_000} megapixel limit.",
            400,
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise HandwrittenImageError(
            "MALFORMED_IMAGE",
            "The uploaded file is not a valid JPEG or PNG image.",
            400,
        ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max

    return NormalizedImageResult(
        data=final_bytes,
        content_type=final_ct,
        width=final_w,
        height=final_h,
        size_bytes=len(final_bytes),
        safe_filename=sanitize_filename(getattr(uploaded_file, "name", None)),
    )


def _encode_within_limit(
    image: Image.Image,
    *,
    out_format: str,
    max_stored_bytes: int,
) -> tuple[bytes, int, int, str]:
    """Re-encode cleanly without metadata, scaling down proportionally if over limit."""
    working = image.copy()

    if out_format == "PNG":
        buf = io.BytesIO()
        working.save(buf, format="PNG", optimize=True)
        raw = buf.getvalue()
        if len(raw) <= max_stored_bytes:
            return raw, working.width, working.height, "image/png"
        # Flatten alpha onto white background and fall back to JPEG to preserve legibility
        bg = Image.new("RGB", working.size, (255, 255, 255))
        bg.paste(working, mask=working.split()[-1] if working.mode == "RGBA" else None)
        working = bg

    for quality in (85, 75, 65, 55):
        buf = io.BytesIO()
        working.save(buf, format="JPEG", quality=quality, optimize=True)
        raw = buf.getvalue()
        if len(raw) <= max_stored_bytes:
            return raw, working.width, working.height, "image/jpeg"

    # Proportionally downscale without cropping if still over stored cap
    for scale in (0.75, 0.55, 0.4):
        scaled = working.copy()
        new_w = max(1, int(working.width * scale))
        new_h = max(1, int(working.height * scale))
        scaled = scaled.resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        scaled.save(buf, format="JPEG", quality=70, optimize=True)
        raw = buf.getvalue()
        if len(raw) <= max_stored_bytes:
            return raw, scaled.width, scaled.height, "image/jpeg"

    raise HandwrittenImageError(
        "IMAGE_STORED_SIZE_EXCEEDED",
        f"Normalized image still exceeds the {max_stored_bytes // 1024} KB storage limit.",
        400,
    )
