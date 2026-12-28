"""Super admin console: roles, sign-in, follow-ups, email setup and the console API.

Role mapping tests always run. The rest need a disposable PostgreSQL database in
ADMIN_CONSOLE_TEST_DATABASE_URL (for example postgresql+psycopg://postgres@/admin_test?host=/tmp/pg&port=5433).
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from services import admin_auth, admin_console
from services.admin_auth import AdminAuthError, can, permission_for

KEY = "k" * 40
STRONG = "Correct-Horse-42"


# --- roles (no database) ----------------------------------------------------------------

@pytest.mark.parametrize("method,path,expected", [
    ("GET", "/admin/vendors", None),
    ("GET", "/admin/payouts/eod", None),
    ("POST", "/admin/vendors/7/status", "cafes.write"),
    ("POST", "/admin/vendors/7/documents/verify", "cafes.write"),
    ("DELETE", "/admin/vendors/7", "cafes.delete"),
    ("DELETE", "/admin/vendors/7/team-access/staff/2", "cafes.write"),
    ("POST", "/admin/vendors/7/subscriptions/change", "money.write"),
    ("POST", "/admin/payouts/mark-paid", "money.write"),
    ("POST", "/admin/invoices", "money.write"),
    ("PUT", "/admin/payouts/settings", "settings.write"),
    ("PUT", "/admin/invoices/profile", "money.write"),
    ("PUT", "/admin/email/templates/document_reminder", "settings.write"),
    ("POST", "/admin/email/templates/document_reminder/preview", None),
    ("POST", "/admin/email/test", "settings.write"),
    ("PUT", "/admin/subscription-models", "money.write"),
    ("DELETE", "/admin/subscription-models/pro_plan", "money.write"),
    ("POST", "/admin/payouts/settings/test", "settings.write"),
    ("POST", "/admin/payouts/vendors/7/bank/verify", "money.write"),
    ("POST", "/admin/invoices/3/void", "money.write"),
    ("POST", "/admin/settlements/daily/settle", "money.write"),
    ("GET", "/admin/analytics/revenue", None),
    ("PATCH", "/admin/onboarding-leads/4", "cafes.write"),
    ("POST", "/admin/onboarding-leads/4/email", "cafes.write"),
    ("POST", "/admin/onboarding-leads/4/email/preview", None),
    ("PATCH", "/admin/winback/7", "cafes.write"),
    ("POST", "/admin/winback/bulk", "cafes.write"),
    ("POST", "/admin/winback/7/offer", "cafes.write"),
    ("POST", "/admin/winback/7/email/preview", None),
    ("PUT", "/admin/mail/templates/gamer.booking_confirmed/draft", "settings.write"),
    ("POST", "/admin/mail/templates/gamer.booking_confirmed/publish", "settings.write"),
    ("POST", "/admin/mail/test-send", "settings.write"),
    ("PUT", "/admin/mail/settings", "settings.write"),
    ("DELETE", "/admin/mail/suppressions", "settings.write"),
    ("POST", "/admin/mail/preview", None),
    ("GET", "/admin/mail/log", None),
    ("GET", "/admin/email/log", None),
    ("POST", "/admin/kiosk-releases", "settings.write"),
    ("PUT", "/admin/notification-context", "settings.write"),
    ("POST", "/admin/newsletters/send", "settings.write"),
    ("POST", "/collaborators", "cafes.write"),
    ("DELETE", "/products/0b6c4f7e-1111-4c1a-9e1e-0123456789ab", "cafes.write"),
    ("POST", "/games", "cafes.write"),
    ("POST", "/games/add-image", "cafes.write"),
    ("GET", "/collaborators", None),
    ("GET", "/admin/team-users", "team.manage"),
    ("GET", "/admin/audit", "audit.read"),
    ("POST", "/admin/auth/password", None),
    ("POST", "/admin/followups", "cafes.write"),
])
def test_permission_for(method, path, expected):
    assert permission_for(method, path) == expected


def test_role_descriptions_match_permissions():
    """Team access promises these; keep them true."""
    finance_areas = [("PUT", "/admin/subscription-models"), ("PUT", "/admin/invoices/profile"),
                     ("POST", "/admin/payouts/mark-paid"), ("POST", "/admin/vendors/7/subscriptions/change")]
    for method, path in finance_areas:
        assert can("finance", permission_for(method, path)), path
        assert not can("operations", permission_for(method, path)), path
    ops_areas = [("POST", "/admin/vendors/7/documents/verify"), ("PATCH", "/admin/onboarding-leads/4"),
                 ("PATCH", "/admin/winback/7"), ("POST", "/admin/followups"), ("POST", "/collaborators"), ("POST", "/games")]
    for method, path in ops_areas:
        assert can("operations", permission_for(method, path)), path
        assert not can("finance", permission_for(method, path)), path
    for method, path in finance_areas + ops_areas + [("PUT", "/admin/mail/settings"), ("PUT", "/admin/payouts/settings")]:
        assert not can("viewer", permission_for(method, path)), path
    for role in ("operations", "finance", "viewer"):
        assert not can(role, permission_for("PUT", "/admin/payouts/settings"))
        assert not can(role, permission_for("POST", "/admin/mail/templates/x/publish"))


@pytest.mark.parametrize("method,path,areas", [
    ("GET", "/admin/vendors", ("cafes",)),
    ("GET", "/admin/console/summary", ("cafes",)),
    ("POST", "/admin/payouts/mark-paid", ("cafes",)),
    ("POST", "/admin/app-offers", ("cafes",)),
    ("GET", "/admin/vouchers", ("cafes",)),
    ("POST", "/games", ("cafes",)),
    ("GET", "/admin/organizers/tournaments", ("tournaments",)),
    ("GET", "/admin/organizersx", ("cafes",)),
    ("GET", "/admin/live", ("streaming",)),
    ("PATCH", "/admin/live/settings", ("streaming",)),
    ("GET", "/admin/whatsapp/config", ("platform",)),
    ("POST", "/admin/tv-releases", ("platform",)),
    ("PUT", "/admin/mail/settings", ("platform",)),
    ("POST", "/admin/email/send", ("cafes",)),
    ("GET", "/admin/email/templates", ("platform", "cafes")),
    ("PUT", "/admin/email/templates/x", ("platform",)),
    ("GET", "/collaborators", ("marketplace",)),
    ("GET", "/admin/auth/me", None),
    ("GET", "/admin/team-users", None),
    ("GET", "/admin/audit", None),
])
def test_areas_for(method, path, areas):
    assert admin_auth.areas_for(method, path) == areas


def test_new_offer_and_voucher_permissions():
    assert permission_for("POST", "/admin/app-offers") == "settings.write"
    assert permission_for("POST", "/admin/app-offers/4/end") == "settings.write"
    assert permission_for("POST", "/admin/vouchers") == "money.write"
    assert permission_for("GET", "/admin/vouchers/gamers") is None


def test_roles():
    assert can("viewer", None) and not can("viewer", "cafes.write")
    assert can("operations", "cafes.write") and not can("operations", "money.write") and not can("operations", "cafes.delete")
    assert can("finance", "money.write") and not can("finance", "cafes.write")
    assert can("admin", "team.manage") and not can("admin", "team.owners")
    assert can("owner", "team.owners")


def test_render_fills_placeholders_and_drops_unknowns():
    out = admin_console.render({"subject": "Hi {{cafe_name}}", "body": "A {{ owner_name }}\n\n\n\nB {{missing}}"},
                               {"cafe_name": "Neon", "owner_name": "Asha"})
    assert out == {"subject": "Hi Neon", "body": "A Asha\n\nB"}


# --- database ---------------------------------------------------------------------------

SCHEMA = """
DROP TABLE IF EXISTS admin_email_log, admin_email_templates, admin_email_settings, admin_followups, admin_audit_log,
    admin_sessions, admin_users, onboarding_leads, documents, vendor_statuses, contact_info, vendor_accounts, vendors,
    subscriptions CASCADE;
DROP TYPE IF EXISTS subscriptionstatus;
CREATE TABLE vendor_accounts (id SERIAL PRIMARY KEY, email VARCHAR(255));
CREATE TABLE vendors (id INTEGER PRIMARY KEY, cafe_name TEXT, display_name VARCHAR(120), owner_name TEXT, account_id INTEGER, timing_id INTEGER, created_at TIMESTAMP DEFAULT now());
CREATE TABLE vendor_statuses (id SERIAL PRIMARY KEY, vendor_id INTEGER, status TEXT, updated_at TIMESTAMP DEFAULT now());
CREATE TABLE contact_info (id SERIAL PRIMARY KEY, parent_id INTEGER, parent_type TEXT, email TEXT, phone TEXT);
CREATE TABLE documents (id SERIAL PRIMARY KEY, vendor_id INTEGER, document_type TEXT, document_url TEXT DEFAULT '',
    status TEXT DEFAULT 'unverified', uploaded_at TIMESTAMP DEFAULT now());
CREATE TABLE onboarding_leads (id BIGSERIAL PRIMARY KEY, contact_name TEXT, email TEXT, cafe_name TEXT, status TEXT,
    created_at TIMESTAMPTZ DEFAULT now());
INSERT INTO vendor_accounts (id, email) VALUES (1, 'owner@live.test');
INSERT INTO vendors (id, cafe_name, owner_name, account_id, created_at) VALUES
  (1, 'Live Cafe', 'Lia', 1, now() - interval '30 days'),
  (2, 'Docs Cafe', 'Dev', NULL, now() - interval '2 days'),
  (3, 'Paused Cafe', 'Pat', NULL, now() - interval '60 days'),
  (4, 'Reupload Cafe', 'Ria', NULL, now() - interval '1 days');
INSERT INTO vendor_statuses (vendor_id, status, updated_at) VALUES
  (1, 'pending_verification', now() - interval '20 days'), (1, 'active', now() - interval '10 days'),
  (3, 'suspended', now()), (4, 'pending_verification', now());
INSERT INTO contact_info (parent_id, parent_type, email) VALUES (2, 'vendor', 'dev@docs.test'), (4, 'vendor', 'ria@re.test');
INSERT INTO documents (vendor_id, document_type, status, uploaded_at) VALUES
  (1, 'business_registration', 'verified', now() - interval '20 days'),
  (2, 'business_registration', 'unverified', now() - interval '2 days'),
  (2, 'owner_identification_proof', 'verified', now() - interval '2 days'),
  (4, 'tax_identification_number', 'rejected', now() - interval '1 days');
UPDATE vendors SET display_name = 'Docs Arena' WHERE id = 2;
UPDATE vendors SET display_name = '   ' WHERE id = 4;
INSERT INTO onboarding_leads (contact_name, email, cafe_name, status) VALUES ('Lee', 'lee@lead.test', 'Lead Cafe', 'in_progress');
"""


@pytest.fixture
def s(monkeypatch):
    url = os.getenv("ADMIN_CONSOLE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("ADMIN_CONSOLE_TEST_DATABASE_URL not configured")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql(SCHEMA)
    monkeypatch.setattr(admin_auth, "_tables_ready", False)
    session = Session(engine)
    yield session
    session.close()
    engine.dispose()


def owner(s):
    admin_auth.bootstrap_owner("Boss@Hash.test", "Bhanu", STRONG, session=s)
    return admin_auth.login("boss@hash.test", STRONG, session=s)


def test_bootstrap_only_once_and_login(s):
    assert admin_auth.user_count(session=s) == 0
    result = owner(s)
    assert result["user"]["role"] == "owner" and result["token"]
    with pytest.raises(AdminAuthError) as err:
        admin_auth.bootstrap_owner("x@hash.test", "Second Owner", STRONG, session=s)
    assert err.value.status == 409
    me = admin_auth.resolve_session(result["token"], session=s)
    assert me["email"] == "boss@hash.test" and "team.owners" in me["permissions"]
    admin_auth.logout(result["token"], session=s)
    assert admin_auth.resolve_session(result["token"], session=s) is None


def test_weak_password_rejected(s):
    with pytest.raises(AdminAuthError):
        admin_auth.bootstrap_owner("boss@hash.test", "Bhanu", "short1", session=s)
    with pytest.raises(AdminAuthError):
        admin_auth.bootstrap_owner("boss@hash.test", "Bhanu", "alllowercase123", session=s)


def test_lockout_after_five_failures(s):
    owner(s)
    for _ in range(5):
        with pytest.raises(AdminAuthError) as err:
            admin_auth.login("boss@hash.test", "Wrong-password-1", session=s)
        assert err.value.status == 401
    with pytest.raises(AdminAuthError) as err:
        admin_auth.login("boss@hash.test", STRONG, session=s)
    assert err.value.status == 429
    failures = s.execute(text("SELECT COUNT(*) FROM admin_audit_log WHERE action = 'auth.login_failed'")).scalar()
    assert failures == 5


def test_team_rules(s):
    boss = admin_auth.resolve_session(owner(s)["token"], session=s)
    ops = admin_auth.create_user(boss, {"email": "ops@hash.test", "name": "Ops Person", "role": "operations"}, session=s)
    assert ops["temporary_password"] and ops["must_change_password"]
    admin = admin_auth.create_user(boss, {"email": "admin@hash.test", "name": "Admin Person", "role": "admin", "password": STRONG}, session=s)
    assert "temporary_password" not in admin
    admin_user = admin_auth.resolve_session(admin_auth.login("admin@hash.test", STRONG, session=s)["token"], session=s)
    with pytest.raises(AdminAuthError):  # admins can't create owners
        admin_auth.create_user(admin_user, {"email": "o2@hash.test", "name": "Owner Two", "role": "owner"}, session=s)
    with pytest.raises(AdminAuthError):  # admins can't touch owners
        admin_auth.update_user(admin_user, boss["id"], {"is_active": False}, session=s)
    with pytest.raises(AdminAuthError):  # the last owner stays
        admin_auth.update_user(boss, boss["id"], {"role": "admin"}, session=s)
    with pytest.raises(AdminAuthError):
        admin_auth.create_user(boss, {"email": "OPS@hash.test", "name": "Dup", "role": "viewer"}, session=s)
    # Deactivating signs the member out.
    ops_token = admin_auth.login("ops@hash.test", ops["temporary_password"], session=s)["token"]
    admin_auth.update_user(admin_user, ops["id"], {"is_active": False}, session=s)
    assert admin_auth.resolve_session(ops_token, session=s) is None
    reset = admin_auth.update_user(admin_user, ops["id"], {"is_active": True, "reset_password": True}, session=s)
    assert admin_auth.login("ops@hash.test", reset["temporary_password"], session=s)["user"]["must_change_password"]


def test_change_password_signs_out_other_devices(s):
    first = owner(s)
    second = admin_auth.login("boss@hash.test", STRONG, session=s)
    me = admin_auth.resolve_session(first["token"], session=s)
    with pytest.raises(AdminAuthError):
        admin_auth.change_password(me, "nope", "Another-Pass-77", session=s)
    admin_auth.change_password(me, STRONG, "Another-Pass-77", session=s)
    assert admin_auth.resolve_session(first["token"], session=s) is not None
    assert admin_auth.resolve_session(second["token"], session=s) is None


def test_summary_and_queue(s):
    admin_auth.ensure_tables(s)
    summary = admin_console.summary(session=s)
    assert summary["cafes"] == {"total": 4, "live": 0, "hidden": 1, "active": 1, "onboarding": 2, "paused": 1, "rejected": 0, "new_7d": 2, "live_this_month": summary["cafes"]["live_this_month"]}
    assert summary["documents"] == {"cafes_to_review": 1, "documents_to_review": 1, "cafes_awaiting_reupload": 1}
    # With opening hours (and no subscriptions table, as the app treats it) the active cafe is live.
    s.execute(text("UPDATE vendors SET timing_id = 1"))
    assert admin_console.summary(session=s)["cafes"]["live"] == 1
    # Production stores the plan status as a Postgres enum: a cafe needs an effective plan to be live.
    s.execute(text("CREATE TYPE subscriptionstatus AS ENUM ('trialing', 'active', 'past_due', 'canceled', 'expired')"))
    s.execute(text("CREATE TABLE subscriptions (id SERIAL PRIMARY KEY, vendor_id INTEGER, status subscriptionstatus NOT NULL, "
                   "current_period_start TIMESTAMPTZ NOT NULL DEFAULT now(), current_period_end TIMESTAMPTZ NOT NULL, "
                   "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
    assert admin_console.summary(session=s)["cafes"]["live"] == 0
    s.execute(text("INSERT INTO subscriptions (vendor_id, status, current_period_end) "
                   "SELECT vendor_id, 'active', now() + interval '30 days' FROM vendor_statuses WHERE status = 'active'"))
    assert admin_console.summary(session=s)["cafes"]["live"] == 1
    s.execute(text("DROP TABLE subscriptions; DROP TYPE subscriptionstatus"))
    # An older, replaced upload of the same document type does not count again.
    s.execute(text("INSERT INTO documents (vendor_id, document_type, status, uploaded_at) "
                   "SELECT vendor_id, document_type, 'rejected', uploaded_at - interval '30 days' FROM documents WHERE vendor_id = 2"))
    assert admin_console.summary(session=s)["documents"] == {"cafes_to_review": 1, "documents_to_review": 1, "cafes_awaiting_reupload": 1}
    assert summary["leads"]["open"] == 1
    queue = admin_console.verification_queue(1, 20, "needs_review", session=s)
    assert [c["vendor_id"] for c in queue["cafes"]] == [2] and queue["cafes"][0]["documents_to_review"] == 1
    assert [c["vendor_id"] for c in admin_console.verification_queue(1, 20, "awaiting_reupload", session=s)["cafes"]] == [4]
    assert {c["vendor_id"] for c in admin_console.verification_queue(1, 20, "all", session=s)["cafes"]} == {2, 4}
    assert admin_console.verification_queue(1, 20, "all", search="docs", session=s)["pagination"]["total"] == 1
    # The display name a cafe set in its dashboard is returned and searchable; blank means unset.
    names = {c["vendor_id"]: c["display_name"] for c in admin_console.verification_queue(1, 20, "all", session=s)["cafes"]}
    assert names == {2: "Docs Arena", 4: None}
    assert [c["vendor_id"] for c in admin_console.verification_queue(1, 20, "all", search="arena", session=s)["cafes"]] == [2]
    assert {c["vendor_id"]: c["display_name"] for c in admin_console.recent_cafes(session=s)}[2] == "Docs Arena"
    with pytest.raises(AdminAuthError):
        admin_console.verification_queue(1, 20, "nope", session=s)


def test_followups_lifecycle(s):
    admin_auth.ensure_tables(s)
    f = admin_console.create_followup("boss@hash.test", {"vendor_id": 2, "kind": "document", "title": "Chase licence", "due_at": "2020-01-01"}, session=s)
    assert f["cafe_name"] == "Docs Cafe" and f["display_name"] == "Docs Arena" and f["status"] == "open"
    assert admin_console.list_followups(search="arena", session=s)["pagination"]["total"] == 1
    assert datetime.fromisoformat(f["due_at"]).astimezone(timezone.utc).hour == 13  # 6:30 PM IST
    assert admin_console.list_followups(due="overdue", session=s)["pagination"]["total"] == 1
    snoozed = admin_console.update_followup("boss@hash.test", f["id"], {"action": "snooze", "days": 3}, session=s)
    assert datetime.fromisoformat(snoozed["due_at"]) > datetime.now(timezone.utc) + timedelta(days=2)
    assert admin_console.list_followups(due="upcoming", session=s)["pagination"]["total"] == 1
    done = admin_console.update_followup("boss@hash.test", f["id"], {"action": "done"}, session=s)
    assert done["status"] == "done" and done["completed_by"] == "boss@hash.test"
    assert admin_console.list_followups(status="done", session=s)["pagination"]["total"] == 1
    with pytest.raises(AdminAuthError):
        admin_console.create_followup("x", {"vendor_id": 999, "title": "Nope"}, session=s)
    # One open document follow-up per cafe.
    a = admin_console.open_document_followup(4, "boss@hash.test", "Re-upload tax id", session=s)
    b = admin_console.open_document_followup(4, "boss@hash.test", "Again", "new note", session=s)
    assert a == b
    assert admin_console.close_document_followups(4, "boss@hash.test", session=s) == 1


def test_templates_and_sending(s):
    admin_auth.ensure_tables(s)
    sent = []
    fake = lambda subject, body, to, settings: sent.append((subject, body, to, settings["effective_sender_email"]))
    with pytest.raises(AdminAuthError):
        admin_console.update_template("boss", "document_reminder", {"subject": "Hi {{nope}}", "body": "x" * 20}, session=s)
    admin_console.update_template("boss", "document_reminder", {"subject": "Docs for {{cafe_name}}", "body": "Hi {{owner_name}}\n\n{{pending_documents}}"}, session=s)
    admin_console.update_email_settings("boss", {"sender_email": "ops@hashforgamers.co.in", "sender_name": "Hash Ops"}, session=s)
    f = admin_console.create_followup("boss", {"vendor_id": 2, "kind": "document", "title": "Chase"}, session=s)
    result = admin_console.send_followup_reminder("boss", f["id"], {}, session=s, sender=fake)
    assert result["sent_to"] == "dev@docs.test"
    subject, body, to, sender = sent[0]
    assert subject == "Docs for Docs Cafe" and "Business Registration (under review)" in body and sender == "ops@hashforgamers.co.in"
    assert admin_console.get_followup(f["id"], s)["reminder_count"] == 1
    assert admin_console.email_log(session=s)["emails"][0]["status"] == "sent"
    # Failures are logged and reported.
    def broken(*_):
        raise RuntimeError("smtp down")
    with pytest.raises(AdminAuthError):
        admin_console.send_template("general_followup", vendor_id=2, session=s, sender=broken)
    assert admin_console.email_log(session=s)["emails"][0]["status"] == "failed"
    # Reset goes back to the default.
    assert not admin_console.update_template("boss", "document_reminder", {"reset": True}, session=s)["customized"]
    timeline = admin_console.vendor_timeline(2, session=s)
    assert {t["type"] for t in timeline} == {"followup", "email"}


def test_auto_reminders(s):
    admin_auth.ensure_tables(s)
    sent = []
    fake = lambda subject, body, to, settings: sent.append(to)
    f = admin_console.create_followup("boss", {"vendor_id": 2, "kind": "document", "title": "Chase", "due_at": "2020-01-01"}, session=s)
    admin_console.create_followup("boss", {"vendor_id": 3, "kind": "document", "title": "No email", "due_at": "2020-01-01"}, session=s)
    assert admin_console.run_auto_reminders(session=s, sender=fake)["enabled"] is False
    admin_console.update_email_settings("boss", {"auto_reminders_enabled": True, "reminder_interval_days": 2, "max_reminders": 2}, session=s)
    first = admin_console.run_auto_reminders(session=s, sender=fake)
    assert first["sent"] == 1 and first["failed"] == 1 and sent == ["dev@docs.test"]
    assert admin_console.run_auto_reminders(session=s, sender=fake)["considered"] == 0  # interval not passed
    s.execute(text("UPDATE admin_followups SET last_reminder_at = now() - interval '3 days'"))
    s.commit()
    admin_console.run_auto_reminders(session=s, sender=fake)
    assert admin_console.get_followup(f["id"], s)["reminder_count"] == 2
    s.execute(text("UPDATE admin_followups SET last_reminder_at = now() - interval '3 days'"))
    s.commit()
    assert admin_console.run_auto_reminders(session=s, sender=fake)["considered"] == 0  # max reached


# --- HTTP: the key, the session and roles together --------------------------------------

@pytest.fixture
def client(s, monkeypatch):
    from controllers import admin_console_controller, super_admin_controller
    from db.extensions import db

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ["ADMIN_CONSOLE_TEST_DATABASE_URL"]
    db.init_app(app)
    app.register_blueprint(super_admin_controller.super_admin_bp, url_prefix="/api")
    app.register_blueprint(admin_console_controller.admin_console_bp, url_prefix="/api")
    monkeypatch.setenv("SUPER_ADMIN_API_KEY", KEY)
    with app.app_context():
        yield app.test_client()
        db.session.remove()
        db.engine.dispose()


def test_http_flow(client):
    h = {"x-admin-key": KEY}
    assert client.get("/api/admin/auth/status").status_code == 401
    assert client.get("/api/admin/auth/status", headers=h).json["needs_bootstrap"] is True
    boot = client.post("/api/admin/auth/bootstrap", headers=h, json={"email": "boss@hash.test", "name": "Bhanu", "password": STRONG})
    assert boot.status_code == 201
    owner_h = {**h, "X-Admin-Session": boot.json["token"]}
    assert client.get("/api/admin/auth/me", headers=owner_h).json["user"]["role"] == "owner"
    assert client.get("/api/admin/auth/me", headers={**h, "X-Admin-Session": "bogus"}).status_code == 401
    viewer = client.post("/api/admin/team-users", headers=owner_h, json={"email": "v@hash.test", "name": "View Only", "role": "viewer"}).json["user"]
    login = client.post("/api/admin/auth/login", headers=h, json={"email": "v@hash.test", "password": viewer["temporary_password"]})
    viewer_h = {**h, "X-Admin-Session": login.json["token"]}
    assert client.get("/api/admin/console/summary", headers=viewer_h).status_code == 200
    denied = client.post("/api/admin/followups", headers=viewer_h, json={"vendor_id": 2, "title": "Nope"})
    assert denied.status_code == 403 and denied.json["code"] == "forbidden"
    assert client.get("/api/admin/team-users", headers=viewer_h).status_code == 403
    created = client.post("/api/admin/followups", headers=owner_h, json={"vendor_id": 2, "title": "Call owner", "kind": "general", "channel": "call"})
    assert created.status_code == 201
    queue = client.get("/api/admin/verification/queue?per_page=5", headers=viewer_h).json
    audit = client.get("/api/admin/audit", headers=owner_h).json["entries"]
    assert any(e["action"] == "POST /admin/followups" and e["actor_email"] == "boss@hash.test" for e in audit)
    assert not any(e["action"].startswith("POST /admin/followups") and e["status_code"] == 403 and e["actor_email"] == "v@hash.test" for e in audit)
    # Key-only callers (cron, other services) still work without a session.
    assert client.get("/api/admin/followups", headers=h).status_code == 200


def test_members_can_be_limited_to_some_areas(client, s):
    boss = admin_auth.resolve_session(owner(s)["token"], session=s)
    base = {"email": "tara@hash.in", "name": "Tara", "role": "admin", "password": STRONG}
    for bad in ([], ["cafe"], "cafes", [["cafes"]]):
        with pytest.raises(AdminAuthError):
            admin_auth.create_user(boss, {**base, "areas": bad}, session=s)
        s.rollback()
    tara = admin_auth.create_user(boss, {**base, "areas": ["streaming", "tournaments"]}, session=s)
    assert tara["areas"] == ["tournaments", "streaming"]
    # An admin limited to some areas can't see the team or the audit log, which cover every area.
    assert "settings.write" in tara["permissions"] and not {"team.manage", "audit.read"} & set(tara["permissions"])
    head = {"x-admin-key": KEY, "X-Admin-Session": admin_auth.login("tara@hash.in", STRONG, session=s)["token"]}
    refused = client.get("/api/admin/console/summary", headers=head)
    assert refused.status_code == 403 and refused.json["code"] == "area_forbidden"
    for path in ("/api/admin/team-users", "/api/admin/audit"):
        assert client.get(path, headers=head).json["code"] == "forbidden"
    me = client.get("/api/admin/auth/me", headers=head).json
    assert me["user"]["areas"] == ["tournaments", "streaming"] and [a["id"] for a in me["areas"]] == list(admin_auth.AREAS)
    # Adding cafes opens it on the very next request; every area is stored as "all".
    admin_auth.update_user(boss, tara["id"], {"areas": ["cafes", "tournaments"]}, session=s)
    assert client.get("/api/admin/console/summary", headers=head).status_code == 200
    assert admin_auth.update_user(boss, tara["id"], {"areas": list(admin_auth.AREAS)}, session=s)["areas"] is None
    assert client.get("/api/admin/team-users", headers=head).status_code == 200
    # Nobody changes their own areas, and owners always have everything.
    tara_now = admin_auth.resolve_session(head["X-Admin-Session"], session=s)
    with pytest.raises(AdminAuthError):
        admin_auth.update_user(tara_now, tara["id"], {"areas": ["cafes"]}, session=s)
    s.rollback()
    admin_auth.update_user(boss, tara["id"], {"areas": ["cafes"]}, session=s)
    assert admin_auth.update_user(boss, tara["id"], {"role": "owner"}, session=s)["areas"] is None
