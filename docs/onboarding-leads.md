# Onboarding leads

The self-onboarding form (onboard.hashforgamers.com) autosaves partly filled forms as leads so the Hash team can follow up from the super-admin console (vendor-Onboard → Onboarding leads).

Apply `sql/20261129_onboarding_leads.sql` to the shared PostgreSQL database before deploying:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/20261129_onboarding_leads.sql
```

## Endpoints

- `POST /api/onboarding/leads/upsert` — public. Body is JSON (`application/json` or `text/plain`, so `navigator.sendBeacon` works without a CORS preflight), max 32 KB. Upserts by `lead_session_id` (client UUID). Needs one of `contact_name`, `email`, `phone`. Public callers may only send `in_progress` or `submitted`; the status never moves backwards, and a lead that is `submitted`/`converted` keeps its data. First-touch UTM/referrer is kept. Rate limit: 120 requests per IP per 10 minutes (Redis; fails open). The response never echoes lead data.
- `GET /api/admin/onboarding-leads` — super admin. Query: `status`, `step` (max step reached, 0-based), `date_from`/`date_to` (YYYY-MM-DD, on `created_at`), `search` (name/email/phone/cafe/city), `page`, `per_page` (≤100). Returns `leads`, `total` and a funnel `summary` (`by_max_step`, `by_status`) that honours date/search but not status/step.
- `GET /api/admin/onboarding-leads/<id>` — super admin; includes `fields`, `notes`, `user_agent`.
- `PATCH /api/admin/onboarding-leads/<id>` — super admin; `{status?, notes?}`. Setting `contacted` stamps `contacted_at`. Admin edits do not change `updated_at` (last form activity).

Admin endpoints use the existing `require_super_admin` check (`SUPER_ADMIN_API_KEY` as `x-admin-key` or Bearer), which the vendor-Onboard proxy injects server-side.

`/api/onboard` also links the lead server-side when the JSON carries `lead_session_id`: it sets `vendor_id` and `submitted`. Failures are logged and never affect onboarding.

## Data kept

Contact name, email, phone, cafe name and city as columns; other non-sensitive form values in `fields` (JSONB). OTPs, verification tokens, passwords, ID/registration/GST numbers, bank details and document files are never stored — the form sends presence flags (`has_owner_proof_number`, `documents_attached`, …) and the server drops sensitive keys again as a safeguard.

Statuses: `in_progress` → `submitted` (form completed, vendor created) → `converted` (set by the team, e.g. after a paid plan); `contacted` and `not_interested` are set by the team.
