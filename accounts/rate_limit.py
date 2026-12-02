import hashlib
import math
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import AuthRateLimit


def _hash_identifier(scope: str, identifier: str) -> str:
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:48]
    return f"{scope}:{digest}"


def get_client_ip(request) -> str:
    if getattr(settings, "AUTH_TRUST_X_FORWARDED_FOR", False):
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            first_ip = forwarded.split(",")[0].strip()
            if first_ip:
                return first_ip
    return (request.META.get("REMOTE_ADDR") or "unknown").strip()


def normalize_login_identifier(username: str) -> str:
    return username.strip().lower()


def build_login_rate_limit_keys(request, username: str) -> tuple[str, str]:
    normalized_user = normalize_login_identifier(username)
    client_ip = get_client_ip(request)
    return (
        _hash_identifier("login_acct", normalized_user),
        _hash_identifier("login_ip", client_ip),
    )


def build_password_change_key(user_id: int) -> str:
    return _hash_identifier("pw_change", str(user_id))


def _remaining_seconds(locked_until, now) -> int:
    delta = (locked_until - now).total_seconds()
    return max(1, math.ceil(delta))


def check_rate_limit(key: str, *, now=None) -> int | None:
    current_time = now or timezone.now()
    with transaction.atomic():
        record = (
            AuthRateLimit.objects.select_for_update()
            .filter(key=key)
            .first()
        )
        if record is None or record.locked_until is None:
            return None
        if record.locked_until > current_time:
            return _remaining_seconds(record.locked_until, current_time)
        return None


def record_failure(
    key: str,
    *,
    max_attempts: int,
    window_seconds: int,
    now=None,
) -> int | None:
    current_time = now or timezone.now()
    window_delta = timedelta(seconds=window_seconds)

    with transaction.atomic():
        record = (
            AuthRateLimit.objects.select_for_update()
            .filter(key=key)
            .first()
        )

        if record is None:
            is_locked = 1 >= max_attempts
            locked_until = (
                current_time + window_delta if is_locked else None
            )
            AuthRateLimit.objects.create(
                key=key,
                attempts=1,
                window_started_at=current_time,
                locked_until=locked_until,
            )
            return window_seconds if is_locked else None

        window_expired = (
            record.window_started_at + window_delta <= current_time
        )
        lock_expired = (
            record.locked_until is not None
            and record.locked_until <= current_time
        )

        if lock_expired or (record.locked_until is None and window_expired):
            record.attempts = 1
            record.window_started_at = current_time
            record.locked_until = (
                current_time + window_delta if 1 >= max_attempts else None
            )
            record.save(
                update_fields=["attempts", "window_started_at", "locked_until"],
            )
            return window_seconds if record.locked_until else None

        if record.locked_until is not None and record.locked_until > current_time:
            return _remaining_seconds(record.locked_until, current_time)

        record.attempts += 1
        if record.attempts >= max_attempts:
            record.locked_until = current_time + window_delta
        record.save(update_fields=["attempts", "locked_until"])
        return None


def clear_rate_limit(key: str) -> None:
    with transaction.atomic():
        AuthRateLimit.objects.filter(key=key).delete()
