# Cafe win-back

Super admin → Cafes → **Win-back** (vendor-Onboard `#winback`) is a pipeline for cafes that
left the Hash app, so the team can bring them back.

Run `sql/20261205_cafe_winback.sql` on Neon before deploying (additive, idempotent):

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/20261205_cafe_winback.sql
```

Until it has run, `/api/admin/winback*` answers 503 `migration_required`; nothing else changes.

## Who is in the list

Every cafe whose latest status is `suspended` or `inactive`, or `active` but hidden from the app
(plan ended, never took a plan, no opening hours), plus every cafe the team has already worked
(`cafe_winbacks` row). `left_reason` says how it left; `churn_reason` is what the owner told us.

Stages: identified → contacted → interested → reverifying (documents) → offer_sent →
reactivated → paid, or not_interested (reason required). The first call / WhatsApp / email moves an
identified cafe to contacted. A tracked cafe that is live in the app again is moved to
reactivated automatically (at most once a minute, when the console loads the list).

`reactivated` only means the plan is running (a claimed offer collects no money). A reactivated
cafe moves to `paid` ("Paid again") by itself when Razorpay captures a plan payment made after
the team started on it, or after it was last moved back into the pipeline. The team can also
move it by hand. Needs `sql/20261223_paid_stage.sql`; see "First plan paid" in
`onboarding-leads.md`. Every "reactivated" number includes paid cafes.

## Endpoints (all need the super-admin key; writes need `cafes.write`)

- `GET /api/admin/winback` — `stage` (a stage, `open` or `working`), `owner` (`me`, `unassigned`, email),
  `due`, `left`, `churn_reason`, `priority`, `search`, `sort` (`priority`, `recent`, `churned`, `follow_up`, `name`),
  `page`, `per_page`. Returns `cafes` (with `score` 0–100), `stage_counts`, `due_counts`.
- `GET /api/admin/winback/stats` — KPIs (open, untouched, follow-ups due, offers sent/claimed,
  reactivated this month, win-back rate, recovered plan amount, docs never checked), funnel,
  reasons, owners, 12-week trend.
- `GET|PATCH /api/admin/winback/<vendor_id>` — detail with timeline, latest documents (with reviewer),
  and a readiness checklist; PATCH stage, churn reason/note, owner, follow-up, priority, notes.
- `POST /api/admin/winback/bulk` — assign owner / priority to up to 200 cafes.
- `POST /api/admin/winback/<id>/activities` — note, call, whatsapp, email, reminder (same outcomes as leads).
- `GET /api/admin/winback/email-templates`, `POST …/<id>/email/preview`, `POST …/<id>/email`.
- `POST /api/admin/winback/<id>/offer` — `{package_code, plan_name, price, list_price, period_days, valid_days, message}`.
  Emails `winback.comeback_offer` with a one-time link (`vendor_promotion_tokens`, promo code
  `winback:<plan>:<price>:<days>`). Claiming it at `/api/promotions/early-onboard/claim` starts the
  plan today at the offer price for that many days and logs "offer claimed". Going live still needs
  approved documents and an active cafe status.
- `POST /api/admin/winback/<id>/documents` — `mode: reupload` (latest files marked rejected, a
  `cafe_requests` re-upload request per file, one `winback.documents_needed` email) or
  `mode: review` (approved files back to unverified, into the Verification queue).

## Emails

`winback.we_miss_you`, `winback.missed_call`, `winback.personal_note`, `winback.comeback_offer`,
`winback.documents_needed` were added to `services/hash_mail_templates.py` (edit wording in
Settings → System emails). Copy that file to the other backends when they are next synced.

## Document review audit

`documents.reviewed_by` / `reviewed_at` (same migration) are now set on every approve / reject in
super admin. Files approved earlier have no reviewer and show as "no reviewer recorded". The legacy
`POST /api/vendor/document/<id>/verify` and `/api/vendor/documents/verify` routes, which approved
documents and activated a cafe with no credentials at all, now need the super-admin key (no app uses them).
