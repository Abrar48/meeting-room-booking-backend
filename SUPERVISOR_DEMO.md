# Supervisor Demonstration Checklist

**Live Staging URLs**
- Live Application: [https://meeting-room-booking-9z6j.onrender.com](https://meeting-room-booking-9z6j.onrender.com)
- Direct Login Page: [https://meeting-room-booking-9z6j.onrender.com/login](https://meeting-room-booking-9z6j.onrender.com/login)
- Backend API: [https://meeting-room-booking-api-54mr.onrender.com](https://meeting-room-booking-api-54mr.onrender.com)
- Backend Health Check: [https://meeting-room-booking-api-54mr.onrender.com/api/health/](https://meeting-room-booking-api-54mr.onrender.com/api/health/)

---

## Pre-Demo Preparation (5 Minutes Before)
1. Open the Backend Health Check link above to wake the Render Free backend instance (`200 OK`, `"database": "connected"`).
2. Open the Direct Login Page and log in as an `ADMIN` account in one browser profile/window (redirects to `/admin/dashboard`) and a `TEAM_MEMBER` account in an incognito/second profile (redirects to `/app/dashboard`).
3. On `/admin/analytics`, ensure **Office Operating Hours** (`ReportingPolicy`) are saved if demonstrating Room Utilization %.

---

## Part 1 — Team Member Workflows
1. **Calendar & Quick Book (`/app/schedule`)**: Switch Day / Week / Month views (`Asia/Dhaka`), filter by status, and click an available future slot to prefill Quick Book.
2. **Submit Booking (`/app/new-request`)**: Submit a valid future booking -> verify `PENDING` status and overlap protection (`409 Conflict`) if overlapping an `APPROVED` slot.
3. **Request Reschedule & Priority Option (`/app/my-requests`)**:
   - Click `Request Reschedule` on an upcoming confirmed meeting.
   - Enter an occupied slot -> show live conflict warning, bounded alternative slots, and the **`Request priority consideration from Admin`** checkbox.
   - Demonstrate `Modify Reschedule` / `Withdraw Reschedule`.
4. **Live Meeting Lifecycle & Smart Early Start (`/app/dashboard`)**:
   - Show `CurrentMeetingCard` countdown, **Start Early** (enabled with no arbitrary time limit when conflict-free; disabled with private conflict reason if blocked), `Start Meeting`, `Extend Meeting` (auto-approve if free or `PENDING` if downstream conflict), and `Finish Early` (early room release + minutes saved).
   - Confirm lifecycle badges (`CONFIRMED`, `IN PROGRESS`, `FINISHED`, `EARLY FINISHED`, `NOT ATTENDED`) and actual start/finish timestamps update across `/app/schedule` and `/app/my-requests`.
5. **Notifications, Profile & Logout**:
   - Open `NotificationBell`, verify team-scoped unread count and `Mark all read`.
   - Confirm navigating to `/admin/analytics` as `TEAM_MEMBER` redirects to `/403 Access Forbidden`.
   - Click username / **My Profile** in the topbar, show **Change Password**, and demonstrate **Logout** at the bottom-right of the profile page.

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
5. **Audit Logs, User Provisioning & Profile (`/admin/audit-logs`, `/admin/users`, `/admin/profile`)**:
   - Filter audit logs by action/date (`STARTED`, `EARLY_STARTED`, `EARLY_FINISHED`, reschedule/override actions, `correlation_id`).
   - Show **Teams & Users** provisioning (public signup is intentionally disabled; Admin creates teams and employee accounts) and **My Profile** (Change Password + bottom-right **Logout**).

---

## Known Demo / Staging Limitations
- **Cold Start:** First API request after ~15 minutes of inactivity takes a few seconds on Render Free.
- **Automatic Cron Pending Approval:** Automatic Render Cron (`*/5 * * * *`) is pending budget approval; on staging, `python manage.py run_scheduled_tasks` runs manually.
- **Email Delivery:** Production email delivery is pending a verified Resend sender domain (`DEFAULT_FROM_EMAIL`); staging enforces recipient/sender safety restrictions.
- **Latest Verified Automated Suite:** `254/254` backend tests passing (migrations `0008` and `0009` included).
