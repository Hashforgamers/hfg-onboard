-- Indexes for the super-admin analytics reports (/api/admin/analytics/*).
-- Optional but recommended: every report filters on these columns. Safe to re-run.
-- Run each statement on its own (CREATE INDEX CONCURRENTLY cannot run inside a transaction block),
-- e.g. in the Neon SQL editor one at a time, or with psql (autocommit is the default).

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_transactions_booked_date ON transactions (booked_date);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_transactions_user_booked ON transactions (user_id, booked_date);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_transactions_vendor_booked ON transactions (vendor_id, booked_date);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_transactions_booking_id ON transactions (booking_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_users_created_at ON users (created_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_bookings_created_at ON bookings (created_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_booking_extra_services_booking ON booking_extra_services (booking_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fcm_tokens_user_created ON fcm_tokens (user_id, created_at DESC);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_hash_wallet_transactions_ts ON hash_wallet_transactions ("timestamp");
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_monthly_credit_accounts_user_active ON monthly_credit_accounts (user_id) WHERE is_active;
