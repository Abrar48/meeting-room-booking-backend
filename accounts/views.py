import hashlib

from django.conf import settings
from django.contrib.auth import authenticate
from django.db import IntegrityError, connection, transaction
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import RegistrationAuditLog, RegistrationRequest, Team, User
from accounts.permissions import requireAdmin, requireAuth
from accounts.rate_limit import (
    build_login_rate_limit_keys,
    build_password_change_key,
    build_registration_ip_key,
    check_rate_limit,
    clear_rate_limit,
    record_failure,
)
from accounts.serializers import (
    ChangePasswordSerializer,
    LoginSerializer,
    ProfileUpdateSerializer,
    PublicRegistrationSerializer,
    PublicRegistrationTeamSerializer,
    UserProfileSerializer,
)
from bookings.notifications import notify_registration_submitted
from core.email_services import schedule_email_after_commit, send_registration_pending_emails
from core.responses import api_response


def _rate_limited_response(message: str, retry_after: int):
    response = api_response(
        status_text="error",
        message=message,
        data={"retry_after": retry_after},
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
    )
    response["Retry-After"] = str(retry_after)
    return response


class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        username = serializer.validated_data["username"]
        password = serializer.validated_data["password"]

        acct_key, ip_key = build_login_rate_limit_keys(request, username)
        acct_retry = check_rate_limit(acct_key)
        ip_retry = check_rate_limit(ip_key)
        active_retry = max(
            acct_retry or 0,
            ip_retry or 0,
        )
        if active_retry > 0:
            return _rate_limited_response(
                "Too many failed login attempts. Please try again later.",
                active_retry,
            )

        user = authenticate(request, username=username, password=password)
        if user is None:
            candidate = (
                User.objects.select_related("registration_request")
                .filter(username=username)
                .first()
            )
            if (
                candidate is not None
                and not candidate.is_active
                and candidate.check_password(password)
            ):
                reg_req = getattr(candidate, "registration_request", None)
                if reg_req is not None:
                    if reg_req.status == RegistrationRequest.Status.PENDING:
                        clear_rate_limit(acct_key)
                        return api_response(
                            status_text="error",
                            message="Your account is awaiting administrator approval.",
                            data={"registration_status": RegistrationRequest.Status.PENDING},
                            status_code=status.HTTP_403_FORBIDDEN,
                        )
                    if reg_req.status == RegistrationRequest.Status.REJECTED:
                        clear_rate_limit(acct_key)
                        return api_response(
                            status_text="error",
                            message=(
                                "Your registration was not approved. "
                                "Please contact your administrator."
                            ),
                            data={"registration_status": RegistrationRequest.Status.REJECTED},
                            status_code=status.HTTP_403_FORBIDDEN,
                        )

            record_failure(
                acct_key,
                max_attempts=settings.AUTH_LOGIN_ACCOUNT_MAX_ATTEMPTS,
                window_seconds=settings.AUTH_LOGIN_ACCOUNT_WINDOW_SECONDS,
            )
            record_failure(
                ip_key,
                max_attempts=settings.AUTH_LOGIN_IP_MAX_ATTEMPTS,
                window_seconds=settings.AUTH_LOGIN_IP_WINDOW_SECONDS,
            )
            return api_response(
                status_text="error",
                message="Invalid username or password.",
                data={},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )

        clear_rate_limit(acct_key)

        refresh = RefreshToken.for_user(user)
        refresh["token_version"] = user.token_version
        user_data = UserProfileSerializer(user).data

        return api_response(
            status_text="success",
            message="Login successful.",
            data={
                "access_token": str(refresh.access_token),
                "refresh_token": str(refresh),
                "user": user_data,
            },
            status_code=status.HTTP_200_OK,
        )


class MeView(APIView):
    permission_classes = [requireAuth]

    def get(self, request):
        user_data = UserProfileSerializer(request.user).data
        return api_response(
            status_text="success",
            message="Authenticated user details retrieved successfully.",
            data={
                "user": user_data,
                "verified_team_id": request.current_team_id,
            },
            status_code=status.HTTP_200_OK,
        )

    def patch(self, request):
        try:
            with transaction.atomic():
                user = User.objects.select_for_update().get(pk=request.user.pk)
                serializer = ProfileUpdateSerializer(
                    instance=user,
                    data=request.data,
                    partial=True,
                )
                if not serializer.is_valid():
                    return api_response(
                        status_text="error",
                        message="Validation failed.",
                        data=serializer.errors,
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                serializer.save()
        except IntegrityError:
            return api_response(
                status_text="error",
                message="A user with this email already exists.",
                data={"email": ["A user with this email already exists."]},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        user_data = UserProfileSerializer(user).data
        return api_response(
            status_text="success",
            message="Profile updated successfully.",
            data={
                "user": user_data,
                "verified_team_id": user.team_id,
            },
            status_code=status.HTTP_200_OK,
        )


class ChangePasswordView(APIView):
    """
    POST /api/auth/change-password/
    Verify current password, validate & hash new password, and invalidate prior JWTs.
    """

    permission_classes = [requireAuth]

    def post(self, request):
        pw_key = build_password_change_key(request.user.id)
        retry_after = check_rate_limit(pw_key)
        if retry_after is not None:
            return _rate_limited_response(
                "Too many incorrect password attempts. Please try again later.",
                retry_after,
            )

        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            serializer = ChangePasswordSerializer(
                data=request.data,
                context={"user": user},
            )
            if not serializer.is_valid():
                is_wrong_current = "current_password" in serializer.errors
                errors_payload = serializer.errors
            else:
                is_wrong_current = False
                user.set_password(serializer.validated_data["new_password"])
                user.token_version += 1
                user.save(update_fields=["password", "token_version"])

        if is_wrong_current:
            record_failure(
                pw_key,
                max_attempts=settings.AUTH_PASSWORD_CHANGE_MAX_ATTEMPTS,
                window_seconds=settings.AUTH_PASSWORD_CHANGE_WINDOW_SECONDS,
            )
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=errors_payload,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=errors_payload,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        clear_rate_limit(pw_key)

        return api_response(
            status_text="success",
            message="Password changed successfully. Please log in again with your new password.",
            data={},
            status_code=status.HTTP_200_OK,
        )


class AdminCheckView(APIView):
    permission_classes = [requireAdmin]

    def get(self, request):
        return api_response(
            status_text="success",
            message="Admin access granted.",
            data={
                "admin_username": request.user.username,
                "role": request.user.role,
            },
            status_code=status.HTTP_200_OK,
        )


def _advisory_lock_key(prefix: str, value: str) -> int:
    digest = hashlib.sha256(f"{prefix}:{value}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class PublicRegistrationTeamsView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        teams = Team.objects.order_by("name", "id")
        serialized = PublicRegistrationTeamSerializer(teams, many=True).data
        response = api_response(
            status_text="success",
            message="Registration teams retrieved successfully.",
            data={"teams": serialized},
            status_code=status.HTTP_200_OK,
        )
        response["Cache-Control"] = "no-store"
        return response


class PublicRegistrationView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        reg_ip_key = build_registration_ip_key(request)
        retry_after = check_rate_limit(reg_ip_key)
        if retry_after is not None:
            return _rate_limited_response(
                "Too many registration attempts. Please try again later.",
                retry_after,
            )

        record_failure(
            reg_ip_key,
            max_attempts=settings.AUTH_REGISTER_IP_MAX_ATTEMPTS,
            window_seconds=settings.AUTH_REGISTER_IP_WINDOW_SECONDS,
        )

        raw_username = (
            str(request.data.get("username", "")).strip().lower()
            if isinstance(request.data, dict)
            else ""
        )
        raw_email = (
            str(request.data.get("email", "")).strip().lower()
            if isinstance(request.data, dict)
            else ""
        )

        try:
            with transaction.atomic():
                if connection.vendor == "postgresql":
                    lock_keys = sorted({
                        _advisory_lock_key("reg_username", raw_username),
                        _advisory_lock_key("reg_email", raw_email),
                    })
                    with connection.cursor() as cursor:
                        for lk in lock_keys:
                            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lk])

                serializer = PublicRegistrationSerializer(data=request.data)
                if not serializer.is_valid():
                    return api_response(
                        status_text="error",
                        message="Validation failed.",
                        data=serializer.errors,
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )

                data = serializer.validated_data
                requested_team = data["requested_team"]
                user = User.objects.create_user(
                    username=data["username"],
                    email=data["email"],
                    password=data["password"],
                    first_name=data["first_name"],
                    last_name=data["last_name"],
                    role=User.Role.TEAM_MEMBER,
                    team=requested_team,
                    is_active=False,
                )
                reg_req = RegistrationRequest.objects.create(
                    user=user,
                    full_name=data["full_name"],
                    requested_team=requested_team,
                    status=RegistrationRequest.Status.PENDING,
                )
                RegistrationAuditLog.objects.create(
                    registration_request=reg_req,
                    actor=None,
                    action=RegistrationAuditLog.Action.SUBMITTED,
                    previous_status="",
                    new_status=RegistrationRequest.Status.PENDING,
                    requested_team=requested_team,
                    reason="Self-registration submitted.",
                )
                notify_registration_submitted(reg_req)
                schedule_email_after_commit(send_registration_pending_emails, user)
        except IntegrityError:
            return api_response(
                status_text="error",
                message="An account with this username or email already exists.",
                data={},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        return api_response(
            status_text="success",
            message=(
                "Your registration request has been submitted successfully. "
                "Please wait for an administrator to review and approve your account."
            ),
            data={
                "registration": {
                    "id": reg_req.id,
                    "full_name": reg_req.full_name,
                    "username": user.username,
                    "email": user.email,
                    "requested_team_id": requested_team.id,
                    "requested_team_name": requested_team.name,
                    "status": reg_req.status,
                    "submitted_at": reg_req.submitted_at,
                }
            },
            status_code=status.HTTP_201_CREATED,
        )