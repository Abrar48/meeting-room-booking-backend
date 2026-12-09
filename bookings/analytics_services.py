import csv
import io
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from accounts.models import Team
from bookings.lifecycle_services import compute_booking_lifecycle_summary
from bookings.models import (
    Booking,
    BookingAuditLog,
    MeetingExtensionRequest,
    ReportingPolicy,
)

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
MAX_RANGE_DAYS = 366

RESCHEDULE_AUDIT_ACTIONS = (
    BookingAuditLog.Action.RESCHEDULED,
    BookingAuditLog.Action.RESCHEDULE_APPROVED,
    BookingAuditLog.Action.ADMIN_DIRECT_RESCHEDULED,
    BookingAuditLog.Action.CONFLICT_SHIFTED,
    BookingAuditLog.Action.AWAITING_RESCHEDULE_ASSIGNED,
)


class AnalyticsFilterError(Exception):
    pass


def sanitize_spreadsheet_cell(value) -> str:
    """Prevent CSV/Excel formula injection by escaping dangerous leading characters."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def get_or_create_reporting_policy() -> ReportingPolicy:
    policy = ReportingPolicy.objects.order_by("id").first()
    if policy is None:
        policy = ReportingPolicy.objects.create(is_configured=False)
    return policy


def resolve_dhaka_date_range(
    *,
    preset: str = "this_month",
    start_date_str: str | None = None,
    end_date_str: str | None = None,
    now=None,
) -> tuple[date, date, str]:
    current_dhaka = (now or timezone.now()).astimezone(DHAKA_TZ).date()
    clean_preset = (preset or "this_month").strip().lower()

    if clean_preset == "today":
        start_d = current_dhaka
        end_d = current_dhaka
    elif clean_preset == "this_week":
        start_d = current_dhaka - timedelta(days=current_dhaka.weekday())
        end_d = start_d + timedelta(days=6)
    elif clean_preset == "this_month":
        start_d = current_dhaka.replace(day=1)
        if current_dhaka.month == 12:
            end_d = current_dhaka.replace(day=31)
        else:
            end_d = current_dhaka.replace(month=current_dhaka.month + 1, day=1) - timedelta(days=1)
    elif clean_preset == "last_month":
        first_this = current_dhaka.replace(day=1)
        end_d = first_this - timedelta(days=1)
        start_d = end_d.replace(day=1)
    elif clean_preset == "custom":
        if not start_date_str or not end_date_str:
            raise AnalyticsFilterError(
                "Both start_date and end_date (YYYY-MM-DD) are required for custom range."
            )
        try:
            start_d = date.fromisoformat(start_date_str.strip())
            end_d = date.fromisoformat(end_date_str.strip())
        except ValueError as exc:
            raise AnalyticsFilterError("Invalid date format. Use YYYY-MM-DD.") from exc
    else:
        raise AnalyticsFilterError(
            "Invalid preset. Allowed: today, this_week, this_month, last_month, custom."
        )

    if end_d < start_d:
        raise AnalyticsFilterError("end_date cannot be earlier than start_date.")
    if (end_d - start_d).days + 1 > MAX_RANGE_DAYS:
        raise AnalyticsFilterError(f"Date range cannot exceed {MAX_RANGE_DAYS} days.")
    return start_d, end_d, clean_preset


def _merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda pair: pair[0])
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def _clip_interval(
    s: datetime, e: datetime, win_s: datetime, win_e: datetime
) -> tuple[datetime, datetime] | None:
    cs = max(s, win_s)
    ce = min(e, win_e)
    return (cs, ce) if ce > cs else None


def _sum_minutes(intervals: list[tuple[datetime, datetime]]) -> float:
    return sum((e - s).total_seconds() / 60.0 for s, e in intervals)


def compute_analytics_report(
    *,
    preset: str = "this_month",
    start_date_str: str | None = None,
    end_date_str: str | None = None,
    team_id: int | None = None,
    now=None,
) -> dict:
    start_d, end_d, clean_preset = resolve_dhaka_date_range(
        preset=preset,
        start_date_str=start_date_str,
        end_date_str=end_date_str,
        now=now,
    )
    win_start = datetime.combine(start_d, time.min, tzinfo=DHAKA_TZ)
    win_end = datetime.combine(end_d + timedelta(days=1), time.min, tzinfo=DHAKA_TZ)

    selected_team = None
    if team_id is not None:
        selected_team = Team.objects.filter(id=team_id).first()
        if selected_team is None:
            raise AnalyticsFilterError("Selected team not found.")

    bookings_qs = Booking.objects.select_related("team", "requester").filter(
        start_time__lt=win_end,
        end_time__gt=win_start,
    )
    if selected_team is not None:
        bookings_qs = bookings_qs.filter(team=selected_team)

    bookings = list(bookings_qs)

    status_counts = {
        "PENDING": 0,
        "APPROVED": 0,
        "REJECTED": 0,
        "CANCELLED": 0,
        "EXPIRED": 0,
        "AWAITING_RESCHEDULE": 0,
    }
    lifecycle_counts = {
        "CONFIRMED": 0,
        "IN_PROGRESS": 0,
        "FINISHED": 0,
        "EARLY_FINISHED": 0,
        "NOT_ATTENDED": 0,
    }
    scheduled_intervals: list[tuple[datetime, datetime]] = []
    actual_intervals: list[tuple[datetime, datetime]] = []
    bookings_with_actual = 0
    confirmed_missing_actual = 0
    early_finish_count = 0
    released_minutes = 0
    completed_lifecycle_count = 0

    peak_hours = {h: 0 for h in range(24)}
    team_stats_map: dict[int, dict] = {}
    daily_trend_map: dict[str, dict] = {}

    cur_d = start_d
    while cur_d <= end_d:
        daily_trend_map[cur_d.isoformat()] = {
            "date": cur_d.isoformat(),
            "total": 0,
            "confirmed": 0,
            "cancelled": 0,
            "scheduled_minutes": 0,
        }
        cur_d += timedelta(days=1)

    for b in bookings:
        status_counts[b.status] = status_counts.get(b.status, 0) + 1
        t_entry = team_stats_map.setdefault(
            b.team_id,
            {
                "team_id": b.team_id,
                "team_name": b.team.name,
                "total_requests": 0,
                "confirmed": 0,
                "cancelled": 0,
                "rejected": 0,
                "awaiting_reschedule": 0,
                "scheduled_minutes": 0.0,
                "actual_minutes": 0.0,
            },
        )
        t_entry["total_requests"] += 1
        if b.status == Booking.Status.APPROVED:
            t_entry["confirmed"] += 1
        elif b.status == Booking.Status.CANCELLED:
            t_entry["cancelled"] += 1
        elif b.status == Booking.Status.REJECTED:
            t_entry["rejected"] += 1
        elif b.status == Booking.Status.AWAITING_RESCHEDULE:
            t_entry["awaiting_reschedule"] += 1

        sched_start = b.scheduled_start_before_early_start or b.start_time
        sched_end = b.scheduled_end_before_early_finish or b.end_time
        b_start_dhaka = sched_start.astimezone(DHAKA_TZ)
        b_end_dhaka = sched_end.astimezone(DHAKA_TZ)
        clipped_sched = _clip_interval(b_start_dhaka, b_end_dhaka, win_start, win_end)

        # Daily trend attribution by Asia/Dhaka start date (or clipped days)
        day_key = max(start_d, b_start_dhaka.date()).isoformat()
        if day_key in daily_trend_map:
            daily_trend_map[day_key]["total"] += 1
            if b.status == Booking.Status.APPROVED:
                daily_trend_map[day_key]["confirmed"] += 1
            elif b.status == Booking.Status.CANCELLED:
                daily_trend_map[day_key]["cancelled"] += 1

        if b.status == Booking.Status.APPROVED and clipped_sched:
            scheduled_intervals.append(clipped_sched)
            sched_mins = _sum_minutes([clipped_sched])
            t_entry["scheduled_minutes"] += sched_mins
            if day_key in daily_trend_map:
                daily_trend_map[day_key]["scheduled_minutes"] += round(sched_mins, 1)

            # Peak hour buckets across clipped scheduled hours
            h_cur = clipped_sched[0].replace(minute=0, second=0, microsecond=0)
            while h_cur < clipped_sched[1]:
                peak_hours[h_cur.hour] += 1
                h_cur += timedelta(hours=1)

            lc = compute_booking_lifecycle_summary(b, now=now)
            lc_status = lc["lifecycle_status"]
            if lc_status in lifecycle_counts:
                lifecycle_counts[lc_status] += 1

            if b.actual_start_time and b.actual_finish_time:
                bookings_with_actual += 1
                completed_lifecycle_count += 1
                clipped_act = _clip_interval(
                    b.actual_start_time.astimezone(DHAKA_TZ),
                    b.actual_finish_time.astimezone(DHAKA_TZ),
                    win_start,
                    win_end,
                )
                if clipped_act:
                    actual_intervals.append(clipped_act)
                    t_entry["actual_minutes"] += _sum_minutes([clipped_act])
                if lc_status == "EARLY_FINISHED":
                    early_finish_count += 1
                    released_minutes += lc["time_saved_minutes"] or 0
            else:
                if lc_status == "FINISHED":
                    completed_lifecycle_count += 1
                confirmed_missing_actual += 1

    total_requests = len(bookings)
    confirmed_count = status_counts["APPROVED"]
    cancelled_count = status_counts["CANCELLED"]
    cancellation_rate = (
        round((cancelled_count / total_requests) * 100, 1) if total_requests > 0 else 0.0
    )

    scheduled_hours = round(_sum_minutes(scheduled_intervals) / 60.0, 2)
    actual_hours = (
        round(_sum_minutes(actual_intervals) / 60.0, 2) if bookings_with_actual > 0 else None
    )

    # Extensions approved in window
    ext_qs = MeetingExtensionRequest.objects.filter(
        status=MeetingExtensionRequest.Status.APPROVED,
        decided_at__gte=win_start,
        decided_at__lt=win_end,
    )
    if selected_team is not None:
        ext_qs = ext_qs.filter(booking__team=selected_team)
    extensions = list(ext_qs.values_list("requested_minutes", flat=True))
    extension_count = len(extensions)
    extension_minutes = sum(extensions)

    # Immutable audit history for reschedules & priority overrides in window
    audit_qs = BookingAuditLog.objects.filter(
        created_at__gte=win_start,
        created_at__lt=win_end,
    )
    if selected_team is not None:
        audit_qs = audit_qs.filter(booking__team=selected_team)

    reschedule_audit_rows = list(
        audit_qs.filter(action__in=RESCHEDULE_AUDIT_ACTIONS).values_list("booking_id", "action")
    )
    reschedule_events = len(reschedule_audit_rows)
    unique_rescheduled_bookings = len({bid for bid, _ in reschedule_audit_rows})

    priority_override_count = audit_qs.filter(
        action=BookingAuditLog.Action.PRIORITY_OVERRIDE
    ).count()
    conflict_shifted_count = audit_qs.filter(action=BookingAuditLog.Action.CONFLICT_SHIFTED).count()
    conflict_cancelled_count = audit_qs.filter(
        action=BookingAuditLog.Action.CONFLICT_CANCELLED
    ).count()
    conflict_postponed_count = audit_qs.filter(
        action=BookingAuditLog.Action.CONFLICT_POSTPONED
    ).count()

    # Configurable Office Operating Hours & Room Utilization
    policy = get_or_create_reporting_policy()
    utilization_configured = bool(
        policy.is_configured
        and policy.office_open_time
        and policy.office_close_time
        and policy.office_close_time > policy.office_open_time
        and policy.working_days
    )

    reserved_util_pct = None
    actual_util_pct = None
    available_capacity_hours = None
    utilization_trend: list[dict] = []
    utilization_message = None

    if not utilization_configured:
        utilization_message = (
            "Office operating hours and working days are not configured yet. "
            "Configure Reporting Policy below to enable room utilization metrics."
        )
    else:
        holiday_set = set(policy.holidays or [])
        working_day_set = set(policy.working_days or [])
        total_cap_minutes = 0.0
        total_reserved_util_minutes = 0.0
        total_actual_util_minutes = 0.0

        merged_sched = _merge_intervals(scheduled_intervals)
        merged_act = _merge_intervals(actual_intervals)

        d_iter = start_d
        while d_iter <= end_d:
            d_iso = d_iter.isoformat()
            is_workday = d_iter.weekday() in working_day_set and d_iso not in holiday_set
            if is_workday:
                day_open = datetime.combine(d_iter, policy.office_open_time, tzinfo=DHAKA_TZ)
                day_close = datetime.combine(d_iter, policy.office_close_time, tzinfo=DHAKA_TZ)
                day_cap = (day_close - day_open).total_seconds() / 60.0
                total_cap_minutes += day_cap

                day_sched_clips = [
                    c for s, e in merged_sched if (c := _clip_interval(s, e, day_open, day_close))
                ]
                day_act_clips = [
                    c for s, e in merged_act if (c := _clip_interval(s, e, day_open, day_close))
                ]
                day_sched_m = _sum_minutes(day_sched_clips)
                day_act_m = _sum_minutes(day_act_clips)
                total_reserved_util_minutes += day_sched_m
                total_actual_util_minutes += day_act_m

                utilization_trend.append(
                    {
                        "date": d_iso,
                        "available_hours": round(day_cap / 60.0, 2),
                        "reserved_utilization_pct": round((day_sched_m / day_cap) * 100, 1)
                        if day_cap > 0
                        else 0.0,
                        "actual_utilization_pct": round((day_act_m / day_cap) * 100, 1)
                        if (day_cap > 0 and bookings_with_actual > 0)
                        else None,
                    }
                )
            d_iter += timedelta(days=1)

        available_capacity_hours = round(total_cap_minutes / 60.0, 2)
        if total_cap_minutes > 0:
            reserved_util_pct = round((total_reserved_util_minutes / total_cap_minutes) * 100, 1)
            if bookings_with_actual > 0:
                actual_util_pct = round((total_actual_util_minutes / total_cap_minutes) * 100, 1)

    team_breakdown = sorted(
        [
            {
                **row,
                "scheduled_hours": round(row["scheduled_minutes"] / 60.0, 2),
                "actual_hours": round(row["actual_minutes"] / 60.0, 2)
                if row["actual_minutes"] > 0
                else None,
            }
            for row in team_stats_map.values()
        ],
        key=lambda r: (-r["total_requests"], r["team_name"]),
    )

    peak_hours_list = [
        {"hour": h, "label": f"{h:02d}:00", "booking_count": count}
        for h, count in sorted(peak_hours.items())
        if count > 0
    ]

    return {
        "filters": {
            "preset": clean_preset,
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "team_id": selected_team.id if selected_team else None,
            "team_name": selected_team.name if selected_team else "All Teams",
            "timezone": "Asia/Dhaka",
        },
        "summary": {
            "total_booking_requests": total_requests,
            "confirmed_bookings": confirmed_count,
            "pending_bookings": status_counts["PENDING"],
            "rejected_bookings": status_counts["REJECTED"],
            "cancelled_bookings": cancelled_count,
            "expired_bookings": status_counts["EXPIRED"],
            "awaiting_reschedule_bookings": status_counts["AWAITING_RESCHEDULE"],
            "scheduled_reserved_hours": scheduled_hours,
            "recorded_actual_hours": actual_hours,
            "bookings_with_actual_usage": bookings_with_actual,
            "confirmed_missing_actual_data": confirmed_missing_actual,
            "cancellation_rate_pct": cancellation_rate,
            "extension_count": extension_count,
            "extension_minutes": extension_minutes,
            "unique_rescheduled_bookings": unique_rescheduled_bookings,
            "reschedule_events": reschedule_events,
            "priority_override_count": priority_override_count,
            "conflict_shifted_count": conflict_shifted_count,
            "conflict_cancelled_count": conflict_cancelled_count,
            "conflict_postponed_count": conflict_postponed_count,
            "early_finish_count": early_finish_count,
            "released_minutes": released_minutes,
            "completed_lifecycle_count": completed_lifecycle_count,
        },
        "utilization": {
            "configured": utilization_configured,
            "message": utilization_message,
            "available_capacity_hours": available_capacity_hours,
            "reserved_utilization_pct": reserved_util_pct,
            "actual_utilization_pct": actual_util_pct,
            "policy": {
                "is_configured": policy.is_configured,
                "office_open_time": policy.office_open_time.strftime("%H:%M")
                if policy.office_open_time
                else None,
                "office_close_time": policy.office_close_time.strftime("%H:%M")
                if policy.office_close_time
                else None,
                "working_days": policy.working_days or [],
                "holidays": policy.holidays or [],
            },
            "trend": utilization_trend,
        },
        "status_distribution": [{"status": k, "count": v} for k, v in status_counts.items()],
        "lifecycle_distribution": [
            {"status": k, "count": v} for k, v in lifecycle_counts.items()
        ],
        "team_breakdown": team_breakdown,
        "daily_trends": list(daily_trend_map.values()),
        "peak_hours": peak_hours_list,
        "metric_definitions": {
            "booking_counts": (
                "Bookings whose scheduled interval overlaps the Asia/Dhaka reporting window."
            ),
            "scheduled_reserved_hours": (
                "Sum of clipped APPROVED booking durations overlapping the reporting window "
                "(excludes PENDING, REJECTED, CANCELLED, EXPIRED, AWAITING_RESCHEDULE)."
            ),
            "recorded_actual_hours": (
                "Sum of clipped actual_start_time to actual_finish_time intervals for APPROVED "
                "bookings with recorded lifecycle timestamps; null if none recorded."
            ),
            "unique_rescheduled_bookings": (
                "Distinct booking IDs with at least one reschedule audit event in the window."
            ),
            "reschedule_events": (
                "Total reschedule audit events (RESCHEDULE_APPROVED, ADMIN_DIRECT_RESCHEDULED, "
                "CONFLICT_SHIFTED, AWAITING_RESCHEDULE_ASSIGNED, RESCHEDULED) in the window."
            ),
            "priority_overrides": (
                "Total PRIORITY_OVERRIDE audit events and conflict actions in the window."
            ),
            "room_utilization": (
                "Clipped APPROVED (or actual) intervals merged to prevent overlap "
                "double-counting, divided by configured office capacity."
            ),
        },
    }


def export_analytics_csv(report: dict) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    f = report["filters"]
    s = report["summary"]
    u = report["utilization"]

    writer.writerow(["Meeting Room Analytics Report"])
    writer.writerow(
        [
            "Generated At (Asia/Dhaka)",
            timezone.now().astimezone(DHAKA_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        ]
    )
    writer.writerow(["Date Range", f"{f['start_date']} to {f['end_date']}"])
    writer.writerow(["Team Filter", sanitize_spreadsheet_cell(f["team_name"])])
    writer.writerow(["Timezone", f["timezone"]])
    writer.writerow([])

    writer.writerow(["Summary Metric", "Value"])
    for key, val in s.items():
        writer.writerow([sanitize_spreadsheet_cell(key), sanitize_spreadsheet_cell(val)])
    writer.writerow(["utilization_configured", u["configured"]])
    writer.writerow(
        ["available_capacity_hours", sanitize_spreadsheet_cell(u["available_capacity_hours"])]
    )
    writer.writerow(
        ["reserved_utilization_pct", sanitize_spreadsheet_cell(u["reserved_utilization_pct"])]
    )
    writer.writerow(
        ["actual_utilization_pct", sanitize_spreadsheet_cell(u["actual_utilization_pct"])]
    )
    writer.writerow([])

    writer.writerow(["Lifecycle Status (Approved Bookings)", "Count"])
    for item in report.get("lifecycle_distribution", []):
        writer.writerow([sanitize_spreadsheet_cell(item["status"]), item["count"]])
    writer.writerow([])

    writer.writerow(
        [
            "Team",
            "Total",
            "Confirmed",
            "Cancelled",
            "Rejected",
            "Awaiting Reschedule",
            "Scheduled Hours",
            "Actual Hours",
        ]
    )
    for row in report["team_breakdown"]:
        writer.writerow(
            [
                sanitize_spreadsheet_cell(row["team_name"]),
                row["total_requests"],
                row["confirmed"],
                row["cancelled"],
                row["rejected"],
                row["awaiting_reschedule"],
                row["scheduled_hours"],
                sanitize_spreadsheet_cell(row["actual_hours"]),
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


def export_analytics_xlsx(report: dict) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    header_fill = PatternFill(start_color="D62472", end_color="D62472", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    f = report["filters"]
    s = report["summary"]
    u = report["utilization"]

    ws.append(["Meeting Room Analytics Report"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(
        [
            "Generated At (Asia/Dhaka)",
            timezone.now().astimezone(DHAKA_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        ]
    )
    ws.append(["Date Range", f"{f['start_date']} to {f['end_date']}"])
    ws.append(["Team Filter", sanitize_spreadsheet_cell(f["team_name"])])
    ws.append(["Timezone", f["timezone"]])
    ws.append([])

    ws.append(["Metric", "Value"])
    for cell in ws[ws.max_row]:
        cell.fill = header_fill
        cell.font = header_font
    for key, val in s.items():
        ws.append([sanitize_spreadsheet_cell(key), sanitize_spreadsheet_cell(val)])
    ws.append(["utilization_configured", str(u["configured"])])
    ws.append(
        ["available_capacity_hours", sanitize_spreadsheet_cell(u["available_capacity_hours"])]
    )
    ws.append(
        ["reserved_utilization_pct", sanitize_spreadsheet_cell(u["reserved_utilization_pct"])]
    )
    ws.append(["actual_utilization_pct", sanitize_spreadsheet_cell(u["actual_utilization_pct"])])
    ws.append([])
    ws.append(["Lifecycle Status (Approved Bookings)", "Count"])
    for cell in ws[ws.max_row]:
        cell.fill = header_fill
        cell.font = header_font
    for item in report.get("lifecycle_distribution", []):
        ws.append([sanitize_spreadsheet_cell(item["status"]), item["count"]])

    ws_team = wb.create_sheet("Team Breakdown")
    ws_team.append(
        [
            "Team",
            "Total",
            "Confirmed",
            "Cancelled",
            "Rejected",
            "Awaiting Reschedule",
            "Scheduled Hours",
            "Actual Hours",
        ]
    )
    for cell in ws_team[1]:
        cell.fill = header_fill
        cell.font = header_font
    for row in report["team_breakdown"]:
        ws_team.append(
            [
                sanitize_spreadsheet_cell(row["team_name"]),
                row["total_requests"],
                row["confirmed"],
                row["cancelled"],
                row["rejected"],
                row["awaiting_reschedule"],
                row["scheduled_hours"],
                sanitize_spreadsheet_cell(row["actual_hours"]),
            ]
        )

    for sheet in (ws, ws_team):
        sheet.column_dimensions["A"].width = 34
        sheet.column_dimensions["B"].width = 24

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_analytics_pdf(report: dict) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4), leftMargin=28, rightMargin=28, topMargin=28, bottomMargin=28
    )
    styles = getSampleStyleSheet()
    story = []
    f = report["filters"]
    s = report["summary"]
    u = report["utilization"]

    story.append(Paragraph("Meeting Room Analytics & Reports", styles["Title"]))
    story.append(
        Paragraph(
            f"Generated: {timezone.now().astimezone(DHAKA_TZ).strftime('%Y-%m-%d %H:%M')} "
            f"(Asia/Dhaka) | Range: {f['start_date']} to {f['end_date']} | Team: {f['team_name']}",
            styles["Normal"],
        )
    )
    story.append(Spacer(1, 12))

    summary_rows = [
        ["Metric", "Value", "Metric", "Value"],
        [
            "Total Requests",
            str(s["total_booking_requests"]),
            "Confirmed",
            str(s["confirmed_bookings"]),
        ],
        [
            "Pending / Expired",
            f"{s['pending_bookings']} / {s['expired_bookings']}",
            "Cancelled / Rejected",
            f"{s['cancelled_bookings']} / {s['rejected_bookings']}",
        ],
        [
            "Awaiting Reschedule",
            str(s["awaiting_reschedule_bookings"]),
            "Cancellation Rate",
            f"{s['cancellation_rate_pct']}%",
        ],
        [
            "Scheduled Hours",
            str(s["scheduled_reserved_hours"]),
            "Actual Recorded Hours",
            str(s["recorded_actual_hours"] if s["recorded_actual_hours"] is not None else "N/A"),
        ],
        [
            "Extensions (Count/Min)",
            f"{s['extension_count']} / {s['extension_minutes']}m",
            "Unique Reschedules / Events",
            f"{s['unique_rescheduled_bookings']} / {s['reschedule_events']}",
        ],
        [
            "Priority Overrides",
            str(s["priority_override_count"]),
            "Early Finishes / Released",
            f"{s['early_finish_count']} / {s['released_minutes']}m",
        ],
        [
            "Reserved Utilization",
            f"{u['reserved_utilization_pct']}%" if u["configured"] else "Unconfigured",
            "Actual Utilization",
            f"{u['actual_utilization_pct']}%"
            if (u["configured"] and u["actual_utilization_pct"] is not None)
            else "N/A",
        ],
    ]
    tbl = Table(summary_rows, colWidths=[160, 140, 180, 140])
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#D62472")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("PADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 16))

    lifecycle_dist = report.get("lifecycle_distribution", [])
    if lifecycle_dist:
        story.append(
            Paragraph("Meeting Lifecycle Distribution (Approved Bookings)", styles["Heading2"])
        )
        lc_rows = [["Lifecycle Status", "Count"]]
        for item in lifecycle_dist:
            lc_rows.append([str(item["status"]).replace("_", " "), str(item["count"])])
        lc_tbl = Table(lc_rows, colWidths=[240, 100])
        lc_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#22242C")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                    ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                    ("PADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story.append(lc_tbl)
        story.append(Spacer(1, 16))

    story.append(Paragraph("Team Breakdown", styles["Heading2"]))
    team_rows = [
        [
            "Team",
            "Total",
            "Confirmed",
            "Cancelled",
            "Rejected",
            "Awaiting",
            "Sched Hrs",
            "Actual Hrs",
        ]
    ]
    for r in report["team_breakdown"]:
        team_rows.append(
            [
                str(r["team_name"])[:28],
                str(r["total_requests"]),
                str(r["confirmed"]),
                str(r["cancelled"]),
                str(r["rejected"]),
                str(r["awaiting_reschedule"]),
                str(r["scheduled_hours"]),
                str(r["actual_hours"] if r["actual_hours"] is not None else "N/A"),
            ]
        )
    if len(team_rows) == 1:
        team_rows.append(["No data in selected range", "0", "0", "0", "0", "0", "0", "N/A"])

    t_tbl = Table(team_rows, colWidths=[150, 55, 65, 65, 65, 65, 70, 70])
    t_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#22242C")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("PADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(t_tbl)
    doc.build(story)
    return buf.getvalue()
