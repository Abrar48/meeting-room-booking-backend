from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Team, User


class ProfileAndChangePasswordTests(APITestCase):
    LOGIN_URL = "/api/auth/login/"
    ME_URL = "/api/auth/me/"
    CHANGE_PW_URL = "/api/auth/change-password/"

    @classmethod
    def setUpTestData(cls):
        cls.team = Team.objects.create(name="Profile Test Team")
        cls.admin = User.objects.create_user(
            username="prof_admin",
            email="prof_admin@example.com",
            password="AdminPassword123!",
            first_name="Admin",
            last_name="One",
            role=User.Role.ADMIN,
        )
        cls.member = User.objects.create_user(
            username="prof_member",
            email="prof_member@example.com",
            password="MemberPassword123!",
            first_name="Member",
            last_name="One",
            role=User.Role.TEAM_MEMBER,
            team=cls.team,
        )
        cls.other_member = User.objects.create_user(
            username="prof_other",
            email="prof_other@example.com",
            password="OtherPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=cls.team,
        )

    def _login(self, username: str, password: str):
        return self.client.post(
            self.LOGIN_URL,
            {"username": username, "password": password},
            format="json",
        )

    def _auth_header(self, token: str):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_unauthenticated_rejected(self):
        self.client.credentials()
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)
        self.assertEqual(
            self.client.patch(self.ME_URL, {"first_name": "X"}, format="json").status_code,
            401,
        )
        self.assertEqual(
            self.client.post(self.CHANGE_PW_URL, {}, format="json").status_code,
            401,
        )

    def test_admin_and_member_profile_retrieve_and_update(self):
        for username, pw in [
            ("prof_admin", "AdminPassword123!"),
            ("prof_member", "MemberPassword123!"),
        ]:
            res = self._login(username, pw)
            self.assertEqual(res.status_code, 200)
            token = res.json()["data"]["access_token"]
            self._auth_header(token)

            get_res = self.client.get(self.ME_URL)
            self.assertEqual(get_res.status_code, 200)
            self.assertIn("is_active", get_res.json()["data"]["user"])

            patch_res = self.client.patch(
                self.ME_URL,
                {
                    "first_name": "UpdatedFirst",
                    "last_name": "UpdatedLast",
                    "email": f"{username}_updated@example.com",
                },
                format="json",
            )
            self.assertEqual(patch_res.status_code, 200)
            user_data = patch_res.json()["data"]["user"]
            self.assertEqual(user_data["first_name"], "UpdatedFirst")
            self.assertEqual(user_data["last_name"], "UpdatedLast")
            self.assertEqual(user_data["email"], f"{username}_updated@example.com")
            self.assertNotIn("password", user_data)

    def test_invalid_duplicate_email_and_protected_fields_rejected(self):
        token = self._login("prof_member", "MemberPassword123!").json()["data"][
            "access_token"
        ]
        self._auth_header(token)

        dup_res = self.client.patch(
            self.ME_URL,
            {"email": "PROF_OTHER@example.com"},
            format="json",
        )
        self.assertEqual(dup_res.status_code, 400)
        self.assertIn("email", dup_res.json()["data"])

        bad_email = self.client.patch(
            self.ME_URL,
            {"email": "not-an-email"},
            format="json",
        )
        self.assertEqual(bad_email.status_code, 400)

        for protected_payload in [
            {"role": "ADMIN"},
            {"username": "hijacked"},
            {"team_id": None},
            {"is_active": False},
            {"user_id": self.admin.id, "first_name": "Cross"},
        ]:
            res = self.client.patch(self.ME_URL, protected_payload, format="json")
            self.assertEqual(res.status_code, 400, msg=protected_payload)

        self.member.refresh_from_db()
        self.assertEqual(self.member.role, User.Role.TEAM_MEMBER)
        self.assertEqual(self.member.username, "prof_member")

    def test_change_password_validation_and_token_invalidation(self):
        member_login = self._login("prof_member", "MemberPassword123!").json()["data"]
        old_access = member_login["access_token"]
        old_refresh = member_login["refresh_token"]

        other_login = self._login("prof_other", "OtherPassword123!").json()["data"]
        other_access = other_login["access_token"]

        self._auth_header(old_access)

        # Wrong current password
        wrong_pw = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "WrongPassword123!",
                "new_password": "NewStrongPassword!99",
                "confirm_password": "NewStrongPassword!99",
            },
            format="json",
        )
        self.assertEqual(wrong_pw.status_code, 400)
        self.assertIn("current_password", wrong_pw.json()["data"])

        # Mismatched passwords
        mismatch = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberPassword123!",
                "new_password": "NewStrongPassword!99",
                "confirm_password": "DifferentPassword!99",
            },
            format="json",
        )
        self.assertEqual(mismatch.status_code, 400)
        self.assertIn("confirm_password", mismatch.json()["data"])

        # Weak password
        weak = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberPassword123!",
                "new_password": "123",
                "confirm_password": "123",
            },
            format="json",
        )
        self.assertEqual(weak.status_code, 400)
        self.assertIn("new_password", weak.json()["data"])

        # Reuse current password
        reuse = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberPassword123!",
                "new_password": "MemberPassword123!",
                "confirm_password": "MemberPassword123!",
            },
            format="json",
        )
        self.assertEqual(reuse.status_code, 400)

        # Successful password change
        ok = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberPassword123!",
                "new_password": "NewStrongPassword!99",
                "confirm_password": "NewStrongPassword!99",
            },
            format="json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["data"], {})

        # Pre-change access token is immediately rejected
        self._auth_header(old_access)
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)

        # Access token derived from pre-change refresh token is also rejected
        derived_access = str(RefreshToken(old_refresh).access_token)
        self._auth_header(derived_access)
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)

        # Old password rejected, new password accepted
        self.client.credentials()
        self.assertEqual(
            self._login("prof_member", "MemberPassword123!").status_code,
            401,
        )
        new_login = self._login("prof_member", "NewStrongPassword!99")
        self.assertEqual(new_login.status_code, 200)
        self._auth_header(new_login.json()["data"]["access_token"])
        self.assertEqual(self.client.get(self.ME_URL).status_code, 200)

        # Other user's session remains unaffected
        self._auth_header(other_access)
        self.assertEqual(self.client.get(self.ME_URL).status_code, 200)

    def test_admin_password_reset_invalidates_target_tokens_only(self):
        member_login = self._login("prof_member", "MemberPassword123!").json()["data"]
        member_access = member_login["access_token"]

        other_login = self._login("prof_other", "OtherPassword123!").json()["data"]
        other_access = other_login["access_token"]

        admin_access = self._login("prof_admin", "AdminPassword123!").json()["data"][
            "access_token"
        ]
        self._auth_header(admin_access)
        reset_res = self.client.post(
            "/api/admin/users/",
            {
                "user_id": self.member.id,
                "password": "AdminResetPassword!77",
            },
            format="json",
        )
        self.assertEqual(reset_res.status_code, 200)

        # Target user's pre-reset token is rejected
        self._auth_header(member_access)
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)

        # Unrelated user's token remains valid
        self._auth_header(other_access)
        self.assertEqual(self.client.get(self.ME_URL).status_code, 200)

        # Target user can log in with the new admin-set password
        self.client.credentials()
        self.assertEqual(
            self._login("prof_member", "AdminResetPassword!77").status_code,
            200,
        )

    def test_legacy_token_without_version_claim_behavior(self):
        legacy_access = str(RefreshToken.for_user(self.member).access_token)
        self._auth_header(legacy_access)
        # Valid while token_version == 1
        self.assertEqual(self.client.get(self.ME_URL).status_code, 200)

        # Rejected once password changes and token_version increments
        ok = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberPassword123!",
                "new_password": "LegacyRotatedPass!88",
                "confirm_password": "LegacyRotatedPass!88",
            },
            format="json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)
