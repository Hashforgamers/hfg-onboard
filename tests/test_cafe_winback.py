"""Cafe win-back pipeline: filters, scoring, promo codes and (optionally) PostgreSQL behaviour.

The PostgreSQL tests use ONBOARDING_LEADS_TEST_DATABASE_URL (a disposable database), like
test_lead_pipeline.py. They build minimal vendors / statuses / plans / documents tables.
"""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine, text

from controllers import cafe_winback_controller as controller
from services import cafe_winback as winback
from services import lead_pipeline as pipeline

ME = {'email': 'asha@hashforgamers.com', 'name': 'Asha'}
SQL_DIR = Path(__file__).resolve().parents[1] / 'sql'


# --- pure functions ---------------------------------------------------------------------------

def test_parse_filters():
    filters, error = winback.parse_filters({'stage': 'open', 'owner': 'me', 'due': 'overdue', 'left': 'plan_ended',
                                            'per_page': '999', 'sort': 'follow_up'}, ME['email'])
    assert error is None and filters['owner'] == ME['email'] and filters['per_page'] == winback.MAX_PER_PAGE
    assert winback.parse_filters({'stage': 'won'})[1] == 'Invalid stage'
    assert winback.parse_filters({'left': 'bored'})[1] == 'Invalid left reason'
    assert winback.parse_filters({'sort': 'random'})[1] == 'Invalid sort'
    assert winback.parse_filters({'owner': 'me'}, 'super_admin')[1]


def test_score_prefers_recent_paying_reachable_cafes():
    now = datetime.now(timezone.utc)
    best = winback.winback_score({'plan_amount': 999, 'churned_at': now - timedelta(days=10), 'phone': '9', 'email': 'a@b.c',
                                  'timing_id': 1, 'docs_total': 4, 'docs_verified': 4, 'docs_unrecorded': 0, 'stage': 'interested'})
    stale = winback.winback_score({'plan_amount': 1, 'plan_status': 'expired', 'churned_at': now - timedelta(days=400)})
    assert best == 100 and stale == 10
    assert winback.winback_score({'plan_amount': 999, 'churned_at': now, 'phone': '9', 'stage': 'not_interested'}) == 15
    # Approvals with no reviewer recorded do not count as checked documents.
    unchecked = winback.winback_score({'docs_total': 4, 'docs_verified': 4, 'docs_unrecorded': 4})
    assert unchecked == 0


def test_promo_code_round_trip():
    offer = winback._parse_offer({'package_code': 'grow', 'price': '499', 'period_days': 30, 'valid_days': 7, 'list_price': 999})
    code = winback.winback_promo_code(offer)
    assert code == 'winback:grow:499:30' and len(code) <= 64
    assert winback.parse_winback_promo_code(code) == ('grow', 499, 30)
    assert winback.parse_winback_promo_code('package:grow') is None
    assert winback.parse_winback_promo_code('winback:grow:abc:30') is None
    assert winback.parse_winback_promo_code('winback:grow:499:3') is None
    with pytest.raises(pipeline.PipelineError):
        winback._parse_offer({'package_code': 'grow', 'price': -1})
    with pytest.raises(pipeline.PipelineError):
        winback._parse_offer({'package_code': 'Grow Plan!', 'price': 10})
    ctx = winback._offer_context(offer, 'https://x/claim', 'o@x.in')
    assert ctx['offer_price'] == '₹499' and ctx['saving'] == '50% off' and ctx['offer_period'] == '30 days'
    assert winback._offer_context(dict(offer, price=0, list_price=None), 'u', '')['offer_price'] == 'Free'


def test_winback_templates_are_registered():
    templates = {t['key']: t for t in winback.list_email_templates()}
    assert {'winback.we_miss_you', 'winback.missed_call', 'winback.comeback_offer',
            'winback.documents_needed', 'winback.personal_note'} <= set(templates)
    assert templates['winback.comeback_offer']['action'] and not templates['winback.we_miss_you']['action']
    with pytest.raises(pipeline.PipelineError):
        winback._check_template('winback.comeback_offer')


# --- endpoints ----------------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(controller.cafe_winback_bp, url_prefix='/api')
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'k' * 40)
    monkeypatch.setattr(controller.db, 'session', SimpleNamespace(commit=lambda: None, rollback=lambda: None))
    return app.test_client()


def test_endpoints_explain_missing_migration(client, monkeypatch):
    monkeypatch.setattr(winback, 'winback_ready', lambda *a, **k: False)
    response = client.get('/api/admin/winback', headers={'x-admin-key': 'k' * 40})
    assert response.status_code == 503 and response.json['code'] == 'migration_required'
    assert client.get('/api/admin/winback').status_code == 401


def test_errors_become_json(client, monkeypatch):
    monkeypatch.setattr(winback, 'winback_ready', lambda *a, **k: True)

    def boom(vendor_id, data, actor):
        raise pipeline.PipelineError('Give a reason when marking a cafe not interested')
    monkeypatch.setattr(winback, 'update_cafe', boom)
    response = client.patch('/api/admin/winback/7', json={'stage': 'not_interested'}, headers={'x-admin-key': 'k' * 40})
    assert response.status_code == 400 and 'reason' in response.json['message']
    response = client.get('/api/admin/winback?stage=nope', headers={'x-admin-key': 'k' * 40})
    assert response.status_code == 400


# --- PostgreSQL ---------------------------------------------------------------------------------

SCHEMA = """
DROP TABLE IF EXISTS cafe_winback_activities, cafe_winbacks, vendor_promotion_tokens, cafe_requests, documents,
  subscriptions, packages, vendor_statuses, physical_address, contact_info, vendors CASCADE;
CREATE TABLE vendors (id SERIAL PRIMARY KEY, cafe_name VARCHAR(255), owner_name VARCHAR(255), timing_id INTEGER,
  created_at TIMESTAMP DEFAULT (now() AT TIME ZONE 'UTC'));
CREATE TABLE contact_info (id SERIAL PRIMARY KEY, email VARCHAR(255), phone VARCHAR(50), parent_id INTEGER, parent_type VARCHAR(50));
CREATE TABLE physical_address (id SERIAL PRIMARY KEY, "addressLine2" VARCHAR(255), state VARCHAR(100), is_active BOOLEAN DEFAULT TRUE,
  parent_id INTEGER, parent_type VARCHAR(50));
CREATE TABLE vendor_statuses (id SERIAL PRIMARY KEY, vendor_id INTEGER, status VARCHAR(40), updated_at TIMESTAMP);
CREATE TABLE packages (id SERIAL PRIMARY KEY, code VARCHAR(40), name VARCHAR(80));
CREATE TABLE subscriptions (id SERIAL PRIMARY KEY, vendor_id INTEGER, package_id INTEGER, status VARCHAR(20), unit_amount NUMERIC, external_ref VARCHAR(64),
  current_period_start TIMESTAMPTZ, current_period_end TIMESTAMPTZ, created_at TIMESTAMPTZ DEFAULT now());
CREATE TABLE documents (id SERIAL PRIMARY KEY, vendor_id INTEGER REFERENCES vendors(id), document_type VARCHAR(100),
  document_url VARCHAR(500) DEFAULT 'x', status VARCHAR(20) DEFAULT 'unverified', uploaded_at TIMESTAMP DEFAULT now());
CREATE TABLE cafe_requests (id BIGSERIAL PRIMARY KEY, vendor_id INTEGER, document_id INTEGER, kind VARCHAR(30), message TEXT,
  status VARCHAR(20) DEFAULT 'open', created_at TIMESTAMPTZ DEFAULT now());
CREATE TABLE vendor_promotion_tokens (id BIGSERIAL PRIMARY KEY, vendor_id INTEGER, promo_code VARCHAR(64), token_hash VARCHAR(128),
  recipient_email VARCHAR(255), login_email VARCHAR(255), sent_by VARCHAR(128), sent_at TIMESTAMPTZ, expires_at TIMESTAMPTZ,
  used_at TIMESTAMPTZ);
INSERT INTO packages (id, code, name) VALUES (1, 'grow', 'Grow Plan');
"""


@pytest.fixture
def pg():
    url = os.getenv('ONBOARDING_LEADS_TEST_DATABASE_URL')
    if not url:
        pytest.skip('ONBOARDING_LEADS_TEST_DATABASE_URL not configured')
    engine = create_engine(url)
    connection = engine.connect()
    connection.execute(text(SCHEMA))
    connection.execute(text((SQL_DIR / '20261205_cafe_winback.sql').read_text()))
    connection.commit()
    winback._ready_cache.update(ok=False, checked=0.0)
    winback._sync_cache['at'] = 0.0
    winback._review_cols['ok'] = None
    assert winback.winback_ready(connection, force=True)
    yield connection
    connection.rollback()
    connection.close()
    engine.dispose()


def cafe(pg, name, status='active', timing=1, plan=None, docs=0, verified=0, reviewed=False, phone='9876543210', days_ago=20):
    vid = pg.execute(text('INSERT INTO vendors (cafe_name, owner_name, timing_id) VALUES (:n, :o, :t) RETURNING id'),
                     {'n': name, 'o': f'{name} Owner', 't': timing}).scalar_one()
    pg.execute(text("INSERT INTO contact_info (email, phone, parent_id, parent_type) VALUES (:e, :p, :v, 'vendor')"),
               {'e': f'{name.lower()}@example.test', 'p': phone, 'v': vid})
    pg.execute(text("INSERT INTO physical_address (\"addressLine2\", state, parent_id, parent_type) VALUES ('Pune', 'MH', :v, 'vendor')"), {'v': vid})
    pg.execute(text("INSERT INTO vendor_statuses (vendor_id, status, updated_at) VALUES (:v, :s, now() - interval '30 days')"),
               {'v': vid, 's': status})
    if plan:
        status_, amount, ends_in = plan
        pg.execute(text("""INSERT INTO subscriptions (vendor_id, package_id, status, unit_amount, current_period_start, current_period_end)
                           VALUES (:v, 1, :s, :a, now() - interval '60 days', now() + make_interval(days => :d))"""),
                   {'v': vid, 's': status_, 'a': amount, 'd': ends_in})
    for i in range(docs):
        pg.execute(text("""INSERT INTO documents (vendor_id, document_type, status, reviewed_by, reviewed_at)
                           VALUES (:v, :t, :s, :rb, CASE WHEN :rb2 THEN now() END)"""),
                   {'v': vid, 't': ['owner_proof', 'gst', 'pan', 'business_proof'][i], 's': 'verified' if i < verified else 'unverified',
                    'rb': 'bhanu@hashforgamers.com' if reviewed and i < verified else None, 'rb2': bool(reviewed and i < verified)})
    pg.commit()
    return vid


def listing(pg, **args):
    filters, error = winback.parse_filters(args, ME['email'])
    assert error is None, error
    return winback.list_cafes(filters, session=pg)


def test_pg_candidates_and_left_reasons(pg):
    ended = cafe(pg, 'Vasai', plan=('active', 299, -27), docs=4, verified=4)
    no_plan = cafe(pg, 'Gamerz', docs=4, verified=4, reviewed=True)
    suspended = cafe(pg, 'Turbo', status='suspended', plan=('active', 999, 10))
    live = cafe(pg, 'LiveOne', plan=('active', 999, 10))
    pending = cafe(pg, 'Pending', status='pending_verification')
    no_hours = cafe(pg, 'NoHours', timing=None, plan=('active', 999, 10))

    data = listing(pg, per_page='50')
    by_id = {c['vendor_id']: c for c in data['cafes']}
    assert set(by_id) == {ended, no_plan, suspended, no_hours}
    assert live not in by_id and pending not in by_id
    assert by_id[ended]['left_reason'] == 'plan_ended' and by_id[ended]['churned_days'] in (26, 27)
    assert by_id[no_plan]['left_reason'] == 'no_plan' and by_id[suspended]['left_reason'] == 'suspended'
    assert by_id[no_hours]['left_reason'] == 'no_hours'
    # 4/4 "verified" with no reviewer recorded is flagged.
    assert by_id[ended]['docs_verified'] == 4 and by_id[ended]['docs_unrecorded'] == 4
    assert by_id[no_plan]['docs_unrecorded'] == 0
    assert data['stage_counts']['identified'] == 4 and all(c['stage'] == 'identified' for c in data['cafes'])
    assert listing(pg, left='suspended')['total'] == 1
    assert listing(pg, search=str(ended))['cafes'][0]['vendor_id'] == ended
    assert listing(pg, search='9876543210')['total'] == 4


def test_pg_touch_stage_owner_followup(pg):
    vid = cafe(pg, 'Vasai', plan=('active', 299, -27))
    with pytest.raises(pipeline.PipelineError, match='not found'):
        winback.update_cafe(999999, {'priority': 'high'}, ME, session=pg)
    got = winback.add_activity(vid, {'type': 'call', 'outcome': 'connected', 'body': 'Owner open to coming back',
                                     'next_follow_up_at': (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}, ME, session=pg)
    assert got['stage'] == 'contacted' and got['tracked']
    assert [a['type'] for a in got['activities']][:2] == ['stage_change', 'call']
    assert listing(pg, due='overdue')['total'] == 1

    with pytest.raises(pipeline.PipelineError, match='reason'):
        winback.update_cafe(vid, {'stage': 'not_interested'}, ME, session=pg)
    got = winback.update_cafe(vid, {'stage': 'interested', 'churn_reason': 'Too expensive', 'churn_note': 'Paid 299, wanted 199',
                                    'assign_to_me': True, 'priority': 'high'}, ME, session=pg)
    assert got['stage'] == 'interested' and got['churn_reason'] == 'Too expensive' and got['owner_email'] == ME['email']
    assert listing(pg, owner='me')['total'] == 1 and listing(pg, churn_reason='Too expensive')['total'] == 1
    got = winback.update_cafe(vid, {'stage': 'not_interested', 'lost_reason': 'Cafe closed'}, ME, session=pg)
    assert got['lost_reason'] == 'Cafe closed' and got['next_follow_up_at'] is None

    other = cafe(pg, 'Gear')
    assert winback.bulk_update({'vendor_ids': [vid, other], 'assign_to_me': True}, ME, session=pg) == 2
    assert listing(pg, owner='me')['total'] == 2


def test_pg_reactivation_sync_and_stats(pg):
    vid = cafe(pg, 'Vasai', plan=('active', 299, -27))
    cafe(pg, 'Gear')
    winback.update_cafe(vid, {'stage': 'offer_sent'}, ME, session=pg)
    pg.execute(text("""INSERT INTO subscriptions (vendor_id, package_id, status, unit_amount, current_period_start, current_period_end, created_at)
                       VALUES (:v, 1, 'active', 499, now() - interval '1 hour', now() + interval '30 days', now())"""), {'v': vid})
    pg.commit()
    assert winback.sync_reactivations(session=pg, force=True) == [vid]
    assert winback.sync_reactivations(session=pg, force=True) == []
    got = winback.get_cafe(vid, session=pg)
    assert got['stage'] == 'reactivated' and got['live_in_app'] and got['reactivated_at']
    assert all(item['ok'] for item in got['readiness'] if item['key'] in ('hours', 'plan', 'status'))
    s = winback.stats({}, session=pg)
    assert s['kpis']['total'] == 2 and s['kpis']['reactivated'] == 1 and s['kpis']['reactivated_this_month'] == 1
    assert s['kpis']['win_back_rate'] == 0.5 and s['kpis']['recovered_amount'] == 499.0
    assert {r['stage']: r['count'] for r in s['by_stage']}['identified'] == 1
    assert len(s['trend']) == 12 and s['trend'][-1]['reactivated'] == 1


def test_pg_documents_recheck(pg, monkeypatch):
    from services import hash_mail
    monkeypatch.setattr(hash_mail, '_query', lambda *a, **k: [])
    sent = []
    monkeypatch.setattr(hash_mail, 'send_template', lambda key, to, ctx, **kw: sent.append((key, to, ctx)) or True)
    vid = cafe(pg, 'Vasai', plan=('active', 299, -27), docs=4, verified=4)
    monkeypatch.setattr(winback, '_recipient', lambda session, v: (SimpleNamespace(owner_name='Sahil Trivedi', cafe_name='Vasai'),
                                                                  'vasai@example.test', 'vasai@example.test'))
    with Flask(__name__).app_context():
        with pytest.raises(pipeline.PipelineError, match='what is wrong'):
            winback.recheck_documents(vid, {'mode': 'reupload', 'reason': 'x'}, ME, session=pg)
        got = winback.recheck_documents(vid, {'mode': 'review'}, ME, session=pg)
        assert got['stage'] == 'reverifying' and got['docs_verified'] == 0
        assert {d['status'] for d in got['documents']} == {'unverified'}

        doc = got['documents'][0]['id']
        got = winback.recheck_documents(vid, {'mode': 'reupload', 'document_ids': [doc], 'reason': 'GST certificate is for another business'},
                                        ME, session=pg)
        rejected = next(d for d in got['documents'] if d['id'] == doc)
        assert rejected['status'] == 'rejected' and rejected['reviewed_by'] == ME['email']
        assert pg.execute(text('SELECT count(*) FROM cafe_requests WHERE vendor_id = :v'), {'v': vid}).scalar() == 1
        assert sent[-1][0] == 'winback.documents_needed' and sent[-1][2]['documents'] and 'another business' in sent[-1][2]['reason']
        with pytest.raises(pipeline.PipelineError):
            winback.recheck_documents(vid, {'mode': 'reupload', 'document_ids': [123456], 'reason': 'wrong file'}, ME, session=pg)


def test_pg_offer_and_claim_log(pg, monkeypatch):
    from services import hash_mail
    from services.super_admin_service import SuperAdminService
    monkeypatch.setattr(hash_mail, '_query', lambda *a, **k: [])
    sent = []
    monkeypatch.setattr(hash_mail, 'send_template', lambda key, to, ctx, **kw: sent.append((key, to, ctx)) or True)
    monkeypatch.setattr(SuperAdminService, '_ensure_promotion_token_table', staticmethod(lambda: None))
    vid = cafe(pg, 'Vasai', plan=('active', 299, -27))
    monkeypatch.setattr(winback, '_recipient', lambda session, v: (SimpleNamespace(owner_name='Sahil', cafe_name='Vasai'),
                                                                  'vasai@example.test', 'login@example.test'))
    with Flask(__name__).app_context():
        got = winback.send_offer(vid, {'package_code': 'grow', 'plan_name': 'Grow', 'price': 149, 'list_price': 299,
                                       'period_days': 30, 'valid_days': 7, 'message': 'Half price to say sorry'}, ME, session=pg)
        assert got['stage'] == 'offer_sent' and got['offer']['price'] == 149 and got['offer_sent_at']
        key, to, ctx = sent[-1]
        assert key == 'winback.comeback_offer' and to == ['vasai@example.test'] and ctx['saving'] == '50% off'
        assert '/api/promotions/early-onboard/claim?token=' in ctx['claim_url']
        assert pg.execute(text('SELECT promo_code FROM vendor_promotion_tokens WHERE vendor_id = :v'), {'v': vid}).scalar() == 'winback:grow:149:30'
        offer = next(a for a in got['activities'] if a['type'] == 'offer')
        assert offer['outcome'] == 'sent' and 'Grow' in offer['body'] or 'Grow' in offer['meta']['summary']

        winback.mark_offer_claimed(vid, 'grow', session=pg)
        got = winback.get_cafe(vid, session=pg)
        assert got['offer_claimed_at'] and got['activities'][0]['outcome'] == 'claimed'
    assert winback.stats({}, session=pg)['kpis']['offers_claimed'] == 1


def test_pg_document_review_audit(pg):
    vid = cafe(pg, 'Vasai', docs=2)
    ids = [r[0] for r in pg.execute(text('SELECT id FROM documents WHERE vendor_id = :v'), {'v': vid})]
    assert winback.record_document_review(pg, vid, ids, 'bhanu@hashforgamers.com')
    assert {r[0] for r in pg.execute(text('SELECT reviewed_by FROM documents WHERE vendor_id = :v'), {'v': vid})} == {'bhanu@hashforgamers.com'}
    assert winback.record_document_review(pg, vid, ids[:1], None)
    rows = dict(pg.execute(text('SELECT id, reviewed_at FROM documents WHERE vendor_id = :v'), {'v': vid}).all())
    assert rows[ids[0]] is None and rows[ids[1]] is not None


def test_pg_parked_cafes_wait_for_interest(pg):
    old_lost = cafe(pg, 'OldLost', status='suspended', docs=4)
    fresh = cafe(pg, 'Fresh', timing=None, docs=4)              # activated last week, still setting up
    interested = cafe(pg, 'Keen', status='suspended', docs=4)
    contacted = cafe(pg, 'Called', status='suspended', docs=4)
    live = cafe(pg, 'LiveOne', plan=('active', 999, 10), docs=4)
    pg.execute(text("UPDATE vendors SET created_at = created_at - interval '200 days' WHERE id <> :f"), {'f': fresh})
    pg.execute(text("INSERT INTO cafe_winbacks (vendor_id, stage) VALUES (:a, 'interested'), (:b, 'contacted')"),
               {'a': interested, 'b': contacted})
    pg.commit()
    parked = set(winback.parked_vendor_ids(pg))
    assert parked == {old_lost, contacted}
    assert fresh not in parked and interested not in parked and live not in parked


# --- paid again ---------------------------------------------------------------------------------

def pay(pg, vid, amount, ref, days_ago=0):
    pg.execute(text("UPDATE subscriptions SET status = 'expired' WHERE vendor_id = :v"), {'v': vid})
    pg.execute(text("""INSERT INTO subscriptions (vendor_id, package_id, status, unit_amount, external_ref, current_period_start, current_period_end, created_at)
                       VALUES (:v, 1, 'active', :a, :r, now() - make_interval(days => :d), now() + interval '30 days', now() - make_interval(days => :d))"""),
               {'v': vid, 'a': amount, 'r': ref, 'd': days_ago})
    pg.commit()


def sync(pg):
    return winback.sync_reactivations(session=pg, force=True), winback.sync_paid(session=pg, force=True)


@pytest.fixture
def paid_pg(pg):
    pg.execute(text("CREATE TABLE IF NOT EXISTS onboarding_leads (id INTEGER, stage VARCHAR(20))"))
    pg.commit()
    pg.exec_driver_sql((SQL_DIR / '20261223_paid_stage.sql').read_text())
    pg.commit()
    yield pg
    pg.rollback()
    pg.execute(text('DROP TABLE onboarding_leads'))
    pg.commit()


def test_pg_paid_again_needs_a_new_payment(paid_pg):
    pg = paid_pg
    vid = cafe(pg, 'Vasai')
    pay(pg, vid, 299, 'pay_old', days_ago=90)
    pg.execute(text("UPDATE subscriptions SET current_period_end = now() - interval '60 days'"))
    pg.commit()
    winback.update_cafe(vid, {'stage': 'offer_sent'}, ME, session=pg)
    assert sync(pg) == ([], [])

    pay(pg, vid, 499, 'super_admin_dashboard')  # offer claimed: running plan, no money collected
    assert sync(pg) == ([vid], [])
    got = winback.get_cafe(vid, session=pg)
    assert got['stage'] == 'reactivated' and got['usage']['team_plan_amount'] == 499

    pay(pg, vid, 1499, 'pay_new')
    assert sync(pg) == ([], [vid]) and sync(pg) == ([], [])
    got = winback.get_cafe(vid, session=pg)
    assert got['stage'] == 'paid' and got['paid_amount'] == 1499 and got['paid_source'] == 'online' and got['reactivated_at']
    k = winback.stats({}, session=pg)['kpis']
    assert k['paid'] == 1 and k['reactivated'] == 1 and k['paid_this_month'] == 1 and k['paid_rate'] == 1.0

    # Left again and is being worked again: the old payment does not count twice.
    pg.execute(text("UPDATE subscriptions SET current_period_end = now() - interval '1 day'"))
    pg.commit()
    assert winback.get_cafe(vid, session=pg)['hidden_again']
    got = winback.update_cafe(vid, {'stage': 'contacted'}, ME, session=pg)
    assert got['paid_at'] is None and got['paid_amount'] is None
    pay(pg, vid, 0, 'super_admin_dashboard')
    assert sync(pg) == ([vid], [])
    pay(pg, vid, 1499, 'sub_auto')
    assert sync(pg) == ([], [vid])


def test_pg_paid_again_by_hand(paid_pg):
    pg = paid_pg
    vid = cafe(pg, 'Vasai', plan=('active', 999, 10))
    got = winback.update_cafe(vid, {'stage': 'paid'}, ME, session=pg)
    assert got['stage'] == 'paid' and got['paid_source'] == 'manual' and got['reactivated_at']
    winback.add_activity(vid, {'type': 'call', 'outcome': 'connected'}, ME, session=pg)
    assert sync(pg) == ([], []) and winback.get_cafe(vid, session=pg)['stage'] == 'paid'
    assert winback.update_cafe(vid, {'stage': 'reactivated'}, ME, session=pg)['paid_at'] is None


def test_pg_board_works_before_the_paid_migration(pg):
    vid = cafe(pg, 'Vasai', plan=('active', 999, 10))
    assert winback.update_cafe(vid, {'stage': 'reactivated'}, ME, session=pg)['paid_at'] is None
    assert winback.update_cafe(vid, {'stage': 'contacted'}, ME, session=pg)['stage'] == 'contacted'
    assert winback.sync_paid(session=pg, force=True) == [] and winback.stats({}, session=pg)['kpis']['paid'] == 0
    with pytest.raises(pipeline.PipelineError, match='20261223_paid_stage'):
        winback.update_cafe(vid, {'stage': 'paid'}, ME, session=pg)
    pg.rollback()
