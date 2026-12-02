from django.contrib.auth import authenticate
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import User
from accounts.permissions import requireAdmin, requireAuth
from accounts.serializers import (
    ChangePasswordSerializer,
    LoginSerializer,
    ProfileUpdateSerializer,
    UserProfileSerializer,
)
from core.responses import api_response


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

        user = authenticate(request, username=username, password=password)
        if user is None:
            return api_response(
                status_text="error",
                message="Invalid username or password.",
                data={},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )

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

    @transaction.atomic
    def post(self, request):
        user = User.objects.select_for_update().get(pk=request.user.pk)
        serializer = ChangePasswordSerializer(
            data=request.data,
            context={"user": user},
        )
        if not serializer.is_valid():
            return api_response(
                status_text="error",
                message="Validation failed.",
                data=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(serializer.validated_data["new_password"])
        user.token_version += 1
        user.save(update_fields=["password", "token_version"])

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