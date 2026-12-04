-- Cafe win-back pipeline (super admin > Cafes > Win-back) and document review audit.
-- Additive and idempotent: safe to run more than once. Needs vendors and documents.
--
-- Every cafe that left the app (hidden: plan ended / no plan / no hours, or suspended /
-- inactive) is a win-back candidate. A cafe gets a cafe_winbacks row the first time the
-- team touches it (stage, owner, call, email, offer...). Every touch is a row in
-- cafe_winback_activities.
--
-- documents.reviewed_by / reviewed_at record who approved or rejected each document from
-- now on, so "4/4 verified" can be traced to a person. Rows approved before this ran stay
-- NULL (shown as "no reviewer recorded").
--
-- Rollback (drops the win-back data and the review audit columns):
--   DROP TABLE IF EXISTS cafe_winback_activities, cafe_winbacks;
--   ALTER TABLE documents DROP COLUMN IF EXISTS reviewed_by, DROP COLUMN IF EXISTS reviewed_at;

CREATE TABLE IF NOT EXISTS cafe_winbacks (
 vendor_id INTEGER PRIMARY KEY REFERENCES vendors(id) ON DELETE CASCADE,
 stage VARCHAR(20) NOT NULL DEFAULT 'identified'
  CHECK (stage IN ('identified','contacted','interested','reverifying','offer_sent','reactivated','not_interested')),
 churn_reason VARCHAR(60),
 churn_note VARCHAR(1000),
 lost_reason VARCHAR(200),
 owner_email VARCHAR(254),
 owner_name VARCHAR(120),
 next_follow_up_at TIMESTAMPTZ,
 priority VARCHAR(10) NOT NULL DEFAULT 'normal' CHECK (priority IN ('low','normal','high')),
 offer JSONB,
 offer_sent_at TIMESTAMPTZ,
 offer_claimed_at TIMESTAMPTZ,
 docs_requested_at TIMESTAMPTZ,
 reactivated_at TIMESTAMPTZ,
 notes TEXT,
 stage_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 last_activity_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cafe_winbacks_stage_idx ON cafe_winbacks(stage);
CREATE INDEX IF NOT EXISTS cafe_winbacks_follow_up_idx ON cafe_winbacks(next_follow_up_at)
 WHERE next_follow_up_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS cafe_winbacks_owner_idx ON cafe_winbacks(owner_email);

CREATE TABLE IF NOT EXISTS cafe_winback_activities (
 id BIGSERIAL PRIMARY KEY,
 vendor_id INTEGER NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
 type VARCHAR(20) NOT NULL
  CHECK (type IN ('note','call','whatsapp','email','stage_change','reminder','assignment','offer','documents','system')),
 body TEXT NOT NULL DEFAULT '',
 outcome VARCHAR(40),
 meta JSONB NOT NULL DEFAULT '{}'::jsonb,
 created_by VARCHAR(254),
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cafe_winback_activities_vendor_idx
 ON cafe_winback_activities(vendor_id, created_at DESC);

ALTER TABLE documents
 ADD COLUMN IF NOT EXISTS reviewed_by VARCHAR(254),
 ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;
