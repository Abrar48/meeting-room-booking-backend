# Meeting Room Booking System — Backend API

A Django REST Framework (DRF) backend service for managing meeting room schedules, team booking requests, administrative approvals/cancellations/reassignments, persistent notifications, audit logs, and user/team administration with PostgreSQL, SimpleJWT, and database-backed concurrency & rate-limit protections.

## Live Application & Login Guide

- **Live Application:** [https://meeting-room-booking-9z6j.onrender.com](https://meeting-room-booking-9z6j.onrender.com)
- **Direct Login Page:** [https://meeting-room-booking-9z6j.onrender.com/login](https://meeting-room-booking-9z6j.onrender.com/login)
- **Backend API:** [https://meeting-room-booking-api-54mr.onrender.com](https://meeting-room-booking-api-54mr.onrender.com)
- **Backend Health Check:** [https://meeting-room-booking-api-54mr.onrender.com/api/health/](https://meeting-room-booking-api-54mr.onrender.com/api/health/)

### Login Instructions

- **Administrator:**
  1. Open the live login page.
  2. Enter the administrator username and password provided securely.
  3. Click **Login** — you are automatically redirected to the **Admin Dashboard** (`/admin/dashboard`) to manage teams, users, bookings, schedules, analytics, and audit logs.
- **Team Member:**
  1. Open the same live login page.
  2. Enter the assigned username and password.
  3. Click **Login** — you are automatically redirected to the **Team Member Dashboard** (`/app/dashboard`) to access room schedules, booking requests, team requests, meeting controls, and notifications.

### Employee Account Creation & Profile Logout

- **Internal Provisioning Only:** This is an internal office application and public self-registration is intentionally disabled. An authorized `ADMIN` creates teams and employee accounts under **Teams & Users** (`/admin/users`), assigns the appropriate role (`ADMIN` or `TEAM_MEMBER`) and team, and securely shares login credentials.
- **Profile & Logout:** Click your username or **My Profile** in the topbar to view/edit personal information or change your password (`Change Password`). Click **Logout** at the bottom-right corner of the **My Profile** page to end your session and return to `/login`.

## Technology Stack

- **Framework:** Python 3.13+ (Render Linux: `PYTHON_VERSION=3.13.5`; local dev verified on Python 3.15), Django 6.1, Django REST Framework
- **Authentication:** SimpleJWT (`VersionedJWTAuthentication` with `token_version` invalidation) + `TokenVerificationMiddleware`
- **Database:** PostgreSQL (local PostgreSQL via `DB_*` or Neon PostgreSQL via `DATABASE_URL`)
- **Production & Exports:** Gunicorn, WhiteNoise, `dj-database-url`, `django-cors-headers`, `openpyxl`, `reportlab`
- **Linting:** Ruff (`ruff check .`)

## Local Setup & Environment Variables

1. Create and activate a Python virtual environment, then install dependencies:

   ```bash
   python -m venv venv
   # Windows PowerShell:
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env` and configure values (never commit `.env`):

   | Variable | Description | Local Default |
   | :--- | :--- | :--- |
   | `SECRET_KEY` | Django secret key (use >=50 random chars in prod) | Required |
   | `DEBUG` | Debug mode (`True` for local dev, `False` in prod) | `False` |
   | `ALLOWED_HOSTS` | Comma-separated hostnames | `127.0.0.1,localhost` |
   | `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | PostgreSQL connection | `127.0.0.1:5432` |
   | `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE` | HTTPS & secure cookie flags | `False` |
   | `SECURE_HSTS_SECONDS`, `SECURE_HSTS_INCLUDE_SUBDOMAINS`, `SECURE_HSTS_PRELOAD` | HSTS headers | `0` / `False` |
   | `CSRF_TRUSTED_ORIGINS`, `TRUST_PROXY_SSL_HEADER` | Reverse-proxy HTTPS/CSRF settings | Empty / `False` |
   | `AUTH_TRUST_X_FORWARDED_FOR` | Only enable if proxy strips/sets `X-Forwarded-For` | `False` |
   | `AUTH_LOGIN_ACCOUNT_MAX_ATTEMPTS` / `_WINDOW_SECONDS` | Login account limit | `5` / `900` |
   | `AUTH_LOGIN_IP_MAX_ATTEMPTS` / `_WINDOW_SECONDS` | Login IP limit | `25` / `900` |
   | `AUTH_PASSWORD_CHANGE_MAX_ATTEMPTS` / `_WINDOW_SECONDS` | Password-change limit | `5` / `900` |
   | `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS` | Mailer config (`console` if `DEBUG=True`, `smtp` if `DEBUG=False`) | Env-driven |

3. Apply migrations and optionally seed initial development accounts (`get_or_create`, non-destructive):

   ```bash
   python manage.py migrate
   python manage.py seed_db
   python manage.py runserver 127.0.0.1:8000
   ```

## Security, RBAC & Business Rules

- **Admin-Controlled Provisioning:** Public signup/registration and refresh-token redemption endpoints are **not** supported. Accounts are created and managed by `ADMIN` users (`TEAM_MEMBER` accounts must belong to a `Team`).
- **JWT & `token_version`:** `VersionedJWTAuthentication` rejects expired, malformed, tampered, inactive-account, and pre-password-change/pre-admin-reset tokens (`401`) and reads current `role`/`team_id` from the database on each request.
- **Atomic Rate Limiting:** `AuthRateLimit` (`auth_rate_limits` table) uses `transaction.atomic()` + `select_for_update()` to enforce `5` failed login attempts per normalized identifier (`900s`), `25` per `REMOTE_ADDR` (`900s`), and `5` incorrect current-password attempts (`900s`), returning HTTP `429` with `Retry-After` and `data.retry_after`. Periodic cleanup of expired rows: `python manage.py cleanup_rate_limits`.
- **Booking Lifecycle & Concurrency:** Requests start `PENDING`, validate future/non-empty time ranges and `APPROVED` overlaps (`startA < endB AND endA > startB`, back-to-back allowed), and use `acquire_booking_schedule_lock()` + `select_for_update()` on approve, cancel, atomic reassign, meeting start/finish/early-release, and extension approval/cascading reschedule (`409 Conflict` on overlap or stale `preview_hash`).
- **Smart Meeting Lifecycle & Extension Policies (`core/settings.py`):**
  - `MEETING_EXTENSION_PRESETS = [5, 10, 15, 20, 30]`
  - `MEETING_MAX_CUMULATIVE_EXTENSION_MINUTES = 30`
  - `MEETING_MAX_RESCHEDULE_DELAY_MINUTES = 30`
  - `MEETING_ENDING_SOON_MINUTES = 10`
  - `MEETING_RESCHEDULE_SAME_LOCAL_DAY = True` (`Asia/Dhaka`)
- **Next-Day Pending Booking Expiration & Same-Day Rescheduling:**
  - Ordinary `PENDING` bookings remain `PENDING` throughout their entire scheduled `Asia/Dhaka` calendar day (`start_time` local date, including cross-midnight bookings anchored to `start_time` local date) and transition to `EXPIRED` at `00:00` the next `Asia/Dhaka` day (preserving records, recording `expired_at`, system `BookingAuditLog(actor=None, action="EXPIRED")`, and `BOOKING_EXPIRED` notification).
  - Run `python manage.py expire_pending_bookings` every minute via cron (`* * * * * cd /path/to/backend && /path/to/venv/bin/python manage.py expire_pending_bookings >> /var/log/expire_bookings.log 2>&1`) or a `systemd` timer (`OnCalendar=*-*-* *:*:00`). API reads and Admin mutations also reconcile overdue `PENDING` bookings automatically so expired requests are never actionable even if the scheduler is delayed.
  - Same-day `PENDING` bookings whose requested `start_time` has passed cannot be approved directly (`409 Conflict`); Admins must use `POST /api/admin/bookings/<id>/reschedule-approve/` to assign a future slot on the same `Asia/Dhaka` day while preserving `original_start_time`/`original_end_time`.
- **Notifications & Audit Logs:** All booking transitions, lifecycle events (`STARTED`, `EARLY_STARTED`, `FINISHED`, `EARLY_FINISHED`), extension decisions (`latest_extension` included on team/admin booking payloads), automatic expirations (`EXPIRED`), and reschedules (`RESCHEDULED`, `PENDING_RESCHEDULED`) create persistent `Notification` and `BookingAuditLog` records inside `@transaction.atomic`.
- **Meeting Lifecycle Statuses, Actual Time Tracking & Smart Early Start:**
  - Approved bookings expose authoritative lifecycle statuses: `CONFIRMED`, `IN PROGRESS`, `FINISHED`, `EARLY FINISHED`, and `NOT ATTENDED` (evaluated on server time without requiring Cron), alongside `actual_start_time`, `actual_finish_time`, `scheduled_start_before_early_start`, `scheduled_end_before_early_finish`, `started_early_minutes`, `actual_duration_minutes`, and `time_saved_minutes` (with migrations `0008` and `0009` applied).
  - **Smart Early Start:** Authorized team members and admins can start an approved upcoming meeting early via `Start Early` with **no arbitrary maximum early-start time limit**, provided the entire proposed occupancy interval `[actual_start_time, end_time)` is conflict-free under PostgreSQL schedule locking. Starting early reserves the occupied interval immediately while preserving `original_start_time`, `original_end_time`, and reservation-based analytics, and suppresses upcoming-meeting reminders for already-started meetings.
  - **Current Meeting Priority:** `/api/bookings/current-meeting/` prioritizes genuinely active `IN_PROGRESS` meetings over older elapsed meetings and exposes `can_start`, `is_early_start`, `start_blocked_reason`, and `upcoming_meetings`.

## Implemented API Endpoints

All responses use `{"status": "success" | "error", "data": {...}, "message": "..."}`.

| Method | Endpoint | Access | Notes |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/health/` | Public | Health check |
| `POST` | `/api/auth/login/` | Public (Rate-limited) | Returns `access_token`, `refresh_token`, `user` |
| `GET` / `PATCH` | `/api/auth/me/` | Authenticated | View own profile; update `first_name`, `last_name`, `email` |
| `POST` | `/api/auth/change-password/` | Authenticated (Rate-limited) | Validates `current_password`, `new_password`, `confirm_password`; increments `token_version` |
| `GET` | `/api/bookings/schedule/` | Public / Role-aware | Confirmed (`APPROVED`) bookings (`start_date`, `end_date`); optional `tz=Asia/Dhaka` and `include_own_team=true` (returns authenticated member's own non-confirmed requests only) |
| `POST` | `/api/bookings/` | Authenticated (with team) | Submit `PENDING` booking (`purpose`, `start_time`, `end_time`, `notes`) |
| `GET` | `/api/bookings/my-requests/` | Authenticated (with team) | Team-scoped requests |
| `PATCH` | `/api/bookings/<id>/cancel/` | Requester | Cancel own `PENDING` request |
| `GET` | `/api/bookings/current-meeting/` | Authenticated | `server_time`, `active_meeting`, `upcoming_meeting`, `policies` |
| `POST` | `/api/bookings/<id>/start/` | Team Member / `ADMIN` | Start `APPROVED` meeting; records `actual_start_time` |
| `POST` | `/api/bookings/<id>/finish/` | Team Member / `ADMIN` | Finish meeting; releases unused future slot if early |
| `GET` / `POST` | `/api/bookings/<id>/extensions/` | Team Member / `ADMIN` | List extensions or request extension (auto-approves if conflict-free) |
| `PATCH` | `/api/bookings/<id>/extensions/<ext_id>/` | Team Member / `ADMIN` | Modify `PENDING` extension request |
| `POST` | `/api/bookings/<id>/extensions/<ext_id>/withdraw/` | Team Member / `ADMIN` | Withdraw `PENDING` extension request |
| `GET` | `/api/notifications/` | Authenticated | Bounded list (`limit`, `offset`) + total `unread_count` |
| `PATCH` | `/api/notifications/<id>/read/` | Authenticated (Owner) | Idempotent mark-one-read (`404` if not owner) |
| `PATCH` | `/api/notifications/read-all/` | Authenticated | Mark all owned notifications read |
| `GET` | `/api/admin/bookings/` | `ADMIN` | Filter by `status`, `team_id`, `start_date`/`end_date` (UTC) |
| `PATCH` | `/api/admin/bookings/<id>/approve/` | `ADMIN` | Optional `decision_note`; `409` on overlap |
| `PATCH` | `/api/admin/bookings/<id>/reject/` | `ADMIN` | Optional `decision_note` |
| `PATCH` | `/api/admin/bookings/<id>/admin-cancel/` | `ADMIN` | Required `reason`; cancels `APPROVED` booking |
| `POST` | `/api/admin/bookings/<id>/reassign/` | `ADMIN` | Atomic cancel + approve (`target_booking_id`, `reason`, optional `decision_note`) |
| `POST` | `/api/admin/bookings/<id>/reschedule-approve/` | `ADMIN` | Reschedule same-day `PENDING` booking to a future slot on the same `Asia/Dhaka` day & approve (`new_start_time`, `new_end_time`, `reason`; `409` on overlap/expired) |
| `GET` / `POST` | `/api/admin/teams/` | `ADMIN` | List teams with `member_count` or create team (`name`, `description`) |
| `GET` / `POST` | `/api/admin/users/` | `ADMIN` | List users or create/update (`user_id` for partial update) |
| `GET` | `/api/admin/audit-logs/` | `ADMIN` | Read-only; filters `action`, `booking_id`, `actor_id`, `start_date`/`end_date` (`Asia/Dhaka`), `search`, `limit`, `offset` |
| `GET` | `/api/admin/extension-requests/` | `ADMIN` | List meeting extension requests (optional `status` filter) |
| `GET` | `/api/admin/extension-requests/<ext_id>/preview/` | `ADMIN` | Calculate cascading reschedule impact preview & `preview_hash` |
| `POST` | `/api/admin/extension-requests/<ext_id>/approve/` | `ADMIN` | Approve & cascade-reschedule downstream bookings (`409` on stale `preview_hash`) |
| `POST` | `/api/admin/extension-requests/<ext_id>/reject/` | `ADMIN` | Reject extension request (`decision_note` required) |
| `POST` | `/api/bookings/<id>/reschedule-availability/` | Team Member / `ADMIN` | Live availability check, conflict metadata, & bounded alternative slot suggestions |
| `GET` / `POST` | `/api/bookings/<id>/reschedule-requests/` | Team Member / `ADMIN` | List reschedule requests or create a `PENDING` reschedule request (one active `PENDING` per booking) |
| `PATCH` | `/api/bookings/<id>/reschedule-requests/<req_id>/` | Requester / Team | Modify `PENDING` reschedule request |
| `POST` | `/api/bookings/<id>/reschedule-requests/<req_id>/withdraw/` | Requester / Team | Withdraw `PENDING` reschedule request |
| `GET` | `/api/admin/reschedule-requests/` | `ADMIN` | List reschedule requests (optional `status` filter) |
| `POST` | `/api/admin/reschedule-requests/<req_id>/preview/` | `ADMIN` | Conflict preview, alternative slots, & deterministic `preview_hash` |
| `POST` | `/api/admin/reschedule-requests/<req_id>/approve/` | `ADMIN` | Atomic approval with Option B (`SHIFT`), Option C (`CANCEL`), or Option D (`POSTPONE` -> `AWAITING_RESCHEDULE`); `409` on stale `preview_hash` |
| `POST` | `/api/admin/reschedule-requests/<req_id>/reject/` | `ADMIN` | Reject reschedule request (`decision_note` required) |
| `POST` | `/api/admin/bookings/<id>/direct-reschedule/preview/` | `ADMIN` | Conflict preview & `preview_hash` for direct admin rescheduling |
| `POST` | `/api/admin/bookings/<id>/direct-reschedule/` | `ADMIN` | Atomic direct reschedule with multi-conflict resolution (`409` on stale `preview_hash`) |
| `POST` | `/api/admin/bookings/<id>/assign-slot/` | `ADMIN` | Assign a new slot to an `AWAITING_RESCHEDULE` booking (restores `APPROVED`) |
| `POST` | `/api/admin/bookings/<id>/cancel-awaiting/` | `ADMIN` | Permanently cancel an `AWAITING_RESCHEDULE` booking |
| `GET` | `/api/admin/analytics/` | `ADMIN` | Analytics summary, status/team/daily/peak-hour breakdowns, & utilization (`preset`, `start_date`, `end_date`, `team_id`) |
| `GET` / `PUT` / `PATCH` | `/api/admin/analytics/policy/` | `ADMIN` | Configure office operating hours, working days (`0=Mon..6=Sun`), & holidays for room utilization |
| `GET` | `/api/admin/analytics/export/` | `ADMIN` | Download filtered analytics report (`export_format=csv\|xlsx\|pdf`) with formula-injection protection |
| `GET` / `PUT` / `PATCH` | `/api/admin/email-settings/` | `ADMIN` | Configure meeting reminder lead times (`1440`, `60`, `30`, `10` min) & catch-up window |
| `GET` | `/api/admin/email-status/` | `ADMIN` | View `EmailOutboxJob` counts by status & recent sanitized failures |
| `GET` / `PATCH` | `/api/auth/email-preferences/` | Authenticated | Toggle personal `email_reminders_enabled` preference |

### Representative API Examples

- **Login (`POST /api/auth/login/`)**:
  ```json
  // Request
  { "username": "<username>", "password": "<password>" }
  // Response (200 OK)
  { "status": "success", "data": { "access_token": "<jwt>", "refresh_token": "<jwt>", "user": { "id": 1, "role": "TEAM_MEMBER", "team_id": 2 } }, "message": "Login successful." }
  ```
- **Create Booking (`POST /api/bookings/`)**:
  ```json
  // Request
  { "purpose": "Sprint Planning", "start_time": "2026-12-10T04:00:00Z", "end_time": "2026-12-10T05:00:00Z", "notes": "Quarterly review" }
  // Response (201 Created, or 409 Conflict on overlap with an APPROVED booking)
  { "status": "success", "data": { "booking": { "id": 42, "status": "PENDING" } }, "message": "Booking request submitted successfully and is pending approval." }
  ```
- **Approve Reschedule w/ Conflict Resolution (`POST /api/admin/reschedule-requests/<req_id>/approve/`)**:
  ```json
  // Request
  { "reason": "Executive review priority", "preview_hash": "<hash-from-preview>", "resolutions": [{ "booking_id": 15, "action": "SHIFT", "new_start_time": "2026-12-10T07:00:00Z", "new_end_time": "2026-12-10T08:00:00Z", "reason": "Shifted" }] }
  ```
| `GET` | `/api/admin/analytics/` | `ADMIN` | Analytics summary, status/team/daily/peak-hour breakdowns, & utilization (`preset`, `start_date`, `end_date`, `team_id`) |
| `GET` / `PUT` / `PATCH` | `/api/admin/analytics/policy/` | `ADMIN` | Configure office operating hours, working days (`0=Mon..6=Sun`), & holidays for room utilization |
| `GET` | `/api/admin/analytics/export/` | `ADMIN` | Download filtered analytics report (`export_format=csv\|xlsx\|pdf`) with formula-injection protection |
| `GET` / `PUT` / `PATCH` | `/api/admin/email-settings/` | `ADMIN` | Configure meeting reminder lead times (`1440`, `60`, `30`, `10` min) & catch-up window |
| `GET` | `/api/admin/email-status/` | `ADMIN` | View `EmailOutboxJob` counts by status & recent sanitized failures |
| `GET` / `PATCH` | `/api/auth/email-preferences/` | Authenticated | Toggle personal `email_reminders_enabled` preference |

## Analytics & Reports

- **Date Boundaries**: All presets (`today`, `this_week`, `this_month`, `last_month`, `custom` up to 366 days) use `Asia/Dhaka` calendar boundaries.
- **Metrics**: Distinguishes `scheduled_reserved_hours` (`APPROVED` overlapping window) from `recorded_actual_hours` (`actual_start_time` to `actual_finish_time` only when recorded), and `unique_rescheduled_bookings` from `reschedule_events` (audit log events).
- **Room Utilization**: Disabled (`configured: false`) until an Admin configures `ReportingPolicy`. Intervals are clipped to configured office hours and working days (excluding holidays) and merged to prevent overlap double counting.

## Automated Email Notifications & Reminders

- **PostgreSQL Outbox (`EmailOutboxJob`)**: Queues decision, reschedule, conflict, extension, and reminder emails inside business transactions (`event_key` idempotency, bounded retries, `OBSOLETE` invalidation on reschedule/cancel/finish, and `SELECT ... FOR UPDATE SKIP LOCKED` worker claiming).
- **Providers & Staging Safeguards**:
  - `EMAIL_PROVIDER=django` (default: uses `EMAIL_BACKEND` console/locmem/SMTP) or `EMAIL_PROVIDER=resend` (HTTPS `https://api.resend.com/emails` with `RESEND_API_KEY`, `Idempotency-Key`, and `EMAIL_TIMEOUT_SECONDS=10`).
  - Safety guards: `EMAIL_ALLOWED_RECIPIENTS` (exact allowlist), `EMAIL_TEST_RECIPIENT_OVERRIDE` (staging redirect), `EMAIL_MIN_CREATED_AT` (ISO cutover so historical queued jobs are skipped as `OBSOLETE`), plus automatic blocking of reserved fake domains (`example.com`, `.invalid`, `.local`) on `resend`.
- **Render Cron Entry Point** (recommended `*/5 * * * *`, build without `migrate`, run `bash cron.sh` or `python manage.py run_scheduled_tasks` under PostgreSQL advisory lock):
  ```bash
  python manage.py run_scheduled_tasks
  # Runs in isolation: expire_pending_bookings -> cleanup_rate_limits -> process_meeting_reminders -> process_email_outbox
  ```

## Smart Rescheduling & Priority Conflict Management

- **Statuses & Constraints**: Adds `Booking.Status.AWAITING_RESCHEDULE` and `MeetingRescheduleRequest` with a database partial unique constraint (`unique_pending_reschedule_per_booking`) enforcing at most one `PENDING` reschedule request per booking. Original confirmed schedules remain reserved while a reschedule request is pending.
- **Protected Meeting Guards**: Active (started), finished, past, cancelled, rejected, or expired meetings cannot be rescheduled or displaced as priority targets.
- **Priority Conflict Resolution & Concurrency**: Supports multi-booking conflict resolution via `SHIFT`, `CANCEL`, or `POSTPONE` (`AWAITING_RESCHEDULE`), deterministic `preview_hash` validation (`409 Conflict` with `refreshed_preview` if schedule state changes), and atomic single-transaction execution under `acquire_booking_schedule_lock()`, including unified `BookingAuditLog` (`correlation_id`) and `Notification` emission.

## Testing & Code Quality

```bash
ruff check .
python manage.py makemigrations --check --dry-run
python manage.py test
```

## Verification Status

- **Automated Backend Suite**: `254/254` tests passing (`python manage.py test`), `ruff check .` clean, `manage.py check` (`0` issues), `makemigrations --check --dry-run` clean (including migrations `0008` and `0009`).
- **Live Staging Verification**: Render + Neon connectivity, auth/RBAC, booking/rescheduling/priority conflict resolution, lifecycle & notifications, analytics & CSV/XLSX/PDF exports, Resend email delivery, `EMAIL_MIN_CREATED_AT` cutover, 30-min reminders, and manual `run_scheduled_tasks` verified on `https://meeting-room-booking-api-54mr.onrender.com`.
- **Staging Limitations & Pending Production Requirements**:
  - **Render Free Cold-Start Delay:** Render Free backend instances sleep after ~15 minutes of inactivity; the first request after idle wakes the service with a brief delay.
  - **Automatic Cron Scheduling Pending Approval:** Automatic Render Cron (`*/5 * * * *`) is pending budget approval; on staging, `python manage.py run_scheduled_tasks` can be executed manually.
  - **Email Delivery & Sender Domain:** Production email delivery requires a verified Resend sender domain (`DEFAULT_FROM_EMAIL`) and removal of staging-only recipient restrictions (`EMAIL_ALLOWED_RECIPIENTS` / `EMAIL_TEST_RECIPIENT_OVERRIDE`), plus Neon backup/PITR retention verification.

## Render + Neon Deployment & Handover Notes

- **Build & Start Commands**:
  - Build: `bash build.sh` (verifies `DATABASE_URL`, installs `requirements.txt`, runs `collectstatic --no-input` and `migrate --no-input`)
  - Start: `gunicorn core.wsgi:application --bind 0.0.0.0:$PORT --workers 2 --threads 2 --timeout 60`
  - Health Check: `/api/health/`
- **Required Staging/Prod Env Vars**: `PYTHON_VERSION=3.13.5`, `DEBUG=False`, `SECRET_KEY`, `DATABASE_URL` (Neon SSL URL), `ALLOWED_HOSTS`, `RENDER_EXTERNAL_HOSTNAME`, `CORS_ALLOWED_ORIGINS=https://meeting-room-booking-9z6j.onrender.com`, `CSRF_TRUSTED_ORIGINS`, `SECURE_SSL_REDIRECT=True`, `SESSION_COOKIE_SECURE=True`, `CSRF_COOKIE_SECURE=True`, `SECURE_HSTS_SECONDS=31536000`, `TRUST_PROXY_SSL_HEADER=True`, `APP_BASE_URL`, `EMAIL_PROVIDER=resend` (or `django`), `RESEND_API_KEY`, `DEFAULT_FROM_EMAIL`.
- **Render Cron Job (Optional Paid Add-on)**: Schedule `*/5 * * * *`, build `pip install -r requirements.txt`, run `bash cron.sh` (no `migrate` per run).
- **Known Limitations & Troubleshooting**:
  - Render Free instances sleep after ~15 min inactivity (first request wakes with a brief cold-start delay).
  - Never commit `.env`; keep local `DATABASE_URL` unset when running `manage.py test` against local PostgreSQL.
  - Creating a staging Admin on Neon requires setting `role=User.Role.ADMIN` explicitly (default `createsuperuser` sets `TEAM_MEMBER`).
  - See [SUPERVISOR_DEMO.md](SUPERVISOR_DEMO.md) for the live demonstration checklist.
