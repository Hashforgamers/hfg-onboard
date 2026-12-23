# Onboarding leads

The self-onboarding form (onboard.hashforgamers.com) autosaves partly filled forms as leads so the Hash team can follow up from the super-admin console (vendor-Onboard → Onboarding leads).

Apply `sql/20261129_onboarding_leads.sql` to the shared PostgreSQL database before deploying:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/20261129_onboarding_leads.sql
```

## Endpoints

- `POST /api/onboarding/leads/upsert` — public. Body is JSON (`application/json` or `text/plain`, so `navigator.sendBeacon` works without a CORS preflight), max 32 KB. Upserts by `lead_session_id` (client UUID). Needs one of `contact_name`, `email`, `phone`. Public callers may only send `in_progress` or `submitted`; the status never moves backwards, and a lead that is `submitted`/`converted` keeps its data. First-touch UTM/referrer is kept. Rate limit: 120 requests per IP per 10 minutes (Redis; fails open). The response never echoes lead data.

Admin endpoints use the existing `require_super_admin` check (`SUPER_ADMIN_API_KEY` as `x-admin-key` or Bearer), which the vendor-Onboard proxy injects server-side.

`/api/onboard` also links the lead server-side when the JSON carries `lead_session_id`: it sets `vendor_id` and `submitted`. Failures are logged and never affect onboarding.

- Super admin endpoints (conversion pipeline): see "Conversion pipeline" below.

## Data kept

Contact name, email, phone, cafe name and city as columns; other non-sensitive form values in `fields` (JSONB). OTPs, verification tokens, passwords, ID/registration/GST numbers, bank details and document files are never stored — the form sends presence flags (`has_owner_proof_number`, `documents_attached`, …) and the server drops sensitive keys again as a safeguard.

Statuses: `in_progress` → `submitted` (form completed, vendor created) → `converted` (set by the team, e.g. after a paid plan); `contacted` and `not_interested` are set by the team.

## Conversion pipeline

Run `sql/20261204_lead_conversion.sql` (after `20261129_onboarding_leads.sql`). It adds
`stage`, `lost_reason`, `owner_email`/`owner_name`, `next_follow_up_at`, `priority`,
`converted_vendor_id`, `converted_at`, `stage_changed_at`, `last_activity_at` and the
`onboarding_lead_activities` timeline table. Until it has run, the admin endpoints answer
503 `migration_required`; the public autosave keeps working.

`status` still describes the form (in_progress / submitted). The sales pipeline is `stage`:
new → contacted → qualified → demo_scheduled → onboarding → converted → paid, or lost (a reason is
required). Code: `services/lead_pipeline.py`.

- `GET /api/admin/onboarding-leads` — query `stage` (one stage or `open`), `owner` (`me`, `unassigned` or an email), `due` (`overdue`, `today`, `due` = overdue + today, `upcoming`, `none`), `priority`, `source` (utm_source or `(direct)`), `step`, `date_from`/`date_to`, `search` (name/email/phone digits/cafe/city), `sort` (`recent`, `created`, `follow_up`, `stage_age`), `page`, `per_page` (≤200). Returns `leads` (with `score` 0–100, `temperature`, `converted_cafe_name`), `total`, `pages`, `stage_counts` (ignores the stage filter) and `due_counts` (ignores the due filter).
- `GET /api/admin/onboarding-leads/stats` — same owner/source/date filters. `kpis` (new_this_week, follow_ups_due, overdue, converted_this_month, conversion_rate, median_days_to_convert, open, unassigned…), `by_stage`, `by_step` (form drop-off: reached and dropped per step), `by_source`, `by_owner`, `trend` (12 weeks of new vs converted).
- `GET /api/admin/onboarding-leads/<id>` — lead with `fields`, `notes` and `activities` (newest first).
- `PATCH /api/admin/onboarding-leads/<id>` — any of `stage` (+ `lost_reason`, + `vendor_id` for converted), `owner_email`/`owner_name` or `assign_to_me: true`, `next_follow_up_at` (ISO; no offset = India time; null clears) + `follow_up_note`, `priority`, `notes`. Each change is logged on the timeline.
- `POST /api/admin/onboarding-leads/<id>/activities` — `{type: note|call|whatsapp|email|reminder, body, outcome, next_follow_up_at}`. Outcomes: call `connected|no_answer|busy|call_back|wrong_number`, whatsapp `sent|replied|no_reply`, email `sent|replied|bounced|failed`. The first call/WhatsApp/email moves a `new` lead to `contacted`.
- `GET /api/admin/onboarding-leads/email-templates` — the `lead.*` system email templates (edit them in Settings → System emails).
- `POST /api/admin/onboarding-leads/<id>/email/preview` and `POST …/<id>/email` — `{template_key, message?, subject?, demo_time?, next_follow_up_at?}`. Sends through `services/hash_mail.py` with Reply-To set to the signed-in team member, and logs `sent` or `failed` on the timeline.
- `GET /api/admin/onboarding-leads/owners` — active team members to assign leads to.

Automatic conversion: when `/api/onboard` creates a cafe from a lead (`link_submitted_lead`),
and, at most once a minute when the console loads leads, for any lead whose email or phone
matches a cafe created after the lead (`sync_conversions`). A lead moved back out of
converted by hand stays where it was put.

### First plan paid

`converted` means the cafe exists on Hash. `paid` means it made its first real plan payment.
Run `sql/20261223_paid_stage.sql` after deploying hfg-onboard and vendor-Onboard (it also adds
the win-back stage `paid`). Until then the board works as before and the column stays empty.

`sync_paid` moves a lead with a cafe to `paid` by itself (at most once a minute, when the
console loads). Only money Razorpay captured counts, see `services/plan_payments.py`: free
plans, ₹1 trial offers and plans a team member set in super admin do not. For a cafe that paid
offline the team moves the lead by hand; `paid_source` is `online` or `manual`. A lead moved
back out of `paid` after a real payment stays where it was put.

Leads with a cafe carry `usage`: `bookings_7d`, `last_used_on` and `team_plan_amount` (price of
a running plan set by the team). Every "converted" number includes paid leads; `kpis` adds
`paid`, `paid_this_month`, `paid_last_month` and `paid_rate` (paid / converted).

Writes need the `cafes.write` permission (Owner, Admin, Operations); every role can read.
Lead email templates (`lead.finish_setup`, `lead.missed_call`, `lead.demo_invite`,
`lead.personal_note`) were added to `services/hash_mail_templates.py`; copy that file to the
other backends when they are next synced (only hfg-onboard sends these). `HASH_ONBOARDING_URL`
(default https://onboard.hashforgamers.com) and optional `HASH_DEMO_URL` set the links.

