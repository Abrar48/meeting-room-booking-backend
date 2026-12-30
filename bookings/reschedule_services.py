import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework import status

from accounts.models import User
from accounts.ownership import requireSameTeamOrAdmin
from bookings.locks import acquire_booking_schedule_lock
from bookings.models import Booking, BookingAuditLog, MeetingRescheduleRequest
from bookings.notifications import (
    notify_awaiting_reschedule_assigned,
    notify_conflict_cancelled,
    notify_conflict_postponed,
    notify_direct_rescheduled,
    notify_meeting_rescheduled,
    notify_reschedule_approved,
    notify_reschedule_closed,
    notify_reschedule_modified,
    notify_reschedule_rejected,
    notify_reschedule_requested,
    notify_reschedule_withdrawn,
)
from bookings.services import ensure_aware_utc, has_overlapping_booking

DHAKA_TZ = dt_timezone(timedelta(hours=6))


class RescheduleRuleError(Exception):
    def __init__(
        self,
        detail: str,
        *,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        extra_data: dict | None = None,
    ):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.extra_data = extra_data or {}


@dataclass
class ConflictInfo:
    booking: Booking
    is_protected: bool
    protection_reason: str


def is_booking_protected(booking: Booking, *, now=None) -> tuple[bool, str]:
    """
    Active, started, finished, or already-past bookings cannot be overridden
    or rescheduled by priority conflict resolution.
    """
    current_time = ensure_aware_utc(now or timezone.now())
    if booking.actual_finish_time is not None or booking.released_early:
        return True, "Finished meetings cannot be modified."
    if booking.actual_start_time is not None:
        return True, "Meetings already in progress cannot be overridden."
    if booking.start_time <= current_time:
        return True, "Meetings whose start time has already arrived cannot be overridden."
    return False, ""


def require_eligible_for_reschedule(booking: Booking, *, now=None) -> None:
    current_time = ensure_aware_utc(now or timezone.now())
    if booking.status != Booking.Status.APPROVED:
        raise RescheduleRuleError(
            f"Only confirmed (APPROVED) bookings can be rescheduled. "
            f"Current status is {booking.status}.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    protected, reason = is_booking_protected(booking, now=current_time)
    if protected:
        raise RescheduleRuleError(reason, status_code=status.HTTP_409_CONFLICT)


def supersede_pending_reschedules_for_booking(
    booking: Booking,
    *,
    actor: User | None,
    reason: str,
    now=None,
    expire: bool = False,
) -> list[MeetingRescheduleRequest]:
    """
    Safely close any PENDING MeetingRescheduleRequest on `booking` when the
    underlying booking starts, finishes, cancels, extends, or is directly
    rescheduled. Caller must hold @transaction.atomic + lock.
    """
    current_time = ensure_aware_utc(now or timezone.now())
    pending_list = list(
        MeetingRescheduleRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "requester")
        .filter(
            booking=booking,
            status=MeetingRescheduleRequest.Status.PENDING,
        )
    )
    if not pending_list:
        return []

    target_status = (
        MeetingRescheduleRequest.Status.EXPIRED
        if expire
        else MeetingRescheduleRequest.Status.SUPERSEDED
    )
    audit_action = (
        BookingAuditLog.Action.RESCHEDULE_EXPIRED
        if expire
        else BookingAuditLog.Action.RESCHEDULE_SUPERSEDED
    )

    for req in pending_list:
        req.status = target_status
        req.decided_by = actor
        req.decided_at = current_time
        req.decision_note = reason
        req.save(
            update_fields=[
                "status",
                "decided_by",
                "decided_at",
                "decision_note",
                "updated_at",
            ]
        )
        BookingAuditLog.objects.create(
            booking=booking,
            actor=actor,
            action=audit_action,
            previous_status=booking.status,
            new_status=booking.status,
            previous_start_time=booking.start_time,
            previous_end_time=booking.end_time,
            updated_start_time=booking.start_time,
            updated_end_time=booking.end_time,
            original_start_time=booking.original_start_time or booking.start_time,
            original_end_time=booking.original_end_time or booking.end_time,
            reschedule_request=req,
            reason=reason,
        )
        notify_reschedule_closed(req, expired=expire, reason=reason)

    return pending_list


def _compute_reschedule_hash(
    *,
    booking: Booking,
    target_start: datetime,
    target_end: datetime,
    conflicts: list[ConflictInfo],
    request_obj: MeetingRescheduleRequest | None = None,
) -> str:
    payload = {
        "booking_id": booking.id,
        "booking_start": booking.start_time.isoformat(),
        "booking_end": booking.end_time.isoformat(),
        "booking_status": booking.status,
        "target_start": target_start.isoformat(),
        "target_end": target_end.isoformat(),
        "request_id": request_obj.id if request_obj else None,
        "request_version": request_obj.version if request_obj else None,
        "request_status": request_obj.status if request_obj else None,
        "conflicts": [
            {
                "id": c.booking.id,
                "start": c.booking.start_time.isoformat(),
                "end": c.booking.end_time.isoformat(),
                "updated": c.booking.updated_at.isoformat(),
            }
            for c in conflicts
        ],
    }
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def find_alternative_slots(
    *,
    duration: timedelta,
    preferred_start: datetime,
    exclude_booking_ids: set[int] | None = None,
    now=None,
    limit: int = 6,
    search_days: int = 4,
) -> list[dict]:
    """
    Generate bounded available slots matching `duration`, preferring the
    preferred Asia/Dhaka date first and expanding to nearby future days.
    """
    current_time = ensure_aware_utc(now or timezone.now())
    if duration <= timedelta(0):
        return []

    excluded = set(exclude_booking_ids or set())
    preferred_date = ensure_aware_utc(preferred_start).astimezone(DHAKA_TZ).date()
    today_date = current_time.astimezone(DHAKA_TZ).date()
    start_search_date = max(preferred_date, today_date)

    window_start = datetime.combine(
        start_search_date, time.min, tzinfo=DHAKA_TZ
    ).astimezone(dt_timezone.utc)
    window_end = datetime.combine(
        start_search_date + timedelta(days=search_days),
        time.min,
        tzinfo=DHAKA_TZ,
    ).astimezone(dt_timezone.utc)

    reserved = list(
        Booking.objects.filter(
            status=Booking.Status.APPROVED,
            start_time__lt=window_end,
            end_time__gt=window_start,
        )
        .exclude(id__in=excluded)
        .order_by("start_time")
        .values_list("start_time", "end_time")
    )

    suggestions: list[dict] = []
    min_start = current_time + timedelta(minutes=5)
    step = timedelta(minutes=30)

    for day_offset in range(search_days):
        if len(suggestions) >= limit:
            break
        day_date = start_search_date + timedelta(days=day_offset)
        day_start = datetime.combine(day_date, time.min, tzinfo=DHAKA_TZ).astimezone(
            dt_timezone.utc
        )
        day_end = datetime.combine(
            day_date + timedelta(days=1), time.min, tzinfo=DHAKA_TZ
        ).astimezone(dt_timezone.utc)

        cursor = day_start
        if cursor < min_start:
            # Round up to next 15-minute boundary
            minute_floor = min_start.replace(second=0, microsecond=0)
            rem = minute_floor.minute % 15
            if rem:
                minute_floor += timedelta(minutes=15 - rem)
            cursor = max(cursor, minute_floor)

        while cursor + duration <= day_end and len(suggestions) < limit:
            cand_end = cursor + duration
            overlaps = any(s < cand_end and e > cursor for s, e in reserved)
            if not overlaps:
                suggestions.append(
                    {
                        "start_time": cursor.isoformat(),
                        "end_time": cand_end.isoformat(),
                        "duration_minutes": int(duration.total_seconds() // 60),
                    }
                )
                cursor += max(duration, step)
            else:
                # Jump past the blocking booking
                blocking_ends = [
                    e for s, e in reserved if s < cand_end and e > cursor
                ]
                next_pos = max(blocking_ends) if blocking_ends else cursor + step
                cursor = max(cursor + timedelta(minutes=15), next_pos)

    return suggestions


def check_reschedule_availability(
    *,
    booking: Booking | None,
    target_start: datetime,
    target_end: datetime,
    exclude_booking_ids: set[int] | None = None,
    request_obj: MeetingRescheduleRequest | None = None,
    now=None,
    include_private_conflict_details: bool = False,
) -> dict:
    current_time = ensure_aware_utc(now or timezone.now())
    start_utc = ensure_aware_utc(target_start)
    end_utc = ensure_aware_utc(target_end)

    if end_utc <= start_utc:
        raise RescheduleRuleError("End time must be strictly after start time.")
    if start_utc <= current_time:
        raise RescheduleRuleError("Replacement start time must be in the future.")

    excluded = set(exclude_booking_ids or set())
    if booking is not None:
        excluded.add(booking.id)

    overlapping = list(
        Booking.objects.select_related("team", "requester")
        .filter(
            status=Booking.Status.APPROVED,
            start_time__lt=end_utc,
            end_time__gt=start_utc,
        )
        .exclude(id__in=excluded)
        .order_by("start_time", "id")
    )

    conflicts: list[ConflictInfo] = []
    for item in overlapping:
        protected, reason = is_booking_protected(item, now=current_time)
        conflicts.append(
            ConflictInfo(
                booking=item,
                is_protected=protected,
                protection_reason=reason,
            )
        )

    duration = end_utc - start_utc
    alternatives = find_alternative_slots(
        duration=duration,
        preferred_start=start_utc,
        exclude_booking_ids=excluded,
        now=current_time,
    )

    preview_hash = (
        _compute_reschedule_hash(
            booking=booking,
            target_start=start_utc,
            target_end=end_utc,
            conflicts=conflicts,
            request_obj=request_obj,
        )
        if booking is not None
        else ""
    )

    serialized_conflicts = []
    for c in conflicts:
        b = c.booking
        entry = {
            "booking_id": b.id,
            "team_id": b.team_id,
            "team_name": b.team.name,
            "start_time": b.start_time.isoformat(),
            "end_time": b.end_time.isoformat(),
            "duration_minutes": int((b.end_time - b.start_time).total_seconds() // 60),
            "is_protected": c.is_protected,
            "protection_reason": c.protection_reason,
        }
        if include_private_conflict_details:
            entry["purpose"] = b.purpose
            entry["requester_username"] = b.requester.username
        serialized_conflicts.append(entry)

    return {
        "is_available": len(conflicts) == 0,
        "has_protected_conflict": any(c.is_protected for c in conflicts),
        "target_start_time": start_utc.isoformat(),
        "target_end_time": end_utc.isoformat(),
        "duration_minutes": int(duration.total_seconds() // 60),
        "conflicts": serialized_conflicts,
        "alternatives": alternatives,
        "preview_hash": preview_hash,
    }


@transaction.atomic
def create_reschedule_request(
    *,
    booking_id: int,
    actor: User,
    requested_start_time: datetime,
    requested_end_time: datetime,
    reason: str,
    priority_requested: bool = False,
    now=None,
) -> tuple[MeetingRescheduleRequest, dict]:
    acquire_booking_schedule_lock()
    current_time = ensure_aware_utc(now or timezone.now())

    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise RescheduleRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    requireSameTeamOrAdmin(actor, booking.team_id)
    if actor.role != User.Role.ADMIN and booking.team_id != actor.team_id:
        raise RescheduleRuleError(
            "You can only request rescheduling for your own team's bookings.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    require_eligible_for_reschedule(booking, now=current_time)

    if MeetingRescheduleRequest.objects.filter(
        booking=booking,
        status=MeetingRescheduleRequest.Status.PENDING,
    ).exists():
        raise RescheduleRuleError(
            "A reschedule request is already pending for this booking. "
            "Modify or withdraw it instead.",
            status_code=status.HTTP_409_CONFLICT,
        )

    clean_reason = reason.strip()
    if not clean_reason:
        raise RescheduleRuleError("A rescheduling reason is required.")

    req_start = ensure_aware_utc(requested_start_time)
    req_end = ensure_aware_utc(requested_end_time)
    if req_end <= req_start:
        raise RescheduleRuleError("Requested end time must be strictly after start time.")
    if req_start <= current_time:
        raise RescheduleRuleError("Requested start time must be in the future.")
    if req_start == booking.start_time and req_end == booking.end_time:
        raise RescheduleRuleError(
            "Requested schedule is identical to the current confirmed schedule."
        )

    availability = check_reschedule_availability(
        booking=booking,
        target_start=req_start,
        target_end=req_end,
        now=current_time,
        include_private_conflict_details=False,
    )

    res_req = MeetingRescheduleRequest.objects.create(
        booking=booking,
        requester=actor,
        original_start_time=booking.start_time,
        original_end_time=booking.end_time,
        requested_start_time=req_start,
        requested_end_time=req_end,
        reason=clean_reason,
        priority_requested=bool(priority_requested),
        status=MeetingRescheduleRequest.Status.PENDING,
        version=1,
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=actor,
        action=BookingAuditLog.Action.RESCHEDULE_REQUESTED,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=booking.start_time,
        previous_end_time=booking.end_time,
        updated_start_time=req_start,
        updated_end_time=req_end,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or booking.end_time,
        reschedule_request=res_req,
        reason=clean_reason,
    )

    notify_reschedule_requested(res_req)
    return res_req, availability


@transaction.atomic
def modify_reschedule_request(
    *,
    booking_id: int,
    request_id: int,
    actor: User,
    requested_start_time: datetime,
    requested_end_time: datetime,
    reason: str | None = None,
    priority_requested: bool | None = None,
    now=None,
) -> tuple[MeetingRescheduleRequest, dict]:
    acquire_booking_schedule_lock()
    current_time = ensure_aware_utc(now or timezone.now())

    res_req = (
        MeetingRescheduleRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "requester")
        .filter(id=request_id, booking_id=booking_id)
        .first()
    )
    if res_req is None:
        raise RescheduleRuleError(
            "Reschedule request not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    booking = Booking.objects.select_for_update().get(pk=booking_id)
    requireSameTeamOrAdmin(actor, booking.team_id)
    if actor.role != User.Role.ADMIN and res_req.requester_id != actor.id:
        raise RescheduleRuleError(
            "You can only modify your own reschedule request.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    if res_req.status != MeetingRescheduleRequest.Status.PENDING:
        raise RescheduleRuleError(
            "Only PENDING reschedule requests can be modified. "
            f"Current status is {res_req.status}.",
            status_code=status.HTTP_409_CONFLICT,
        )

    require_eligible_for_reschedule(booking, now=current_time)

    req_start = ensure_aware_utc(requested_start_time)
    req_end = ensure_aware_utc(requested_end_time)
    if req_end <= req_start:
        raise RescheduleRuleError("Requested end time must be strictly after start time.")
    if req_start <= current_time:
        raise RescheduleRuleError("Requested start time must be in the future.")
    if req_start == booking.start_time and req_end == booking.end_time:
        raise RescheduleRuleError(
            "Requested schedule is identical to the current confirmed schedule."
        )

    clean_reason = reason.strip() if reason is not None else res_req.reason
    if not clean_reason:
        raise RescheduleRuleError("A rescheduling reason is required.")

    materially_changed = (
        req_start != res_req.requested_start_time
        or req_end != res_req.requested_end_time
        or clean_reason != res_req.reason
    )

    res_req.requested_start_time = req_start
    res_req.requested_end_time = req_end
    res_req.reason = clean_reason
    if priority_requested is not None:
        res_req.priority_requested = bool(priority_requested)
    res_req.version += 1
    res_req.save(
        update_fields=[
            "requested_start_time",
            "requested_end_time",
            "reason",
            "priority_requested",
            "version",
            "updated_at",
        ]
    )

    availability = check_reschedule_availability(
        booking=booking,
        target_start=req_start,
        target_end=req_end,
        request_obj=res_req,
        now=current_time,
        include_private_conflict_details=False,
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=actor,
        action=BookingAuditLog.Action.RESCHEDULE_MODIFIED,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=booking.start_time,
        previous_end_time=booking.end_time,
        updated_start_time=req_start,
        updated_end_time=req_end,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or booking.end_time,
        reschedule_request=res_req,
        reason=clean_reason,
    )

    if materially_changed:
        notify_reschedule_modified(res_req)

    return res_req, availability


@transaction.atomic
def withdraw_reschedule_request(
    *,
    booking_id: int,
    request_id: int,
    actor: User,
    now=None,
) -> MeetingRescheduleRequest:
    acquire_booking_schedule_lock()
    current_time = ensure_aware_utc(now or timezone.now())

    res_req = (
        MeetingRescheduleRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "requester")
        .filter(id=request_id, booking_id=booking_id)
        .first()
    )
    if res_req is None:
        raise RescheduleRuleError(
            "Reschedule request not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    booking = res_req.booking
    requireSameTeamOrAdmin(actor, booking.team_id)
    if actor.role != User.Role.ADMIN and res_req.requester_id != actor.id:
        raise RescheduleRuleError(
            "You can only withdraw your own reschedule request.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    if res_req.status != MeetingRescheduleRequest.Status.PENDING:
        raise RescheduleRuleError(
            "Only PENDING reschedule requests can be withdrawn. "
            f"Current status is {res_req.status}.",
            status_code=status.HTTP_409_CONFLICT,
        )

    res_req.status = MeetingRescheduleRequest.Status.WITHDRAWN
    res_req.decided_by = actor
    res_req.decided_at = current_time
    res_req.decision_note = "Withdrawn by requester."
    res_req.save(
        update_fields=[
            "status",
            "decided_by",
            "decided_at",
            "decision_note",
            "updated_at",
        ]
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=actor,
        action=BookingAuditLog.Action.RESCHEDULE_WITHDRAWN,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=booking.start_time,
        previous_end_time=booking.end_time,
        updated_start_time=booking.start_time,
        updated_end_time=booking.end_time,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or booking.end_time,
        reschedule_request=res_req,
        reason="Withdrawn by requester.",
    )

    notify_reschedule_withdrawn(res_req)
    return res_req


@transaction.atomic
def reject_reschedule_request(
    *,
    request_id: int,
    admin_user: User,
    decision_note: str,
    now=None,
) -> MeetingRescheduleRequest:
    acquire_booking_schedule_lock()
    current_time = ensure_aware_utc(now or timezone.now())

    clean_note = decision_note.strip()
    if not clean_note:
        raise RescheduleRuleError("A rejection reason is required.")

    res_req = (
        MeetingRescheduleRequest.objects.select_for_update(of=("self",))
        .select_related("booking", "booking__team", "requester")
        .filter(id=request_id)
        .first()
    )
    if res_req is None:
        raise RescheduleRuleError(
            "Reschedule request not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if res_req.status != MeetingRescheduleRequest.Status.PENDING:
        raise RescheduleRuleError(
            "Only PENDING reschedule requests can be rejected. "
            f"Current status is {res_req.status}.",
            status_code=status.HTTP_409_CONFLICT,
        )

    booking = res_req.booking
    res_req.status = MeetingRescheduleRequest.Status.REJECTED
    res_req.decided_by = admin_user
    res_req.decided_at = current_time
    res_req.decision_note = clean_note
    res_req.save(
        update_fields=[
            "status",
            "decided_by",
            "decided_at",
            "decision_note",
            "updated_at",
        ]
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=admin_user,
        action=BookingAuditLog.Action.RESCHEDULE_REJECTED,
        previous_status=booking.status,
        new_status=booking.status,
        previous_start_time=booking.start_time,
        previous_end_time=booking.end_time,
        updated_start_time=booking.start_time,
        updated_end_time=booking.end_time,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or booking.end_time,
        reschedule_request=res_req,
        reason=clean_note,
    )

    notify_reschedule_rejected(res_req)
    return res_req


def _commit_reschedule_with_resolutions(
    *,
    booking: Booking,
    admin_user: User,
    target_start: datetime,
    target_end: datetime,
    reason: str,
    resolutions: list[dict] | None,
    preview_hash: str | None,
    res_req: MeetingRescheduleRequest | None,
    current_time: datetime,
    is_direct: bool,
) -> tuple[Booking, list[Booking]]:
    """
    Shared atomic executor for Admin direct rescheduling and User reschedule
    request approval (including Option A adjusted slot and Option B/C/D
    multi-booking priority conflict resolution).
    Caller holds @transaction.atomic + acquire_booking_schedule_lock() + lock on `booking`.
    """
    clean_reason = reason.strip()
    if not clean_reason:
        raise RescheduleRuleError("A rescheduling/decision reason is required.")

    start_utc = ensure_aware_utc(target_start)
    end_utc = ensure_aware_utc(target_end)
    if end_utc <= start_utc:
        raise RescheduleRuleError("New end time must be strictly after start time.")
    if start_utc <= current_time:
        raise RescheduleRuleError("New start time must be in the future.")

    require_eligible_for_reschedule(booking, now=current_time)

    # Identify all overlapping APPROVED bookings (locked in deterministic order)
    overlapping = list(
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(
            status=Booking.Status.APPROVED,
            start_time__lt=end_utc,
            end_time__gt=start_utc,
        )
        .exclude(id=booking.id)
        .order_by("id")
    )

    conflicts = []
    for item in overlapping:
        protected, prot_reason = is_booking_protected(item, now=current_time)
        conflicts.append(
            ConflictInfo(
                booking=item,
                is_protected=protected,
                protection_reason=prot_reason,
            )
        )

    current_availability = check_reschedule_availability(
        booking=booking,
        target_start=start_utc,
        target_end=end_utc,
        request_obj=res_req,
        now=current_time,
        include_private_conflict_details=True,
    )

    if preview_hash and preview_hash != current_availability["preview_hash"]:
        raise RescheduleRuleError(
            "Schedule or request state changed since preview was loaded. "
            "Review the refreshed conflict preview and confirm again.",
            status_code=status.HTTP_409_CONFLICT,
            extra_data={"refreshed_preview": current_availability},
        )

    if any(c.is_protected for c in conflicts):
        raise RescheduleRuleError(
            "Cannot override active, started, finished, or past meetings.",
            status_code=status.HTTP_409_CONFLICT,
            extra_data={"refreshed_preview": current_availability},
        )

    resolution_map: dict[int, dict] = {}
    for entry in resolutions or []:
        cid = int(entry["booking_id"])
        if cid in resolution_map:
            raise RescheduleRuleError(f"Duplicate resolution for booking #{cid}.")
        resolution_map[cid] = entry

    conflict_ids = {c.booking.id for c in conflicts}
    if conflict_ids and set(resolution_map.keys()) != conflict_ids:
        missing = sorted(conflict_ids - set(resolution_map.keys()))
        raise RescheduleRuleError(
            f"Incomplete conflict resolution plan. Missing resolution for booking(s): {missing}.",
            status_code=status.HTTP_400_BAD_REQUEST,
            extra_data={"refreshed_preview": current_availability},
        )

    correlation_id = uuid4().hex[:16] if conflict_ids else ""
    displaced_bookings: list[Booking] = []
    proposed_intervals: list[tuple[int, datetime, datetime]] = [
        (booking.id, start_utc, end_utc)
    ]
    displaced_actions: list[tuple[Booking, str, datetime | None, datetime | None, str]] = []

    for c in conflicts:
        target = c.booking
        plan = resolution_map[target.id]
        action = str(plan.get("action", "")).upper()
        item_reason = str(plan.get("reason", "")).strip() or clean_reason

        if action == "SHIFT":
            if not plan.get("new_start_time") or not plan.get("new_end_time"):
                raise RescheduleRuleError(
                    f"SHIFT resolution for booking #{target.id} requires "
                    "new_start_time and new_end_time."
                )
            s_start = ensure_aware_utc(plan["new_start_time"])
            s_end = ensure_aware_utc(plan["new_end_time"])
            if s_end <= s_start:
                raise RescheduleRuleError(
                    f"Replacement end time for booking #{target.id} must be after start time."
                )
            if s_start <= current_time:
                raise RescheduleRuleError(
                    f"Replacement start time for booking #{target.id} must be in the future."
                )
            proposed_intervals.append((target.id, s_start, s_end))
            displaced_actions.append((target, "SHIFT", s_start, s_end, item_reason))
        elif action in {"CANCEL", "POSTPONE"}:
            if not item_reason:
                raise RescheduleRuleError(
                    f"{action} resolution for booking #{target.id} requires a reason."
                )
            displaced_actions.append((target, action, None, None, item_reason))
        else:
            raise RescheduleRuleError(
                f"Unsupported conflict resolution action '{action}' for booking #{target.id}."
            )

    # Validate pairwise non-overlap across all proposed intervals (incoming + shifted)
    for idx in range(len(proposed_intervals)):
        id_a, s_a, e_a = proposed_intervals[idx]
        for jdx in range(idx + 1, len(proposed_intervals)):
            id_b, s_b, e_b = proposed_intervals[jdx]
            if s_a < e_b and e_a > s_b:
                raise RescheduleRuleError(
                    f"Replacement schedule for booking #{id_a} conflicts with booking #{id_b}.",
                    status_code=status.HTTP_409_CONFLICT,
                )

    # Validate each proposed SHIFT interval against all remaining untouched APPROVED bookings
    all_mutated_ids = {booking.id} | conflict_ids
    for prop_id, p_start, p_end in proposed_intervals:
        if prop_id == booking.id:
            continue
        if (
            Booking.objects.select_for_update()
            .filter(
                status=Booking.Status.APPROVED,
                start_time__lt=p_end,
                end_time__gt=p_start,
            )
            .exclude(id__in=all_mutated_ids)
            .exists()
        ):
            raise RescheduleRuleError(
                f"Replacement slot for booking #{prop_id} overlaps an existing confirmed booking.",
                status_code=status.HTTP_409_CONFLICT,
            )

    # Apply displaced booking updates first (freeing slots cleanly)
    for target, action, s_start, s_end, item_reason in displaced_actions:
        old_s = target.start_time
        old_e = target.end_time
        if target.original_start_time is None:
            target.original_start_time = old_s
        if target.original_end_time is None:
            target.original_end_time = old_e

        # Supersede any pending reschedule requests on displaced bookings
        supersede_pending_reschedules_for_booking(
            target,
            actor=admin_user,
            reason=(
                f"Closed because booking #{target.id} was modified by "
                "priority conflict resolution."
            ),
            now=current_time,
        )

        if action == "SHIFT" and s_start is not None and s_end is not None:
            target.start_time = s_start
            target.end_time = s_end
            target.rescheduled_count += 1
            target.decision_note = item_reason
            target.save(
                update_fields=[
                    "start_time",
                    "end_time",
                    "original_start_time",
                    "original_end_time",
                    "rescheduled_count",
                    "decision_note",
                    "updated_at",
                ]
            )
            BookingAuditLog.objects.create(
                booking=target,
                actor=admin_user,
                action=BookingAuditLog.Action.CONFLICT_SHIFTED,
                previous_status=Booking.Status.APPROVED,
                new_status=Booking.Status.APPROVED,
                previous_start_time=old_s,
                previous_end_time=old_e,
                updated_start_time=s_start,
                updated_end_time=s_end,
                original_start_time=target.original_start_time,
                original_end_time=target.original_end_time,
                duration_delta_minutes=int((s_start - old_s).total_seconds() // 60),
                related_booking_id=booking.id,
                correlation_id=correlation_id,
                reason=item_reason,
            )
            notify_meeting_rescheduled(
                booking=target,
                old_start=old_s,
                old_end=old_e,
                new_start=s_start,
                new_end=s_end,
                reason=item_reason,
            )
        elif action == "CANCEL":
            target.status = Booking.Status.CANCELLED
            target.decision_note = item_reason
            target.save(
                update_fields=[
                    "status",
                    "original_start_time",
                    "original_end_time",
                    "decision_note",
                    "updated_at",
                ]
            )
            BookingAuditLog.objects.create(
                booking=target,
                actor=admin_user,
                action=BookingAuditLog.Action.CONFLICT_CANCELLED,
                previous_status=Booking.Status.APPROVED,
                new_status=Booking.Status.CANCELLED,
                previous_start_time=old_s,
                previous_end_time=old_e,
                original_start_time=target.original_start_time,
                original_end_time=target.original_end_time,
                related_booking_id=booking.id,
                correlation_id=correlation_id,
                reason=item_reason,
            )
            notify_conflict_cancelled(
                booking=target,
                old_start=old_s,
                old_end=old_e,
                reason=item_reason,
            )
        elif action == "POSTPONE":
            target.status = Booking.Status.AWAITING_RESCHEDULE
            target.decision_note = item_reason
            target.save(
                update_fields=[
                    "status",
                    "original_start_time",
                    "original_end_time",
                    "decision_note",
                    "updated_at",
                ]
            )
            BookingAuditLog.objects.create(
                booking=target,
                actor=admin_user,
                action=BookingAuditLog.Action.CONFLICT_POSTPONED,
                previous_status=Booking.Status.APPROVED,
                new_status=Booking.Status.AWAITING_RESCHEDULE,
                previous_start_time=old_s,
                previous_end_time=old_e,
                original_start_time=target.original_start_time,
                original_end_time=target.original_end_time,
                related_booking_id=booking.id,
                correlation_id=correlation_id,
                reason=item_reason,
            )
            notify_conflict_postponed(
                booking=target,
                old_start=old_s,
                old_end=old_e,
                reason=item_reason,
            )
        displaced_bookings.append(target)

    # Update incoming booking
    old_in_start = booking.start_time
    old_in_end = booking.end_time
    if booking.original_start_time is None:
        booking.original_start_time = old_in_start
    if booking.original_end_time is None:
        booking.original_end_time = old_in_end

    booking.start_time = start_utc
    booking.end_time = end_utc
    booking.rescheduled_count += 1
    booking.decision_note = clean_reason
    booking.save(
        update_fields=[
            "start_time",
            "end_time",
            "original_start_time",
            "original_end_time",
            "rescheduled_count",
            "decision_note",
            "updated_at",
        ]
    )

    if res_req is not None:
        res_req.status = MeetingRescheduleRequest.Status.APPROVED
        res_req.approved_start_time = start_utc
        res_req.approved_end_time = end_utc
        res_req.decided_by = admin_user
        res_req.decided_at = current_time
        res_req.decision_note = clean_reason
        res_req.save(
            update_fields=[
                "status",
                "approved_start_time",
                "approved_end_time",
                "decided_by",
                "decided_at",
                "decision_note",
                "updated_at",
            ]
        )

    if is_direct:
        supersede_pending_reschedules_for_booking(
            booking,
            actor=admin_user,
            reason="Superseded by direct Admin rescheduling.",
            now=current_time,
        )

    main_action = (
        BookingAuditLog.Action.PRIORITY_OVERRIDE
        if conflict_ids
        else (
            BookingAuditLog.Action.ADMIN_DIRECT_RESCHEDULED
            if is_direct
            else BookingAuditLog.Action.RESCHEDULE_APPROVED
        )
    )
    BookingAuditLog.objects.create(
        booking=booking,
        actor=admin_user,
        action=main_action,
        previous_status=Booking.Status.APPROVED,
        new_status=Booking.Status.APPROVED,
        previous_start_time=old_in_start,
        previous_end_time=old_in_end,
        updated_start_time=start_utc,
        updated_end_time=end_utc,
        original_start_time=booking.original_start_time,
        original_end_time=booking.original_end_time,
        duration_delta_minutes=int((start_utc - old_in_start).total_seconds() // 60),
        reschedule_request=res_req,
        correlation_id=correlation_id,
        reason=clean_reason,
    )

    if res_req is not None:
        # Sync the in-memory relation so notifications and outbox emails read the updated slot.
        res_req.booking = booking
        notify_reschedule_approved(
            res_req,
            old_start=old_in_start,
            old_end=old_in_end,
        )
    else:
        notify_direct_rescheduled(
            booking=booking,
            old_start=old_in_start,
            old_end=old_in_end,
            reason=clean_reason,
        )

    return booking, displaced_bookings


def approve_or_resolve_reschedule_request(
    *,
    request_id: int,
    admin_user: User,
    target_start: datetime | None = None,
    target_end: datetime | None = None,
    reason: str = "",
    resolutions: list[dict] | None = None,
    preview_hash: str | None = None,
    expected_version: int | None = None,
    now=None,
) -> tuple[MeetingRescheduleRequest, Booking, list[Booking]]:
    expired_now = False
    with transaction.atomic():
        acquire_booking_schedule_lock()
        current_time = ensure_aware_utc(now or timezone.now())

        res_req = (
            MeetingRescheduleRequest.objects.select_for_update(of=("self",))
            .select_related("booking", "booking__team", "requester")
            .filter(id=request_id)
            .first()
        )
        if res_req is None:
            raise RescheduleRuleError(
                "Reschedule request not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        if res_req.status != MeetingRescheduleRequest.Status.PENDING:
            raise RescheduleRuleError(
                "Only PENDING reschedule requests can be approved. "
                f"Current status is {res_req.status}.",
                status_code=status.HTTP_409_CONFLICT,
            )

        if expected_version is not None and res_req.version != expected_version:
            raise RescheduleRuleError(
                "The reschedule request was updated by the requester. "
                "Please review the latest version.",
                status_code=status.HTTP_409_CONFLICT,
            )

        booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("team", "requester")
            .get(pk=res_req.booking_id)
        )

        eff_start = ensure_aware_utc(target_start or res_req.requested_start_time)
        eff_end = ensure_aware_utc(target_end or res_req.requested_end_time)

        # Check if requested slot already passed (unless Admin supplied a future Option A override)
        if target_start is None and eff_start <= current_time:
            res_req.status = MeetingRescheduleRequest.Status.EXPIRED
            res_req.decided_by = admin_user
            res_req.decided_at = current_time
            res_req.decision_note = "Requested replacement start time has already passed."
            res_req.save(
                update_fields=[
                    "status",
                    "decided_by",
                    "decided_at",
                    "decision_note",
                    "updated_at",
                ]
            )
            BookingAuditLog.objects.create(
                booking=booking,
                actor=admin_user,
                action=BookingAuditLog.Action.RESCHEDULE_EXPIRED,
                previous_status=booking.status,
                new_status=booking.status,
                reason=res_req.decision_note,
                reschedule_request=res_req,
            )
            notify_reschedule_closed(
                res_req, expired=True, reason=res_req.decision_note
            )
            expired_now = True
        else:
            updated_booking, displaced = _commit_reschedule_with_resolutions(
                booking=booking,
                admin_user=admin_user,
                target_start=eff_start,
                target_end=eff_end,
                reason=reason.strip() or res_req.reason,
                resolutions=resolutions,
                preview_hash=preview_hash,
                res_req=res_req,
                current_time=current_time,
                is_direct=False,
            )
    if expired_now:
        raise RescheduleRuleError(
            "Requested replacement start time has already passed. "
            "Select an alternative future slot or reject the request.",
            status_code=status.HTTP_409_CONFLICT,
        )
    return res_req, updated_booking, displaced


@transaction.atomic
def admin_direct_reschedule(
    *,
    booking_id: int,
    admin_user: User,
    target_start: datetime,
    target_end: datetime,
    reason: str,
    resolutions: list[dict] | None = None,
    preview_hash: str | None = None,
    now=None,
) -> tuple[Booking, list[Booking]]:
    acquire_booking_schedule_lock()
    current_time = ensure_aware_utc(now or timezone.now())

    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise RescheduleRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    return _commit_reschedule_with_resolutions(
        booking=booking,
        admin_user=admin_user,
        target_start=target_start,
        target_end=target_end,
        reason=reason,
        resolutions=resolutions,
        preview_hash=preview_hash,
        res_req=None,
        current_time=current_time,
        is_direct=True,
    )


@transaction.atomic
def assign_awaiting_reschedule_slot(
    *,
    booking_id: int,
    admin_user: User,
    new_start_time: datetime,
    new_end_time: datetime,
    reason: str,
    now=None,
) -> Booking:
    acquire_booking_schedule_lock()
    current_time = ensure_aware_utc(now or timezone.now())
    clean_reason = reason.strip()
    if not clean_reason:
        raise RescheduleRuleError("A rescheduling reason is required.")

    start_utc = ensure_aware_utc(new_start_time)
    end_utc = ensure_aware_utc(new_end_time)
    if end_utc <= start_utc:
        raise RescheduleRuleError("New end time must be strictly after start time.")
    if start_utc <= current_time:
        raise RescheduleRuleError("New start time must be in the future.")

    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise RescheduleRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if booking.status != Booking.Status.AWAITING_RESCHEDULE:
        raise RescheduleRuleError(
            f"Only AWAITING_RESCHEDULE bookings can be assigned a new slot. "
            f"Current status is {booking.status}.",
            status_code=status.HTTP_409_CONFLICT,
        )

    if has_overlapping_booking(
        start_time=start_utc,
        end_time=end_utc,
        exclude_booking_id=booking.id,
        lock_rows=True,
    ):
        raise RescheduleRuleError(
            "Selected replacement slot overlaps with an existing confirmed booking.",
            status_code=status.HTTP_409_CONFLICT,
        )

    old_start = booking.start_time
    old_end = booking.end_time
    if booking.original_start_time is None:
        booking.original_start_time = old_start
    if booking.original_end_time is None:
        booking.original_end_time = old_end

    booking.start_time = start_utc
    booking.end_time = end_utc
    booking.status = Booking.Status.APPROVED
    booking.rescheduled_count += 1
    booking.decision_note = clean_reason
    booking.save(
        update_fields=[
            "start_time",
            "end_time",
            "original_start_time",
            "original_end_time",
            "status",
            "rescheduled_count",
            "decision_note",
            "updated_at",
        ]
    )

    BookingAuditLog.objects.create(
        booking=booking,
        actor=admin_user,
        action=BookingAuditLog.Action.AWAITING_RESCHEDULE_ASSIGNED,
        previous_status=Booking.Status.AWAITING_RESCHEDULE,
        new_status=Booking.Status.APPROVED,
        previous_start_time=old_start,
        previous_end_time=old_end,
        updated_start_time=start_utc,
        updated_end_time=end_utc,
        original_start_time=booking.original_start_time,
        original_end_time=booking.original_end_time,
        duration_delta_minutes=int((start_utc - old_start).total_seconds() // 60),
        reason=clean_reason,
    )

    notify_awaiting_reschedule_assigned(
        booking=booking,
        old_start=old_start,
        old_end=old_end,
        reason=clean_reason,
    )
    return booking


@transaction.atomic
def cancel_awaiting_reschedule_booking(
    *,
    booking_id: int,
    admin_user: User,
    reason: str,
) -> Booking:
    acquire_booking_schedule_lock()
    clean_reason = reason.strip()
    if not clean_reason:
        raise RescheduleRuleError("A cancellation reason is required.")

    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("team", "requester")
        .filter(id=booking_id)
        .first()
    )
    if booking is None:
        raise RescheduleRuleError(
            "Booking not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if booking.status != Booking.Status.AWAITING_RESCHEDULE:
        raise RescheduleRuleError(
            f"Only AWAITING_RESCHEDULE bookings can be cancelled via this action. "
            f"Current status is {booking.status}.",
            status_code=status.HTTP_409_CONFLICT,
        )

    booking.status = Booking.Status.CANCELLED
    booking.decision_note = clean_reason
    booking.save(update_fields=["status", "decision_note", "updated_at"])

    BookingAuditLog.objects.create(
        booking=booking,
        actor=admin_user,
        action=BookingAuditLog.Action.CANCELLED,
        previous_status=Booking.Status.AWAITING_RESCHEDULE,
        new_status=Booking.Status.CANCELLED,
        previous_start_time=booking.start_time,
        previous_end_time=booking.end_time,
        original_start_time=booking.original_start_time or booking.start_time,
        original_end_time=booking.original_end_time or booking.end_time,
        reason=clean_reason,
    )

    notify_conflict_cancelled(
        booking=booking,
        old_start=booking.start_time,
        old_end=booking.end_time,
        reason=clean_reason,
    )
    return booking
