# Super admin console (team sign-in, follow-ups, email)

Backend for the Hash super admin dashboard (`vendor-Onboard`).

## Migration

Run `sql/20261203_admin_console.sql` once on the database before deploying. It is idempotent and only
adds tables and indexes: `admin_users`, `admin_sessions`, `admin_audit_log`, `admin_followups`,
`admin_email_settings`, `admin_email_templates`, `admin_email_log`, plus two read indexes on
`vendor_statuses` and `documents`. The app also runs it at start-up as a safety net.

## Sign-in

- `POST /api/admin/auth/bootstrap` creates the first owner. It only works while `admin_users` is empty
  (the dashboard checks the old shared login before calling it).
- `POST /api/admin/auth/login` returns an opaque token; only its SHA-256 is stored. Sessions last
  12 hours. Five wrong passwords lock the account for 15 minutes.
- Every `/api/admin/*` call still needs `X-Admin-Key`. When the dashboard also sends
  `X-Admin-Session`, the role is checked and every change is written to `admin_audit_log`.
  Calls with the key alone keep working, so other services are not affected.

Roles and what they can change: owner (all), admin (all except owner accounts), operations (cafes,
onboarding leads, win-back, documents, follow-ups, partners, products and the games catalog), finance
(payouts, invoices and the invoice profile, cafe subscriptions and plans), viewer (nothing). Payout
settings, email and system email templates, WhatsApp, newsletter, push notifications and kiosk releases
need settings.write (owner, admin). Partner (`/collaborators`), product (`/products`) and game catalog
writes (`POST /games`, `/games/batch`, `/games/add-image`) now also need the super admin key and a
member session; the console proxy sends both.

## Follow-ups and email

- Rejecting a document, requesting a re-upload or requesting information opens a follow-up for the
  cafe; marking the cafe active closes its document follow-ups.
- Templates live in `admin_email_templates` and fall back to the defaults in
  `services/admin_console.py`. Every send, failed or not, is logged in `admin_email_log`.
- Mail goes through the existing Flask-Mail settings (`MAIL_SERVER`, `MAIL_PORT`, `MAIL_USERNAME`,
  `MAIL_PASSWORD`, `MAIL_DEFAULT_SENDER`). Sender name, reply-to, BCC and signature are set in the
  dashboard.
- Automatic reminders are off by default. To use them, turn them on in Settings → Email & reminders
  and call `POST /api/cron/admin/followup-reminders` hourly with header `Authorization: Bearer $CRON_JOB_API_KEY` (or `X-Cron-Key`).

## Faster cafe lists

`GET /api/admin/vendors?lite=1` skips the two dashboard-service calls per cafe and the PIN, password and
notice lookups. It also accepts `stage` (onboarding, onboarded, paused, rejected, documents) and `sort`
(newest, oldest, name, updated). Without `lite` the response is unchanged.

## Unlink cafe devices

Cafe → Devices lists the kiosk PCs and PS TVs linked to a cafe and unlinks the selected ones or all of them, so
the cafe can link them again. `GET /api/admin/vendors/<id>/devices` and `POST .../devices/unlink` (body
`{"console_ids": [..]}` or `{"all": true}`) forward to hfg-dashboard-service, which must be deployed first. No
migration. Needs cafes.write (owner, admin, operations). A device with a running session is skipped.

## Cafe bookings

Cafe → Bookings lists every booking of a cafe (upcoming, playing now, past, discarded) and can change the time or
station of one that has not started, or discard it with no refund, a refund to the original payment, or Hash wallet
credit. `GET /api/admin/vendors/<id>/bookings`, `GET .../bookings/<booking>/options`, `PATCH .../bookings/<booking>`
and `POST .../bookings/discard` forward to hfg-booking (`BOOKING_SERVICE_URL`), which must be deployed first and have
the same `SUPER_ADMIN_API_KEY`. No migration. Changes need cafes.write (owner, admin, operations). A running session
can't be discarded. "Refund to original payment" records a pending refund; it does not send the money.
