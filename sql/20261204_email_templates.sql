-- Email templates managed from super admin > Email.
-- Safe to run more than once. Run on the Neon database shared by
-- hfg-onboard, hfg-booking, hfg-login, hfg-user-onboard and hfg-dashboard.
-- Until this runs, every service keeps sending the built-in default templates.

CREATE TABLE IF NOT EXISTS email_templates (
  key           VARCHAR(80)  PRIMARY KEY,
  name          VARCHAR(160) NOT NULL,
  category      VARCHAR(20)  NOT NULL DEFAULT 'transactional'
                CHECK (category IN ('transactional', 'announcement', 'marketing')),
  subject       TEXT         NOT NULL,
  preheader     TEXT         NOT NULL DEFAULT '',
  blocks        JSONB        NOT NULL DEFAULT '[]'::jsonb,   -- published design
  draft         JSONB,                                       -- unpublished {subject, preheader, blocks}
  version       INTEGER      NOT NULL DEFAULT 1,
  updated_by    VARCHAR(160),
  updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
  published_at  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS email_template_versions (
  id            BIGSERIAL    PRIMARY KEY,
  template_key  VARCHAR(80)  NOT NULL,
  version       INTEGER      NOT NULL,
  subject       TEXT         NOT NULL,
  preheader     TEXT         NOT NULL DEFAULT '',
  blocks        JSONB        NOT NULL,
  note          VARCHAR(300),
  published_by  VARCHAR(160),
  published_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
  UNIQUE (template_key, version)
);

CREATE TABLE IF NOT EXISTS email_settings (
  id          SMALLINT    PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  settings    JSONB       NOT NULL DEFAULT '{}'::jsonb,
  updated_by  VARCHAR(160),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS email_suppressions (
  email       VARCHAR(320) NOT NULL,
  category    VARCHAR(20)  NOT NULL DEFAULT 'all',
  reason      VARCHAR(40)  NOT NULL DEFAULT 'unsubscribe',
  created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
  PRIMARY KEY (email, category)
);

CREATE TABLE IF NOT EXISTS email_send_log (
  id            BIGSERIAL    PRIMARY KEY,
  template_key  VARCHAR(80)  NOT NULL,
  recipient     VARCHAR(320) NOT NULL,
  status        VARCHAR(20)  NOT NULL,          -- sent | failed | suppressed | test
  message_id    VARCHAR(255),
  error         VARCHAR(500),
  service       VARCHAR(80),
  created_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS email_send_log_created_idx ON email_send_log (created_at DESC);
CREATE INDEX IF NOT EXISTS email_send_log_template_idx ON email_send_log (template_key, created_at DESC);
