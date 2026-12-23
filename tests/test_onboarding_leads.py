"""Onboarding leads: validation, endpoint auth, and (optionally) PostgreSQL upsert semantics.

The PostgreSQL tests run when ONBOARDING_LEADS_TEST_DATABASE_URL points to a disposable
database; they create their own tables inside a transaction that is rolled back.
"""
import json
import os
import uuid
from pathlib import Path

import pytest
from flask import Flask
from sqlalchemy import create_engine, text

from controllers import onboarding_leads_controller as controller
from services import lead_pipeline as pipeline
from services import onboarding_leads as leads

LEAD = str(uuid.uuid4())


def body(**overrides):
    data = {
        'lead_session_id': LEAD,
        'contact_name': 'Test Owner',
        'email': 'Owner@Example.test',
        'phone': '98765 43210',
        'cafe_name': 'Test Cafe',
        'city': 'Pune',
        'last_step_index': 1,
        'last_step_name': 'cafe_identity',
        'max_step_reached': 1,
        'total_steps': 5,
        'fields': {'state': 'Maharashtra', 'email_verified': True},
    }
    data.update(overrides)
    return data


# --- validation -----------------------------------------------------------------------------

def test_validate_normalises_contact_fields():
    values, error = leads.validate_upsert(body(), 'UA')
    assert error is None
    assert values['email'] == 'owner@example.test'
    assert values['phone'] == '9876543210'
    assert values['status'] == 'in_progress'
    assert json.loads(values['fields']) == {'state': 'Maharashtra', 'email_verified': True}


def test_requires_a_contact_field_and_uuid():
    assert leads.validate_upsert(body(contact_name='', email='', phone=''))[1]
    assert leads.validate_upsert(body(lead_session_id='not-a-uuid'))[1]
    assert leads.validate_upsert(body(email=''))[1] is None


def test_public_caller_cannot_set_admin_statuses():
    for status in ('converted', 'contacted', 'not_interested', 'bogus'):
        assert leads.validate_upsert(body(status=status))[1] == 'Invalid status'
    assert leads.validate_upsert(body(status='submitted'))[0]['status'] == 'submitted'


def test_sensitive_keys_are_dropped_at_any_depth():
    fields = leads.clean_fields({
        'otpCode': '123456', 'email_verification_token': 't', 'password': 'p',
        'ownerProofNumber': '1234 5678 9012', 'business_registration_number': 'GST1',
        'taxId': '27AAAA', 'bank_account_number': '1', 'ifsc': 'X', 'pan': 'ABCDE1234F',
        'documents': {'a': 'b'}, 'file': 'x',
        'nested': {'aadhaar': '1', 'ok': 1},
        'has_owner_proof_number': True, 'has_tax_id': False,
        'documents_attached': {'bank_acc_details': True, 'tax_identification_number': False, 'x': 'leak'},
        'pincode': '411001', 'business_registration_type': 'GST Certificate',
    })
    assert fields == {
        'nested': {'ok': 1},
        'has_owner_proof_number': True, 'has_tax_id': False,
        'documents_attached': {'bank_acc_details': True, 'tax_identification_number': False},
        'pincode': '411001', 'business_registration_type': 'GST Certificate',
    }


def test_rejects_oversized_fields_and_clips_strings():
    big = {f'k{i}': 'x' * 1000 for i in range(30)}
    assert leads.validate_upsert(body(fields=big))[1] == 'fields is too large'
    values, _ = leads.validate_upsert(body(contact_name='a' * 500))
    assert len(values['contact_name']) == 120


# --- endpoints ------------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(controller.onboarding_leads_bp, url_prefix='/api')
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'k' * 40)
    monkeypatch.setattr(controller, '_rate_limited', lambda ip: False)
    saved = []
    monkeypatch.setattr(leads, 'upsert_lead', lambda values: saved.append(values) or values['status'])
    monkeypatch.setattr(controller.db, 'session', type('S', (), {'commit': lambda self: None,
                                                                'rollback': lambda self: None})())
    monkeypatch.setattr(pipeline, 'pipeline_ready', lambda *a, **k: True)
    monkeypatch.setattr(pipeline, 'sync_conversions', lambda *a, **k: [])
    monkeypatch.setattr(pipeline, 'list_leads', lambda filters: {'leads': [], 'total': 0})
    monkeypatch.setattr(pipeline, 'get_lead', lambda lead_id: None)

    def missing(*args, **kwargs):
        raise pipeline.PipelineError('Lead not found', 404)
    monkeypatch.setattr(pipeline, 'update_lead', missing)
    monkeypatch.setattr(pipeline, 'add_activity', missing)
    monkeypatch.setattr(pipeline, 'send_email', missing)
    client = app.test_client()
    client.saved = saved
    return client


def test_public_upsert_accepts_text_plain_beacon(client):
    response = client.post('/api/onboarding/leads/upsert', data=json.dumps(body()), content_type='text/plain')
    assert response.status_code == 200
    assert response.json == {'success': True, 'status': 'in_progress'}
    assert client.saved[0]['lead_session_id'] == LEAD


def test_public_upsert_rejects_bad_and_large_bodies(client):
    assert client.post('/api/onboarding/leads/upsert', data='{', content_type='text/plain').status_code == 400
    large = json.dumps(body(notes='x' * (leads.MAX_BODY_BYTES + 1)))
    assert client.post('/api/onboarding/leads/upsert', data=large, content_type='application/json').status_code == 413


def test_public_upsert_is_rate_limited(client, monkeypatch):
    monkeypatch.setattr(controller, '_rate_limited', lambda ip: True)
    assert client.post('/api/onboarding/leads/upsert', json=body()).status_code == 429


@pytest.mark.parametrize('method,path', [
    ('get', '/api/admin/onboarding-leads'),
    ('get', '/api/admin/onboarding-leads/1'),
    ('patch', '/api/admin/onboarding-leads/1'),
    ('post', '/api/admin/onboarding-leads/1/activities'),
    ('post', '/api/admin/onboarding-leads/1/email'),
])
def test_admin_endpoints_require_super_admin_key(client, method, path):
    assert getattr(client, method)(path, json={}).status_code == 401
    assert getattr(client, method)(path, json={}, headers={'x-admin-key': 'wrong'}).status_code == 401
    ok = getattr(client, method)(path, json={'notes': 'x'}, headers={'x-admin-key': 'k' * 40})
    assert ok.status_code in (200, 404)


def test_rate_limit_fails_open_without_redis(monkeypatch):
    class Broken:
        def incr(self, key):
            raise ConnectionError('down')
    monkeypatch.setattr(controller, 'redis_client', Broken())
    assert controller._rate_limited('1.2.3.4') is False


# --- PostgreSQL ---------------------------------------------------------------------------

SQL_DIR = Path(__file__).resolve().parents[1] / 'sql'


def reset_tables(connection):
    """Fresh leads tables plus minimal vendors/contact_info, built from the real migrations."""
    connection.execute(text('DROP TABLE IF EXISTS onboarding_lead_activities, onboarding_leads'))
    connection.execute(text('CREATE TABLE IF NOT EXISTS vendors (id SERIAL PRIMARY KEY)'))
    connection.execute(text("ALTER TABLE vendors ADD COLUMN IF NOT EXISTS cafe_name VARCHAR(255), "
                            "ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT (now() AT TIME ZONE 'UTC')"))
    connection.execute(text('CREATE TABLE IF NOT EXISTS contact_info (id SERIAL PRIMARY KEY, email VARCHAR(255), phone VARCHAR(50), '
                            'parent_id INTEGER, parent_type VARCHAR(50))'))
    connection.execute(text('DELETE FROM contact_info'))
    connection.execute(text('INSERT INTO vendors (id) VALUES (42) ON CONFLICT DO NOTHING'))
    connection.execute(text((SQL_DIR / '20261129_onboarding_leads.sql').read_text()))
    connection.execute(text((SQL_DIR / '20261204_lead_conversion.sql').read_text()))
    connection.commit()


def run_paid_stage_migration(connection):
    """sql/20261223_paid_stage.sql, twice because it must be safe to rerun."""
    # The file updates both boards; this suite only needs a stand-in for the win-back table.
    connection.execute(text('CREATE TABLE IF NOT EXISTS cafe_winbacks (vendor_id INTEGER PRIMARY KEY, stage VARCHAR(20))'))
    connection.commit()
    for _ in range(2):
        connection.exec_driver_sql((SQL_DIR / '20261223_paid_stage.sql').read_text())
    connection.commit()


@pytest.fixture
def pg():
    url = os.getenv('ONBOARDING_LEADS_TEST_DATABASE_URL')
    if not url:
        pytest.skip('ONBOARDING_LEADS_TEST_DATABASE_URL not configured')
    engine = create_engine(url)
    connection = engine.connect()
    # Disposable database: rebuild the tables for every test (update_lead commits).
    reset_tables(connection)
    yield connection
    connection.rollback()
    connection.execute(text('DROP TABLE IF EXISTS onboarding_lead_activities, onboarding_leads'))
    connection.commit()
    connection.close()
    engine.dispose()


def save(pg, **overrides):
    values, error = leads.validate_upsert(body(**overrides), 'pytest')
    assert error is None
    return leads.upsert_lead(values, session=pg)


def lead_row(pg):
    return pg.execute(text('SELECT * FROM onboarding_leads WHERE lead_session_id = :l'), {'l': LEAD}).mappings().one()


def test_pg_upsert_merges_and_never_downgrades(pg):
    assert save(pg, fields={'state': 'MH'}) == 'in_progress'
    assert save(pg, contact_name='', last_step_index=2, max_step_reached=2, fields={'pincode': '411001'}) == 'in_progress'
    row = lead_row(pg)
    assert row['contact_name'] == 'Test Owner'  # blank does not erase
    assert row['fields'] == {'state': 'MH', 'pincode': '411001'}
    assert row['max_step_reached'] == 2

    assert save(pg, last_step_index=0, max_step_reached=0) == 'in_progress'
    assert lead_row(pg)['max_step_reached'] == 2

    assert save(pg, status='submitted', vendor_id=42, last_step_index=4, max_step_reached=4) == 'submitted'
    row = lead_row(pg)
    assert row['vendor_id'] == 42 and row['submitted_at'] is not None

    # A late autosave after submission neither downgrades nor overwrites.
    assert save(pg, status='in_progress', contact_name='Someone Else') == 'submitted'
    assert lead_row(pg)['contact_name'] == 'Test Owner'


def test_pg_unknown_vendor_id_is_ignored(pg):
    save(pg, status='submitted', vendor_id=999999)
    assert lead_row(pg)['vendor_id'] is None


def test_pg_link_submitted_lead(pg):
    save(pg)

    class Engine:
        def begin(self):
            class Ctx:
                def __enter__(self_inner):
                    return pg

                def __exit__(self_inner, *args):
                    return False
            return Ctx()

    pipeline._ready_cache.update(ok=False, checked=0.0)
    assert leads.link_submitted_lead(LEAD, 42, engine=Engine()) is True
    row = lead_row(pg)
    assert row['status'] == 'submitted' and row['vendor_id'] == 42
    # The form created a cafe, so the lead is converted in the pipeline, with a timeline entry.
    assert row['stage'] == 'converted' and row['converted_vendor_id'] == 42 and row['converted_at']
    activity = pg.execute(text('SELECT type, meta FROM onboarding_lead_activities WHERE lead_id = :i'),
                          {'i': row['id']}).mappings().one()
    assert activity['type'] == 'stage_change' and activity['meta']['match'] == 'form'
    assert leads.link_submitted_lead('not-a-uuid', 42, engine=Engine()) is False
