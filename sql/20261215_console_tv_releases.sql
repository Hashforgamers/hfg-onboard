-- PS TV app releases, managed in the super admin console (Platform > TV app releases).
-- hfg-dashboard-service reads the current release from this table (same database) to
-- offer "Get the TV app" in hash-dashboard and to update TVs (UPDATE_APP).
-- Additive and repeatable.
BEGIN;

CREATE TABLE IF NOT EXISTS console_tv_releases (
  id bigserial PRIMARY KEY,
  version varchar(40) NOT NULL UNIQUE,
  download_url text NOT NULL,
  -- Filled in by the server from the file itself, never typed by a person.
  sha256 char(64),
  size_bytes bigint,
  checked_at timestamptz,
  notes text NOT NULL DEFAULT '',
  status varchar(12) NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','withdrawn')),
  is_current boolean NOT NULL DEFAULT false,
  -- TVs on an older version must update (shown as "Update required"; updated even if auto update is off).
  required boolean NOT NULL DEFAULT false,
  -- TVs update themselves to this version when no session is running.
  auto_update boolean NOT NULL DEFAULT true,
  created_by varchar(160),
  created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  published_by varchar(160),
  published_at timestamptz,
  withdrawn_by varchar(160),
  withdrawn_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS console_tv_releases_one_current ON console_tv_releases (is_current) WHERE is_current;

COMMIT;
