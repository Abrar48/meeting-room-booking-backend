from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from accounts.models import AuthRateLimit, Team, User
from accounts.rate_limit import (
    build_password_change_key,
    cleanup_expired_rate_limits,
    record_failure,
)


class SecurityHardeningTests(APITestCase):
    LOGIN_URL = "/api/auth/login/"
    LOGIN_ALIAS_URL = "/auth/login/"
    ME_URL = "/api/auth/me/"
    CHANGE_PW_URL = "/api/auth/change-password/"
    CHANGE_PW_ALIAS_URL = "/auth/change-password/"

    @classmethod
    def setUpTestData(cls):
        cls.team_a = Team.objects.create(name="Sec Team A")
        cls.team_b = Team.objects.create(name="Sec Team B")

        cls.admin = User.objects.create_user(
            username="sec_admin",
            email="sec_admin@example.com",
            password="AdminPassword123!",
            role=User.Role.ADMIN,
        )
        cls.member_a = User.objects.create_user(
            username="sec_member_a",
            email="sec_member_a@example.com",
            password="MemberAPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=cls.team_a,
        )
        cls.member_b = User.objects.create_user(
            username="sec_member_b",
            email="sec_member_b@example.com",
            password="MemberBPassword123!",
            role=User.Role.TEAM_MEMBER,
            team=cls.team_b,
        )

    def _login(self, username: str, password: str, url=None, **extra_headers):
        return self.client.post(
            url or self.LOGIN_URL,
            {"username": username, "password": password},
            format="json",
            **extra_headers,
        )

    def test_login_account_rate_limit_aliases_and_case_normalization(self):
        # 5 failed attempts across canonical + alias + case variants
        for idx, (url, uname) in enumerate(
            [
                (self.LOGIN_URL, "sec_member_a"),
                (self.LOGIN_ALIAS_URL, "SEC_MEMBER_A"),
                (self.LOGIN_URL, " sec_member_a "),
                (self.LOGIN_ALIAS_URL, "Sec_Member_A"),
                (self.LOGIN_URL, "sec_member_a"),
            ],
            start=1,
        ):
            res = self._login(uname, "WrongPassword!", url=url)
            self.assertEqual(res.status_code, 401, msg=f"attempt {idx}")
            self.assertEqual(res.json()["message"], "Invalid username or password.")

        # 6th attempt (even with valid password) is blocked with 429 + Retry-After
        blocked = self._login("sec_member_a", "MemberAPassword123!")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked)
        self.assertGreater(int(blocked["Retry-After"]), 0)
        self.assertGreater(blocked.json()["data"]["retry_after"], 0)

        # Even spoofed X-Forwarded-For cannot bypass account or IP limit
        spoofed = self._login(
            "sec_member_a",
            "WrongPassword!",
            HTTP_X_FORWARDED_FOR="198.51.100.77",
        )
        self.assertEqual(spoofed.status_code, 429)

        # Shared office IP: another user on the same IP can still log in
        other_ok = self._login("sec_member_b", "MemberBPassword123!")
        self.assertEqual(other_ok.status_code, 200)

        # Cooldown expiration restores login access
        AuthRateLimit.objects.update(
            locked_until=timezone.now() - timedelta(seconds=1),
        )
        restored = self._login("sec_member_a", "MemberAPassword123!")
        self.assertEqual(restored.status_code, 200)

    def test_unknown_username_rate_limited_identically_without_enumeration(self):
        for _ in range(5):
            res = self._login("nonexistent_user_xyz", "WrongPass!")
            self.assertEqual(res.status_code, 401)
            self.assertEqual(res.json()["message"], "Invalid username or password.")

        blocked = self._login("nonexistent_user_xyz", "WrongPass!")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked)

    @override_settings(AUTH_LOGIN_IP_MAX_ATTEMPTS=4)
    def test_ip_rate_limit_ignores_spoofed_xff(self):
        for idx in range(4):
            res = self._login(
                f"user_enum_{idx}",
                "WrongPass!",
                HTTP_X_FORWARDED_FOR=f"203.0.113.{idx + 1}",
            )
            self.assertEqual(res.status_code, 401)

        # 5th attempt from same REMOTE_ADDR hits IP-level 429 even with different user & XFF
        blocked = self._login(
            "sec_member_b",
            "MemberBPassword123!",
            HTTP_X_FORWARDED_FOR="203.0.113.99",
        )
        self.assertEqual(blocked.status_code, 429)

    def test_successful_login_clears_account_counter(self):
        for _ in range(3):
            self.assertEqual(
                self._login("sec_member_b", "WrongPass!").status_code,
                401,
            )

        self.assertEqual(
            self._login("sec_member_b", "MemberBPassword123!").status_code,
            200,
        )

        # Counter was cleared, so 4 more failures still return 401 (not 429)
        for _ in range(4):
            self.assertEqual(
                self._login("sec_member_b", "WrongPass!").status_code,
                401,
            )

    def test_concurrent_rate_limit_recording_is_atomic(self):
        key = build_password_change_key(99999)

        def fail_once(_):
            return record_failure(key, max_attempts=10, window_seconds=900)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(fail_once, range(6)))

        record = AuthRateLimit.objects.get(key=key)
        self.assertEqual(record.attempts, 6)

    def test_password_change_rate_limit_and_isolation(self):
        token_a = self._login("sec_member_a", "MemberAPassword123!").json()["data"][
            "access_token"
        ]
        token_b = self._login("sec_member_b", "MemberBPassword123!").json()["data"][
            "access_token"
        ]

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_a}")
        for idx in range(5):
            url = (
                self.CHANGE_PW_URL
                if idx % 2 == 0
                else self.CHANGE_PW_ALIAS_URL
            )
            res = self.client.post(
                url,
                {
                    "current_password": "WrongPassword!",
                    "new_password": "ValidNewPassword!99",
                    "confirm_password": "ValidNewPassword!99",
                },
                format="json",
            )
            self.assertEqual(res.status_code, 400)

        # 6th attempt returns 429 with Retry-After; password and token_version unchanged
        blocked = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberAPassword123!",
                "new_password": "ValidNewPassword!99",
                "confirm_password": "ValidNewPassword!99",
            },
            format="json",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked)
        self.member_a.refresh_from_db()
        self.assertEqual(self.member_a.token_version, 1)
        self.assertTrue(self.member_a.check_password("MemberAPassword123!"))

        # Other user remains unaffected
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_b}")
        ok_b = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberBPassword123!",
                "new_password": "ValidNewBPassword!99",
                "confirm_password": "ValidNewBPassword!99",
            },
            format="json",
        )
        self.assertEqual(ok_b.status_code, 200)

        # Cooldown expiration restores member_a password change
        AuthRateLimit.objects.update(
            locked_until=timezone.now() - timedelta(seconds=1),
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_a}")
        restored = self.client.post(
            self.CHANGE_PW_URL,
            {
                "current_password": "MemberAPassword123!",
                "new_password": "ValidNewAPassword!99",
                "confirm_password": "ValidNewAPassword!99",
            },
            format="json",
        )
        self.assertEqual(restored.status_code, 200)

    def test_expired_malformed_tampered_inactive_and_role_updated_jwt(self):
        # Malformed token
        self.client.credentials(HTTP_AUTHORIZATION="Bearer not.a.jwt")
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)

        # Tampered token
        valid = str(RefreshToken.for_user(self.member_a).access_token)
        tampered = valid[:-4] + ("aaaa" if not valid.endswith("aaaa") else "bbbb")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tampered}")
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)

        # Expired token
        expired = AccessToken.for_user(self.member_a)
        expired["exp"] = int((timezone.now() - timedelta(minutes=5)).timestamp())
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {str(expired)}")
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)

        # Role & team changes enforced immediately for existing tokens
        token_a = str(RefreshToken.for_user(self.member_a).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_a}")
        self.assertEqual(self.client.get("/api/admin/bookings/").status_code, 403)

        self.member_a.role = User.Role.ADMIN
        self.member_a.save(update_fields=["role"])
        self.assertEqual(self.client.get("/api/admin/bookings/").status_code, 200)

        # Deactivated user's existing token is immediately rejected
        self.member_a.is_active = False
        self.member_a.save(update_fields=["is_active"])
        self.assertEqual(self.client.get(self.ME_URL).status_code, 401)

    def test_cleanup_expired_rate_limits_preserves_active_locks(self):
        now = timezone.now()
        expired_lock = AuthRateLimit.objects.create(
            key="expired_lock_key",
            attempts=5,
            window_started_at=now - timedelta(minutes=30),
            locked_until=now - timedelta(seconds=1),
        )
        active_lock = AuthRateLimit.objects.create(
            key="active_lock_key",
            attempts=5,
            window_started_at=now - timedelta(minutes=2),
            locked_until=now + timedelta(minutes=10),
        )
        active_window = AuthRateLimit.objects.create(
            key="active_window_key",
            attempts=2,
            window_started_at=now - timedelta(minutes=2),
            locked_until=None,
        )

        deleted = cleanup_expired_rate_limits(max_window_seconds=900, now=now)
        self.assertEqual(deleted, 1)
        self.assertFalse(AuthRateLimit.objects.filter(pk=expired_lock.pk).exists())
        self.assertTrue(AuthRateLimit.objects.filter(pk=active_lock.pk).exists())
        self.assertTrue(AuthRateLimit.objects.filter(pk=active_window.pk).exists())
