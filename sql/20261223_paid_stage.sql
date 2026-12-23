-- "First plan paid" stage on Onboarding leads and "Paid again" stage on Win-back.
-- Additive and idempotent: safe to run more than once. Needs 20261204_lead_conversion.sql
-- and 20261205_cafe_winback.sql first. Run it after hfg-onboard and vendor-Onboard are
-- deployed: until it runs both boards keep working and the new column stays empty.
--
-- paid_source: 'online' = a real Razorpay payment was found, 'manual' = marked by the team
-- (for example the cafe paid by cash or bank transfer).
--
-- Rollback:
--   UPDATE onboarding_leads SET stage = 'converted' WHERE stage = 'paid';
--   UPDATE cafe_winbacks SET stage = 'reactivated' WHERE stage = 'paid';
--   ALTER TABLE onboarding_leads DROP CONSTRAINT onboarding_leads_stage_check,
--     ADD CONSTRAINT onboarding_leads_stage_check CHECK (stage IN
--       ('new','contacted','qualified','demo_scheduled','onboarding','converted','lost')),
--     DROP COLUMN paid_at, DROP COLUMN paid_amount, DROP COLUMN paid_source;
--   ALTER TABLE cafe_winbacks DROP CONSTRAINT cafe_winbacks_stage_check,
--     ADD CONSTRAINT cafe_winbacks_stage_check CHECK (stage IN
--       ('identified','contacted','interested','reverifying','offer_sent','reactivated','not_interested')),
--     DROP COLUMN paid_at, DROP COLUMN paid_amount, DROP COLUMN paid_source;

BEGIN;

ALTER TABLE onboarding_leads
 ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ,
 ADD COLUMN IF NOT EXISTS paid_amount NUMERIC(12,2),
 ADD COLUMN IF NOT EXISTS paid_source VARCHAR(10) CHECK (paid_source IN ('online','manual')),
 DROP CONSTRAINT IF EXISTS onboarding_leads_stage_check;
ALTER TABLE onboarding_leads ADD CONSTRAINT onboarding_leads_stage_check
 CHECK (stage IN ('new','contacted','qualified','demo_scheduled','onboarding','converted','paid','lost'));

ALTER TABLE cafe_winbacks
 ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ,
 ADD COLUMN IF NOT EXISTS paid_amount NUMERIC(12,2),
 ADD COLUMN IF NOT EXISTS paid_source VARCHAR(10) CHECK (paid_source IN ('online','manual')),
 DROP CONSTRAINT IF EXISTS cafe_winbacks_stage_check;
ALTER TABLE cafe_winbacks ADD CONSTRAINT cafe_winbacks_stage_check
 CHECK (stage IN ('identified','contacted','interested','reverifying','offer_sent','reactivated','paid','not_interested'));

COMMIT;
