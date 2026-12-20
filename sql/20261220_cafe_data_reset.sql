-- Super admin: clear one cafe's bookings and transactions (for example a cafe that
-- practised on the dashboard before going live). Every deleted or changed row is copied
-- here first, in the same database transaction, so a reset can be inspected or restored.
-- Safe to run more than once. The server also runs it on first use.

CREATE TABLE IF NOT EXISTS admin_data_resets (
    id SERIAL PRIMARY KEY,
    vendor_id INTEGER NOT NULL,
    cafe_name VARCHAR(255),
    include_wallets BOOLEAN NOT NULL DEFAULT TRUE,
    counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    rows_backed_up INTEGER NOT NULL DEFAULT 0,
    actor_id INTEGER,
    actor_email VARCHAR(254),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS admin_data_resets_vendor_idx ON admin_data_resets (vendor_id, created_at DESC);

-- action: deleted (row removed), nulled (a kept row lost its link to a deleted row),
-- reset (a balance was set to zero). row_data is the row as it was before.
CREATE TABLE IF NOT EXISTS admin_data_reset_rows (
    id BIGSERIAL PRIMARY KEY,
    reset_id INTEGER NOT NULL REFERENCES admin_data_resets(id) ON DELETE CASCADE,
    table_name VARCHAR(128) NOT NULL,
    action VARCHAR(16) NOT NULL DEFAULT 'deleted',
    row_data JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS admin_data_reset_rows_reset_idx ON admin_data_reset_rows (reset_id, table_name);
