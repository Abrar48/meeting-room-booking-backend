from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import TransactionTestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import RegistrationAuditLog, RegistrationRequest, Team
from bookings.models import EmailOutboxJob, Notification

User = get_user_model()


class SelfRegistrationFunctionalTests(TransactionTestCase):
    def setUp(self):
        self.client = APIClient()
        self.team_eng = Team.objects.create(name="Engineering", description="Core team")
        self.team_design = Team.objects.create(name="Design", description="Product design")
        self.admin = User.objects.create_user(
            username="reg_admin",
            email="reg_admin@example.com",
            password="AdminPass123!@#",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.admin2 = User.objects.create_user(
            username="reg_admin2",
            email="reg_admin2@example.com",
            password="AdminPass123!@#",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.existing_member = User.objects.create_user(
            username="existing_mem",
            email="existing@example.com",
            password="MemberPass123!@#",
            role=User.Role.TEAM_MEMBER,
            team=self.team_eng,
            is_active=True,
        )
        self.deactivated_member = User.objects.create_user(
            username="deactivated_mem",
            email="deactivated@example.com",
            password="MemberPass123!@#",
            role=User.Role.TEAM_MEMBER,
            team=self.team_eng,
            is_active=False,
        )

    def _auth_client(self, user: User) -> APIClient:
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def _register(self, payload: dict, **extra):
        return self.client.post("/api/auth/register/", payload, format="json", **extra)

    def test_public_registration_teams_list_exposes_minimal_data_only(self):
        res = self.client.get("/api/auth/registration-teams/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        teams = res.data["data"]["teams"]
        self.assertEqual(len(teams), 2)
        for item in teams:
            self.assertEqual(set(item.keys()), {"id", "name"})
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")

    def test_successful_anonymous_registration_and_security_invariants(self):
        res = self._register(
            {
                "full_name": "  Alice   Smith  ",
                "username": "  alice_new  ",
                "email": "ALICE.NEW@Example.COM",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            }
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        reg_data = res.data["data"]["registration"]
        self.assertEqual(reg_data["status"], "PENDING")
        self.assertEqual(reg_data["username"], "alice_new")
        self.assertEqual(reg_data["email"], "alice.new@example.com")
        self.assertEqual(reg_data["requested_team_id"], self.team_eng.id)
        self.assertNotIn("access_token", res.data["data"])
        self.assertNotIn("refresh_token", res.data["data"])
        self.assertNotIn("password", str(res.data))

        user = User.objects.get(username="alice_new")
        self.assertFalse(user.is_active)
        self.assertEqual(user.role, User.Role.TEAM_MEMBER)
        self.assertEqual(user.team_id, self.team_eng.id)
        self.assertEqual(user.first_name, "Alice")
        self.assertEqual(user.last_name, "Smith")
        self.assertNotEqual(user.password, "StrongPassword!2026")
        self.assertTrue(user.check_password("StrongPassword!2026"))

        reg_req = RegistrationRequest.objects.get(user=user)
        self.assertEqual(reg_req.status, RegistrationRequest.Status.PENDING)
        self.assertEqual(reg_req.requested_team_id, self.team_eng.id)
        self.assertIsNone(reg_req.approved_team_id)

        audit = RegistrationAuditLog.objects.filter(registration_request=reg_req)
        self.assertEqual(audit.count(), 1)
        self.assertEqual(audit.first().action, RegistrationAuditLog.Action.SUBMITTED)

        # Admin notifications created once per active admin
        admin_notifs = Notification.objects.filter(
            registration_request=reg_req,
            notification_type=Notification.Type.REGISTRATION_SUBMITTED,
        )
        self.assertEqual(admin_notifs.count(), 2)
        self.assertEqual(
            set(admin_notifs.values_list("recipient_id", flat=True)),
            {self.admin.id, self.admin2.id},
        )

    def test_registration_validation_errors_and_privileges_blocked(self):
        # Missing required fields
        r_missing = self._register({"username": "only_user"})
        self.assertEqual(r_missing.status_code, status.HTTP_400_BAD_REQUEST)

        # Invalid team
        r_bad_team = self._register(
            {
                "full_name": "Bob Jones",
                "username": "bob_badteam",
                "email": "bob@example.com",
                "team_id": 999999,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            }
        )
        self.assertEqual(r_bad_team.status_code, status.HTTP_400_BAD_REQUEST)

        # Invalid email
        r_bad_email = self._register(
            {
                "full_name": "Bob Jones",
                "username": "bob_bademail",
                "email": "not-an-email",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            }
        )
        self.assertEqual(r_bad_email.status_code, status.HTTP_400_BAD_REQUEST)

        # Weak password
        r_weak = self._register(
            {
                "full_name": "Bob Jones",
                "username": "bob_weak",
                "email": "bobweak@example.com",
                "team_id": self.team_eng.id,
                "password": "123",
                "confirm_password": "123",
            }
        )
        self.assertEqual(r_weak.status_code, status.HTTP_400_BAD_REQUEST)

        # Password mismatch
        r_mismatch = self._register(
            {
                "full_name": "Bob Jones",
                "username": "bob_mismatch",
                "email": "bobmm@example.com",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "OtherPassword!2026",
            }
        )
        self.assertEqual(r_mismatch.status_code, status.HTTP_400_BAD_REQUEST)

        # Attempted privilege escalation (role / is_active)
        r_priv = self._register(
            {
                "full_name": "Bob Jones",
                "username": "bob_priv",
                "email": "bobpriv@example.com",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
                "role": "ADMIN",
                "is_active": True,
            }
        )
        self.assertEqual(r_priv.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(username="bob_priv").exists())

        # Case-insensitive duplicate username & email
        r_dup_u = self._register(
            {
                "full_name": "Dup User",
                "username": "EXISTING_MEM",
                "email": "unique_email@example.com",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            }
        )
        self.assertEqual(r_dup_u.status_code, status.HTTP_400_BAD_REQUEST)

        r_dup_e = self._register(
            {
                "full_name": "Dup Email",
                "username": "unique_uname",
                "email": "EXISTING@EXAMPLE.COM",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            }
        )
        self.assertEqual(r_dup_e.status_code, status.HTTP_400_BAD_REQUEST)

    def test_pending_and_rejected_login_blocks_and_credential_safety(self):
        self._register(
            {
                "full_name": "Pending User",
                "username": "pending_user",
                "email": "pending@example.com",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            }
        )

        # Wrong password MUST NOT disclose pending registration status
        bad_login = self.client.post(
            "/api/auth/login/",
            {"username": "pending_user", "password": "WrongPassword!999"},
            format="json",
        )
        self.assertEqual(bad_login.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(bad_login.data["message"], "Invalid username or password.")

        # Correct credentials for PENDING account -> 403 with safe status message, NO tokens
        pending_login = self.client.post(
            "/api/auth/login/",
            {"username": "pending_user", "password": "StrongPassword!2026"},
            format="json",
        )
        self.assertEqual(pending_login.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            pending_login.data["message"],
            "Your account is awaiting administrator approval.",
        )
        self.assertNotIn("access_token", pending_login.data["data"])

        # Protected endpoints remain inaccessible
        me_res = self.client.get("/api/auth/me/")
        self.assertEqual(me_res.status_code, status.HTTP_401_UNAUTHORIZED)

        # Existing deactivated user still gets standard 401
        deact_login = self.client.post(
            "/api/auth/login/",
            {"username": "deactivated_mem", "password": "MemberPass123!@#"},
            format="json",
        )
        self.assertEqual(deact_login.status_code, status.HTTP_401_UNAUTHORIZED)

        # Reject and verify REJECTED login message
        reg_req = RegistrationRequest.objects.get(user__username="pending_user")
        admin_client = self._auth_client(self.admin)
        rej = admin_client.post(
            f"/api/admin/registration-requests/{reg_req.id}/reject/",
            {"decision_note": "Not in employee directory"},
            format="json",
        )
        self.assertEqual(rej.status_code, status.HTTP_200_OK)

        rej_login = self.client.post(
            "/api/auth/login/",
            {"username": "pending_user", "password": "StrongPassword!2026"},
            format="json",
        )
        self.assertEqual(rej_login.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            rej_login.data["message"],
            "Your registration was not approved. Please contact your administrator.",
        )

    def test_admin_review_approve_with_team_correction_and_rbac_enforcement(self):
        self._register(
            {
                "full_name": "Clara Dev",
                "username": "clara_dev",
                "email": "clara@example.com",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            }
        )
        reg_req = RegistrationRequest.objects.get(user__username="clara_dev")

        # Anonymous & TEAM_MEMBER blocked from admin registration endpoints
        self.assertEqual(
            self.client.get("/api/admin/registration-requests/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        member_client = self._auth_client(self.existing_member)
        self.assertEqual(
            member_client.get("/api/admin/registration-requests/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            member_client.post(
                f"/api/admin/registration-requests/{reg_req.id}/approve/",
                {},
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Admin cannot bypass registration approval via generic /api/admin/users/
        admin_client = self._auth_client(self.admin)
        bypass_res = admin_client.post(
            "/api/admin/users/",
            {"user_id": reg_req.user_id, "is_active": True},
            format="json",
        )
        self.assertEqual(bypass_res.status_code, status.HTTP_400_BAD_REQUEST)
        reg_req.user.refresh_from_db()
        self.assertFalse(reg_req.user.is_active)

        # Admin list & detail
        list_res = admin_client.get("/api/admin/registration-requests/?status=PENDING&search=clara")
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(list_res.data["data"]["counts"]["pending"], 1)
        self.assertEqual(len(list_res.data["data"]["requests"]), 1)

        detail_res = admin_client.get(f"/api/admin/registration-requests/{reg_req.id}/")
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(detail_res.data["data"]["audit_logs"]), 1)

        # Approve with team correction (Engineering -> Design)
        app_res = admin_client.post(
            f"/api/admin/registration-requests/{reg_req.id}/approve/",
            {"team_id": self.team_design.id, "decision_note": "Moved to Design team"},
            format="json",
        )
        self.assertEqual(app_res.status_code, status.HTTP_200_OK)
        reg_req.refresh_from_db()
        reg_req.user.refresh_from_db()
        self.assertEqual(reg_req.status, RegistrationRequest.Status.APPROVED)
        self.assertEqual(reg_req.requested_team_id, self.team_eng.id)
        self.assertEqual(reg_req.approved_team_id, self.team_design.id)
        self.assertTrue(reg_req.user.is_active)
        self.assertEqual(reg_req.user.team_id, self.team_design.id)
        self.assertEqual(reg_req.user.role, User.Role.TEAM_MEMBER)

        # Repeated approve/reject returns 409 Conflict
        self.assertEqual(
            admin_client.post(
                f"/api/admin/registration-requests/{reg_req.id}/approve/",
                {},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(
            admin_client.post(
                f"/api/admin/registration-requests/{reg_req.id}/reject/",
                {},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # Approval notification & email outbox job created
        self.assertTrue(
            Notification.objects.filter(
                recipient=reg_req.user,
                registration_request=reg_req,
                notification_type=Notification.Type.REGISTRATION_APPROVED,
            ).exists()
        )
        self.assertTrue(
            EmailOutboxJob.objects.filter(
                recipient_user=reg_req.user,
                event_type="REGISTRATION_APPROVED",
            ).exists()
        )

        # Approved user can log in and gets corrected team
        ok_login = self.client.post(
            "/api/auth/login/",
            {"username": "clara_dev", "password": "StrongPassword!2026"},
            format="json",
        )
        self.assertEqual(ok_login.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_login.data["data"]["user"]["team_id"], self.team_design.id)
        self.assertEqual(ok_login.data["data"]["user"]["role"], User.Role.TEAM_MEMBER)

        # Admin Create User still creates active users directly without registration approval
        direct_create = admin_client.post(
            "/api/admin/users/",
            {
                "username": "direct_created",
                "email": "direct@example.com",
                "password": "DirectPassword!2026",
                "role": "TEAM_MEMBER",
                "team_id": self.team_eng.id,
            },
            format="json",
        )
        self.assertEqual(direct_create.status_code, status.HTTP_201_CREATED)
        self.assertTrue(direct_create.data["data"]["user"]["is_active"])

    @override_settings(AUTH_REGISTER_IP_MAX_ATTEMPTS=2, AUTH_REGISTER_IP_WINDOW_SECONDS=60)
    def test_registration_ip_throttling(self):
        for idx in range(2):
            r = self._register(
                {
                    "full_name": f"Throttle {idx}",
                    "username": f"throttle_u_{idx}",
                    "email": f"throttle_{idx}@example.com",
                    "team_id": self.team_eng.id,
                    "password": "StrongPassword!2026",
                    "confirm_password": "StrongPassword!2026",
                },
                REMOTE_ADDR="10.10.10.99",
            )
            self.assertEqual(r.status_code, status.HTTP_201_CREATED)

        blocked = self._register(
            {
                "full_name": "Throttle Blocked",
                "username": "throttle_u_2",
                "email": "throttle_2@example.com",
                "team_id": self.team_eng.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            },
            REMOTE_ADDR="10.10.10.99",
        )
        self.assertEqual(blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Retry-After", blocked.headers)

    def test_transaction_rollback_when_notification_fails(self):
        with patch(
            "accounts.views.notify_registration_submitted",
            side_effect=RuntimeError("Simulated failure"),
        ):
            with self.assertRaises(RuntimeError):
                self._register(
                    {
                        "full_name": "Rollback User",
                        "username": "rollback_user",
                        "email": "rollback@example.com",
                        "team_id": self.team_eng.id,
                        "password": "StrongPassword!2026",
                        "confirm_password": "StrongPassword!2026",
                    }
                )
        self.assertFalse(User.objects.filter(username="rollback_user").exists())
        self.assertFalse(RegistrationRequest.objects.filter(user__username="rollback_user").exists())


class SelfRegistrationConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Concurrent Team")
        self.admin1 = User.objects.create_user(
            username="conc_admin1",
            email="conc_admin1@example.com",
            password="AdminPass123!@#",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.admin2 = User.objects.create_user(
            username="conc_admin2",
            email="conc_admin2@example.com",
            password="AdminPass123!@#",
            role=User.Role.ADMIN,
            is_active=True,
        )

    @override_settings(AUTH_REGISTER_IP_MAX_ATTEMPTS=50)
    def test_concurrent_duplicate_registration_creates_single_user_and_notification(self):
        payload = {
            "full_name": "Concurrent Applicant",
            "username": "conc_applicant",
            "email": "conc_app@example.com",
            "team_id": self.team.id,
            "password": "StrongPassword!2026",
            "confirm_password": "StrongPassword!2026",
        }

        def submit():
            close_old_connections()
            c = APIClient()
            try:
                return c.post("/api/auth/register/", payload, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda _: submit(), range(2)))

        self.assertEqual(sorted(statuses), [201, 400])
        self.assertEqual(User.objects.filter(username__iexact="conc_applicant").count(), 1)
        self.assertEqual(RegistrationRequest.objects.count(), 1)
        # 2 active admins => 2 notifications total (no duplicate batch)
        self.assertEqual(
            Notification.objects.filter(
                notification_type=Notification.Type.REGISTRATION_SUBMITTED
            ).count(),
            2,
        )

    def test_concurrent_approve_and_reject_allows_only_one_decision(self):
        c = APIClient()
        res = c.post(
            "/api/auth/register/",
            {
                "full_name": "Race Applicant",
                "username": "race_applicant",
                "email": "race_app@example.com",
                "team_id": self.team.id,
                "password": "StrongPassword!2026",
                "confirm_password": "StrongPassword!2026",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        reg_id = res.data["data"]["registration"]["id"]

        def decide(admin_user, action):
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=admin_user)
            try:
                return client.post(
                    f"/api/admin/registration-requests/{reg_id}/{action}/",
                    {"decision_note": f"{action} by {admin_user.username}"},
                    format="json",
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(decide, self.admin1, "approve")
            f2 = pool.submit(decide, self.admin2, "reject")
            statuses = sorted([f1.result(), f2.result()])

        self.assertEqual(statuses, [200, 409])
        reg_req = RegistrationRequest.objects.get(pk=reg_id)
        self.assertIn(
            reg_req.status,
            [RegistrationRequest.Status.APPROVED, RegistrationRequest.Status.REJECTED],
        )
        self.assertEqual(
            RegistrationAuditLog.objects.filter(registration_request=reg_req).count(),
            2,  # 1 SUBMITTED + 1 final decision
        )
