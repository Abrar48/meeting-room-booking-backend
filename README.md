# Meeting Room Booking System — Backend API

A Django REST Framework (DRF) backend service for managing meeting room schedules, team booking requests, administrative approvals/cancellations/reassignments, persistent notifications, audit logs, and user/team administration with PostgreSQL, SimpleJWT, and database-backed concurrency & rate-limit protections.

## Technology Stack

- **Framework:** Python 3.15, Django 6.1, Django REST Framework
- **Authentication:** SimpleJWT (`VersionedJWTAuthentication` with `token_version` invalidation) + `TokenVerificationMiddleware`
- **Database:** PostgreSQL (configured via environment variables)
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
- **Booking Lifecycle & Concurrency:** Requests start `PENDING`, validate future/non-empty time ranges and `APPROVED` overlaps (`startA < endB AND endA > startB`, back-to-back allowed), and use `acquire_booking_schedule_lock()` + `select_for_update()` on approve, cancel, and atomic reassign (`409 Conflict` on overlap).
- **Notifications & Audit Logs:** All booking transitions create persistent `Notification` records and `BookingAuditLog` entries inside the same `@transaction.atomic` block.

## Implemented API Endpoints

All responses use `{"status": "success" | "error", "data": {...}, "message": "..."}`.

| Method | Endpoint | Access | Notes |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/health/` | Public | Health check |
| `POST` | `/api/auth/login/` | Public (Rate-limited) | Returns `access_token`, `refresh_token`, `user` |
| `GET` / `PATCH` | `/api/auth/me/` | Authenticated | View own profile; update `first_name`, `last_name`, `email` |
| `POST` | `/api/auth/change-password/` | Authenticated (Rate-limited) | Validates `current_password`, `new_password`, `confirm_password`; increments `token_version` |
| `GET` | `/api/bookings/schedule/` | Public / Role-aware | Confirmed (`APPROVED`) bookings (`start_date`, `end_date`) |
| `POST` | `/api/bookings/` | Authenticated (with team) | Submit `PENDING` booking (`purpose`, `start_time`, `end_time`, `notes`) |
| `GET` | `/api/bookings/my-requests/` | Authenticated (with team) | Team-scoped requests |
| `PATCH` | `/api/bookings/<id>/cancel/` | Requester | Cancel own `PENDING` request |
| `GET` | `/api/notifications/` | Authenticated | Bounded list (`limit`, `offset`) + total `unread_count` |
| `PATCH` | `/api/notifications/<id>/read/` | Authenticated (Owner) | Idempotent mark-one-read (`404` if not owner) |
| `PATCH` | `/api/notifications/read-all/` | Authenticated | Mark all owned notifications read |
| `GET` | `/api/admin/bookings/` | `ADMIN` | Filter by `status`, `team_id`, `start_date`/`end_date` (UTC) |
| `PATCH` | `/api/admin/bookings/<id>/approve/` | `ADMIN` | Optional `decision_note`; `409` on overlap |
| `PATCH` | `/api/admin/bookings/<id>/reject/` | `ADMIN` | Optional `decision_note` |
| `PATCH` | `/api/admin/bookings/<id>/admin-cancel/` | `ADMIN` | Required `reason`; cancels `APPROVED` booking |
| `POST` | `/api/admin/bookings/<id>/reassign/` | `ADMIN` | Atomic cancel + approve (`target_booking_id`, `reason`, optional `decision_note`) |
| `GET` / `POST` | `/api/admin/teams/` | `ADMIN` | List teams with `member_count` or create team (`name`, `description`) |
| `GET` / `POST` | `/api/admin/users/` | `ADMIN` | List users or create/update (`user_id` for partial update) |
| `GET` | `/api/admin/audit-logs/` | `ADMIN` | Read-only; filters `action`, `booking_id`, `actor_id`, `start_date`/`end_date` (`Asia/Dhaka`), `search`, `limit`, `offset` |

## Testing & Code Quality

```bash
ruff check .
python manage.py makemigrations --check --dry-run
python manage.py test
```

## Production Deployment Notes

- **Recommended Architecture (Same-Origin Reverse Proxy):** Serve the built frontend static files (`dist/`) and proxy `/api/` to Gunicorn (`gunicorn core.wsgi:application`) behind Nginx/Caddy on the same HTTPS origin (no cross-origin CORS needed).
- **Separate-Origin Deployment:** Requires adding `django-cors-headers` with explicit allowed origins (never wildcard `*`).
- **Pre-launch Steps:** Set `DEBUG=False`, a >=50-char random `SECRET_KEY`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, HTTPS/HSTS env flags, `EMAIL_BACKEND`/`EMAIL_HOST`, run `python manage.py migrate`, `python manage.py collectstatic --noinput`, and `python manage.py check --deploy`. Schedule `pg_dump` backups and `python manage.py cleanup_rate_limits`.
