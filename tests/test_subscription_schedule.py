"""Super admin > next subscription charge: forwarding, roles and the list column."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from flask import Flask

from controllers import subscription_schedule_controller as controller
from services import admin_auth
from services.super_admin_service import SuperAdminService

KEY = 'k' * 40
H = {'x-admin-key': KEY}
URL = '/api/admin/vendors/7/subscriptions/schedule'
UPSTREAM = 'https://dashboard.invalid/api/admin/subscriptions/cafes/7/schedule'


@pytest.fixture
def http(monkeypatch):
    fake = SimpleNamespace(request=Mock(), RequestException=requests.RequestException)
    monkeypatch.setattr(controller, 'requests', fake)
    monkeypatch.setattr(admin_auth, 'audit_request', Mock())
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY)
    monkeypatch.setenv('DASHBOARD_SERVICE_URL', 'https://dashboard.invalid/')
    return fake


@pytest.fixture
def client(http):
    app = Flask(__name__)
    app.register_blueprint(controller.subscription_schedule_bp, url_prefix='/api')
    return app.test_client()


def respond(http, status, body):
    http.request.return_value = SimpleNamespace(status_code=status, json=lambda: body)


def test_forwards_with_the_member_name_and_audits(client, http):
    assert client.get(URL).status_code == 401 and client.post(URL, json={}).status_code == 401
    http.request.assert_not_called()
    respond(http, 200, {'success': True, 'schedule': {'mode': 'manual'}})
    assert client.get(URL, headers=H).json['schedule'] == {'mode': 'manual'}
    assert http.request.call_args.args == ('GET', UPSTREAM)
    client.post(URL, json={'date': '2027-01-20', 'actor': 'forged'}, headers={**H, 'x-admin-user': 'Asha'})
    assert http.request.call_args.args == ('POST', UPSTREAM)
    assert http.request.call_args.kwargs['json'] == {'date': '2027-01-20', 'actor': 'Asha'}
    assert admin_auth.audit_request.call_args.args[1:4] == ('POST', '/admin/vendors/7/subscriptions/schedule', 200)
    client.post(URL + '/withdraw', headers=H)
    assert http.request.call_args.args == ('POST', UPSTREAM + '/withdraw')


def test_discount_forwards_only_known_fields_with_the_member_name(client, http):
    url = URL.replace('schedule', 'discount'); upstream = UPSTREAM.replace('schedule', 'discount')
    assert client.post(url, json={}).status_code == 401
    respond(http, 200, {'success': True, 'schedule': {}})
    client.post(url, json={'kind': 'percent', 'percent': 20, 'payments': 3, 'reason': 'r', 'actor': 'forged', 'x': 1}, headers={**H, 'x-admin-user': 'Asha'})
    assert http.request.call_args.args == ('POST', upstream)
    assert http.request.call_args.kwargs['json'] == {'kind': 'percent', 'percent': 20, 'price': None, 'package_code': None, 'billing_cycle': None,
                                                     'payments': 3, 'reason': 'r', 'actor': 'Asha'}
    for action in ('approval', 'remove'):
        assert client.post(f'{url}/{action}', headers=H).status_code == 200
        assert http.request.call_args.args == ('POST', f'{upstream}/{action}')
        assert admin_auth.permission_for('POST', f'/admin/vendors/7/subscriptions/discount/{action}') == 'money.write'
    assert admin_auth.permission_for('POST', '/admin/vendors/7/subscriptions/discount') == 'money.write'


def test_failures_are_readable(client, http):
    assert client.post(URL, data='x', headers=H).status_code == 400
    respond(http, 400, {'success': False, 'message': 'The date cannot be in the past'})
    r = client.post(URL, json={}, headers=H)
    assert (r.status_code, r.json['message']) == (400, 'The date cannot be in the past')
    for upstream, status in ((401, 503), (404, 502), (500, 502)):
        respond(http, upstream, {'message': 'secret detail'})
        r = client.get(URL, headers=H)
        assert r.status_code == status and 'secret' not in r.json['message']
    http.request.side_effect = requests.ConnectionError()
    assert client.get(URL, headers=H).status_code == 503


def test_only_money_roles_can_move_the_date():
    write = admin_auth.permission_for('POST', '/admin/vendors/7/subscriptions/schedule')
    assert write == 'money.write' == admin_auth.permission_for('POST', '/admin/vendors/7/subscriptions/schedule/withdraw')
    assert admin_auth.permission_for('GET', '/admin/vendors/7/subscriptions/schedule') is None


def test_next_charge_of_a_row():
    now = datetime.now(timezone.utc)
    row = dict(status='active', current_period_start=now - timedelta(days=3), current_period_end=now + timedelta(days=13),
               paid_through='2027-01-10T00:00:00+00:00', recurring_paise='149900', unit_amount=0)
    assert SuperAdminService._next_charge(row, None, now) == {'mode': 'manual', 'date': row['paid_through'], 'amount_paise': 149900}
    debit = now + timedelta(days=10)
    assert SuperAdminService._next_charge(row, {'charge_at': debit, 'amount_paise': 239900}, now) == {'mode': 'autopay', 'date': debit, 'amount_paise': 239900}
    row['terms'] = {'package_code': 'base', 'billing_cycle': 'monthly', 'extra_pc_monthly': 100.0, 'extra_pcs': 2}
    percent = dict(kind='percent', percent=20, price_paise=None, package_code=None, billing_cycle=None)
    fixed = dict(kind='fixed', percent=None, price_paise=99900, package_code='base', billing_cycle='monthly')
    amount = lambda discount: SuperAdminService._next_charge(row, None, now, discount)['amount_paise']
    assert amount(percent) == 119920 and amount(fixed) == 119900 and amount(dict(fixed, package_code='pro')) == 149900
    free = dict(row, paid_through=None, recurring_paise=None)
    assert SuperAdminService._next_charge(free, None, now) == {'mode': 'free', 'date': row['current_period_end'], 'amount_paise': 0}
    assert SuperAdminService._next_charge(dict(row, status='expired'), None, now) is None


@pytest.mark.skipif(not os.getenv('SCHEDULE_TEST_DATABASE_URL'), reason='needs PostgreSQL')
def test_list_query_on_postgres():
    from db.extensions import db
    app = Flask(__name__); app.config['SQLALCHEMY_DATABASE_URI'] = os.environ['SCHEDULE_TEST_DATABASE_URL']
    db.init_app(app)
    with app.app_context():
        for statement in (
            'DROP TABLE IF EXISTS subscription_discounts, subscription_mandates, subscriptions, packages, vendors CASCADE',
            'CREATE TABLE vendors (id INT PRIMARY KEY, cafe_name TEXT, display_name TEXT, owner_name TEXT)',
            'CREATE TABLE packages (id INT PRIMARY KEY, code TEXT, name TEXT, pc_limit INT)',
            'CREATE TABLE subscriptions (id INT PRIMARY KEY, vendor_id INT, package_id INT, status TEXT, unit_amount NUMERIC, currency TEXT, '
            'external_ref TEXT, commercial_terms JSON, current_period_start TIMESTAMPTZ, current_period_end TIMESTAMPTZ, created_at TIMESTAMPTZ DEFAULT now())',
            'CREATE TABLE subscription_mandates (vendor_id INT, status TEXT, charge_at TIMESTAMPTZ, start_at TIMESTAMPTZ, amount_paise BIGINT, created_at TIMESTAMPTZ)',
            "INSERT INTO vendors VALUES (1,'A',NULL,'x'),(2,'B',NULL,'y')", "INSERT INTO packages VALUES (1,'base','Base',5)",
            "INSERT INTO subscriptions SELECT v,v,1,'active',100,'INR',NULL,'{\"paid_through\":\"2027-01-10T00:00:00+00:00\",\"recurring_paise\":10000}',now()-interval '1 day',now()+interval '30 days' FROM generate_series(1,2) v",
            "INSERT INTO subscription_mandates VALUES (1,'cancelled',now(),NULL,1,now()),(1,'active','2027-01-05T04:30:00Z',NULL,20000,now()-interval '1 day')"):
            db.session.connection().exec_driver_sql(statement)
        db.session.commit()
        rows = {r['vendor_id']: r['next_charge'] for r in SuperAdminService.list_subscriptions()['subscriptions']}
        assert rows[1]['mode'] == 'autopay' and rows[1]['amount_paise'] == 20000 and rows[1]['date'].isoformat().startswith('2027-01-05')
        assert rows[2] == {'mode': 'manual', 'date': '2027-01-10T00:00:00+00:00', 'amount_paise': 10000}
        db.session.connection().exec_driver_sql("CREATE TABLE subscription_discounts AS SELECT 2 AS vendor_id, 'percent' AS kind, 25.5::numeric AS percent, "
                                                "NULL::bigint AS price_paise, NULL AS package_code, NULL AS billing_cycle, 3 AS payments, 1 AS used_payments, TRUE AS active")
        db.session.commit(); SuperAdminService._table_cache.clear()
        rows = {r['vendor_id']: r['next_charge'] for r in SuperAdminService.list_subscriptions()['subscriptions']}
        assert rows[1]['amount_paise'] == 20000 and rows[2]['amount_paise'] == 7450
        cafes = SuperAdminService._subscription_snapshot_map([1, 2])  # the plan column of All cafes
        assert {vendor: cafe['next_charge'] for vendor, cafe in cafes.items()} == rows
