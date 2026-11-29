-- Leads captured by the cafe self-onboarding form (onboard.hashforgamers.com),
-- including partly filled forms, for follow-up from the super-admin console.
-- Sensitive values (OTP, verification token, ID/registration/tax numbers, bank
-- details, document files) are never stored; the form sends presence flags only.
CREATE TABLE IF NOT EXISTS onboarding_leads (
 id BIGSERIAL PRIMARY KEY,
 lead_session_id UUID NOT NULL UNIQUE,
 contact_name VARCHAR(120),
 email VARCHAR(254),
 phone VARCHAR(20),
 cafe_name VARCHAR(160),
 city VARCHAR(80),
 fields JSONB NOT NULL DEFAULT '{}'::jsonb,
 last_step_index SMALLINT NOT NULL DEFAULT 0,
 last_step_name VARCHAR(60),
 max_step_reached SMALLINT NOT NULL DEFAULT 0,
 total_steps SMALLINT NOT NULL DEFAULT 5,
 status VARCHAR(20) NOT NULL DEFAULT 'in_progress'
  CHECK (status IN ('in_progress','submitted','converted','contacted','not_interested')),
 utm_source VARCHAR(120),
 utm_medium VARCHAR(120),
 utm_campaign VARCHAR(160),
 referrer VARCHAR(500),
 user_agent VARCHAR(400),
 vendor_id INTEGER REFERENCES vendors(id) ON DELETE SET NULL,
 notes TEXT NOT NULL DEFAULT '',
 contacted_at TIMESTAMPTZ,
 submitted_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS onboarding_leads_status_idx ON onboarding_leads(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS onboarding_leads_created_idx ON onboarding_leads(created_at DESC);
CREATE INDEX IF NOT EXISTS onboarding_leads_step_idx ON onboarding_leads(max_step_reached);
