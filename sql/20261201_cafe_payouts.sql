-- EOD cafe payouts (super admin). Payouts themselves stay in payout_transactions,
-- which the cafe dashboard settlement report reads (status SUCCESS = paid by Hash).

-- Extra facts about a payout: which day it closes, how it was paid, RazorpayX ids.
CREATE TABLE IF NOT EXISTS cafe_payout_details (
    payout_transaction_id INTEGER PRIMARY KEY REFERENCES payout_transactions(id) ON DELETE CASCADE,
    vendor_id INTEGER NOT NULL,
    settlement_date DATE NOT NULL,
    method VARCHAR(20) NOT NULL DEFAULT 'manual',
    razorpay_payout_id VARCHAR(64),
    razorpay_status VARCHAR(32),
    failure_reason TEXT,
    created_by VARCHAR(120) NOT NULL DEFAULT 'super_admin',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cafe_payout_details_vendor_day ON cafe_payout_details(vendor_id, settlement_date);
CREATE UNIQUE INDEX IF NOT EXISTS cafe_payout_details_rzp ON cafe_payout_details(razorpay_payout_id) WHERE razorpay_payout_id IS NOT NULL;

-- Which transactions a payout covered. A transaction belongs to at most one live payout.
CREATE TABLE IF NOT EXISTS cafe_payout_items (
    transaction_id INTEGER PRIMARY KEY,
    payout_transaction_id INTEGER NOT NULL REFERENCES payout_transactions(id) ON DELETE CASCADE,
    vendor_id INTEGER NOT NULL,
    amount NUMERIC(12, 2) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cafe_payout_items_payout ON cafe_payout_items(payout_transaction_id);

-- One row of payout settings. Secrets are Fernet-encrypted with PAYOUT_SECRETS_KEY.
CREATE TABLE IF NOT EXISTS cafe_payout_settings (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    razorpayx_key_id VARCHAR(64),
    razorpayx_key_secret_enc TEXT,
    razorpayx_account_number VARCHAR(40),
    razorpayx_webhook_secret_enc TEXT,
    auto_payout_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    eod_run_time VARCHAR(5) NOT NULL DEFAULT '23:45',
    payout_mode VARCHAR(10) NOT NULL DEFAULT 'IMPS',
    min_payout_amount NUMERIC(12, 2) NOT NULL DEFAULT 1,
    last_auto_run_date DATE,
    last_auto_run_at TIMESTAMPTZ,
    last_auto_run_summary JSONB,
    updated_by VARCHAR(120),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- RazorpayX contact and fund account per cafe, recreated when bank details change.
CREATE TABLE IF NOT EXISTS cafe_razorpayx_accounts (
    vendor_id INTEGER PRIMARY KEY,
    contact_id VARCHAR(64) NOT NULL,
    fund_account_id VARCHAR(64) NOT NULL,
    bank_fingerprint VARCHAR(64) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The booking status a payout changed (Hash-collected bookings go from pending to
-- completed when the payout succeeds), so undoing the payout can put it back.
ALTER TABLE cafe_payout_items ADD COLUMN IF NOT EXISTS prev_settlement_status VARCHAR(50);

-- Invoice letterhead: Hash legal name, address, GSTIN, payment details, GST rate, prefix.
ALTER TABLE cafe_payout_settings ADD COLUMN IF NOT EXISTS invoice_profile JSONB;

-- Invoices for platform fees a cafe owes Hash on bookings the cafe collected itself.
-- Fees on an open or paid invoice are no longer netted from payouts.
CREATE TABLE IF NOT EXISTS cafe_fee_invoices (
    id SERIAL PRIMARY KEY,
    invoice_number VARCHAR(40) NOT NULL UNIQUE,
    fiscal_year VARCHAR(9) NOT NULL,
    seq INTEGER NOT NULL,
    vendor_id INTEGER NOT NULL,
    period_from DATE NOT NULL,
    period_to DATE NOT NULL,
    issue_date DATE NOT NULL,
    due_date DATE NOT NULL,
    status VARCHAR(10) NOT NULL DEFAULT 'ISSUED',
    total NUMERIC(12, 2) NOT NULL,
    gst_rate NUMERIC(5, 2) NOT NULL DEFAULT 0,
    amount_paid NUMERIC(12, 2) NOT NULL DEFAULT 0,
    paid_at TIMESTAMP,
    paid_reference VARCHAR(60),
    paid_mode VARCHAR(10),
    void_reason TEXT,
    notes TEXT,
    issuer JSONB NOT NULL,
    cafe JSONB NOT NULL,
    created_by VARCHAR(120) NOT NULL DEFAULT 'super_admin',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cafe_fee_invoices_vendor ON cafe_fee_invoices(vendor_id, status);

CREATE TABLE IF NOT EXISTS cafe_fee_invoice_items (
    invoice_id INTEGER NOT NULL REFERENCES cafe_fee_invoices(id) ON DELETE CASCADE,
    transaction_id INTEGER NOT NULL,
    vendor_id INTEGER NOT NULL,
    line_date DATE NOT NULL,
    line_time VARCHAR(5),
    booking_id INTEGER,
    customer VARCHAR(255),
    description VARCHAR(255),
    payment VARCHAR(120),
    booking_amount NUMERIC(12, 2) NOT NULL DEFAULT 0,
    fee NUMERIC(12, 2) NOT NULL,
    PRIMARY KEY (invoice_id, transaction_id)
);
CREATE INDEX IF NOT EXISTS cafe_fee_invoice_items_tx ON cafe_fee_invoice_items(transaction_id);
