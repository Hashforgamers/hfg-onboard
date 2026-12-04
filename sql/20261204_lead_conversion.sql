-- Onboarding leads conversion pipeline (super admin > Onboarding leads).
-- Additive and idempotent: safe to run more than once. Needs 20261129_onboarding_leads.sql first.
--
-- `status` keeps tracking the self-onboarding form (in_progress / submitted). The sales
-- pipeline lives in `stage`; every call, WhatsApp, email, note, reminder and stage change
-- is a row in onboarding_lead_activities.
--
-- Rollback (drops the pipeline data, keeps the leads themselves):
--   DROP TABLE IF EXISTS onboarding_lead_activities;
--   DROP INDEX IF EXISTS onboarding_leads_stage_idx, onboarding_leads_follow_up_idx,
--     onboarding_leads_owner_idx, onboarding_leads_email_idx, onboarding_leads_phone_idx;
--   ALTER TABLE onboarding_leads DROP COLUMN IF EXISTS stage, DROP COLUMN IF EXISTS lost_reason,
--     DROP COLUMN IF EXISTS owner_email, DROP COLUMN IF EXISTS owner_name,
--     DROP COLUMN IF EXISTS next_follow_up_at, DROP COLUMN IF EXISTS priority,
--     DROP COLUMN IF EXISTS converted_vendor_id, DROP COLUMN IF EXISTS converted_at,
--     DROP COLUMN IF EXISTS stage_changed_at, DROP COLUMN IF EXISTS last_activity_at;

ALTER TABLE onboarding_leads
 ADD COLUMN IF NOT EXISTS stage VARCHAR(20) NOT NULL DEFAULT 'new'
  CHECK (stage IN ('new','contacted','qualified','demo_scheduled','onboarding','converted','lost')),
 ADD COLUMN IF NOT EXISTS lost_reason VARCHAR(200),
 ADD COLUMN IF NOT EXISTS owner_email VARCHAR(254),
 ADD COLUMN IF NOT EXISTS owner_name VARCHAR(120),
 ADD COLUMN IF NOT EXISTS next_follow_up_at TIMESTAMPTZ,
 ADD COLUMN IF NOT EXISTS priority VARCHAR(10) NOT NULL DEFAULT 'normal'
  CHECK (priority IN ('low','normal','high')),
 ADD COLUMN IF NOT EXISTS converted_vendor_id INTEGER REFERENCES vendors(id) ON DELETE SET NULL,
 ADD COLUMN IF NOT EXISTS converted_at TIMESTAMPTZ,
 ADD COLUMN IF NOT EXISTS stage_changed_at TIMESTAMPTZ,
 ADD COLUMN IF NOT EXISTS last_activity_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS onboarding_leads_stage_idx ON onboarding_leads(stage, updated_at DESC);
CREATE INDEX IF NOT EXISTS onboarding_leads_follow_up_idx ON onboarding_leads(next_follow_up_at)
 WHERE next_follow_up_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS onboarding_leads_owner_idx ON onboarding_leads(owner_email);
CREATE INDEX IF NOT EXISTS onboarding_leads_email_idx ON onboarding_leads(email);
CREATE INDEX IF NOT EXISTS onboarding_leads_phone_idx ON onboarding_leads(phone);

CREATE TABLE IF NOT EXISTS onboarding_lead_activities (
 id BIGSERIAL PRIMARY KEY,
 lead_id BIGINT NOT NULL REFERENCES onboarding_leads(id) ON DELETE CASCADE,
 type VARCHAR(20) NOT NULL
  CHECK (type IN ('note','call','whatsapp','email','stage_change','reminder','assignment','system')),
 body TEXT NOT NULL DEFAULT '',
 outcome VARCHAR(40),
 meta JSONB NOT NULL DEFAULT '{}'::jsonb,
 created_by VARCHAR(254),
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS onboarding_lead_activities_lead_idx
 ON onboarding_lead_activities(lead_id, created_at DESC);

-- One-time backfill of the stage from the old status column. Only touches leads still
-- on the default stage, so running it again changes nothing the team has set.
UPDATE onboarding_leads SET
 stage = CASE
  WHEN status IN ('submitted','converted') THEN 'converted'
  WHEN status = 'contacted' THEN 'contacted'
  WHEN status = 'not_interested' THEN 'lost'
  ELSE stage END,
 lost_reason = CASE WHEN status = 'not_interested' THEN COALESCE(lost_reason, 'Not interested') ELSE lost_reason END,
 converted_vendor_id = CASE WHEN status IN ('submitted','converted') THEN COALESCE(converted_vendor_id, vendor_id)
  ELSE converted_vendor_id END,
 converted_at = CASE WHEN status IN ('submitted','converted') THEN COALESCE(converted_at, submitted_at, updated_at)
  ELSE converted_at END,
 stage_changed_at = COALESCE(stage_changed_at, contacted_at, submitted_at, updated_at),
 last_activity_at = COALESCE(last_activity_at, contacted_at)
WHERE stage = 'new' AND status <> 'in_progress';
