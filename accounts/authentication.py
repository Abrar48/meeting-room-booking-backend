from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication


class VersionedJWTAuthentication(JWTAuthentication):
    """
    Validate that the JWT's token_version matches the user's current token_version
    so password changes immediately invalidate pre-change access and refresh tokens.
    """

    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        token_version = validated_token.get("token_version")

        if token_version is None:
            if user.token_version != 1:
                raise AuthenticationFailed(
                    "Session is no longer valid. Please log in again.",
                    code="token_not_valid",
                )
        elif token_version != user.token_version:
            raise AuthenticationFailed(
                "Session is no longer valid. Please log in again.",
                code="token_not_valid",
            )

        return user
