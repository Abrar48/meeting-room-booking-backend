# Supervisor Demonstration Checklist

**Live Staging URLs**
- Frontend: `https://meeting-room-booking-9z6j.onrender.com`
- Backend Health: `https://meeting-room-booking-api-54mr.onrender.com/api/health/`

---

## Pre-Demo Preparation (5 Minutes Before)
1. Open `/api/health/` to wake the Render Free backend instance (`200 OK`, `"database": "connected"`).
2. Log in as an `ADMIN` account in one browser profile/window and a `TEAM_MEMBER` account in an incognito/second profile.
3. On `/admin/analytics`, ensure **Office Operating Hours** (`ReportingPolicy`) are saved if demonstrating Room Utilization %.

---

## Part 1 — Team Member Workflows
1. **Calendar & Quick Book (`/app/schedule`)**: Switch Day / Week / Month views (`Asia/Dhaka`), filter by status, and click an available future slot to prefill Quick Book.
2. **Submit Booking (`/app/new-request`)**: Submit a valid future booking -> verify `PENDING` status and overlap protection (`409 Conflict`) if overlapping an `APPROVED` slot.
3. **Request Reschedule & Priority Option (`/app/my-requests`)**:
   - Click `Request Reschedule` on an upcoming confirmed meeting.
   - Enter an occupied slot -> show live conflict warning, bounded alternative slots, and the **`Request priority consideration from Admin`** checkbox.
   - Demonstrate `Modify Reschedule` / `Withdraw Reschedule`.
4. **Live Meeting Lifecycle (`/app/dashboard`)**:
   - Show `CurrentMeetingCard` countdown, `Start Meeting`, `Extend Meeting` (auto-approve if free or `PENDING` if downstream conflict), and `Finish Meeting` (early release).
5. **Notifications & RBAC**:
   - Open `NotificationBell`, verify team-scoped unread count and `Mark all read`.
   - Confirm navigating to `/admin/analytics` as `TEAM_MEMBER` redirects to `/403 Access Forbidden`.

---

## Part 2 — Admin Workflows
1. **Pending Queue & Same-Day Reschedule (`/admin/pending-queue`)**:
   - Approve/Reject a pending booking request.
   - Review a `PENDING` extension request (Impact Preview + cascading reschedule) or `PENDING` reschedule request.
2. **Priority Conflict Resolution (`ConflictResolutionModal`)**:
   - Preview a reschedule overlapping an existing `APPROVED` meeting.
   - Demonstrate **Option A** (select alternative slot), **Option B** (`SHIFT`), **Option C** (`CANCEL`), and **Option D** (`POSTPONE` -> `AWAITING_RESCHEDULE` -> `Assign New Slot`).
3. **Master Room Schedule & All Bookings (`/admin/schedule`, `/admin/bookings`)**:
   - Verify live schedule sync across open tabs without full page reload.
   - Demonstrate `Reschedule Meeting` (direct reschedule) and `Reassign`.
4. **Analytics, Exports & Email Status (`/admin/analytics`)**:
   - Filter by Date Range (`Today`, `This Month`, `Custom`) and Team.
   - Download **CSV**, **XLSX**, and **PDF** reports.
   - Show **Email Reminders & Outbox Status** (`Sent` / `Pending` / `Obsolete` counts and `30m`/`10m` reminder settings).
5. **Audit Logs & User Admin (`/admin/audit-logs`, `/admin/users`)**:
   - Filter audit logs by action/date to show traceable history (`correlation_id`, reschedule/override actions).
   - Show Team & User management and Profile/Change Password.

---

## Known Demo / Staging Notes
- **Cold Start**: First API request after ~15 min idle takes a few seconds on Render Free.
- **Email & Scheduler**: Automatic Render Cron (`*/5 * * * *`) is pending budget approval; on staging, `python manage.py run_scheduled_tasks` runs manually, and Resend delivery uses staging recipient/sender rules until a verified production domain is configured.
