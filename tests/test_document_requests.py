"""Verification document requests: rejections and missing documents go out as one email.

PostgreSQL tests use ONBOARDING_LEADS_TEST_DATABASE_URL (a disposable database).
"""
import os
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine, text

from services import admin_auth, document_requests as dr, hash_mail
from services.admin_auth import AdminAuthError

ME = {'email': 'asha@hashforgamers.com', 'name': 'Asha'}

SCHEMA = """
DROP TABLE IF EXISTS admin_email_log, admin_document_requests, cafe_requests, documents, vendor_statuses, contact_info, vendor_accounts, vendors CASCADE;
CREATE TABLE vendor_accounts (id SERIAL PRIMARY KEY, email VARCHAR(255));
CREATE TABLE vendors (id SERIAL PRIMARY KEY, cafe_name VARCHAR(255), owner_name VARCHAR(255), account_id INTEGER);
CREATE TABLE contact_info (id SERIAL PRIMARY KEY, email VARCHAR(255), phone VARCHAR(50), parent_id INTEGER, parent_type VARCHAR(50));
CREATE TABLE vendor_statuses (id SERIAL PRIMARY KEY, vendor_id INTEGER, status VARCHAR(40), updated_at TIMESTAMP);
CREATE TABLE documents (id SERIAL PRIMARY KEY, vendor_id INTEGER REFERENCES vendors(id), document_type VARCHAR(100),
  document_url VARCHAR(500) DEFAULT 'x', status VARCHAR(20) DEFAULT 'unverified', uploaded_at TIMESTAMP DEFAULT now(),
  reviewed_by VARCHAR(254), reviewed_at TIMESTAMPTZ);
CREATE TABLE cafe_requests (id BIGSERIAL PRIMARY KEY, vendor_id INTEGER, document_id INTEGER, kind VARCHAR(30), message TEXT,
  status VARCHAR(20) DEFAULT 'open', created_at TIMESTAMPTZ DEFAULT now());
"""


def test_template_is_in_the_editor_with_a_sample():
    from services.hash_mail_templates import DEFAULT_TEMPLATES
    tpl = DEFAULT_TEMPLATES[dr.TEMPLATE_KEY]
    assert tpl['sample_lists']['documents'] and any(b.get('type') == 'table' for b in tpl['blocks'])


@pytest.fixture
def pg(monkeypatch):
    url = os.getenv('ONBOARDING_LEADS_TEST_DATABASE_URL')
    if not url:
        pytest.skip('ONBOARDING_LEADS_TEST_DATABASE_URL not configured')
    engine = create_engine(url)
    connection = engine.connect()
    connection.execute(text(SCHEMA))
    connection.commit()
    monkeypatch.setattr(admin_auth, '_tables_ready', False)
    from services import cafe_winback
    cafe_winback._review_cols['ok'] = None
    monkeypatch.setattr(hash_mail, '_query', lambda *a, **k: [])
    yield connection
    connection.rollback()
    connection.close()
    engine.dispose()


def cafe(pg, docs=('business_registration', 'owner_identification_proof')):
    vid = pg.execute(text("INSERT INTO vendors (cafe_name, owner_name) VALUES ('Level Up', 'Rohit Sharma') RETURNING id")).scalar_one()
    pg.execute(text("INSERT INTO contact_info (email, parent_id, parent_type) VALUES ('owner@example.test', :v, 'vendor')"), {'v': vid})
    ids = [pg.execute(text("INSERT INTO documents (vendor_id, document_type) VALUES (:v, :t) RETURNING id"), {'v': vid, 't': t}).scalar_one()
           for t in docs]
    pg.commit()
    return vid, ids


def test_pg_rejections_and_missing_go_out_as_one_email(pg):
    vid, (business, owner_id) = cafe(pg)
    sent = []
    sender = lambda key, to, ctx, **kw: sent.append((key, to, ctx)) or True  # noqa: E731
    with Flask(__name__).app_context():
        with pytest.raises(AdminAuthError, match='reason'):
            dr.queue_reupload(vid, business, 'bad', ME['email'], session=pg)
        dr.queue_reupload(vid, business, 'Photo is blurry, upload a clear copy', ME['email'], session=pg)
        # Asking again replaces the reason instead of adding a second row.
        got = dr.queue_reupload(vid, business, 'Certificate is for another business', ME['email'], session=pg)
        assert len(got['requests']) == 1 and 'another business' in got['requests'][0]['reason']
        assert pg.execute(text("SELECT status FROM documents WHERE id = :d"), {'d': business}).scalar() == 'rejected'
        assert pg.execute(text("SELECT count(*) FROM cafe_requests WHERE status = 'open'")).scalar() == 1

        with pytest.raises(AdminAuthError, match='already uploaded'):
            dr.queue_missing(vid, 'owner_identification_proof', 'Please upload it', ME['email'], session=pg)
        with pytest.raises(AdminAuthError, match='four required'):
            dr.queue_missing(vid, 'selfie', 'Please upload it', ME['email'], session=pg)
        got = dr.queue_missing(vid, 'bank_acc_details', 'Upload a cancelled cheque', ME['email'], session=pg)
        dr.queue_missing(vid, 'tax_identification_number', 'Upload your GST certificate', ME['email'], session=pg)
        dr.queue_reupload(vid, owner_id, 'Aadhaar is cut off on the right', ME['email'], session=pg)
        assert len(dr.pending(vid, pg)['requests']) == 4

        # Removing a rejection puts the file back to review and closes its dashboard request.
        owner_req = next(r for r in dr.pending(vid, pg)['requests'] if r['document_id'] == owner_id)
        got = dr.remove(vid, owner_req['id'], ME['email'], session=pg)
        assert len(got['requests']) == 3
        assert pg.execute(text("SELECT status FROM documents WHERE id = :d"), {'d': owner_id}).scalar() == 'unverified'

        # The cafe uploads the tax ID before we send: that request drops off.
        pg.execute(text("INSERT INTO documents (vendor_id, document_type) VALUES (:v, 'tax_identification_number')"), {'v': vid})
        pg.commit()

        result = dr.send(vid, ME, note='Call us if you need help', session=pg, sender=sender)
        assert len(sent) == 1 and sent[0][1] == ['owner@example.test'] and sent[0][0] == dr.TEMPLATE_KEY
        ctx = sent[0][2]
        assert [d['document'] for d in ctx['documents']] == ['Business registration', 'Bank account details']
        assert ctx['documents'][1]['action'] == 'Not uploaded yet' and ctx['owner_name'] == 'Rohit'
        assert result['sent_count'] == 2 and result['requests'] == [] and result['last_sent_count'] == 2
        rendered = hash_mail.render(dr.TEMPLATE_KEY, ctx, recipient='owner@example.test')
        assert 'Level Up: 2 documents to upload' in rendered.subject
        assert 'another business' in rendered.html and 'cancelled cheque' in rendered.html and 'Call us' in rendered.html

        with pytest.raises(AdminAuthError, match='nothing to send'):
            dr.send(vid, ME, session=pg, sender=sender)
        assert pg.execute(text("SELECT count(*) FROM admin_email_log WHERE vendor_id = :v AND status = 'sent'"), {'v': vid}).scalar() == 1


def test_pg_failed_send_keeps_the_list(pg):
    vid, (business, _) = cafe(pg)

    def broken(*a, **k):
        raise RuntimeError('smtp down')
    with Flask(__name__).app_context():
        dr.queue_reupload(vid, business, 'Photo is blurry, upload a clear copy', ME['email'], session=pg)
        with pytest.raises(AdminAuthError, match='could not be sent'):
            dr.send(vid, ME, session=pg, sender=broken)
        assert len(dr.pending(vid, pg)['requests']) == 1
        # Approving the file after all drops the request.
        pg.execute(text("UPDATE documents SET status = 'verified' WHERE id = :d"), {'d': business})
        pg.commit()
        assert dr.pending(vid, pg)['requests'] == []
