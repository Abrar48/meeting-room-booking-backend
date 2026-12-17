from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from accounts.models import Team, User


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(required=True)
    password = serializers.CharField(required=True, write_only=True)


class UserProfileSerializer(serializers.ModelSerializer):
    team_id = serializers.IntegerField(source="team.id", allow_null=True, read_only=True)
    team_name = serializers.CharField(source="team.name", allow_null=True, read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "role",
            "team_id",
            "team_name",
            "is_active",
        ]
        read_only_fields = fields


class ProfileUpdateSerializer(serializers.Serializer):
    ALLOWED_FIELDS = frozenset({"first_name", "last_name", "email"})

    first_name = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=150,
    )
    last_name = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=150,
    )
    email = serializers.EmailField(
        required=False,
        allow_blank=False,
        max_length=254,
    )

    def validate(self, attrs):
        if isinstance(self.initial_data, dict):
            disallowed = sorted(
                set(self.initial_data.keys()) - self.ALLOWED_FIELDS,
            )
            if disallowed:
                raise serializers.ValidationError(
                    {
                        field: "This field cannot be modified through profile update."
                        for field in disallowed
                    },
                )

        if not attrs:
            raise serializers.ValidationError(
                "At least one of first_name, last_name, or email must be provided.",
            )

        user = self.instance
        if "email" in attrs:
            normalized = User.objects.normalize_email(attrs["email"].strip())
            attrs["email"] = normalized
            if (
                User.objects.exclude(pk=user.pk)
                .filter(email__iexact=normalized)
                .exists()
            ):
                raise serializers.ValidationError(
                    {"email": "A user with this email already exists."},
                )

        if "first_name" in attrs:
            attrs["first_name"] = attrs["first_name"].strip()
        if "last_name" in attrs:
            attrs["last_name"] = attrs["last_name"].strip()

        return attrs

    def update(self, instance, validated_data):
        update_fields = []
        for field in ("first_name", "last_name", "email"):
            if field in validated_data:
                setattr(instance, field, validated_data[field])
                update_fields.append(field)

        if update_fields:
            instance.save(update_fields=update_fields)
        return instance


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(
        required=True,
        write_only=True,
        trim_whitespace=False,
        allow_blank=False,
    )
    new_password = serializers.CharField(
        required=True,
        write_only=True,
        trim_whitespace=False,
        allow_blank=False,
    )
    confirm_password = serializers.CharField(
        required=True,
        write_only=True,
        trim_whitespace=False,
        allow_blank=False,
    )

    def validate(self, attrs):
        user = self.context["user"]
        current_password = attrs["current_password"]
        new_password = attrs["new_password"]
        confirm_password = attrs["confirm_password"]

        if not user.check_password(current_password):
            raise serializers.ValidationError(
                {"current_password": "Current password is incorrect."},
            )

        if new_password != confirm_password:
            raise serializers.ValidationError(
                {"confirm_password": "New password and confirmation do not match."},
            )

        if new_password == current_password:
            raise serializers.ValidationError(
                {"new_password": "New password must be different from your current password."},
            )

        try:
            validate_password(new_password, user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                {"new_password": exc.messages},
            ) from exc

        return attrs


class PublicRegistrationTeamSerializer(serializers.ModelSerializer):
    class Meta:
        model = Team
        fields = ("id", "name")
        read_only_fields = fields


class PublicRegistrationSerializer(serializers.Serializer):
    ALLOWED_FIELDS = frozenset({
        "full_name",
        "username",
        "email",
        "team_id",
        "password",
        "confirm_password",
    })

    full_name = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=150,
    )
    username = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=150,
        validators=User._meta.get_field("username").validators,
    )
    email = serializers.EmailField(
        required=True,
        allow_blank=False,
        max_length=254,
    )
    team_id = serializers.PrimaryKeyRelatedField(
        queryset=Team.objects.all(),
        source="requested_team",
        required=True,
        error_messages={
            "does_not_exist": "Selected team is invalid or no longer available.",
            "incorrect_type": "Selected team is invalid.",
        },
    )
    password = serializers.CharField(
        required=True,
        write_only=True,
        trim_whitespace=False,
        allow_blank=False,
    )
    confirm_password = serializers.CharField(
        required=True,
        write_only=True,
        trim_whitespace=False,
        allow_blank=False,
    )

    def validate(self, attrs):
        if isinstance(self.initial_data, dict):
            disallowed = sorted(
                set(self.initial_data.keys()) - self.ALLOWED_FIELDS,
            )
            if disallowed:
                raise serializers.ValidationError(
                    {
                        field: ["This field is not permitted during registration."]
                        for field in disallowed
                    },
                )

        full_name = attrs["full_name"].strip()
        if not full_name:
            raise serializers.ValidationError(
                {"full_name": ["Full name cannot be blank."]},
            )
        attrs["full_name"] = full_name

        username = attrs["username"].strip()
        attrs["username"] = username

        email = User.objects.normalize_email(attrs["email"].strip()).lower()
        attrs["email"] = email

        if User.objects.filter(username__iexact=username).exists():
            raise serializers.ValidationError(
                {"username": ["This username is already taken."]},
            )

        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError(
                {"email": ["An account with this email already exists."]},
            )

        password = attrs["password"]
        confirm_password = attrs["confirm_password"]
        if password != confirm_password:
            raise serializers.ValidationError(
                {"confirm_password": ["Password and confirmation do not match."]},
            )

        parts = full_name.split(None, 1)
        first_name = parts[0]
        last_name = parts[1] if len(parts) > 1 else ""

        temp_user = User(
            username=username,
            email=email,
            first_name=first_name,
            last_name=last_name,
        )
        try:
            validate_password(password, user=temp_user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                {"password": exc.messages},
            ) from exc

        attrs["first_name"] = first_name
        attrs["last_name"] = last_name
        return attrs