"""Onboarding leads conversion pipeline: filters, scoring and (optionally) PostgreSQL behaviour.

The PostgreSQL tests use ONBOARDING_LEADS_TEST_DATABASE_URL (a disposable database), like
test_onboarding_leads.py. Run them with both drivers:
  postgresql+psycopg://...   (production uses psycopg 3)
  postgresql+psycopg2://...
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask
from sqlalchemy import text

from controllers import onboarding_leads_controller as controller
from services import lead_pipeline as pipeline
from services import onboarding_leads as leads
from test_onboarding_leads import body, pg, run_paid_stage_migration  # noqa: F401  (pg is a fixture)

ME = {'email': 'asha@hashforgamers.com', 'name': 'Asha'}


# --- pure functions ---------------------------------------------------------------------------

def test_parse_filters_validates_and_caps():
    filters, error = pipeline.parse_filters({'stage': 'open', 'due': 'overdue', 'owner': 'me', 'per_page': '999',
                                             'sort': 'follow_up', 'date_from': '2026-11-01'}, ME['email'])
    assert error is None
    assert filters['owner'] == ME['email'] and filters['per_page'] == pipeline.MAX_PER_PAGE
    assert pipeline.parse_filters({'stage': 'won'})[1] == 'Invalid stage'
    assert pipeline.parse_filters({'due': 'someday'})[1] == 'Invalid due filter'
    assert pipeline.parse_filters({'sort': 'random'})[1] == 'Invalid sort'
    assert pipeline.parse_filters({'owner': 'me'}, 'super_admin')[1]
    assert pipeline.parse_filters({'date_to': '01/12/2026'})[1]


def test_lead_score_rewards_progress_contact_and_recency():
    now = datetime.now(timezone.utc)
    cold = pipeline.lead_score({'max_step_reached': 0, 'total_steps': 5, 'updated_at': now - timedelta(days=60)})
    hot = pipeline.lead_score({'max_step_reached': 4, 'total_steps': 5, 'email_verified': True, 'phone': '9876543210',
                               'cafe_name': 'Pixel', 'city': 'Pune', 'updated_at': now})
    assert cold == 0 and hot == 100
    assert pipeline._temperature(hot) == 'hot' and pipeline._temperature(45) == 'warm'


def test_follow_up_without_timezone_is_india_time():
    at = pipeline._parse_dt('2026-12-05T10:00', 'x')
    assert at == datetime(2026, 12, 5, 4, 30, tzinfo=timezone.utc)
    with pytest.raises(pipeline.PipelineError):
        pipeline._parse_dt('tomorrow', 'x')


def test_lead_email_templates_are_registered():
    keys = {t['key'] for t in pipeline.list_email_templates()}
    assert {'lead.finish_setup', 'lead.missed_call', 'lead.demo_invite', 'lead.personal_note'} <= keys


# --- endpoints ----------------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(controller.onboarding_leads_bp, url_prefix='/api')
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'k' * 40)
    monkeypatch.setattr(controller.db, 'session', type('S', (), {'commit': lambda self: None,
                                                                'rollback': lambda self: None})())
    return app.test_client()


def test_admin_endpoints_explain_missing_migration(client, monkeypatch):
    monkeypatch.setattr(pipeline, 'pipeline_ready', lambda *a, **k: False)
    response = client.get('/api/admin/onboarding-leads', headers={'x-admin-key': 'k' * 40})
    assert response.status_code == 503 and response.json['code'] == 'migration_required'


def test_pipeline_errors_become_json(client, monkeypatch):
    monkeypatch.setattr(pipeline, 'pipeline_ready', lambda *a, **k: True)

    def boom(lead_id, data, actor):
        assert actor['email'] == 'super_admin'
        raise pipeline.PipelineError('Give a reason when marking a lead lost')
    monkeypatch.setattr(pipeline, 'update_lead', boom)
    response = client.patch('/api/admin/onboarding-leads/3', json={'stage': 'lost'}, headers={'x-admin-key': 'k' * 40})
    assert response.status_code == 400 and response.json == {'success': False, 'message': 'Give a reason when marking a lead lost'}


# --- PostgreSQL ---------------------------------------------------------------------------------

def make_lead(pg, **overrides):
    data = body(lead_session_id=str(uuid.uuid4()), **overrides)
    values, error = leads.validate_upsert(data, 'pytest')
    assert error is None
    leads.upsert_lead(values, session=pg)
    pg.commit()
    return pg.execute(text('SELECT id FROM onboarding_leads WHERE lead_session_id = CAST(:l AS uuid)'),
                      {'l': data['lead_session_id']}).scalar_one()


def activities(pg, lead_id):
    return pg.execute(text('SELECT type, body, outcome, meta, created_by FROM onboarding_lead_activities '
                           'WHERE lead_id = :i ORDER BY id'), {'i': lead_id}).mappings().all()


def listing(pg, actor_email='', **args):
    filters, error = pipeline.parse_filters(args, actor_email)
    assert error is None, error
    return pipeline.list_leads(filters, session=pg)


@pytest.fixture
def ready(pg):  # noqa: F811
    pipeline._ready_cache.update(ok=False, checked=0.0)
    pipeline._sync_cache['at'] = 0.0
    assert pipeline.pipeline_ready(pg, force=True)
    return pg


def test_pg_new_leads_start_new_and_list_with_counts(ready):
    pg = ready
    first = make_lead(pg, contact_name='Ravi Kumar', phone='+91 98200 11111', city='Pune')
    make_lead(pg, contact_name='Meera', email='meera@example.test', phone='9000000000', city='Mumbai')
    data = listing(pg)
    assert data['total'] == 2 and data['stage_counts']['new'] == 2 and data['stage_counts']['converted'] == 0
    lead = next(row for row in data['leads'] if row['id'] == first)
    assert lead['stage'] == 'new' and lead['stage_label'] == 'New' and 0 <= lead['score'] <= 100
    assert 'fields' not in lead
    # Digits search finds a phone typed with spaces or +91.
    assert [row['id'] for row in listing(pg, search='98200 11111')['leads']] == [first]
    assert listing(pg, stage='converted')['total'] == 0
    assert listing(pg, stage='converted')['stage_counts']['new'] == 2  # tab counts ignore the stage filter


def test_pg_stage_owner_and_follow_up_changes_are_logged(ready):
    pg = ready
    lead_id = make_lead(pg)
    with pytest.raises(pipeline.PipelineError, match='reason'):
        pipeline.update_lead(lead_id, {'stage': 'lost'}, ME, session=pg)
    pg.rollback()

    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    lead = pipeline.update_lead(lead_id, {'stage': 'qualified', 'assign_to_me': True, 'next_follow_up_at': tomorrow,
                                          'follow_up_note': 'Call after 6', 'priority': 'high'}, ME, session=pg)
    assert lead['stage'] == 'qualified' and lead['owner_email'] == ME['email'] and lead['owner_name'] == 'Asha'
    assert lead['priority'] == 'high' and lead['next_follow_up_at']
    kinds = [a['type'] for a in activities(pg, lead_id)]
    assert kinds == ['stage_change', 'assignment', 'reminder']
    assert activities(pg, lead_id)[0]['meta'] == {'from': 'new', 'to': 'qualified'}
    assert {a['created_by'] for a in activities(pg, lead_id)} == {ME['email']}

    assert listing(pg, ME['email'], owner='me')['total'] == 1
    assert listing(pg, owner='unassigned')['total'] == 0
    assert listing(pg, due='upcoming')['total'] == 1 and listing(pg, due='overdue')['total'] == 0

    lead = pipeline.update_lead(lead_id, {'stage': 'lost', 'lost_reason': 'Chose a competitor'}, ME, session=pg)
    assert lead['stage'] == 'lost' and lead['lost_reason'] == 'Chose a competitor'
    assert lead['next_follow_up_at'] is None  # closing a lead clears its reminder
    assert lead['activities'][0]['body'] == 'Chose a competitor'

    lead = pipeline.update_lead(lead_id, {'stage': 'contacted', 'owner_email': ''}, ME, session=pg)
    assert lead['lost_reason'] is None and lead['owner_email'] is None


def test_pg_overdue_and_due_today_counts(ready):
    pg = ready
    overdue = make_lead(pg)
    later = make_lead(pg)
    pipeline.update_lead(overdue, {'next_follow_up_at': (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()}, ME, session=pg)
    pipeline.update_lead(later, {'next_follow_up_at': (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()}, ME, session=pg)
    data = listing(pg)
    assert data['due_counts']['overdue'] == 1 and data['due_counts']['upcoming'] == 1
    assert [row['id'] for row in listing(pg, due='due')['leads']] == [overdue]
    assert listing(pg, due='none')['total'] == 0
    assert [row['id'] for row in listing(pg, sort='follow_up')['leads']] == [overdue, later]


def test_pg_first_touch_moves_new_lead_to_contacted(ready):
    pg = ready
    lead_id = make_lead(pg)
    with pytest.raises(pipeline.PipelineError):
        pipeline.add_activity(lead_id, {'type': 'call', 'outcome': 'maybe'}, ME, session=pg)
    with pytest.raises(pipeline.PipelineError):
        pipeline.add_activity(lead_id, {'type': 'note', 'body': ''}, ME, session=pg)

    lead = pipeline.add_activity(lead_id, {'type': 'call', 'outcome': 'wrong_number'}, ME, session=pg)
    assert lead['stage'] == 'new'  # a wrong number is not a contact

    follow_up = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    lead = pipeline.add_activity(lead_id, {'type': 'call', 'outcome': 'call_back', 'body': 'Busy, call Saturday',
                                           'next_follow_up_at': follow_up}, ME, session=pg)
    assert lead['stage'] == 'contacted' and lead['contacted_at'] and lead['last_activity_at'] and lead['next_follow_up_at']
    assert [(a['type'], a['outcome']) for a in lead['activities']][:2] == [('stage_change', None), ('call', 'call_back')]

    lead = pipeline.add_activity(lead_id, {'type': 'whatsapp', 'outcome': 'sent'}, ME, session=pg)
    assert lead['stage'] == 'contacted'
    assert sum(1 for a in lead['activities'] if a['type'] == 'stage_change') == 1


def test_pg_sync_converts_by_email_or_phone_for_new_cafes_only(ready):
    pg = ready
    by_email = make_lead(pg, email='owner1@example.test', phone='')
    by_phone = make_lead(pg, email='other@example.test', phone='98765 00001')
    old_cafe = make_lead(pg, email='existing@example.test', phone='')
    pipeline.update_lead(by_phone, {'stage': 'lost', 'lost_reason': 'No response'}, ME, session=pg)

    pg.execute(text("INSERT INTO vendors (id, created_at) VALUES (501, now() AT TIME ZONE 'UTC'), "
                    "(502, now() AT TIME ZONE 'UTC'), (503, (now() AT TIME ZONE 'UTC') - interval '90 days') "
                    "ON CONFLICT (id) DO UPDATE SET created_at = EXCLUDED.created_at"))
    pg.execute(text("INSERT INTO contact_info (email, phone, parent_id, parent_type) VALUES "
                    "('Owner1@Example.test', '1111111111', 501, 'vendor'), "
                    "('someone@example.test', '+91-98765-00001', 502, 'vendor'), "
                    "('existing@example.test', '2222222222', 503, 'vendor')"))
    pg.commit()

    converted = pipeline.sync_conversions(session=pg, force=True)
    assert sorted(converted) == sorted([by_email, by_phone])
    rows = {r['id']: r for r in pg.execute(text('SELECT id, stage, converted_vendor_id, lost_reason, converted_at '
                                                 'FROM onboarding_leads')).mappings().all()}
    assert rows[by_email]['converted_vendor_id'] == 501 and rows[by_phone]['converted_vendor_id'] == 502
    assert rows[by_phone]['lost_reason'] is None
    assert rows[old_cafe]['stage'] == 'new'  # the cafe existed long before the lead
    assert activities(pg, by_phone)[-1]['meta']['match'] == 'phone'

    # Moving a lead back out of converted by hand sticks.
    pipeline.update_lead(by_email, {'stage': 'onboarding'}, ME, session=pg)
    assert pipeline.sync_conversions(session=pg, force=True) == []
    assert pipeline.get_lead(by_email, session=pg)['stage'] == 'onboarding'


def test_pg_manual_conversion_links_a_cafe(ready):
    pg = ready
    lead_id = make_lead(pg)
    with pytest.raises(pipeline.PipelineError, match='Cafe not found'):
        pipeline.update_lead(lead_id, {'stage': 'converted', 'vendor_id': 999}, ME, session=pg)
    pg.rollback()
    lead = pipeline.update_lead(lead_id, {'stage': 'converted', 'vendor_id': 42}, ME, session=pg)
    assert lead['converted_vendor_id'] == 42 and lead['converted_at']


def test_pg_stats(ready):
    pg = ready
    a = make_lead(pg, max_step_reached=3, last_step_index=3)
    make_lead(pg, max_step_reached=1, last_step_index=1, utm_source='instagram')
    make_lead(pg, max_step_reached=0, last_step_index=0, utm_source='instagram')
    pipeline.update_lead(a, {'stage': 'converted', 'vendor_id': 42, 'assign_to_me': True}, ME, session=pg)

    filters, _ = pipeline.parse_filters({})
    data = pipeline.stats(filters, session=pg)
    kpis = data['kpis']
    assert kpis['total'] == 3 and kpis['converted'] == 1 and kpis['open'] == 2
    assert kpis['conversion_rate'] == round(1 / 3, 4)
    assert kpis['new_this_week'] == 3 and kpis['converted_this_month'] == 1
    assert kpis['median_days_to_convert'] is not None
    assert {s['stage']: s['count'] for s in data['by_stage']}['converted'] == 1
    steps = {s['step']: s for s in data['by_step']}
    # Old 5-step leads: step 3 ("Amenities & documents") is read as step 2 of the 3-step form.
    assert [s['label'] for s in data['by_step']] == list(pipeline.FORM_STEPS)
    assert steps[0]['reached'] == 3 and steps[1]['reached'] == 2 and steps[2]['reached'] == 1
    assert steps[0]['dropped'] == 1 and steps[2]['dropped'] == 0  # converted leads did not drop off
    sources = {s['source']: s for s in data['by_source']}
    assert sources['instagram']['total'] == 2 and sources['(direct)']['rate'] == 1.0
    assert data['by_owner'][0]['owner_email'] == ME['email'] and data['by_owner'][0]['converted'] == 1
    assert len(data['trend']) == 12 and data['trend'][-1]['new'] == 3

    mine, _ = pipeline.parse_filters({'owner': 'me'}, ME['email'])
    assert pipeline.stats(mine, session=pg)['kpis']['total'] == 1


def test_pg_send_email_logs_sent_and_failed(ready, monkeypatch):
    pg = ready
    from services import hash_mail
    monkeypatch.setattr(hash_mail, '_query', lambda *a, **k: [])
    sent = []

    def fake_send(key, recipients, context, reply_to=None, raise_errors=False, **kwargs):
        sent.append((key, recipients, context, reply_to))
        return True
    monkeypatch.setattr(hash_mail, 'send_template', fake_send)

    lead_id = make_lead(pg, contact_name='Ravi Kumar', email='ravi@example.test')
    app = Flask(__name__)
    with app.app_context():
        preview = pipeline.preview_email(lead_id, {'template_key': 'lead.finish_setup', 'message': 'See you soon'}, ME, session=pg)
        assert preview['to'] == 'ravi@example.test' and 'Ravi' in preview['subject'] and 'See you soon' in preview['text']
        with pytest.raises(pipeline.PipelineError):
            pipeline.send_email(lead_id, {'template_key': 'vendor.welcome'}, ME, session=pg)
        with pytest.raises(pipeline.PipelineError, match='subject'):
            pipeline.send_email(lead_id, {'template_key': 'lead.personal_note', 'message': 'Hi'}, ME, session=pg)

        lead = pipeline.send_email(lead_id, {'template_key': 'lead.finish_setup'}, ME, session=pg)
        assert sent[0][0] == 'lead.finish_setup' and sent[0][1] == ['ravi@example.test'] and sent[0][3] == ME['email']
        assert sent[0][2]['owner_name'] == 'Ravi' and 'utm_source=hash_team' in sent[0][2]['resume_url']
        assert lead['stage'] == 'contacted'
        email = next(a for a in lead['activities'] if a['type'] == 'email')
        assert email['outcome'] == 'sent' and email['meta']['template_key'] == 'lead.finish_setup'

        def broken(*args, **kwargs):
            raise RuntimeError('smtp down')
        monkeypatch.setattr(hash_mail, 'send_template', broken)
        with pytest.raises(pipeline.PipelineError) as failure:
            pipeline.send_email(lead_id, {'template_key': 'lead.missed_call'}, ME, session=pg)
        assert failure.value.status == 502
    assert activities(pg, lead_id)[-1]['outcome'] == 'failed'

    no_email = make_lead(pg, email='')
    with pytest.raises(pipeline.PipelineError, match='no valid email'):
        pipeline.send_email(no_email, {'template_key': 'lead.finish_setup'}, ME, session=pg)


def test_owners_without_admin_users_table():
    class Session:
        rolled_back = False

        def execute(self, *args, **kwargs):
            raise RuntimeError('relation "admin_users" does not exist')

        def rollback(self):
            Session.rolled_back = True
    assert pipeline.list_owners(session=Session()) == [] and Session.rolled_back


def test_pg_old_and_new_form_steps_line_up(ready):
    pg = ready
    old = make_lead(pg, max_step_reached=3, last_step_index=3, total_steps=5)
    new = make_lead(pg, max_step_reached=2, last_step_index=2, total_steps=4)
    rows = {lead['id']: lead for lead in listing(pg)['leads']}
    assert rows[old]['max_step_reached'] == 2 and rows[old]['total_steps'] == 4
    assert rows[new]['max_step_reached'] == 2 and rows[new]['total_steps'] == 4
    assert listing(pg, step='2')['total'] == 2
    assert pipeline.get_lead(old, session=pg)['form_steps'] == list(pipeline.FORM_STEPS)


def test_pg_old_lead_continuing_on_new_form_keeps_its_place(ready):
    pg = ready
    session_id = str(uuid.uuid4())
    for steps, reached in ((5, 3), (4, 1)):
        values, error = leads.validate_upsert(body(lead_session_id=session_id, max_step_reached=reached,
                                                   last_step_index=reached, total_steps=steps), 'pytest')
        assert error is None
        leads.upsert_lead(values, session=pg)
        pg.commit()
    row = pg.execute(text('SELECT max_step_reached, total_steps FROM onboarding_leads WHERE lead_session_id = CAST(:l AS uuid)'),
                     {'l': session_id}).mappings().one()
    assert row['max_step_reached'] == 2 and row['total_steps'] == 4


# --- first plan paid ------------------------------------------------------------------------------

BILLING = """
DROP TABLE IF EXISTS subscription_checkouts, transactions, subscriptions CASCADE;
CREATE TABLE subscriptions (id SERIAL PRIMARY KEY, vendor_id INTEGER, package_id INTEGER, status VARCHAR(20), unit_amount NUMERIC,
  external_ref VARCHAR(64), current_period_start TIMESTAMPTZ DEFAULT now(), current_period_end TIMESTAMPTZ DEFAULT now() + interval '30 days',
  created_at TIMESTAMPTZ DEFAULT now());
CREATE TABLE subscription_checkouts (id VARCHAR(36) PRIMARY KEY, vendor_id INTEGER, payment_id VARCHAR(80), state VARCHAR(24),
  snapshot JSON, paid_at TIMESTAMPTZ);
CREATE TABLE transactions (id SERIAL PRIMARY KEY, vendor_id INTEGER, booking_id INTEGER, booked_date DATE);
"""


@pytest.fixture
def billing(ready):
    ready.execute(text(BILLING))
    ready.commit()
    run_paid_stage_migration(ready)
    yield ready
    ready.rollback()
    ready.execute(text('DROP TABLE subscription_checkouts, transactions, subscriptions, cafe_winbacks CASCADE'))
    ready.commit()


def converted_lead(pg, vendor_id, **overrides):
    pg.execute(text('INSERT INTO vendors (id) VALUES (:v) ON CONFLICT DO NOTHING'), {'v': vendor_id})
    lead_id = make_lead(pg, **overrides)
    pipeline.update_lead(lead_id, {'stage': 'converted', 'vendor_id': vendor_id}, ME, session=pg)
    return lead_id


def plan(pg, vendor_id, amount, ref):
    pg.execute(text("INSERT INTO subscriptions (vendor_id, status, unit_amount, external_ref) VALUES (:v, 'active', :a, :r)"),
               {'v': vendor_id, 'a': amount, 'r': ref})
    pg.commit()


def checkout(pg, vendor_id, paise, state='paid', payment_id='pay_x', days_ago=0):
    pg.execute(text("""INSERT INTO subscription_checkouts VALUES (:i, :v, :p, :s, CAST(:snap AS json), now() - make_interval(days => :d))"""),
               {'i': str(uuid.uuid4()), 'v': vendor_id, 'p': payment_id, 's': state, 'snap': f'{{"amount_paise": {paise}}}', 'd': days_ago})
    pg.commit()


def test_pg_only_captured_plan_payments_move_a_lead_to_paid(billing):
    pg = billing
    free, one_rupee, team_set, online, autopay, renewed, pending = (converted_lead(pg, v) for v in range(701, 708))
    plan(pg, 701, 0, 'free:abc')
    plan(pg, 702, 1, 'pay_trial')
    plan(pg, 703, 1499, 'super_admin_dashboard')  # a price typed by the team is not a payment
    plan(pg, 704, 1499, 'pay_first')
    plan(pg, 705, 2999, 'sub_auto')
    checkout(pg, 706, 599900, days_ago=3)
    checkout(pg, 706, 299900, days_ago=1)
    checkout(pg, 707, 149900, state='mandate_pending', payment_id=None)

    assert sorted(pipeline.sync_paid(session=pg, force=True)) == sorted([online, autopay, renewed])
    assert pipeline.sync_paid(session=pg, force=True) == []
    data = listing(pg)
    rows = {row['id']: row for row in data['leads']}
    assert data['stage_counts']['paid'] == 3 and data['stage_counts']['converted'] == 4
    assert rows[online]['paid_amount'] == 1499 and rows[online]['paid_source'] == 'online'
    assert rows[renewed]['paid_amount'] == 5999  # the first payment, not the latest
    assert rows[team_set]['usage']['team_plan_amount'] == 1499 and rows[online]['usage']['team_plan_amount'] is None
    last = activities(pg, online)[-1]['meta']
    assert last['to'] == 'paid' and last['from'] == 'converted' and last['auto'] and last['amount'] == 1499
    # Conversions still count every lead that became a cafe.
    kpis = pipeline.stats({}, session=pg)['kpis']
    assert kpis['converted'] == 7 and kpis['paid'] == 3 and kpis['paid_this_month'] >= 1 and kpis['paid_rate'] == round(3 / 7, 4)
    assert pipeline.sync_conversions(session=pg, force=True) == []  # never pulls a paid lead back


def test_pg_paid_by_hand_and_undo(billing):
    pg = billing
    lead_id = converted_lead(pg, 711)
    lead = pipeline.update_lead(lead_id, {'stage': 'paid'}, ME, session=pg)
    assert lead['stage'] == 'paid' and lead['paid_source'] == 'manual' and lead['paid_at'] and lead['paid_amount'] is None
    # Marked by mistake: undo forgets it, and a real payment later still moves the lead.
    lead = pipeline.update_lead(lead_id, {'stage': 'converted'}, ME, session=pg)
    assert lead['paid_at'] is None and lead['paid_source'] is None and lead['converted_at']
    plan(pg, 711, 1499, 'pay_real')
    assert pipeline.sync_paid(session=pg, force=True) == [lead_id]
    # Moving it out by hand after a real payment sticks.
    pipeline.update_lead(lead_id, {'stage': 'converted'}, ME, session=pg)
    assert pipeline.sync_paid(session=pg, force=True) == []
    lead = pipeline.update_lead(lead_id, {'stage': 'paid'}, ME, session=pg)
    assert lead['paid_source'] == 'online' and lead['paid_amount'] == 1499


def test_pg_manual_mark_gets_the_real_amount(billing):
    pg = billing
    lead_id = converted_lead(pg, 712)
    pipeline.update_lead(lead_id, {'stage': 'paid'}, ME, session=pg)
    checkout(pg, 712, 149900)
    assert pipeline.sync_paid(session=pg, force=True) == []
    lead = pipeline.get_lead(lead_id, session=pg)
    assert lead['paid_source'] == 'online' and lead['paid_amount'] == 1499


def test_pg_usage_counts_bookings_of_the_last_week(billing):
    pg = billing
    lead_id = converted_lead(pg, 713)
    quiet = converted_lead(pg, 714)
    pg.execute(text("INSERT INTO transactions (vendor_id, booking_id, booked_date) VALUES (713, 1, CURRENT_DATE), (713, 1, CURRENT_DATE), "
                    "(713, 2, CURRENT_DATE - 6), (713, 3, CURRENT_DATE - 7), (714, 4, CURRENT_DATE - 20)"))
    pg.commit()
    rows = {row['id']: row['usage'] for row in listing(pg)['leads']}
    assert rows[lead_id]['bookings_7d'] == 2 and rows[quiet]['bookings_7d'] == 0 and rows[quiet]['last_used_on']


def test_pg_board_works_before_the_paid_migration(ready):
    pg = ready
    lead_id = make_lead(pg)
    assert pipeline.sync_paid(session=pg, force=True) == []
    lead = pipeline.update_lead(lead_id, {'stage': 'converted', 'vendor_id': 42}, ME, session=pg)
    assert lead['paid_at'] is None and pipeline.stats({}, session=pg)['kpis']['paid'] == 0
    assert listing(pg)['stage_counts']['paid'] == 0
    with pytest.raises(pipeline.PipelineError, match='20261223_paid_stage'):
        pipeline.update_lead(lead_id, {'stage': 'paid'}, ME, session=pg)
    pg.rollback()
