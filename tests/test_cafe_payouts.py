"""EOD cafe payouts against a disposable PostgreSQL database.

Set CAFE_PAYOUTS_TEST_DATABASE_URL (for example postgresql://postgres@/payouts_test?host=/tmp&port=5433).
"""
import hashlib
import hmac
import json
import os
from datetime import date, datetime, time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from services import cafe_invoices, cafe_payouts, settlement_math
from services.cafe_payouts import PayoutError
from services.razorpayx_client import RazorpayXError

DAY = date(2026, 11, 30)

SCHEMA = """
DROP TABLE IF EXISTS cafe_fee_invoice_items, cafe_fee_invoices, cafe_payout_items, cafe_payout_details, cafe_payout_settings, cafe_razorpayx_accounts,
    payout_transactions, bank_transfer_details, transactions, vendors CASCADE;
CREATE TABLE vendors (id INTEGER PRIMARY KEY, cafe_name TEXT);
CREATE TABLE bank_transfer_details (
    id SERIAL PRIMARY KEY, vendor_id INTEGER UNIQUE NOT NULL REFERENCES vendors(id),
    account_holder_name VARCHAR(100), bank_name VARCHAR(100), account_number VARCHAR(30), ifsc_code VARCHAR(15),
    upi_id VARCHAR(100), is_verified BOOLEAN DEFAULT FALSE, verification_status VARCHAR(10) DEFAULT 'PENDING',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE payout_transactions (
    id SERIAL PRIMARY KEY, vendor_id INTEGER NOT NULL REFERENCES vendors(id), amount NUMERIC(10,2) NOT NULL,
    transfer_mode VARCHAR(10) NOT NULL, utr_number VARCHAR(100),
    payout_date TIMESTAMPTZ DEFAULT TIMEZONE('Asia/Kolkata', now()), status VARCHAR(10) NOT NULL DEFAULT 'PENDING',
    remarks TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE transactions (
    id SERIAL PRIMARY KEY, booking_id INTEGER, vendor_id INTEGER, user_id INTEGER, user_name VARCHAR(255) NOT NULL,
    booked_date DATE, booking_date DATE NOT NULL, booking_time TIME NOT NULL, amount DOUBLE PRECISION NOT NULL,
    original_amount DOUBLE PRECISION DEFAULT 0, mode_of_payment VARCHAR(50) NOT NULL DEFAULT 'online',
    payment_use_case VARCHAR(100), booking_type VARCHAR(100) NOT NULL DEFAULT 'booking',
    settlement_status VARCHAR(50) NOT NULL DEFAULT 'pending', source_channel VARCHAR(20) NOT NULL DEFAULT 'app',
    app_fee_amount DOUBLE PRECISION NOT NULL DEFAULT 0);
INSERT INTO vendors VALUES (87, 'Beyond games'), (41, 'Hash Gaming Cafe'), (5, 'Quiet Cafe');
INSERT INTO bank_transfer_details (vendor_id, account_holder_name, bank_name, account_number, ifsc_code, is_verified)
VALUES (87, 'Beyond Games LLP', 'HDFC', '50100123456789', 'HDFC0001234', TRUE),
       (41, 'Hash Cafe', 'SBI', '3333444455', 'SBIN0000001', FALSE);
"""


@pytest.fixture
def s(monkeypatch):
    url = os.getenv("CAFE_PAYOUTS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CAFE_PAYOUTS_TEST_DATABASE_URL not configured")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql(SCHEMA)
    monkeypatch.setattr(cafe_payouts, "_tables_ready", False)
    monkeypatch.setattr(cafe_payouts, "_tx_columns_cache", None)
    monkeypatch.setattr(cafe_payouts, "now_ist", lambda: datetime(2026, 12, 1, 0, 30))
    monkeypatch.setenv("PAYOUT_SECRETS_KEY", "x" * 40)
    session = Session(engine)
    yield session
    session.close()
    engine.dispose()


def tx(s, vendor_id, amount, *, fee=0.0, use_case="payment_gateway", mode="payment_gateway", booking_id=None,
       utc=datetime(2026, 11, 30, 8, 0), channel="app", user="Gamer", btype="booking"):
    return s.execute(text("""
        INSERT INTO transactions (booking_id, vendor_id, user_name, booking_date, booking_time, amount, mode_of_payment,
            payment_use_case, booking_type, source_channel, app_fee_amount)
        VALUES (:b, :v, :u, :d, :t, :a, :m, :uc, :bt, :c, :f) RETURNING id
    """), {"b": booking_id, "v": vendor_id, "u": user, "d": utc.date(), "t": utc.time(), "a": amount, "m": mode,
           "uc": use_case, "bt": btype, "c": channel, "f": fee}).scalar()


def seed(s):
    # Beyond games: two online bookings and one cash booking with an app fee to recover.
    tx(s, 87, 30, fee=3, booking_id=1)
    tx(s, 87, 20, fee=2, booking_id=2)
    tx(s, 87, 20, fee=1, booking_id=3, use_case="cash", mode="cash")
    # Hash Gaming Cafe: a pass purchase with no booking id (the "0 bookings, 1 transaction" row).
    tx(s, 41, 15, booking_id=None, use_case="hash_global_pass", mode="hash_wallet", btype="pass_purchase")
    s.commit()


def row(overview, vid):
    return next(r for r in overview["rows"] if r["vendor_id"] == vid)


def test_settlement_math_matches_ledger_rules():
    def owes(amount, fee, use_case=None, mode=None):
        return settlement_math.settle_row(amount, fee, use_case, mode, "completed", "app")["hashOwesCafe"]
    assert owes(100, 10, "payment_gateway") == 90
    assert owes(100, 10, "cash", "cash") == -10
    assert owes(50, 0, None, "online") == 50
    assert owes(50, 0, None, "cash") == 0
    # 20:00 UTC is 01:30 next day IST; Excel imports are already local.
    late = {"booking_date": date(2026, 11, 29), "booking_time": time(20, 0)}
    assert cafe_payouts.local_stamp(late).date() == date(2026, 11, 30)
    assert cafe_payouts.local_stamp({**late, "source_channel": "excel_import"}).date() == date(2026, 11, 29)


def test_overview_counts_and_amounts(s):
    seed(s)
    ov = cafe_payouts.eod_overview(DAY, session=s)
    beyond, hashcafe = row(ov, 87), row(ov, 41)
    assert (beyond["bookings"], beyond["transactions"]) == (3, 3)
    assert beyond["collected_by_hash"] == 50 and beyond["collected_by_cafe"] == 20
    assert beyond["app_fee"] == 6 and beyond["payable_for_day"] == 44 and beyond["due_now"] == 44
    assert (hashcafe["bookings"], hashcafe["other_sales"], hashcafe["transactions"]) == (0, 1, 1)
    assert hashcafe["due_now"] == 15 and hashcafe["status"] == "due"
    assert ov["summary"]["due_now"] == 59
    assert all(r["vendor_id"] != 5 for r in ov["rows"])  # idle cafe hidden


def test_ist_day_boundary(s):
    tx(s, 87, 40, booking_id=9, utc=datetime(2026, 11, 29, 19, 0))  # 00:30 IST on the 30th
    tx(s, 87, 70, booking_id=10, utc=datetime(2026, 11, 30, 18, 45))  # 00:15 IST on Dec 1
    s.commit()
    assert row(cafe_payouts.eod_overview(DAY, session=s), 87)["payable_for_day"] == 40


def test_mark_paid_links_bookings_and_writes_payout_transactions(s):
    seed(s)
    res = cafe_payouts.mark_paid(87, DAY, "UTR12345678", "BANK", "bhanu", expected_amount=44, session=s)
    assert res["amount"] == 44 and res["booking_count"] == 3
    pt = s.execute(text("SELECT status, amount, utr_number, transfer_mode FROM payout_transactions")).mappings().one()
    assert (pt["status"], float(pt["amount"]), pt["utr_number"], pt["transfer_mode"]) == ("SUCCESS", 44.0, "UTR12345678", "BANK")

    beyond = row(cafe_payouts.eod_overview(DAY, session=s), 87)
    assert beyond["due_now"] == 0 and beyond["paid_for_day"] == 44 and beyond["status"] == "paid"
    assert beyond["ledger_balance"] == 0
    detail = cafe_payouts.vendor_detail(87, DAY, session=s)
    assert {l["payout_status"] for l in detail["lines"]} == {"paid"}
    assert {l["utr"] for l in detail["lines"]} == {"UTR12345678"}
    assert detail["payouts"][0]["paid_at"] == "2026-12-01T00:30:00+05:30"

    with pytest.raises(PayoutError) as again:
        cafe_payouts.mark_paid(87, DAY, "UTR99999999", "BANK", "bhanu", session=s)
    assert again.value.status == 409


def test_mark_paid_validation(s):
    seed(s)
    for bad in ("", "12", "has space!"):
        with pytest.raises(PayoutError):
            cafe_payouts.mark_paid(87, DAY, bad, "BANK", "bhanu", session=s)
    with pytest.raises(PayoutError):
        cafe_payouts.mark_paid(87, DAY, "UTR12345678", "CASH", "bhanu", session=s)
    with pytest.raises(PayoutError) as changed:
        cafe_payouts.mark_paid(87, DAY, "UTR12345678", "BANK", "bhanu", expected_amount=50, session=s)
    assert "changed" in str(changed.value)
    with pytest.raises(PayoutError):
        cafe_payouts.mark_paid(87, date(2026, 12, 5), "UTR12345678", "BANK", "bhanu", session=s)


def test_cafe_that_owes_app_fees_cannot_be_paid(s):
    tx(s, 5, 100, fee=8, booking_id=20, use_case="pay_at_cafe", mode="pay_at_cafe")
    s.commit()
    quiet = row(cafe_payouts.eod_overview(DAY, session=s), 5)
    assert quiet["due_now"] == -8 and quiet["status"] == "recover"
    with pytest.raises(PayoutError) as owes:
        cafe_payouts.mark_paid(5, DAY, "UTR12345678", "BANK", "bhanu", session=s)
    assert "owes Hash" in str(owes.value)


def test_partial_selection_and_carry_forward(s):
    seed(s)
    first = tx(s, 87, 10, booking_id=30, utc=datetime(2026, 11, 29, 8, 0))  # earlier day
    s.commit()
    cafe_payouts.mark_paid(87, DAY, "UTRSEL0001", "UPI", "bhanu", transaction_ids=[first], session=s)
    beyond = row(cafe_payouts.eod_overview(DAY, session=s), 87)
    assert beyond["carried_forward"] == 0 and beyond["due_now"] == 44
    with pytest.raises(PayoutError):
        cafe_payouts.mark_paid(87, DAY, "UTRSEL0002", "UPI", "bhanu", transaction_ids=[first], session=s)


def test_void_releases_bookings(s):
    seed(s)
    res = cafe_payouts.mark_paid(41, DAY, "UTRVOID001", "BANK", "bhanu", session=s)
    out = cafe_payouts.void_payout(res["payout_id"], "Wrong cafe", "bhanu", session=s)
    assert out["released_bookings"] == 1
    assert row(cafe_payouts.eod_overview(DAY, session=s), 41)["due_now"] == 15
    # same UTR can be reused after undo
    cafe_payouts.mark_paid(41, DAY, "UTRVOID001", "BANK", "bhanu", session=s)


def test_settings_store_secrets_encrypted_and_never_return_them(s):
    with pytest.raises(PayoutError):
        cafe_payouts.update_settings({"auto_payout_enabled": True}, "bhanu", session=s)
    out = cafe_payouts.update_settings({
        "key_id": "rzp_test_ABCDEF123456", "key_secret": "supersecretvalue", "account_number": "2323230012345678",
        "webhook_secret": "whsec", "auto_payout_enabled": True, "eod_run_time": "23:30", "payout_mode": "IMPS",
    }, "bhanu", session=s)
    blob = json.dumps(out)
    assert "supersecretvalue" not in blob and "whsec" not in blob and "2323230012345678" not in blob
    assert out["razorpayx"]["key_id"].startswith("rzp_test_") and out["razorpayx"]["key_id"].endswith("3456")
    assert out["auto_payout"]["active"] is True
    stored = s.execute(text("SELECT razorpayx_key_secret_enc FROM cafe_payout_settings")).scalar()
    assert "supersecretvalue" not in stored
    with pytest.raises(PayoutError):
        cafe_payouts.update_settings({"eod_run_time": "25:00"}, "bhanu", session=s)


def test_settings_refuse_secrets_without_server_key(s, monkeypatch):
    monkeypatch.delenv("PAYOUT_SECRETS_KEY")
    with pytest.raises(PayoutError) as exc:
        cafe_payouts.update_settings({"key_secret": "abc"}, "bhanu", session=s)
    assert exc.value.status == 503


class FakeRzp:
    def __init__(self, status="processing", fail_for=None):
        self.status, self.fail_for, self.payouts, self.contacts = status, fail_for, [], 0
        self.idempotency = []

    def create_contact(self, name, ref):
        self.contacts += 1
        return f"cont_{self.contacts}"

    def create_fund_account(self, contact_id, bank):
        return f"fa_{contact_id}"

    def create_payout(self, fund, paise, mode, ref, narration, key):
        if self.fail_for and self.fail_for in ref:
            raise RazorpayXError("Insufficient balance", 400)
        self.idempotency.append(key)
        self.payouts.append((fund, paise, mode))
        return {"id": f"pout_{len(self.payouts)}", "status": self.status, "utr": "RZPUTR1" if self.status == "processed" else None}

    def fetch_payout(self, pid):
        return {"id": pid, "status": "processed", "utr": "RZPUTR9"}


def enable_auto(s):
    cafe_payouts.update_settings({"key_id": "rzp_test_ABCDEF123456", "key_secret": "secret", "account_number": "2323230012345678",
                                  "auto_payout_enabled": True, "eod_run_time": "23:45"}, "bhanu", session=s)


def test_cron_runs_once_after_eod_and_only_verified_banks(s):
    seed(s)
    enable_auto(s)
    fake = FakeRzp()
    early = cafe_payouts.cron_tick(session=s, now=datetime(2026, 11, 30, 22, 0), client=fake)
    assert early["ran"] is False and not fake.payouts

    out = cafe_payouts.cron_tick(session=s, now=datetime(2026, 11, 30, 23, 50), client=fake)
    assert out["ran"] and out["paid"] == 1
    assert fake.payouts == [("fa_cont_1", 4400, "IMPS")]
    skipped = next(r for r in out["results"] if r["vendor_id"] == 41)
    assert skipped["reason"] == "Bank details not verified"
    beyond = row(cafe_payouts.eod_overview(DAY, session=s), 87)
    assert beyond["status"] == "processing" and beyond["due_now"] == 0

    again = cafe_payouts.cron_tick(session=s, now=datetime(2026, 11, 30, 23, 59), client=fake)
    assert again["ran"] is False and again["synced"] == 1  # pending payout picked up as processed
    pt = s.execute(text("SELECT status, utr_number FROM payout_transactions")).mappings().one()
    assert (pt["status"], pt["utr_number"]) == ("SUCCESS", "RZPUTR9")


def test_cron_is_off_without_toggle(s):
    seed(s)
    assert cafe_payouts.cron_tick(session=s, now=datetime(2026, 11, 30, 23, 50))["ran"] is False


def test_failed_razorpay_payout_releases_bookings(s):
    seed(s)
    enable_auto(s)
    out = cafe_payouts.run_auto_payout(DAY, "bhanu", [87], trigger="admin", session=s, client=FakeRzp(fail_for="hash-payout"))
    assert out["failed"] == 1
    assert row(cafe_payouts.eod_overview(DAY, session=s), 87)["due_now"] == 44
    status = s.execute(text("SELECT status FROM payout_transactions")).scalar()
    assert status == "FAILED"


def test_webhook_signature_and_status(s):
    seed(s)
    enable_auto(s)
    cafe_payouts.update_settings({"webhook_secret": "hooksecret"}, "bhanu", session=s)
    cafe_payouts.run_auto_payout(DAY, "bhanu", [87], trigger="admin", session=s, client=FakeRzp())
    body = json.dumps({"event": "payout.processed", "payload": {"payout": {"entity": {"id": "pout_1", "status": "processed", "utr": "HOOKUTR"}}}}).encode()
    with pytest.raises(PayoutError):
        cafe_payouts.handle_webhook(body, "bad", session=s)
    sig = hmac.new(b"hooksecret", body, hashlib.sha256).hexdigest()
    assert cafe_payouts.handle_webhook(body, sig, session=s)["status"] == "SUCCESS"
    assert s.execute(text("SELECT utr_number FROM payout_transactions")).scalar() == "HOOKUTR"


@pytest.fixture
def client(monkeypatch):
    from flask import Flask
    from controllers.cafe_payouts_controller import cafe_payouts_bp

    monkeypatch.setenv("SUPER_ADMIN_API_KEY", "admin-key")
    app = Flask(__name__)
    app.register_blueprint(cafe_payouts_bp, url_prefix="/api")
    return app.test_client()


@pytest.mark.parametrize("method,path", [
    ("get", "/api/admin/payouts/eod"), ("post", "/api/admin/payouts/mark-paid"), ("get", "/api/admin/payouts/settings"),
    ("put", "/api/admin/payouts/settings"), ("post", "/api/admin/payouts/razorpayx/run"), ("post", "/api/admin/payouts/1/void"),
])
def test_admin_routes_need_super_admin_key(client, method, path):
    assert getattr(client, method)(path).status_code == 401


def test_cron_route_refuses_without_configured_key(client, monkeypatch):
    monkeypatch.delenv("CRON_JOB_API_KEY", raising=False)
    assert client.post("/api/cron/payouts/eod").status_code == 503
    monkeypatch.setenv("CRON_JOB_API_KEY", "cron-key")
    assert client.post("/api/cron/payouts/eod", headers={"X-Cron-Key": "nope"}).status_code == 401
    monkeypatch.setattr(cafe_payouts, "cron_tick", lambda: {"ran": False, "reason": "Auto payout is turned off"})
    assert client.post("/api/cron/payouts/eod", headers={"X-Cron-Key": "cron-key"}).get_json()["ran"] is False


def test_mark_paid_route_maps_errors(client, monkeypatch):
    def boom(**kw):
        raise PayoutError("Nothing is due", 409)
    monkeypatch.setattr(cafe_payouts, "mark_paid", boom)
    res = client.post("/api/admin/payouts/mark-paid", json={"vendor_id": 87, "utr": "UTR1234", "date": "2026-11-30"},
                      headers={"x-admin-key": "admin-key"})
    assert res.status_code == 409 and res.get_json()["message"] == "Nothing is due"
    assert client.post("/api/admin/payouts/mark-paid", json={}, headers={"x-admin-key": "admin-key"}).status_code == 400


def booking_status(s, tid):
    return s.execute(text("SELECT settlement_status FROM transactions WHERE id = :t"), {"t": tid}).scalar()


def test_paid_payout_settles_hash_collected_bookings_and_undo_restores(s):
    online = tx(s, 87, 30, fee=3, booking_id=1)
    cash_due = tx(s, 87, 20, fee=1, booking_id=3, use_case="pay_at_cafe", mode="pay_at_cafe")
    s.commit()
    res = cafe_payouts.mark_paid(87, DAY, "UTRSET0001", "BANK", "bhanu", session=s)
    assert res["bookings_settled"] == 1
    # The cafe dashboard reads this column: the online booking no longer shows pending.
    assert booking_status(s, online) == "completed"
    # Pay at cafe stays pending: that means the gamer still owes the cafe.
    assert booking_status(s, cash_due) == "pending"
    cafe_payouts.void_payout(res["payout_id"], "Wrong amount", "bhanu", session=s)
    assert booking_status(s, online) == "pending"


def test_existing_paid_payouts_are_backfilled(s):
    online = tx(s, 87, 30, fee=3, booking_id=1)
    s.commit()
    cafe_payouts.mark_paid(87, DAY, "UTRBACK001", "BANK", "bhanu", session=s)
    s.execute(text("UPDATE transactions SET settlement_status = 'pending'"))
    s.execute(text("UPDATE cafe_payout_items SET prev_settlement_status = NULL"))
    s.commit()
    cafe_payouts._tables_ready = False
    cafe_payouts.ensure_tables(s)
    assert booking_status(s, online) == "completed"


def test_payout_made_today_for_earlier_days_shows_paid(s, monkeypatch):
    tx(s, 87, 50, fee=5, booking_id=1, utc=datetime(2026, 11, 28, 8, 0))
    s.commit()
    monkeypatch.setattr(cafe_payouts, "now_ist", lambda: datetime(2026, 11, 30, 15, 6))
    cafe_payouts.mark_paid(87, DAY, "UTRTODAY01", "BANK", "bhanu", session=s)
    ov = cafe_payouts.eod_overview(DAY, session=s)
    beyond = row(ov, 87)
    assert beyond["status"] == "paid" and beyond["paid_today"] == 45 and beyond["paid_today_count"] == 1
    assert beyond["last_paid"]["utr"] == "UTRTODAY01"
    assert ov["summary"]["paid_today"] == 45 and ov["summary"]["cafes_paid_today"] == 1
    lines = cafe_payouts.vendor_detail(87, DAY, session=s)["lines"]
    assert [(l["day"], l["payout_status"], l["utr"]) for l in lines] == [("2026-11-28", "paid", "UTRTODAY01")]


def test_invoice_bills_cafe_fees_and_stops_payout_netting(s):
    seed(s)  # Beyond games: 44 due, includes a 1.00 fee on a cash booking
    draft = cafe_invoices.unbilled(DAY, DAY, 87, session=s)["draft"]
    assert draft["totals"]["total"] == 1 and draft["line_count"] == 1
    listing = cafe_invoices.unbilled(DAY, DAY, session=s)
    assert listing["cafes"][0]["vendor_id"] == 87 and listing["total"] == 1

    inv = cafe_invoices.create_invoice(87, DAY, DAY, "bhanu", expected_total=1, session=s)
    assert inv["invoice_number"] == "HFG/2026-27/0001" and inv["status"] == "ISSUED"
    assert inv["due_date"] == "2026-12-08"
    # The fee is now billed, so the payout is the full 45 instead of 44.
    beyond = row(cafe_payouts.eod_overview(DAY, session=s), 87)
    assert beyond["due_now"] == 45 and beyond["invoiced_open"] == 1
    assert beyond["open_invoices"][0]["invoice_number"] == "HFG/2026-27/0001"
    with pytest.raises(PayoutError):
        cafe_invoices.create_invoice(87, DAY, DAY, "bhanu", session=s)  # nothing left to bill

    paid = cafe_invoices.mark_invoice_paid(inv["id"], "UPIREF1234", "UPI", "bhanu", session=s)
    assert paid["status"] == "PAID" and paid["totals"]["balance"] == 0
    cafe_payouts.mark_paid(87, DAY, "UTRINV0001", "BANK", "bhanu", expected_amount=45, session=s)
    beyond = row(cafe_payouts.eod_overview(DAY, session=s), 87)
    assert beyond["due_now"] == 0 and beyond["ledger_balance"] == 0
    summary = cafe_invoices.list_invoices(session=s)["summary"]
    assert summary["collected"] == 1 and summary["outstanding"] == 0


def test_void_invoice_returns_fees_to_netting_and_numbers_continue(s):
    tx(s, 5, 100, fee=8, booking_id=20, use_case="pay_at_cafe", mode="pay_at_cafe")
    s.commit()
    cafe_invoices.update_profile({"gst_rate": 18, "state": "Karnataka", "gstin": "29abcde1234f1z5", "prefix": "HASH"}, "bhanu", session=s)
    inv = cafe_invoices.create_invoice(5, DAY, DAY, "bhanu", session=s)
    assert inv["invoice_number"] == "HASH/2026-27/0001"
    t = inv["totals"]
    assert t["total"] == 8 and t["taxable"] == 6.78 and round(t["cgst"] + t["sgst"] + t["igst"], 2) == 1.22
    quiet = row(cafe_payouts.eod_overview(DAY, session=s), 5)
    assert quiet["status"] == "invoiced" and quiet["due_now"] == 0
    cafe_invoices.void_invoice(inv["id"], "Wrong period", "bhanu", session=s)
    assert row(cafe_payouts.eod_overview(DAY, session=s), 5)["due_now"] == -8
    again = cafe_invoices.create_invoice(5, DAY, DAY, "bhanu", session=s)
    assert again["invoice_number"] == "HASH/2026-27/0002"
    with pytest.raises(PayoutError):
        cafe_invoices.update_profile({"gstin": "bad"}, "bhanu", session=s)
