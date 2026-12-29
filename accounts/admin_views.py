from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView

from accounts.admin_serializers import (
    AdminRegistrationApproveSerializer,
    AdminRegistrationAuditLogSerializer,
    AdminRegistrationRejectSerializer,
    AdminRegistrationRequestSerializer,
    AdminTeamCreateSerializer,
    AdminTeamListSerializer,
    AdminUserIdSerializer,
    AdminUserManagementSerializer,
    AdminUserResponseSerializer,
)
from accounts.models import RegistrationAuditLog, RegistrationRequest, Team, User
from accounts.permissions import requireAdmin
from bookings.notifications import (
    notify_registration_approved,
    notify_registration_rejected,
)
from core.email_services import schedule_email_after_commit, send_account_status_email
from core.responses import api_response


class AdminTeamCreateView(APIView):
    """Allow an ADMIN to list or create teams."""

    permission_classes = [requireAdmin]

    def get(self, request):
        teams = Team.objects.annotate(
            member_count=Count("members"),
        ).order_by("name", "id")

        serialized = AdminTeamListSerializer(
            teams,
            many=True,
        ).data

        return api_response(
            status_text="success",
            message="Teams retrieved successfully.",
            data={
                "count": len(serialized),
                "teams": serialized,
            },
            status_code=status.HTTP_200_OK,
        )

    def post(self, request):
        serializer = AdminTeamCreateSerializer(
            data=request.data,
        )

        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                team = serializer.save()

        except IntegrityError:
            return api_response(
                status_text="error",
                message="A team with this name already exists.",
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        return api_response(
            status_text="success",
            message="Team created successfully.",
            data={
                "team": AdminTeamCreateSerializer(team).data,
            },
            status_code=status.HTTP_201_CREATED,
        )


class AdminUserManagementView(APIView):
    """
    GET /api/admin/users
    POST /api/admin/users

    List users or create/update a user.
    """

    permission_classes = [requireAdmin]

    def get(self, request):
        users = User.objects.select_related(
            "team",
        ).order_by("id")

        serialized = AdminUserResponseSerializer(
            users,
            many=True,
        ).data

        return api_response(
            status_text="success",
            message="Users retrieved successfully.",
            data={
                "count": len(serialized),
                "users": serialized,
            },
            status_code=status.HTTP_200_OK,
        )

    def post(self, request):
        try:
            with transaction.atomic():
                return self.manage_user(request)

        except IntegrityError:
            return api_response(
                status_text="error",
                message="User information conflicts with an existing record.",
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    def manage_user(self, request):
        if "user_id" not in request.data:
            return self.save_user(request)

        id_serializer = AdminUserIdSerializer(
            data=request.data,
        )

        if not id_serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=id_serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        user_id = id_serializer.validated_data["user_id"]

        target_user = (
            User.objects.select_for_update(of=("self",))
            .select_related("registration_request")
            .filter(id=user_id)
            .first()
        )

        if target_user is None:
            return api_response(
                status_text="error",
                message="User not found.",
                data={},
                status_code=status.HTTP_404_NOT_FOUND,
            )

        return self.save_user(
            request,
            target_user,
        )

    def save_user(self, request, target_user=None):
        serializer = AdminUserManagementSerializer(
            instance=target_user,
            data=request.data,
            partial=target_user is not None,
            context={"request": request},
        )

        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        user = serializer.save()

        is_created = target_user is None

        message = (
            "User created successfully."
            if is_created
            else "User updated successfully."
        )

        response_status = (
            status.HTTP_201_CREATED
            if is_created
            else status.HTTP_200_OK
        )

        return api_response(
            status_text="success",
            message=message,
            data={
                "user": AdminUserResponseSerializer(user).data,
            },
            status_code=response_status,
        )


def _parse_bounded_int(raw_value: str | None, *, default: int, minimum: int, maximum: int) -> int:
    if raw_value is None:
        return default
    try:
        parsed = int(raw_value)
    except ValueError:
        return default
    return max(minimum, min(parsed, maximum))


class AdminRegistrationRequestListView(APIView):
    permission_classes = [requireAdmin]

    def get(self, request):
        base_qs = RegistrationRequest.objects.select_related(
            "user",
            "requested_team",
            "approved_team",
            "reviewed_by",
        )
        counts_raw = base_qs.aggregate(
            pending=Count("id", filter=Q(status=RegistrationRequest.Status.PENDING)),
            approved=Count("id", filter=Q(status=RegistrationRequest.Status.APPROVED)),
            rejected=Count("id", filter=Q(status=RegistrationRequest.Status.REJECTED)),
            total=Count("id"),
        )
        counts = {
            "pending": counts_raw["pending"] or 0,
            "approved": counts_raw["approved"] or 0,
            "rejected": counts_raw["rejected"] or 0,
            "total": counts_raw["total"] or 0,
        }

        filtered_qs = base_qs
        status_param = (request.query_params.get("status") or "").strip().upper()
        if status_param and status_param != "ALL":
            if status_param in RegistrationRequest.Status.values:
                filtered_qs = filtered_qs.filter(status=status_param)
            else:
                return api_response(
                    status_text="error",
                    message="Invalid status filter.",
                    data={"status": ["Status must be PENDING, APPROVED, REJECTED, or ALL."]},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        search = (request.query_params.get("search") or "").strip()
        if search:
            filtered_qs = filtered_qs.filter(
                Q(full_name__icontains=search)
                | Q(user__username__icontains=search)
                | Q(user__email__icontains=search)
            )

        team_param = (request.query_params.get("team_id") or "").strip()
        if team_param:
            try:
                team_id = int(team_param)
            except ValueError:
                return api_response(
                    status_text="error",
                    message="Invalid team_id filter.",
                    data={"team_id": ["team_id must be a valid integer."]},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            filtered_qs = filtered_qs.filter(
                Q(requested_team_id=team_id) | Q(approved_team_id=team_id)
            )

        limit = _parse_bounded_int(
            request.query_params.get("limit"),
            default=50,
            minimum=1,
            maximum=100,
        )
        offset = _parse_bounded_int(
            request.query_params.get("offset"),
            default=0,
            minimum=0,
            maximum=10000,
        )
        total_filtered = filtered_qs.count()
        items = filtered_qs.order_by("-submitted_at", "-id")[offset : offset + limit]
        serialized = AdminRegistrationRequestSerializer(items, many=True).data

        return api_response(
            status_text="success",
            message="Registration requests retrieved successfully.",
            data={
                "count": len(serialized),
                "total_count": total_filtered,
                "counts": counts,
                "requests": serialized,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminRegistrationRequestDetailView(APIView):
    permission_classes = [requireAdmin]

    def get(self, request, request_id: int):
        reg_req = (
            RegistrationRequest.objects.select_related(
                "user",
                "requested_team",
                "approved_team",
                "reviewed_by",
            )
            .filter(pk=request_id)
            .first()
        )
        if reg_req is None:
            return api_response(
                status_text="error",
                message="Registration request not found.",
                data={},
                status_code=status.HTTP_404_NOT_FOUND,
            )

        logs = reg_req.audit_logs.select_related(
            "actor",
            "requested_team",
            "approved_team",
        ).order_by("-created_at", "-id")

        return api_response(
            status_text="success",
            message="Registration request retrieved successfully.",
            data={
                "request": AdminRegistrationRequestSerializer(reg_req).data,
                "audit_logs": AdminRegistrationAuditLogSerializer(logs, many=True).data,
            },
            status_code=status.HTTP_200_OK,
        )


class AdminRegistrationApproveView(APIView):
    permission_classes = [requireAdmin]

    def post(self, request, request_id: int):
        serializer = AdminRegistrationApproveSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            reg_req = (
                RegistrationRequest.objects.select_for_update(of=("self",))
                .select_related("user", "requested_team", "approved_team", "reviewed_by")
                .filter(pk=request_id)
                .first()
            )
            if reg_req is None:
                return api_response(
                    status_text="error",
                    message="Registration request not found.",
                    data={},
                    status_code=status.HTTP_404_NOT_FOUND,
                )

            if reg_req.status != RegistrationRequest.Status.PENDING:
                return api_response(
                    status_text="error",
                    message="This registration request has already been reviewed.",
                    data={"status": reg_req.status},
                    status_code=status.HTTP_409_CONFLICT,
                )

            user = User.objects.select_for_update().get(pk=reg_req.user_id)
            approved_team = (
                serializer.validated_data.get("approved_team")
                or reg_req.requested_team
            )
            note = (serializer.validated_data.get("decision_note") or "").strip()

            user.is_active = True
            user.role = User.Role.TEAM_MEMBER
            user.team = approved_team
            user.save(update_fields=["is_active", "role", "team"])

            reg_req.status = RegistrationRequest.Status.APPROVED
            reg_req.approved_team = approved_team
            reg_req.reviewed_by = request.user
            reg_req.reviewed_at = timezone.now()
            reg_req.decision_note = note
            reg_req.save(
                update_fields=[
                    "status",
                    "approved_team",
                    "reviewed_by",
                    "reviewed_at",
                    "decision_note",
                ]
            )

            RegistrationAuditLog.objects.create(
                registration_request=reg_req,
                actor=request.user,
                action=RegistrationAuditLog.Action.APPROVED,
                previous_status=RegistrationRequest.Status.PENDING,
                new_status=RegistrationRequest.Status.APPROVED,
                requested_team=reg_req.requested_team,
                approved_team=approved_team,
                reason=note,
            )
            notify_registration_approved(reg_req)
            schedule_email_after_commit(send_account_status_email, reg_req.user, "APPROVED", note)

        reg_req.refresh_from_db()
        return api_response(
            status_text="success",
            message="Registration request approved successfully.",
            data={"request": AdminRegistrationRequestSerializer(reg_req).data},
            status_code=status.HTTP_200_OK,
        )


class AdminRegistrationRejectView(APIView):
    permission_classes = [requireAdmin]

    def post(self, request, request_id: int):
        serializer = AdminRegistrationRejectSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            reg_req = (
                RegistrationRequest.objects.select_for_update(of=("self",))
                .select_related("user", "requested_team", "approved_team", "reviewed_by")
                .filter(pk=request_id)
                .first()
            )
            if reg_req is None:
                return api_response(
                    status_text="error",
                    message="Registration request not found.",
                    data={},
                    status_code=status.HTTP_404_NOT_FOUND,
                )

            if reg_req.status != RegistrationRequest.Status.PENDING:
                return api_response(
                    status_text="error",
                    message="This registration request has already been reviewed.",
                    data={"status": reg_req.status},
                    status_code=status.HTTP_409_CONFLICT,
                )

            user = User.objects.select_for_update().get(pk=reg_req.user_id)
            note = (
                serializer.validated_data.get("decision_note")
                or serializer.validated_data.get("reason")
                or ""
            ).strip()

            if user.is_active:
                user.is_active = False
                user.save(update_fields=["is_active"])

            reg_req.status = RegistrationRequest.Status.REJECTED
            reg_req.reviewed_by = request.user
            reg_req.reviewed_at = timezone.now()
            reg_req.decision_note = note
            reg_req.save(
                update_fields=[
                    "status",
                    "reviewed_by",
                    "reviewed_at",
                    "decision_note",
                ]
            )

            RegistrationAuditLog.objects.create(
                registration_request=reg_req,
                actor=request.user,
                action=RegistrationAuditLog.Action.REJECTED,
                previous_status=RegistrationRequest.Status.PENDING,
                new_status=RegistrationRequest.Status.REJECTED,
                requested_team=reg_req.requested_team,
                approved_team=None,
                reason=note,
            )
            notify_registration_rejected(reg_req)
            schedule_email_after_commit(send_account_status_email, reg_req.user, "REJECTED", note)

        reg_req.refresh_from_db()
        return api_response(
            status_text="success",
            message="Registration request rejected.",
            data={"request": AdminRegistrationRequestSerializer(reg_req).data},
            status_code=status.HTTP_200_OK,
        )


class AdminUserDeleteView(APIView):
    """DELETE /api/admin/users/<int:user_id>/ — permanently delete a user account.

    Preserves all historical bookings, audit logs, extension/reschedule requests,
    meeting notes, handwritten notes, and audio transcripts via SET_NULL FKs.
    """

    permission_classes = [requireAdmin]

    def delete(self, request, user_id: int):
        with transaction.atomic():
            target_user = User.objects.select_for_update().filter(pk=user_id).first()
            if target_user is None:
                return api_response(
                    status_text="error",
                    message="User not found.",
                    data={},
                    status_code=status.HTTP_404_NOT_FOUND,
                )

            if target_user.id == request.user.id:
                return api_response(
                    status_text="error",
                    message="You cannot delete your own account.",
                    data={"error_code": "CANNOT_DELETE_SELF"},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            if target_user.role == User.Role.ADMIN and target_user.is_active:
                active_admins = (
                    User.objects.select_for_update()
                    .filter(role=User.Role.ADMIN, is_active=True)
                    .count()
                )
                if active_admins <= 1:
                    return api_response(
                        status_text="error",
                        message="Cannot delete the last remaining active administrator.",
                        data={"error_code": "LAST_ACTIVE_ADMIN"},
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )

            deleted_id = target_user.id
            deleted_username = target_user.username
            target_user.delete()

        return api_response(
            status_text="success",
            message=(
                f"User '{deleted_username}' deleted permanently. "
                "Historical bookings and audit logs were preserved."
            ),
            data={
                "deleted_user_id": deleted_id,
                "deleted_username": deleted_username,
            },
            status_code=status.HTTP_200_OK,
        )