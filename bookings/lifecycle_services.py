import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from accounts.models import User
from bookings.locks import acquire_booking_schedule_lock
from bookings.models import (
    Booking,
    BookingAuditLog,
    MeetingExtensionRequest,
)
from bookings.notifications import (
    notify_extension_approved,
    notify_extension_rejected,
    notify_extension_requested,
    notify_extension_withdrawn,
    notify_meeting_rescheduled,
)

DHAKA_TZ = dt_timezone(timedelta(hours=6))


class LifecycleRuleError(APIException):
    def __init__(
        self,
        detail: str,
        *,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        extra_data: dict | None = None,
    ):
        self.status_code = status_code
        self.detail = detail
        self.extra_data = extra_data or {}


@dataclass
class RescheduleShift:
    booking: Booking
    old_start: object
    old_end: object
    new_start: object
    new_end: object
    delay_minutes: int


@dataclass
class ExtensionImpact:
    booking: Booking
    requested_minutes: int
    previous_end: object
    proposed_end: object
    is_conflict_free: bool
    is_feasible: bool
    block_reason: str | None
    shifts: list[RescheduleShift]
    max_delay_minutes: int
    preview_hash: str


def get_booking_lifecycle_state(booking: Booking, *, now=None) -> str:
    if booking.actual_finish_time is not None:
        return "FINISHED"

    current_time = now or timezone.now()
    if booking.status == Booking.Status.APPROVED and current_time >= booking.end_time:
        return "TIME_EXPIRED"

    if booking.actual_start_time is not None:
        ending_soon_threshold = timedelta(
            minutes=getattr(settings, "MEETING_ENDING_SOON_MINUTES", 10),
        )
        if booking.end_time - current_time <= ending_soon_threshold:
            return "ENDING_SOON"
        return "IN_PROGRESS"

    return "NOT_STARTED"


def _resolve_early_finish_scheduled_end(booking: Booking):
    if booking.scheduled_end_before_early_finish is not None:
        return booking.scheduled_end_before_early_finish
    if not booking.released_early:
        return None
    audit_prev = (
        BookingAuditLog.objects.filter(
            booking_id=booking.id,
            action=BookingAuditLog.Action.EARLY_FINISHED,
            previous_end_time__isnull=False,
        )
        .order_by("-id")
        .values_list("previous_end_time", flat=True)
        .first()
    )
    return audit_prev


def compute_booking_lifecycle_summary(booking: Booking, *, now=None) -> dict:
    """Centralized authoritative lifecycle/display status & time-tracking calculation."""
    current_time = now or timezone.now()
    effective_sched_start = booking.scheduled_start_before_early_start or booking.start_time

    if booking.status != Booking.Status.APPROVED:
        return {
            "lifecycle_status": booking.status,
            "effective_scheduled_start_time": effective_sched_start,
            "effective_scheduled_end_time": booking.end_time,
            "effective_completion_time": None,
            "completion_time_source": None,
            "actual_duration_minutes": None,
            "time_saved_minutes": None,
            "started_early_minutes": None,
        }

    prior_sched_end = _resolve_early_finish_scheduled_end(booking)
    effective_sched_end = prior_sched_end or booking.end_time

    if booking.released_early:
        lifecycle_status = "EARLY_FINISHED"
        completion_time = booking.actual_finish_time
        completion_source = "RECORDED" if completion_time is not None else None
        time_saved = (
            max(0, int((effective_sched_end - completion_time).total_seconds() // 60))
            if (completion_time is not None and effective_sched_end > completion_time)
            else None
        )
    elif booking.actual_finish_time is not None:
        lifecycle_status = "FINISHED"
        completion_time = booking.actual_finish_time
        completion_source = "RECORDED"
        time_saved = None
    elif booking.actual_start_time is not None:
        if current_time >= booking.end_time:
            lifecycle_status = "FINISHED"
            completion_time = booking.end_time
            completion_source = "SCHEDULED_END"
        else:
            lifecycle_status = "IN_PROGRESS"
            completion_time = None
            completion_source = None
        time_saved = None
    else:
        if current_time >= booking.end_time:
            lifecycle_status = "NOT_ATTENDED"
        else:
            lifecycle_status = "CONFIRMED"
        completion_time = None
        completion_source = None
        time_saved = None

    actual_duration_minutes = None
    if booking.actual_start_time is not None and completion_time is not None:
        delta_secs = (completion_time - booking.actual_start_time).total_seconds()
        if delta_secs >= 0:
            actual_duration_minutes = int(delta_secs // 60)

    started_early_minutes = None
    if booking.actual_start_time is not None and effective_sched_start > booking.actual_start_time:
        started_early_minutes = max(
            0, int((effective_sched_start - booking.actual_start_time).total_seconds() // 60)
        )

    return {
        "lifecycle_status": lifecycle_status,
        "effective_scheduled_start_time": effective_sched_start,
        "effective_scheduled_end_time": effective_sched_end,
        "effective_completion_time": completion_time,
        "completion_time_source": completion_source,
        "actual_duration_minutes": actual_duration_minutes,
        "time_saved_minutes": time_saved,
        "started_early_minutes": started_early_minutes,
    }


def evaluate_start_eligibility(
    booking: Booking,
    *,
    actor: User | None = None,
    now=None,
) -> dict:
    """
    Evaluate whether an approved booking can currently be started (on-time or early)
    without any arbitrary early-start time limit.
    """
    from bookings.services import has_overlapping_booking

    current_time = now or timezone.now()
    is_early_start = current_time < booking.start_time

    if booking.status != Booking.Status.APPROVED:
        return {
            "can_start": False,
            "is_early_start": is_early_start,
            "start_blocked_reason": "Only confirmed (APPROVED) bookings can be started.",
        }

    if booking.actual_finish_time is not None or booking.released_early:
        return {
            "can_start": False,
            "is_early_start": is_early_start,
            "start_blocked_reason": "This meeting has already finished.",
        }

    if booking.actual_start_time is not None:
        return {
            "can_start": False,
            "is_early_start": False,
            "start_blocked_reason": "This meeting has already started.",
        }

    if current_time >= booking.end_time:
        return {
            "can_start": False,
            "is_early_start": False,
            "start_blocked_reason": (
                "Cannot start meeting because its scheduled window has expired."
            ),
        }

    if actor is not None and not (
        actor.role == User.Role.ADMIN
        or (
            actor.role == User.Role.TEAM_MEMBER
            and getattr(actor, "is_active", False)
            and actor.team_id is not None
            and actor.team_id == booking.team_id
        )
    ):
        return {
            "can_start": False,
            "is_early_start": is_early_start,
            "start_blocked_reason": (
                "Only a member of this team or an administrator can start this meeting."
            ),
        }

    active_other_exists = (
        Booking.objects.filter(
            status=Booking.Status.APPROVED,
            actual_start_time__isnull=False,
            actual_finish_time__isnull=True,
            end_time__gt=current_time,
        )
        .exclude(id=booking.id)
        .exists()
    )
    if active_other_exists:
        return {
            "can_start": False,
            "is_early_start": is_early_start,
            "start_blocked_reason": (
                "Another meeting is currently in progress. "
                "Finish it before starting a new meeting."
            ),
        }

    if is_early_start and has_overlapping_booking(
        start_time=current_time,
        end_time=booking.end_time,
        exclude_booking_id=booking.id,
        lock_rows=False,
    ):
        return {
            "can_start": False,
            "is_early_start": True,
            "start_blocked_reason": (
                "Early start is unavailable because the room has a conflicting reservation."
            ),
        }

    return {
        "can_start": True,
        "is_early_start": is_early_start,
        "start_blocked_reason": None,
    }


def _classify_todays_room_bookings(
    *,
    current_time: datetime,
    include_team: bool = False,
):
    local_now = current_time.astimezone(DHAKA_TZ)
    local_date = local_now.date()
    day_start_utc = datetime.combine(local_date, time.min, tzinfo=DHAKA_TZ).astimezone(
        dt_timezone.utc
    )
    day_end_utc = datetime.combine(
        local_date + timedelta(days=1), time.min, tzinfo=DHAKA_TZ
    ).astimezone(dt_timezone.utc)

    qs = Booking.objects.filter(
        status=Booking.Status.APPROVED,
        start_time__lt=day_end_utc,
        end_time__gt=day_start_utc,
    )
    if include_team:
        qs = qs.select_related("team").only(
            "id",
            "team_id",
            "team__name",
            "status",
            "start_time",
            "end_time",
            "original_start_time",
            "original_end_time",
            "actual_start_time",
            "actual_finish_time",
            "scheduled_start_before_early_start",
            "scheduled_end_before_early_finish",
            "released_early",
            "cumulative_extension_minutes",
        )
    else:
        qs = qs.only(
            "id",
            "status",
            "start_time",
            "end_time",
            "original_start_time",
            "original_end_time",
            "actual_start_time",
            "actual_finish_time",
            "scheduled_start_before_early_start",
            "scheduled_end_before_early_finish",
            "released_early",
            "cumulative_extension_minutes",
        )

    todays_bookings = list(qs.order_by("start_time", "id"))

    in_progress_candidate = None
    reserved_candidate = None
    next_candidate = None
    raw_occupied: list[tuple[datetime, datetime]] = []

    for b in todays_bookings:
        is_completed = b.released_early or b.actual_finish_time is not None
        if is_completed:
            continue

        if b.end_time > current_time and b.start_time < day_end_utc:
            occ_start = max(current_time, b.start_time)
            occ_end = min(day_end_utc, b.end_time)
            if occ_end > occ_start:
                raw_occupied.append((occ_start, occ_end))

        if b.start_time <= current_time < b.end_time:
            summary = compute_booking_lifecycle_summary(b, now=current_time)
            if summary["lifecycle_status"] == "IN_PROGRESS":
                if in_progress_candidate is None:
                    in_progress_candidate = (b, summary)
            elif reserved_candidate is None:
                reserved_candidate = (b, summary)
        elif b.start_time > current_time and b.actual_start_time is None:
            if next_candidate is None:
                next_candidate = b

    return (
        local_date,
        day_start_utc,
        day_end_utc,
        in_progress_candidate,
        reserved_candidate,
        next_candidate,
        raw_occupied,
        len(todays_bookings) > 0,
    )


def get_global_room_status(*, viewer_team_id: int | None, now=None) -> dict:
    """
    Return strictly sanitized shared-room occupancy status for authenticated users.
    Never exposes booking IDs, purposes, notes, requesters, emails, or audit details.
    """
    from bookings.services import ensure_aware_utc

    current_time = ensure_aware_utc(now or timezone.now())
    (
        _local_date,
        _day_start_utc,
        _day_end_utc,
        in_progress_candidate,
        reserved_candidate,
        _next_candidate,
        _raw_occupied,
        _has_meetings_today,
    ) = _classify_todays_room_bookings(current_time=current_time, include_team=True)

    if in_progress_candidate is not None:
        b, _summary = in_progress_candidate
        return {
            "status": "IN_PROGRESS",
            "is_occupied": True,
            "team_name": b.team.name if b.team_id else None,
            "is_own_team": bool(viewer_team_id is not None and b.team_id == viewer_team_id),
            "start_time": b.start_time.isoformat(),
            "end_time": b.end_time.isoformat(),
            "lifecycle_status": "IN_PROGRESS",
            "remaining_seconds": max(0, int((b.end_time - current_time).total_seconds())),
        }

    if reserved_candidate is not None:
        b, _summary = reserved_candidate
        return {
            "status": "RESERVED",
            "is_occupied": True,
            "team_name": b.team.name if b.team_id else None,
            "is_own_team": bool(viewer_team_id is not None and b.team_id == viewer_team_id),
            "start_time": b.start_time.isoformat(),
            "end_time": b.end_time.isoformat(),
            "lifecycle_status": "RESERVED",
            "remaining_seconds": None,
        }

    return {
        "status": "AVAILABLE",
        "is_occupied": False,
        "team_name": None,
        "is_own_team": False,
        "start_time": None,
        "end_time": None,
        "lifecycle_status": "AVAILABLE",
        "remaining_seconds": None,
    }


def get_public_room_availability(*, now=None) -> dict:
    """
    Compute sanitized real-time room availability for today's Asia/Dhaka day.
    Exposes no booking IDs, purposes, team identities, usernames, or notes.
    """
    from bookings.services import ensure_aware_utc

    current_time = ensure_aware_utc(now or timezone.now())
    (
        local_date,
        day_start_utc,
        day_end_utc,
        in_progress_candidate,
        reserved_candidate,
        next_candidate,
        raw_occupied,
        has_meetings_today,
    ) = _classify_todays_room_bookings(current_time=current_time, include_team=False)

    room_status = "AVAILABLE"
    current_meeting = None
    if in_progress_candidate is not None:
        b, summary = in_progress_candidate
        room_status = "IN_PROGRESS"
        current_meeting = {
            "start_time": b.start_time.isoformat(),
            "end_time": b.end_time.isoformat(),
            "effective_scheduled_start_time": summary[
                "effective_scheduled_start_time"
            ].isoformat(),
            "effective_scheduled_end_time": summary[
                "effective_scheduled_end_time"
            ].isoformat(),
            "actual_start_time": b.actual_start_time.isoformat(),
            "started_early_minutes": summary["started_early_minutes"],
            "cumulative_extension_minutes": b.cumulative_extension_minutes,
            "lifecycle_status": "IN_PROGRESS",
            "remaining_seconds": max(0, int((b.end_time - current_time).total_seconds())),
        }
    elif reserved_candidate is not None:
        b, summary = reserved_candidate
        room_status = "RESERVED"
        current_meeting = {
            "start_time": b.start_time.isoformat(),
            "end_time": b.end_time.isoformat(),
            "effective_scheduled_start_time": summary[
                "effective_scheduled_start_time"
            ].isoformat(),
            "effective_scheduled_end_time": summary[
                "effective_scheduled_end_time"
            ].isoformat(),
            "actual_start_time": None,
            "started_early_minutes": None,
            "cumulative_extension_minutes": b.cumulative_extension_minutes,
            "lifecycle_status": "RESERVED",
            "remaining_seconds": None,
        }

    next_meeting = (
        {
            "start_time": next_candidate.start_time.isoformat(),
            "end_time": next_candidate.end_time.isoformat(),
            "lifecycle_status": "CONFIRMED",
        }
        if next_candidate is not None
        else None
    )

    merged_occupied: list[list[datetime]] = []
    for occ_s, occ_e in sorted(raw_occupied, key=lambda pair: (pair[0], pair[1])):
        if not merged_occupied or occ_s > merged_occupied[-1][1]:
            merged_occupied.append([occ_s, occ_e])
        else:
            merged_occupied[-1][1] = max(merged_occupied[-1][1], occ_e)

    available_slots: list[dict] = []
    cursor = current_time
    for occ_s, occ_e in merged_occupied:
        if occ_s > cursor:
            mins = int((occ_s - cursor).total_seconds() // 60)
            if mins >= 1:
                available_slots.append(
                    {
                        "start_time": cursor.isoformat(),
                        "end_time": occ_s.isoformat(),
                        "duration_minutes": mins,
                    }
                )
        cursor = max(cursor, occ_e)

    if day_end_utc > cursor:
        mins = int((day_end_utc - cursor).total_seconds() // 60)
        if mins >= 1:
            available_slots.append(
                {
                    "start_time": cursor.isoformat(),
                    "end_time": day_end_utc.isoformat(),
                    "duration_minutes": mins,
                }
            )

    return {
        "server_time": current_time.isoformat(),
        "timezone": "Asia/Dhaka",
        "local_date": local_date.isoformat(),
        "window_start": current_time.isoformat(),
        "window_end": day_end_utc.isoformat(),
        "room_status": room_status,
        "current_meeting": current_meeting,
        "next_meeting": next_meeting,
        "available_slots": available_slots,
        "has_meetings_today": has_meetings_today,
        "last_updated_at": current_time.isoformat(),
    }


def _require_start_actor(booking: Booking, user: User) -> None:
    if user.role == User.Role.ADMIN:
        return
    if (
        user.role == User.Role.TEAM_MEMBER
        and user.is_active
        and user.team_id is not None
        and user.team_id == booking.team_id
    ):
        return
    raise LifecycleRuleError(
        "Only a member of this team or an administrator can start this meeting.",
        status_code=status.HTTP_403_FORBIDDEN,
    )


def _require_lifecycle_actor(booking: Booking, user: User) -> None:
    if user.role == User.Role.ADMIN:
        return
    if (
        user.role == User.Role.TEAM_MEMBER
        and user.is_active
        and user.team_id is not None
        and user.team_id == booking.team_id
    ):
        return
    raise LifecycleRuleError(
        "Only a member of this team or an administrator can perform this action.",
        status_code=status.HTTP_403_FORBIDDEN,
    )


def _expire_pending_extensions(booking: Booking, now) -> None:
    MeetingExtensionRequest.objects.filter(
        booking=booking,
        status=MeetingExtensionRequest.Status.PENDING,
    ).update(
        status=MeetingExtensionRequest.Status.EXPIRED,
        decided_at=now,
    )


def _compute_preview_hash(
    booking: Booking,
    proposed_end,
    shifts: list[RescheduleShift],
) -> str:
    payload = {
        "booking_id": booking.id,
        "booking_end": booking.end_time.isoformat(),
        "proposed_end": proposed_end.isoformat(),
        "shifts": [
            {
                "id": s.booking.id,
                "old_start": s.old_start.isoformat(),
                "old_end": s.old_end.isoformat(),
                "new_start": s.new_start.isoformat(),
                "new_end": s.new_end.isoformat(),
            }
            for s in shifts
        ],
    }
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def calculate_extension_impact(
    *,
    booking: Booking,
    additional_minutes: int,
    now=None,
) -> ExtensionImpact:
    current_time = now or timezone.now()

    if booking.status != Booking.Status.APPROVED:
        raise LifecycleRuleError(
            "Only confirmed (APPROVED) bookings can be extended.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if booking.actual_finish_time is not None:
        raise LifecycleRuleError(
            "Finished meetings cannot be extended.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if booking.actual_start_time is None:
        raise LifecycleRuleError(
            "Meeting must be started before requesting an extension.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if current_time >= booking.end_time:
        raise LifecycleRuleError(
            "Authorized meeting time has already expired.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    max_cumulative = getattr(
        settings,
        "MEETING_MAX_CUMULATIVE_EXTENSION_MINUTES",
        30,
    )
    if additional_minutes < 1:
        raise LifecycleRuleError(
            "Extension duration must be a positive whole number of minutes.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if booking.cumulative_extension_minutes + additional_minutes > max_cumulative:
        remaining = max(0, max_cumulative - booking.cumulative_extension_minutes)
        raise LifecycleRuleError(
            f"Extension exceeds maximum cumulative limit of {max_cumulative} minutes "
            f"({remaining} minutes remaining).",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    previous_end = booking.end_time
    proposed_end = previous_end + timedelta(minutes=additional_minutes)

    same_day_policy = getattr(settings, "MEETING_RESCHEDULE_SAME_LOCAL_DAY", True)
    if same_day_policy:
        base_dhaka_date = previous_end.astimezone(DHAKA_TZ).date()
        end_dhaka_date = (proposed_end - timedelta(microseconds=1)).astimezone(
            DHAKA_TZ,
        ).date()
        if end_dhaka_date != base_dhaka_date:
            raise LifecycleRuleError(
                "Extension cannot cross past midnight (Asia/Dhaka same-day policy).",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    downstream_qs = (
        Booking.objects.select_related("team", "requester")
        .filter(
            status=Booking.Status.APPROVED,
            actual_finish_time__isnull=True,
            end_time__gt=previous_end,
        )
        .exclude(id=booking.id)
        .order_by("start_time", "id")
    )

    max_delay = getattr(settings, "MEETING_MAX_RESCHEDULE_DELAY_MINUTES", 30)
    shifts: list[RescheduleShift] = []
    cursor_end = proposed_end
    block_reason: str | None = None
    is_feasible = True

    for candidate in downstream_qs:
        if candidate.start_time >= cursor_end:
            break

        if candidate.actual_start_time is not None:
            is_feasible = False
            block_reason = (
                f"Cannot reschedule booking #{candidate.id} "
                f'("{candidate.purpose}") because it has already started.'
            )
            break

        duration = candidate.end_time - candidate.start_time
        new_start = cursor_end
        new_end = new_start + duration

        orig_start = candidate.original_start_time or candidate.start_time
        total_delay_minutes = int(
            (new_start - orig_start).total_seconds() // 60,
        )
        step_delay_minutes = int(
            (new_start - candidate.start_time).total_seconds() // 60,
        )

        if total_delay_minutes > max_delay:
            is_feasible = False
            block_reason = (
                f"Rescheduling booking #{candidate.id} would delay it by "
                f"{total_delay_minutes} minutes, exceeding the {max_delay}-minute policy limit."
            )
            break

        if same_day_policy:
            orig_dhaka = candidate.start_time.astimezone(DHAKA_TZ).date()
            new_end_dhaka = (new_end - timedelta(microseconds=1)).astimezone(
                DHAKA_TZ,
            ).date()
            if new_end_dhaka != orig_dhaka:
                is_feasible = False
                block_reason = (
                    f"Rescheduling booking #{candidate.id} would cross midnight "
                    "(Asia/Dhaka same-day policy)."
                )
                break

        shifts.append(
            RescheduleShift(
                booking=candidate,
                old_start=candidate.start_time,
                old_end=candidate.end_time,
                new_start=new_start,
                new_end=new_end,
                delay_minutes=step_delay_minutes,
            ),
        )
        cursor_end = new_end

    max_shift_delay = max((s.delay_minutes for s in shifts), default=0)
    preview_hash = _compute_preview_hash(booking, proposed_end, shifts)

    return ExtensionImpact(
        booking=booking,
        requested_minutes=additional_minutes,
        previous_end=previous_end,
        proposed_end=proposed_end,
        is_conflict_free=len(shifts) == 0,
        is_feasible=is_feasible,
        block_reason=block_reason,
        shifts=shifts,
        max_delay_minutes=max_shift_delay,
        preview_hash=preview_hash,
    )


@transaction.atomic
def start_meeting(*, booking_id: int, actor: User, now=None) -> Booking:
    acquire_booking_schedule_lock()
    current_time = now or timezone.now()

    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise LifecycleRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    _require_start_actor(booking, actor)

    if booking.status != Booking.Status.APPROVED:
        raise LifecycleRuleError(
            "Only confirmed (APPROVED) bookings can be started.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if booking.actual_finish_time is not None:
        raise LifecycleRuleError(
            "This meeting has already finished.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if booking.actual_start_time is not None:
        raise LifecycleRuleError(
            "This meeting has already started.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if current_time >= booking.end_time:
        raise LifecycleRuleError(
            "Cannot start meeting because its scheduled window has expired.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    active_other = (
        Booking.objects.select_for_update()
        .filter(
            status=Booking.Status.APPROVED,
            actual_start_time__isnull=False,
            actual_finish_time__isnull=True,
            end_time__gt=current_time,
        )
        .exclude(id=booking.id)
        .first()
    )
    if active_other is not None:
        raise LifecycleRuleError(
            "Another meeting is currently in progress. "
            "Finish it before starting a new meeting.",
            status_code=status.HTTP_409_CONFLICT,
        )

    previous_start = booking.start_time
    is_early_start = current_time < previous_start

    if is_early_start:
        from bookings.services import has_overlapping_booking

        if has_overlapping_booking(
            start_time=current_time,
            end_time=booking.end_time,
            exclude_booking_id=booking.id,
            lock_rows=True,
        ):
            raise LifecycleRuleError(
                "Early start is unavailable because the room has a conflicting reservation.",
                status_code=status.HTTP_409_CONFLICT,
            )

        if booking.original_start_time is None:
            booking.original_start_time = previous_start
        if booking.original_end_time is None:
            booking.original_end_time = booking.end_time
        booking.scheduled_start_before_early_start = previous_start
        booking.start_time = current_time
        booking.actual_start_time = current_time
        booking.started_by = actor
        booking.save(
            update_fields=[
                "original_start_time",
                "original_end_time",
                "scheduled_start_before_early_start",
                "start_time",
                "actual_start_time",
                "started_by",
                "updated_at",
            ]
        )
        early_mins = max(1, int((previous_start - current_time).total_seconds() // 60))
        audit_action = BookingAuditLog.Action.EARLY_STARTED
        audit_reason = f"Meeting started early ({early_mins}m before scheduled start)."
    else:
        booking.actual_start_time = current_time
        booking.started_by = actor
        booking.save(update_fields=["actual_start_time", "started_by", "updated_at"])
        audit_action = BookingAuditLog.Action.STARTED
        audit_reason = "Meeting started."

    from bookings.attendance_services import seed_attendance_on_meeting_start
    from bookings.email_services import invalidate_pending_reminders_for_booking
    from bookings.reschedule_services import supersede_pending_reschedules_for_booking

    seed_attendance_on_meeting_start(booking, starter=actor, now=current_time)
    invalidate_pending_reminders_for_booking(booking)
    supersede_pending_reschedules_for_booking(
        booking,
        actor=actor,
        reason="Closed because the meeting has already started.",
        now=current_time,
        expire=True,
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=actor,
        action=audit_action,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=previous_start,
        previous_end_time=booking.end_time,
        updated_start_time=booking.start_time,
        updated_end_time=booking.end_time,
        original_start_time=booking.original_start_time or previous_start,
        original_end_time=booking.original_end_time or booking.end_time,
        reason=audit_reason,
    )

    return booking


@transaction.atomic
def finish_meeting(*, booking_id: int, actor: User, now=None) -> Booking:
    acquire_booking_schedule_lock()
    current_time = now or timezone.now()

    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise LifecycleRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    _require_lifecycle_actor(booking, actor)

    if booking.status != Booking.Status.APPROVED:
        raise LifecycleRuleError(
            "Only confirmed (APPROVED) bookings can be finished.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if booking.actual_start_time is None:
        raise LifecycleRuleError(
            "Meeting has not been started yet.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if booking.actual_finish_time is not None:
        raise LifecycleRuleError(
            "This meeting has already finished.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    previous_end = booking.end_time
    booking.actual_finish_time = current_time
    booking.finished_by = actor
    update_fields = ["actual_finish_time", "finished_by", "updated_at"]

    if current_time < previous_end:
        booking.released_early = True
        booking.scheduled_end_before_early_finish = previous_end
        booking.end_time = current_time
        update_fields.extend(
            ["released_early", "scheduled_end_before_early_finish", "end_time"]
        )
        action = BookingAuditLog.Action.EARLY_FINISHED
        audit_reason = "Meeting finished early; unused room slot released."
    else:
        action = BookingAuditLog.Action.FINISHED
        audit_reason = "Meeting finished."

    booking.save(update_fields=update_fields)
    _expire_pending_extensions(booking, current_time)

    from bookings.reschedule_services import supersede_pending_reschedules_for_booking

    supersede_pending_reschedules_for_booking(
        booking,
        actor=actor,
        reason="Closed because the meeting has finished.",
        now=current_time,
        expire=True,
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=actor,
        action=action,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=booking.start_time,
        previous_end_time=previous_end,
        updated_start_time=booking.start_time,
        updated_end_time=booking.end_time,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or previous_end,
        reason=audit_reason,
    )

    return booking


@transaction.atomic
def request_meeting_extension(
    *,
    booking_id: int,
    actor: User,
    requested_minutes: int,
    note: str = "",
    now=None,
) -> tuple[Booking, MeetingExtensionRequest, ExtensionImpact]:
    acquire_booking_schedule_lock()
    current_time = now or timezone.now()

    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise LifecycleRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    _require_lifecycle_actor(booking, actor)

    existing_pending = MeetingExtensionRequest.objects.filter(
        booking=booking,
        status=MeetingExtensionRequest.Status.PENDING,
    ).exists()
    if existing_pending:
        raise LifecycleRuleError(
            "An extension request is already pending for this meeting. "
            "Modify or withdraw it instead.",
            status_code=status.HTTP_409_CONFLICT,
        )

    impact = calculate_extension_impact(
        booking=booking,
        additional_minutes=requested_minutes,
        now=current_time,
    )

    if not impact.is_feasible:
        raise LifecycleRuleError(
            impact.block_reason or "Extension cannot be scheduled.",
            status_code=status.HTTP_409_CONFLICT,
        )

    clean_note = note.strip()

    if impact.is_conflict_free:
        ext = MeetingExtensionRequest.objects.create(
            booking=booking,
            requester=actor,
            requested_minutes=requested_minutes,
            note=clean_note,
            status=MeetingExtensionRequest.Status.APPROVED,
            approval_mode=MeetingExtensionRequest.ApprovalMode.AUTO,
            previous_end_time=impact.previous_end,
            proposed_end_time=impact.proposed_end,
            decided_by=actor,
            decided_at=current_time,
            decision_note=clean_note,
        )

        booking.end_time = impact.proposed_end
        booking.cumulative_extension_minutes += requested_minutes
        booking.save(
            update_fields=["end_time", "cumulative_extension_minutes", "updated_at"],
        )

        BookingAuditLog.objects.create(
            booking=booking,
            actor=actor,
            action=BookingAuditLog.Action.EXTENSION_AUTO_APPROVED,
            previous_status=booking.status,
            new_status=booking.status,
            previous_start_time=booking.start_time,
            previous_end_time=impact.previous_end,
            updated_start_time=booking.start_time,
            updated_end_time=booking.end_time,
            original_start_time=booking.original_start_time or booking.start_time,
            original_end_time=booking.original_end_time or impact.previous_end,
            duration_delta_minutes=requested_minutes,
            extension_request=ext,
            reason=clean_note or "Conflict-free meeting extension automatically approved.",
        )

        notify_extension_approved(ext, auto=True)
        return booking, ext, impact

    ext = MeetingExtensionRequest.objects.create(
        booking=booking,
        requester=actor,
        requested_minutes=requested_minutes,
        note=clean_note,
        status=MeetingExtensionRequest.Status.PENDING,
        approval_mode=MeetingExtensionRequest.ApprovalMode.NONE,
        previous_end_time=impact.previous_end,
        proposed_end_time=impact.proposed_end,
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=actor,
        action=BookingAuditLog.Action.EXTENSION_REQUESTED,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=booking.start_time,
        previous_end_time=impact.previous_end,
        updated_start_time=booking.start_time,
        updated_end_time=impact.proposed_end,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or impact.previous_end,
        duration_delta_minutes=requested_minutes,
        extension_request=ext,
        reason=clean_note or "Conflicting extension requested; pending admin approval.",
    )

    notify_extension_requested(ext)
    return booking, ext, impact


@transaction.atomic
def modify_pending_extension(
    *,
    booking_id: int,
    extension_id: int,
    actor: User,
    requested_minutes: int,
    note: str | None = None,
    now=None,
) -> tuple[Booking, MeetingExtensionRequest, ExtensionImpact]:
    acquire_booking_schedule_lock()
    current_time = now or timezone.now()

    ext = (
        MeetingExtensionRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "booking__requester")
        .filter(id=extension_id, booking_id=booking_id)
        .first()
    )
    if ext is None:
        raise LifecycleRuleError(
            "Extension request not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    booking = ext.booking
    _require_lifecycle_actor(booking, actor)

    if ext.status != MeetingExtensionRequest.Status.PENDING:
        raise LifecycleRuleError(
            "Only PENDING extension requests can be modified.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    impact = calculate_extension_impact(
        booking=booking,
        additional_minutes=requested_minutes,
        now=current_time,
    )

    if not impact.is_feasible:
        raise LifecycleRuleError(
            impact.block_reason or "Updated extension cannot be scheduled.",
            status_code=status.HTTP_409_CONFLICT,
        )

    clean_note = ext.note if note is None else note.strip()
    ext.requested_minutes = requested_minutes
    ext.note = clean_note
    ext.previous_end_time = impact.previous_end
    ext.proposed_end_time = impact.proposed_end

    if impact.is_conflict_free:
        ext.status = MeetingExtensionRequest.Status.APPROVED
        ext.approval_mode = MeetingExtensionRequest.ApprovalMode.AUTO
        ext.decided_by = actor
        ext.decided_at = current_time
        ext.decision_note = clean_note
        ext.save()

        booking.end_time = impact.proposed_end
        booking.cumulative_extension_minutes += requested_minutes
        booking.save(
            update_fields=["end_time", "cumulative_extension_minutes", "updated_at"],
        )

        BookingAuditLog.objects.create(
            booking=booking,
            actor=actor,
            action=BookingAuditLog.Action.EXTENSION_AUTO_APPROVED,
            previous_status=booking.status,
            new_status=booking.status,
            previous_start_time=booking.start_time,
            previous_end_time=impact.previous_end,
            updated_start_time=booking.start_time,
            updated_end_time=booking.end_time,
            original_start_time=booking.original_start_time or booking.start_time,
            original_end_time=booking.original_end_time or impact.previous_end,
            duration_delta_minutes=requested_minutes,
            extension_request=ext,
            reason=clean_note or "Modified extension is conflict-free and approved.",
        )

        notify_extension_approved(ext, auto=True)
        return booking, ext, impact

    ext.save()
    return booking, ext, impact


@transaction.atomic
def withdraw_pending_extension(
    *,
    booking_id: int,
    extension_id: int,
    actor: User,
    now=None,
) -> MeetingExtensionRequest:
    acquire_booking_schedule_lock()
    current_time = now or timezone.now()

    ext = (
        MeetingExtensionRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "booking__requester")
        .filter(id=extension_id, booking_id=booking_id)
        .first()
    )
    if ext is None:
        raise LifecycleRuleError(
            "Extension request not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    _require_lifecycle_actor(ext.booking, actor)

    if ext.status != MeetingExtensionRequest.Status.PENDING:
        raise LifecycleRuleError(
            "Only PENDING extension requests can be withdrawn.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    ext.status = MeetingExtensionRequest.Status.WITHDRAWN
    ext.decided_by = actor
    ext.decided_at = current_time
    ext.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])

    BookingAuditLog.objects.create(
        booking=ext.booking,
        actor=actor,
        action=BookingAuditLog.Action.EXTENSION_WITHDRAWN,
        previous_status=ext.booking.status,
        new_status=ext.booking.status,
        duration_delta_minutes=ext.requested_minutes,
        extension_request=ext,
        reason="Extension request withdrawn by requester.",
    )

    notify_extension_withdrawn(ext)
    return ext


def serialize_impact_preview(impact: ExtensionImpact) -> dict:
    return {
        "is_conflict_free": impact.is_conflict_free,
        "is_feasible": impact.is_feasible,
        "block_reason": impact.block_reason,
        "previous_end_time": impact.previous_end.isoformat(),
        "proposed_end_time": impact.proposed_end.isoformat(),
        "affected_count": len(impact.shifts),
        "max_delay_minutes": impact.max_delay_minutes,
        "preview_hash": impact.preview_hash,
        "affected_bookings": [
            {
                "booking_id": s.booking.id,
                "team_id": s.booking.team_id,
                "team_name": s.booking.team.name,
                "purpose": s.booking.purpose,
                "old_start_time": s.old_start.isoformat(),
                "old_end_time": s.old_end.isoformat(),
                "new_start_time": s.new_start.isoformat(),
                "new_end_time": s.new_end.isoformat(),
                "delay_minutes": s.delay_minutes,
            }
            for s in impact.shifts
        ],
    }


@transaction.atomic
def approve_extension_request(
    *,
    extension_id: int,
    admin_user: User,
    decision_note: str = "",
    preview_hash: str | None = None,
    now=None,
) -> tuple[MeetingExtensionRequest, ExtensionImpact]:
    acquire_booking_schedule_lock()
    current_time = now or timezone.now()

    ext = (
        MeetingExtensionRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "booking__requester", "requester")
        .filter(id=extension_id)
        .first()
    )
    if ext is None:
        raise LifecycleRuleError(
            "Extension request not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if ext.status != MeetingExtensionRequest.Status.PENDING:
        raise LifecycleRuleError(
            f"Only PENDING extension requests can be approved. Current status is {ext.status}.",
            status_code=status.HTTP_409_CONFLICT,
        )

    booking = Booking.objects.select_for_update().get(pk=ext.booking_id)

    if (
        booking.status != Booking.Status.APPROVED
        or booking.actual_finish_time is not None
        or current_time >= booking.end_time
    ):
        ext.status = MeetingExtensionRequest.Status.EXPIRED
        ext.decided_at = current_time
        ext.save(update_fields=["status", "decided_at", "updated_at"])
        raise LifecycleRuleError(
            "Extension request is no longer valid because the meeting finished or expired.",
            status_code=status.HTTP_409_CONFLICT,
        )

    impact = calculate_extension_impact(
        booking=booking,
        additional_minutes=ext.requested_minutes,
        now=current_time,
    )

    if preview_hash and preview_hash != impact.preview_hash:
        raise LifecycleRuleError(
            "The room schedule changed since you loaded the preview. "
            "Review the refreshed schedule impact and confirm again.",
            status_code=status.HTTP_409_CONFLICT,
            extra_data={"refreshed_preview": serialize_impact_preview(impact)},
        )

    if not impact.is_feasible:
        raise LifecycleRuleError(
            impact.block_reason or "Extension cannot be scheduled.",
            status_code=status.HTTP_409_CONFLICT,
            extra_data={"refreshed_preview": serialize_impact_preview(impact)},
        )

    clean_note = decision_note.strip()
    shift_reason = clean_note or (
        f"Rescheduled to accommodate approved +{ext.requested_minutes}m extension "
        f"for booking #{booking.id}."
    )

    # Lock and update downstream bookings
    for s in impact.shifts:
        target = Booking.objects.select_for_update().get(pk=s.booking.id)
        target.start_time = s.new_start
        target.end_time = s.new_end
        target.rescheduled_count += 1
        target.save(
            update_fields=["start_time", "end_time", "rescheduled_count", "updated_at"],
        )

        BookingAuditLog.objects.create(
            booking=target,
            actor=admin_user,
            action=BookingAuditLog.Action.RESCHEDULED,
            previous_status=target.status,
            new_status=target.status,
            previous_start_time=s.old_start,
            previous_end_time=s.old_end,
            updated_start_time=s.new_start,
            updated_end_time=s.new_end,
            original_start_time=target.original_start_time or s.old_start,
            original_end_time=target.original_end_time or s.old_end,
            duration_delta_minutes=s.delay_minutes,
            extension_request=ext,
            reason=shift_reason,
        )

    booking.end_time = impact.proposed_end
    booking.cumulative_extension_minutes += ext.requested_minutes
    booking.save(
        update_fields=["end_time", "cumulative_extension_minutes", "updated_at"],
    )

    from bookings.reschedule_services import supersede_pending_reschedules_for_booking

    for s in impact.shifts:
        supersede_pending_reschedules_for_booking(
            s.booking,
            actor=admin_user,
            reason="Superseded because the meeting was shifted by an approved extension cascade.",
            now=current_time,
            expire=False,
        )

    ext.status = MeetingExtensionRequest.Status.APPROVED
    ext.approval_mode = MeetingExtensionRequest.ApprovalMode.ADMIN
    ext.decided_by = admin_user
    ext.decided_at = current_time
    ext.decision_note = clean_note
    ext.save()

    BookingAuditLog.objects.create(
        booking=booking,
        actor=admin_user,
        action=BookingAuditLog.Action.EXTENSION_ADMIN_APPROVED,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=booking.start_time,
        previous_end_time=impact.previous_end,
        updated_start_time=booking.start_time,
        updated_end_time=booking.end_time,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or impact.previous_end,
        duration_delta_minutes=ext.requested_minutes,
        extension_request=ext,
        reason=clean_note or "Admin approved extension and rescheduled affected bookings.",
    )

    notify_extension_approved(ext, auto=False)
    for s in impact.shifts:
        notify_meeting_rescheduled(
            booking=s.booking,
            old_start=s.old_start,
            old_end=s.old_end,
            new_start=s.new_start,
            new_end=s.new_end,
            reason=shift_reason,
        )

    return ext, impact


@transaction.atomic
def reject_extension_request(
    *,
    extension_id: int,
    admin_user: User,
    decision_note: str = "",
    now=None,
) -> MeetingExtensionRequest:
    acquire_booking_schedule_lock()
    current_time = now or timezone.now()

    ext = (
        MeetingExtensionRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "requester")
        .filter(id=extension_id)
        .first()
    )
    if ext is None:
        raise LifecycleRuleError(
            "Extension request not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if ext.status != MeetingExtensionRequest.Status.PENDING:
        raise LifecycleRuleError(
            f"Only PENDING extension requests can be rejected. Current status is {ext.status}.",
            status_code=status.HTTP_409_CONFLICT,
        )

    clean_note = decision_note.strip()
    ext.status = MeetingExtensionRequest.Status.REJECTED
    ext.decided_by = admin_user
    ext.decided_at = current_time
    ext.decision_note = clean_note
    ext.save()

    BookingAuditLog.objects.create(
        booking=ext.booking,
        actor=admin_user,
        action=BookingAuditLog.Action.EXTENSION_REJECTED,
        previous_status=ext.booking.status,
        new_status=ext.booking.status,
        duration_delta_minutes=ext.requested_minutes,
        extension_request=ext,
        reason=clean_note or "Extension request rejected by administrator.",
    )

    notify_extension_rejected(ext)
    return ext
