"""Super admin: clear one cafe's bookings and transactions.

Permission tests always run. The rest need a disposable PostgreSQL database in
CAFE_RESET_TEST_DATABASE_URL or ADMIN_CONSOLE_TEST_DATABASE_URL (each test drops and
rebuilds the public schema), for example
postgresql+psycopg://postgres@/reset_test?host=/tmp/pg&port=5433
"""
import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from services import admin_auth, cafe_data_reset
from services.admin_auth import permission_for
from services.cafe_data_reset import ResetError


def test_clearing_needs_the_delete_permission():
    assert permission_for("POST", "/admin/vendors/7/data-reset") == "cafes.delete"
    assert permission_for("GET", "/admin/vendors/7/data-reset") is None
    assert admin_auth.can("admin", "cafes.delete") and admin_auth.can("owner", "cafes.delete")
    assert not admin_auth.can("operations", "cafes.delete") and not admin_auth.can("finance", "cafes.delete")


# A cut-down copy of the shared Hash schema: two cafes (7 is cleared, 8 must not change).
SCHEMA = """
DROP SCHEMA public CASCADE; CREATE SCHEMA public;
CREATE TABLE vendors (id integer PRIMARY KEY, cafe_name varchar(255), display_name varchar(255));
CREATE TABLE users (id integer PRIMARY KEY, name varchar(80));
CREATE TABLE vendor_statuses (id serial PRIMARY KEY, vendor_id integer, status text, updated_at timestamp DEFAULT now());
CREATE TABLE documents (id serial PRIMARY KEY, vendor_id integer, status text);
CREATE TABLE available_games (id integer PRIMARY KEY, vendor_id integer REFERENCES vendors(id), game_name varchar(50), total_slot integer, single_slot_price integer);
CREATE TABLE slots (id integer PRIMARY KEY, gaming_type_id integer REFERENCES available_games(id), start_time time, end_time time, available_slot integer, is_available boolean);
CREATE TABLE consoles (id integer PRIMARY KEY, vendor_id integer);
CREATE TABLE access_booking_codes (id integer PRIMARY KEY, code varchar(20));
CREATE TABLE bookings (id integer PRIMARY KEY, user_id integer, game_id integer REFERENCES available_games(id),
  slot_id integer REFERENCES slots(id), status varchar(20), squad_details json, access_code_id integer REFERENCES access_booking_codes(id));
CREATE TABLE transactions (id integer PRIMARY KEY, booking_id integer, vendor_id integer, user_id integer, booked_date date,
  user_name varchar(50), amount float, settlement_status varchar(20));
CREATE TABLE payment_transaction_mappings (id serial PRIMARY KEY, booking_id integer NOT NULL REFERENCES bookings(id),
  transaction_id integer NOT NULL REFERENCES transactions(id), payment_id varchar(50));
CREATE TABLE booking_extra_services (id serial PRIMARY KEY, booking_id integer NOT NULL REFERENCES bookings(id), total_price float);
CREATE TABLE kiosk_code_redemptions (access_code_id integer PRIMARY KEY REFERENCES access_booking_codes(id) ON DELETE CASCADE,
  console_id integer, booking_id integer NOT NULL REFERENCES bookings(id));
CREATE TABLE cafe_reviews (id serial PRIMARY KEY, vendor_id integer, booking_id integer, rating integer);

CREATE TABLE vendor_7_dashboard (id serial PRIMARY KEY, book_id integer NOT NULL, console_id integer, book_status varchar(20));
CREATE TABLE vendor_7_promo_detail (id serial PRIMARY KEY, booking_id integer NOT NULL, transaction_id integer NOT NULL);
CREATE TABLE vendor_7_console_availability (vendor_id integer, console_id integer, game_id integer, is_available boolean,
  PRIMARY KEY (vendor_id, console_id));
CREATE TABLE vendor_7_slot (vendor_id integer, date date, slot_id integer, is_available boolean, available_slot integer);
CREATE TABLE vendor_8_dashboard (id serial PRIMARY KEY, book_id integer NOT NULL, console_id integer, book_status varchar(20));
CREATE TABLE vendor_8_promo_detail (id serial PRIMARY KEY, booking_id integer NOT NULL, transaction_id integer NOT NULL);

CREATE TABLE cafe_activity_audit (id serial PRIMARY KEY, vendor_id integer NOT NULL, actor_id varchar(80) NOT NULL,
  actor_name varchar(120) NOT NULL, action varchar(64) NOT NULL, details json NOT NULL, created_at timestamp NOT NULL);
CREATE TABLE cafe_wallet_ledger (id serial PRIMARY KEY, vendor_id integer NOT NULL, user_id integer NOT NULL, amount bigint, session_id varchar(36));
CREATE TABLE cafe_wallets (vendor_id integer, user_id integer, balance bigint, reserved bigint, PRIMARY KEY (vendor_id, user_id));
CREATE OR REPLACE FUNCTION cafe_reject_history_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Cafe history is append-only: create a reversal'; END $$;
CREATE TRIGGER cafe_ledger_immutable BEFORE UPDATE OR DELETE ON cafe_wallet_ledger FOR EACH ROW EXECUTE FUNCTION cafe_reject_history_mutation();
CREATE TRIGGER cafe_audit_immutable BEFORE UPDATE OR DELETE ON cafe_activity_audit FOR EACH ROW EXECUTE FUNCTION cafe_reject_history_mutation();
CREATE TABLE cafe_play_sessions (id varchar(36) PRIMARY KEY, vendor_id integer NOT NULL, console_claim integer UNIQUE, state varchar(24));
CREATE TABLE cafe_slot_reservations (vendor_id integer, date date, slot_id integer, units integer, released_at timestamp, session_id varchar(36));
CREATE TABLE cafe_staff_shifts (id varchar(36) PRIMARY KEY, vendor_id integer NOT NULL, closed_at timestamp);
CREATE TABLE kiosk_runtime_sessions (id varchar(36) PRIMARY KEY, vendor_id integer NOT NULL, console_claim integer, booking_ids json);
CREATE TABLE kiosk_extension_segments (id varchar(36) PRIMARY KEY, runtime_id varchar(36) NOT NULL REFERENCES kiosk_runtime_sessions(id));
CREATE TABLE kiosk_session_credit_ledger (id serial PRIMARY KEY, runtime_id varchar(36) NOT NULL REFERENCES kiosk_runtime_sessions(id),
  segment_id varchar(36) REFERENCES kiosk_extension_segments(id));

CREATE TABLE monthly_credit_accounts (id serial PRIMARY KEY, vendor_id integer, user_id integer, credit_limit float,
  outstanding_amount float, updated_at timestamp);
CREATE TABLE monthly_credit_ledgers (id serial PRIMARY KEY, account_id integer NOT NULL REFERENCES monthly_credit_accounts(id) ON DELETE CASCADE,
  transaction_id integer REFERENCES transactions(id), amount float);
CREATE TABLE time_wallet_accounts (id serial PRIMARY KEY, vendor_id integer, user_id integer, balance_minutes integer, balance_amount float);
CREATE TABLE time_wallet_ledgers (id serial PRIMARY KEY, account_id integer NOT NULL REFERENCES time_wallet_accounts(id),
  booking_id integer REFERENCES bookings(id), transaction_id integer REFERENCES transactions(id), minutes integer);

CREATE TABLE payout_transactions (id serial PRIMARY KEY, vendor_id integer, status varchar(20));
CREATE TABLE cafe_payout_items (transaction_id integer PRIMARY KEY, payout_transaction_id integer REFERENCES payout_transactions(id), vendor_id integer, amount numeric);
CREATE TABLE user_passes (id serial PRIMARY KEY, user_id integer);
CREATE TABLE pass_purchases (id serial PRIMARY KEY, user_id integer, user_pass_id integer REFERENCES user_passes(id),
  transaction_id integer NOT NULL REFERENCES transactions(id));
CREATE TABLE voucher_redemption_logs (id serial PRIMARY KEY, user_id integer, booking_id integer REFERENCES bookings(id));
"""

DATA = """
INSERT INTO vendors VALUES (7, 'Vortex Gaming Pvt Ltd', 'Vortex Arena'), (8, 'Other Cafe', NULL);
INSERT INTO users VALUES (1, 'Asha'), (2, 'Ravi');
INSERT INTO available_games VALUES (70, 7, 'pc', 4, 100), (80, 8, 'pc', 2, 100);
INSERT INTO slots VALUES (700, 70, '10:00', '11:00', 4, true), (800, 80, '10:00', '11:00', 2, true);
INSERT INTO consoles VALUES (71, 7), (72, 7), (81, 8);
INSERT INTO access_booking_codes VALUES (1, 'A1'), (2, 'B2');
-- cafe 7: a slot booking, an hourly booking (no slot), a cancelled one; cafe 8: one booking
INSERT INTO bookings VALUES (1, 1, 70, 700, 'current', '{"booked_date": "2099-01-01"}', 1),
  (2, 2, 70, NULL, 'completed', NULL, NULL), (3, 1, 70, 700, 'cancelled', NULL, NULL), (10, 1, 80, 800, 'confirmed', NULL, 2);
INSERT INTO transactions VALUES (11, 1, 7, 1, '2026-12-01', 'Asha', 200, 'pending'), (12, 2, 7, 2, '2026-12-05', 'Ravi', 150, 'completed'),
  (13, NULL, 7, 1, '2026-12-06', 'Asha', 500, 'pending'), (20, 10, 8, 1, '2026-12-05', 'Asha', 100, 'pending');
INSERT INTO payment_transaction_mappings (booking_id, transaction_id, payment_id) VALUES (1, 11, 'pay_a'), (10, 20, 'pay_b');
INSERT INTO booking_extra_services (booking_id, total_price) VALUES (1, 40), (10, 40);
INSERT INTO kiosk_code_redemptions VALUES (1, 71, 1), (2, 81, 10);
INSERT INTO cafe_reviews (vendor_id, booking_id, rating) VALUES (7, 2, 5), (8, 10, 4);
INSERT INTO vendor_7_dashboard (book_id, console_id, book_status) VALUES (1, 71, 'current'), (2, 72, 'completed');
INSERT INTO vendor_7_promo_detail (booking_id, transaction_id) VALUES (1, 11);
INSERT INTO vendor_7_console_availability VALUES (7, 71, 70, false), (7, 72, 70, false);
INSERT INTO vendor_7_slot VALUES (7, '2099-01-01', 700, true, 3), (7, '2099-01-02', 700, false, 0);
INSERT INTO vendor_8_dashboard (book_id, console_id, book_status) VALUES (10, 81, 'upcoming');
INSERT INTO vendor_8_promo_detail (booking_id, transaction_id) VALUES (10, 20);
INSERT INTO cafe_activity_audit (vendor_id, actor_id, actor_name, action, details, created_at) VALUES (7, 's1', 'Staff', 'wallet.topup', '{}', now());
INSERT INTO cafe_wallet_ledger (vendor_id, user_id, amount) VALUES (7, 1, 50000), (8, 1, 1000);
INSERT INTO cafe_wallets VALUES (7, 1, 50000, 0), (8, 1, 1000, 0);
INSERT INTO cafe_play_sessions VALUES ('p1', 7, 72, 'running'), ('p8', 8, 81, 'running');
INSERT INTO cafe_slot_reservations VALUES (7, '2099-01-02', 700, 4, NULL, 'p1');
INSERT INTO cafe_staff_shifts VALUES ('open', 7, NULL), ('closed', 7, now()), ('other', 8, now());
INSERT INTO kiosk_runtime_sessions VALUES ('r1', 7, NULL, '[1]'), ('r8', 8, NULL, '[10]');
INSERT INTO kiosk_extension_segments VALUES ('s1', 'r1'), ('s8', 'r8');
INSERT INTO kiosk_session_credit_ledger (runtime_id, segment_id) VALUES ('r1', 's1'), ('r8', 's8');
INSERT INTO monthly_credit_accounts (vendor_id, user_id, credit_limit, outstanding_amount) VALUES (7, 1, 1000, 500), (8, 1, 1000, 100);
INSERT INTO monthly_credit_ledgers (account_id, transaction_id, amount) VALUES (1, 13, 500), (2, 20, 100);
INSERT INTO time_wallet_accounts (vendor_id, user_id, balance_minutes, balance_amount) VALUES (7, 2, 120, 300);
INSERT INTO time_wallet_ledgers (account_id, booking_id, transaction_id, minutes) VALUES (1, 2, 12, 60);
INSERT INTO payout_transactions (vendor_id, status) VALUES (7, 'SUCCESS');
INSERT INTO cafe_payout_items VALUES (12, 1, 7, 150);
INSERT INTO user_passes (user_id) VALUES (1), (1);
INSERT INTO pass_purchases (user_id, user_pass_id, transaction_id) VALUES (1, 1, 13), (1, 2, 20);
INSERT INTO voucher_redemption_logs (user_id, booking_id) VALUES (1, 1);
"""

OWNER = {"id": 1, "email": "boss@hash.test", "role": "owner"}


@pytest.fixture
def s(monkeypatch):
    url = os.getenv("CAFE_RESET_TEST_DATABASE_URL") or os.getenv("ADMIN_CONSOLE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CAFE_RESET_TEST_DATABASE_URL not configured")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql(SCHEMA)
        conn.exec_driver_sql(DATA)
    monkeypatch.setattr(cafe_data_reset, "_tables_ready", False)
    monkeypatch.setattr(admin_auth, "_tables_ready", False)
    session = Session(engine)
    yield session
    session.close()
    engine.dispose()


def count(s, sql):
    return s.execute(text(sql)).scalar()


def confirm(preview, **extra):
    return {"confirm": preview["cafe"]["confirm_name"], "expected_bookings": preview["bookings"],
            "expected_transactions": preview["transactions"], **extra}


def test_preview_counts_without_changing_anything(s):
    p = cafe_data_reset.preview(7, session=s)
    assert p["cafe"]["confirm_name"] == "Vortex Arena"
    assert (p["bookings"], p["transactions"]) == (3, 3)
    assert p["amount"] == 850 and p["first_date"] == "2026-12-01" and p["last_date"] == "2026-12-06"
    assert p["live_sessions"] == 1 and p["in_payouts"] == 1
    tables = {t["table"]: t["rows"] for t in p["tables"]}
    assert tables["bookings"] == 3 and tables["transactions"] == 3 and tables["vendor_7_dashboard"] == 2
    assert tables["cafe_wallet_ledger"] == 1 and tables["kiosk_session_credit_ledger"] == 1
    assert tables["cafe_staff_shifts"] == 1  # the open shift stays
    assert tables["pass_purchases"] == 1  # its NOT NULL key to a deleted transaction takes it along
    assert "user_passes" not in tables and "cafe_payout_items" not in tables and "cafe_activity_audit" not in tables
    assert any("payout" in w for w in p["warnings"]) and any("running right now" in w for w in p["warnings"])
    assert count(s, "SELECT COUNT(*) FROM bookings") == 4 and count(s, "SELECT COUNT(*) FROM transactions") == 4


def test_clears_one_cafe_and_keeps_everything_else(s):
    p = cafe_data_reset.preview(7, session=s)
    result = cafe_data_reset.run(7, OWNER, confirm(p), session=s)

    assert result["bookings"] == 3 and result["transactions"] == 3
    # cafe 7 is empty
    for table, where in [("bookings", "game_id = 70"), ("transactions", "vendor_id = 7"), ("vendor_7_dashboard", "true"),
                         ("vendor_7_promo_detail", "true"), ("payment_transaction_mappings", "booking_id = 1"),
                         ("booking_extra_services", "booking_id = 1"), ("kiosk_code_redemptions", "booking_id = 1"),
                         ("cafe_reviews", "vendor_id = 7"), ("cafe_wallet_ledger", "vendor_id = 7"), ("cafe_wallets", "vendor_id = 7"),
                         ("cafe_play_sessions", "vendor_id = 7"), ("cafe_slot_reservations", "vendor_id = 7"),
                         ("kiosk_runtime_sessions", "vendor_id = 7"), ("kiosk_extension_segments", "runtime_id = 'r1'"),
                         ("kiosk_session_credit_ledger", "runtime_id = 'r1'"), ("monthly_credit_ledgers", "account_id = 1"),
                         ("time_wallet_ledgers", "true"), ("voucher_redemption_logs", "true")]:
        assert count(s, f"SELECT COUNT(*) FROM {table} WHERE {where}") == 0, table
    # cafe 8 is untouched
    for table, n in [("bookings", 1), ("transactions", 1), ("vendor_8_dashboard", 1), ("vendor_8_promo_detail", 1),
                     ("payment_transaction_mappings", 1), ("booking_extra_services", 1), ("kiosk_code_redemptions", 1),
                     ("cafe_reviews", 1), ("cafe_wallet_ledger", 1), ("cafe_wallets", 1), ("cafe_play_sessions", 1),
                     ("kiosk_runtime_sessions", 1), ("kiosk_session_credit_ledger", 1), ("monthly_credit_ledgers", 1)]:
        assert count(s, f"SELECT COUNT(*) FROM {table}") == n, table
    # setup and Hash records stay
    assert count(s, "SELECT COUNT(*) FROM cafe_staff_shifts WHERE vendor_id = 7") == 1
    assert count(s, "SELECT COUNT(*) FROM cafe_payout_items") == 1
    assert count(s, "SELECT transaction_id FROM pass_purchases") == 20 and count(s, "SELECT COUNT(*) FROM user_passes") == 2
    assert count(s, "SELECT outstanding_amount FROM monthly_credit_accounts WHERE vendor_id = 7") == 0
    assert count(s, "SELECT credit_limit FROM monthly_credit_accounts WHERE vendor_id = 7") == 1000
    assert count(s, "SELECT outstanding_amount FROM monthly_credit_accounts WHERE vendor_id = 8") == 100
    assert count(s, "SELECT balance_minutes FROM time_wallet_accounts") == 0
    # PCs and slots are free again
    assert count(s, "SELECT bool_and(is_available) FROM vendor_7_console_availability") is True
    assert s.execute(text("SELECT available_slot, is_available FROM vendor_7_slot ORDER BY date")).all() == [(4, True), (4, True)]
    # history guards are back on and the reset is recorded
    with pytest.raises(Exception):
        s.execute(text("DELETE FROM cafe_wallet_ledger"))
    s.rollback()
    assert count(s, "SELECT COUNT(*) FROM cafe_activity_audit WHERE vendor_id = 7 AND action = 'hash_admin.data_reset'") == 1
    assert count(s, "SELECT COUNT(*) FROM admin_audit_log WHERE action = 'cafe.data_reset' AND target_id = '7'") == 1
    # every deleted row has a copy
    backup = cafe_data_reset.backup(7, result["reset_id"], session=s)
    assert len(backup["tables"]["bookings"]["deleted"]) == 3
    assert {r["id"] for r in backup["tables"]["transactions"]["deleted"]} == {11, 12, 13}
    assert backup["tables"]["monthly_credit_accounts"]["reset"][0]["outstanding_amount"] == 500
    assert result["rows_backed_up"] == sum(len(rows) for t in backup["tables"].values() for rows in t.values())
    assert cafe_data_reset.list_resets(7, session=s)[0]["id"] == result["reset_id"]


def test_keeping_wallets_unlinks_instead_of_deleting(s):
    p = cafe_data_reset.preview(7, include_wallets=False, session=s)
    assert not any(t["table"] in ("cafe_wallet_ledger", "time_wallet_ledgers") for t in p["tables"])
    assert {u["table"] for u in p["unlinked"]} >= {"monthly_credit_ledgers", "time_wallet_ledgers"}
    cafe_data_reset.run(7, OWNER, confirm(p, include_wallets=False), session=s)
    assert count(s, "SELECT COUNT(*) FROM cafe_wallet_ledger WHERE vendor_id = 7") == 1
    assert count(s, "SELECT COUNT(*) FROM monthly_credit_ledgers WHERE account_id = 1 AND transaction_id IS NULL") == 1
    assert count(s, "SELECT COUNT(*) FROM time_wallet_ledgers WHERE booking_id IS NULL AND transaction_id IS NULL") == 1
    assert count(s, "SELECT outstanding_amount FROM monthly_credit_accounts WHERE vendor_id = 7") == 500
    assert count(s, "SELECT COUNT(*) FROM bookings WHERE game_id = 70") == 0


def test_wrong_name_or_changed_data_deletes_nothing(s):
    p = cafe_data_reset.preview(7, session=s)
    with pytest.raises(ResetError) as err:
        cafe_data_reset.run(7, OWNER, {**confirm(p), "confirm": "Vortex"}, session=s)
    assert err.value.status == 400
    # the registered name works too, in any case and spacing
    body = {**confirm(p), "confirm": "  vortex  gaming pvt ltd "}
    s.execute(text("INSERT INTO transactions VALUES (14, NULL, 7, 1, '2026-12-07', 'Asha', 10, 'pending')"))
    s.commit()
    with pytest.raises(ResetError) as err:
        cafe_data_reset.run(7, OWNER, body, session=s)
    assert err.value.status == 409
    assert count(s, "SELECT COUNT(*) FROM bookings") == 4 and count(s, "SELECT COUNT(*) FROM admin_data_resets") == 0
    with pytest.raises(ResetError):
        cafe_data_reset.run(7, OWNER, {"confirm": "Vortex Arena"}, session=s)


def test_stops_when_a_hash_record_must_point_at_a_deleted_row(s):
    s.execute(text("CREATE TABLE cafe_fee_invoice_items (id serial PRIMARY KEY, transaction_id integer NOT NULL REFERENCES transactions(id))"))
    s.execute(text("INSERT INTO cafe_fee_invoice_items (transaction_id) VALUES (11)"))
    s.commit()
    with pytest.raises(ResetError) as err:
        cafe_data_reset.preview(7, session=s)
    assert err.value.status == 409 and "cafe_fee_invoice_items" in str(err.value)


def test_unknown_cafe(s):
    with pytest.raises(ResetError) as err:
        cafe_data_reset.preview(999, session=s)
    assert err.value.status == 404


@pytest.fixture
def client(s, monkeypatch):
    from flask import Flask

    from controllers import admin_console_controller, super_admin_controller
    from db.extensions import db

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = str(s.get_bind().url.render_as_string(hide_password=False))
    db.init_app(app)
    app.register_blueprint(super_admin_controller.super_admin_bp, url_prefix="/api")
    app.register_blueprint(admin_console_controller.admin_console_bp, url_prefix="/api")
    monkeypatch.setenv("SUPER_ADMIN_API_KEY", "k" * 40)
    with app.app_context():
        yield app.test_client()
        db.session.remove()
        db.engine.dispose()


def test_http_only_owners_and_admins_can_clear(client):
    key = {"x-admin-key": "k" * 40}
    strong = "Correct-Horse-42"
    boot = client.post("/api/admin/auth/bootstrap", headers=key, json={"email": "boss@hash.test", "name": "Bhanu", "password": strong})
    owner_h = {**key, "X-Admin-Session": boot.json["token"]}
    ops = client.post("/api/admin/team-users", headers=owner_h, json={"email": "ops@hash.test", "name": "Ops", "role": "operations"}).json["user"]
    ops_login = client.post("/api/admin/auth/login", headers=key, json={"email": "ops@hash.test", "password": ops["temporary_password"]})
    ops_h = {**key, "X-Admin-Session": ops_login.json["token"]}

    preview = client.get("/api/admin/vendors/7/data-reset", headers=ops_h)
    assert preview.status_code == 200 and preview.json["preview"]["bookings"] == 3
    body = confirm(preview.json["preview"])
    assert client.post("/api/admin/vendors/7/data-reset", headers=ops_h, json=body).status_code == 403
    assert client.post("/api/admin/vendors/7/data-reset", headers=key, json=body).status_code == 401  # key alone is not enough
    bad = client.post("/api/admin/vendors/7/data-reset", headers=owner_h, json={**body, "confirm": "nope"})
    assert bad.status_code == 400 and "Vortex Arena" in bad.json["message"]
    done = client.post("/api/admin/vendors/7/data-reset", headers=owner_h, json=body)
    assert done.status_code == 200 and done.json["result"]["deleted"]["bookings"] == 3
    reset_id = done.json["result"]["reset_id"]
    assert client.get("/api/admin/vendors/7/data-resets", headers=ops_h).json["resets"][0]["id"] == reset_id
    assert client.get(f"/api/admin/vendors/7/data-resets/{reset_id}/backup", headers=ops_h).status_code == 403
    backup = client.get(f"/api/admin/vendors/7/data-resets/{reset_id}/backup", headers=owner_h)
    assert backup.status_code == 200 and len(backup.json["backup"]["tables"]["transactions"]["deleted"]) == 3
    assert client.get(f"/api/admin/vendors/8/data-resets/{reset_id}/backup", headers=owner_h).status_code == 404
