-- Super admin console: Hash team logins with roles, sessions, audit log,
-- follow-ups (document verification and onboarding) and email setup.
-- Safe to run more than once. The server also runs it on first use.

-- Hash team members who can sign in to the super admin console.
-- role: owner | admin | operations | finance | viewer
CREATE TABLE IF NOT EXISTS admin_users (
    id SERIAL PRIMARY KEY,
    email VARCHAR(254) NOT NULL,
    name VARCHAR(120) NOT NULL,
    role VARCHAR(20) NOT NULL DEFAULT 'viewer',
    password_hash TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    must_change_password BOOLEAN NOT NULL DEFAULT FALSE,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TIMESTAMPTZ,
    last_login_at TIMESTAMPTZ,
    created_by VARCHAR(254),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS admin_users_email_uq ON admin_users (lower(email));

-- Signed-in sessions. Only a SHA-256 of the token is stored.
CREATE TABLE IF NOT EXISTS admin_sessions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
    token_hash CHAR(64) NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at TIMESTAMPTZ,
    ip VARCHAR(64),
    user_agent VARCHAR(300)
);
CREATE INDEX IF NOT EXISTS admin_sessions_user_idx ON admin_sessions (user_id);

-- Who changed what in the console (request bodies are never stored).
CREATE TABLE IF NOT EXISTS admin_audit_log (
    id BIGSERIAL PRIMARY KEY,
    actor_id INTEGER,
    actor_email VARCHAR(254),
    action VARCHAR(160) NOT NULL,
    target_type VARCHAR(40),
    target_id VARCHAR(64),
    status_code INTEGER,
    detail JSONB,
    ip VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS admin_audit_log_created_idx ON admin_audit_log (created_at DESC);
CREATE INDEX IF NOT EXISTS admin_audit_log_target_idx ON admin_audit_log (target_type, target_id);

-- Follow-ups: chase a cafe for documents, onboarding steps, payments or anything else.
-- kind: document | onboarding | payment | general   status: open | done | cancelled
CREATE TABLE IF NOT EXISTS admin_followups (
    id SERIAL PRIMARY KEY,
    vendor_id INTEGER,
    lead_id BIGINT,
    kind VARCHAR(20) NOT NULL DEFAULT 'general',
    title VARCHAR(200) NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    channel VARCHAR(20) NOT NULL DEFAULT 'email',
    status VARCHAR(12) NOT NULL DEFAULT 'open',
    due_at TIMESTAMPTZ NOT NULL,
    assigned_to INTEGER REFERENCES admin_users(id) ON DELETE SET NULL,
    reminder_count INTEGER NOT NULL DEFAULT 0,
    last_reminder_at TIMESTAMPTZ,
    auto_reminders BOOLEAN NOT NULL DEFAULT TRUE,
    created_by VARCHAR(254),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    completed_by VARCHAR(254)
);
CREATE INDEX IF NOT EXISTS admin_followups_open_idx ON admin_followups (status, due_at);
CREATE INDEX IF NOT EXISTS admin_followups_vendor_idx ON admin_followups (vendor_id);
CREATE INDEX IF NOT EXISTS admin_followups_lead_idx ON admin_followups (lead_id);

-- Email sender and follow-up reminder rules (one row). SMTP login stays in MAIL_* env vars.
CREATE TABLE IF NOT EXISTS admin_email_settings (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    sender_name VARCHAR(120),
    sender_email VARCHAR(254),
    reply_to VARCHAR(254),
    bcc_email VARCHAR(254),
    signature TEXT,
    auto_reminders_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    reminder_interval_days INTEGER NOT NULL DEFAULT 2,
    max_reminders INTEGER NOT NULL DEFAULT 3,
    default_followup_days INTEGER NOT NULL DEFAULT 2,
    last_reminder_run_at TIMESTAMPTZ,
    updated_by VARCHAR(254),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Editable email templates. Missing keys fall back to the built-in defaults.
CREATE TABLE IF NOT EXISTS admin_email_templates (
    key VARCHAR(60) PRIMARY KEY,
    subject VARCHAR(200) NOT NULL,
    body TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_by VARCHAR(254),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Every email sent from the console or by reminders.
CREATE TABLE IF NOT EXISTS admin_email_log (
    id BIGSERIAL PRIMARY KEY,
    template_key VARCHAR(60),
    vendor_id INTEGER,
    lead_id BIGINT,
    followup_id INTEGER,
    recipient VARCHAR(254) NOT NULL,
    subject VARCHAR(200) NOT NULL,
    status VARCHAR(10) NOT NULL,
    error TEXT,
    sent_by VARCHAR(254),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS admin_email_log_created_idx ON admin_email_log (created_at DESC);
CREATE INDEX IF NOT EXISTS admin_email_log_vendor_idx ON admin_email_log (vendor_id);

-- Faster console lists: latest status per cafe and documents by cafe.
CREATE INDEX IF NOT EXISTS vendor_status_vendor_updated_idx ON vendor_statuses (vendor_id, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS documents_vendor_status_idx ON documents (vendor_id, status);

-- Document requests made in Verification (a rejected file to re-upload, or a document the
-- cafe never uploaded). They wait here until the reviewer presses "Send to cafe", which
-- emails the owner one message listing every document with its reason.
CREATE TABLE IF NOT EXISTS admin_document_requests (
    id BIGSERIAL PRIMARY KEY,
    vendor_id INTEGER NOT NULL,
    kind VARCHAR(10) NOT NULL CHECK (kind IN ('reupload', 'missing')),
    document_type VARCHAR(60) NOT NULL,
    document_id INTEGER,
    cafe_request_id BIGINT,
    reason TEXT NOT NULL,
    requested_by VARCHAR(254),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at TIMESTAMPTZ,
    cancelled_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS admin_document_requests_pending_idx ON admin_document_requests (vendor_id)
    WHERE sent_at IS NULL AND cancelled_at IS NULL;
