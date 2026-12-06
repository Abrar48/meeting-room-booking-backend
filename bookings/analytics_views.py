from datetime import date, time

from django.http import HttpResponse
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import requireAdmin, requireAuth
from bookings.analytics_services import (
    AnalyticsFilterError,
    compute_analytics_report,
    export_analytics_csv,
    export_analytics_pdf,
    export_analytics_xlsx,
    get_or_create_reporting_policy,
)


def _parse_team_id(raw_team_id: str | None) -> int | None:
    if not raw_team_id:
        return None
    try:
        tid = int(raw_team_id)
        if tid <= 0:
            raise ValueError
        return tid
    except ValueError as exc:
        raise AnalyticsFilterError("team_id must be a positive integer.") from exc


class AdminAnalyticsView(APIView):
    """GET /api/admin/analytics/"""

    permission_classes = [requireAuth, requireAdmin]

    def get(self, request):
        try:
            team_id = _parse_team_id(request.query_params.get("team_id"))
            report = compute_analytics_report(
                preset=request.query_params.get("preset", "this_month"),
                start_date_str=request.query_params.get("start_date"),
                end_date_str=request.query_params.get("end_date"),
                team_id=team_id,
            )
        except AnalyticsFilterError as exc:
            return Response(
                {"status": "error", "message": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({"status": "success", "data": report}, status=status.HTTP_200_OK)


class AdminReportingPolicyView(APIView):
    """GET / PUT / PATCH /api/admin/analytics/policy/"""

    permission_classes = [requireAuth, requireAdmin]

    def get(self, request):
        policy = get_or_create_reporting_policy()
        return Response(
            {
                "status": "success",
                "data": {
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
            },
            status=status.HTTP_200_OK,
        )

    def put(self, request):
        return self._update(request)

    def patch(self, request):
        return self._update(request)

    def _update(self, request):
        data = request.data
        open_str = (data.get("office_open_time") or "").strip()
        close_str = (data.get("office_close_time") or "").strip()
        working_days = data.get("working_days", [])
        holidays = data.get("holidays", [])

        try:
            open_t = time.fromisoformat(open_str)
            close_t = time.fromisoformat(close_str)
        except ValueError:
            return Response(
                {
                    "status": "error",
                    "message": "office_open_time and office_close_time must be valid HH:MM times.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if close_t <= open_t:
            return Response(
                {"status": "error", "message": "office_close_time must be after office_open_time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not isinstance(working_days, list) or not working_days:
            return Response(
                {
                    "status": "error",
                    "message": "At least one working day (0=Mon..6=Sun) must be selected.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        clean_days = sorted({int(d) for d in working_days})
        if any(d < 0 or d > 6 for d in clean_days):
            return Response(
                {
                    "status": "error",
                    "message": "working_days values must be integers between 0 and 6.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        clean_holidays: list[str] = []
        if isinstance(holidays, list):
            for h in holidays:
                h_str = str(h).strip()
                if not h_str:
                    continue
                try:
                    date.fromisoformat(h_str)
                except ValueError:
                    return Response(
                        {
                            "status": "error",
                            "message": f"Invalid holiday date '{h_str}'. Use YYYY-MM-DD.",
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if h_str not in clean_holidays:
                    clean_holidays.append(h_str)

        policy = get_or_create_reporting_policy()
        policy.is_configured = True
        policy.office_open_time = open_t
        policy.office_close_time = close_t
        policy.working_days = clean_days
        policy.holidays = sorted(clean_holidays)
        policy.updated_by = request.user
        policy.save()

        return self.get(request)


class AdminAnalyticsExportView(APIView):
    """GET /api/admin/analytics/export/?export_format=csv|xlsx|pdf"""

    permission_classes = [requireAuth, requireAdmin]

    def get(self, request):
        fmt = (
            (
                request.query_params.get("export_format")
                or request.query_params.get("file_format")
                or "csv"
            )
            .strip()
            .lower()
        )
        if fmt not in ("csv", "xlsx", "pdf"):
            return Response(
                {"status": "error", "message": "Invalid export_format. Use csv, xlsx, or pdf."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            team_id = _parse_team_id(request.query_params.get("team_id"))
            report = compute_analytics_report(
                preset=request.query_params.get("preset", "this_month"),
                start_date_str=request.query_params.get("start_date"),
                end_date_str=request.query_params.get("end_date"),
                team_id=team_id,
            )
        except AnalyticsFilterError as exc:
            return Response(
                {"status": "error", "message": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        f = report["filters"]
        base_name = f"meeting_room_analytics_{f['start_date']}_to_{f['end_date']}"

        if fmt == "csv":
            payload = export_analytics_csv(report)
            resp = HttpResponse(payload, content_type="text/csv; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="{base_name}.csv"'
            return resp

        if fmt == "xlsx":
            payload = export_analytics_xlsx(report)
            resp = HttpResponse(
                payload,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            resp["Content-Disposition"] = f'attachment; filename="{base_name}.xlsx"'
            return resp

        payload = export_analytics_pdf(report)
        resp = HttpResponse(payload, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="{base_name}.pdf"'
        return resp
