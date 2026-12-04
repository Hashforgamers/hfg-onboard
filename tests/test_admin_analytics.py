"""Super-admin analytics: parameter validation, endpoint auth, and (optionally) every report on PostgreSQL.

The PostgreSQL tests run when ANALYTICS_TEST_DATABASE_URL points to a disposable database. They
build a small fixture schema inside their own ``analytics_test`` schema and drop it afterwards.
"""
import os
from datetime import date

import pytest
from flask import Flask
from sqlalchemy import create_engine, text

from controllers import admin_analytics_controller as controller
from services import admin_analytics as analytics

KEY = 'k' * 40


# --- parameters ------------------------------------------------------------------------------

def test_defaults_to_last_30_days():
    p = analytics.parse_params({}, today=date(2026, 12, 4))
    assert p['start'] == date(2026, 11, 5) and p['end'] == date(2026, 12, 4)
    assert p['channel'] is None and p['basis'] == 'transactions'
    assert p['page'] == 1 and p['per_page'] == analytics.PAGE_SIZE


def test_rejects_bad_filters():
    for args in (
        {'start': '2026-12-05', 'end': '2026-12-01'},
        {'start': 'yesterday'},
        {'start': '2020-01-01', 'end': '2026-12-01'},
        {'channel': 'kiosk'},
        {'basis': 'logins'},
        {'page': 'x'},
    ):
        with pytest.raises(analytics.ReportError):
            analytics.parse_params(args, today=date(2026, 12, 4))


def test_page_size_is_capped():
    p = analytics.parse_params({'per_page': '500', 'page': '0'}, today=date(2026, 12, 4))
    assert p['per_page'] == analytics.MAX_PAGE_SIZE and p['page'] == 1


def test_month_series_covers_partial_months():
    assert analytics._months(date(2026, 11, 20), date(2027, 1, 3)) == ['2026-11-01', '2026-12-01', '2027-01-01']


# --- endpoints -------------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(controller.admin_analytics_bp, url_prefix='/api')
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY)
    calls = []
    monkeypatch.setattr(analytics, 'run_report', lambda name, params: calls.append((name, params)) or {'rows': []})
    client = app.test_client()
    client.calls = calls
    return client


def test_requires_super_admin_key(client):
    assert client.get('/api/admin/analytics/overview').status_code == 401
    assert client.get('/api/admin/analytics/overview', headers={'x-admin-key': 'wrong'}).status_code == 401
    assert client.calls == []


def test_runs_known_report_with_filters(client):
    response = client.get('/api/admin/analytics/monthly?start=2026-01-01&end=2026-03-31&channel=app&basis=wallet',
                          headers={'Authorization': f'Bearer {KEY}'})
    assert response.status_code == 200
    assert response.get_json()['success'] is True
    name, params = client.calls[0]
    assert name == 'monthly' and params['channel'] == 'app' and params['basis'] == 'wallet'


def test_unknown_report_and_bad_params(client):
    headers = {'x-admin-key': KEY}
    assert client.get('/api/admin/analytics/drop-tables', headers=headers).status_code == 404
    assert client.get('/api/admin/analytics/overview?channel=x', headers=headers).status_code == 400


def test_lists_reports(client):
    data = client.get('/api/admin/analytics/reports', headers={'x-admin-key': KEY}).get_json()
    assert 'overview' in data['reports'] and data['page_size'] == 25


# --- PostgreSQL ------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE users (id INT PRIMARY KEY, platform TEXT, created_at TIMESTAMP);
CREATE TABLE vendors (id INT PRIMARY KEY, cafe_name TEXT);
CREATE TABLE bookings (id INT PRIMARY KEY, user_id INT, game_id INT, status TEXT, created_at TIMESTAMP);
CREATE TABLE transactions (
  id INT PRIMARY KEY, booking_id INT, vendor_id INT, user_id INT, user_name TEXT,
  booked_date DATE, booking_time TIME, amount FLOAT, original_amount FLOAT, discounted_amount FLOAT,
  mode_of_payment TEXT, booking_type TEXT, settlement_status TEXT);
CREATE TABLE booking_extra_services (id SERIAL PRIMARY KEY, booking_id INT, total_price NUMERIC, quantity INT);
CREATE TABLE hash_wallet_transactions (id SERIAL PRIMARY KEY, user_id INT, "timestamp" TIMESTAMP);
CREATE TABLE fcm_tokens (id SERIAL PRIMARY KEY, user_id INT, platform TEXT, created_at TIMESTAMP);
CREATE TABLE monthly_credit_accounts (id SERIAL PRIMARY KEY, user_id INT, city TEXT, is_active BOOLEAN);

INSERT INTO users VALUES (1, 'app', '2026-10-03'), (2, 'dashboard', '2026-10-20'), (3, 'app', '2026-11-02'), (4, NULL, '2026-11-15');
INSERT INTO vendors VALUES (10, 'Alpha Arena'), (11, 'Beta Base');
INSERT INTO bookings VALUES
  (100, 1, 1, 'confirmed', '2026-10-05'), (101, 2, 1, 'pending_acceptance', '2026-10-21'),
  (102, 1, 1, 'confirmed', '2026-11-06'), (103, 3, 1, 'cancelled', '2026-11-08'),
  (104, 4, 1, 'confirmed', '2026-12-01');
INSERT INTO transactions VALUES
  (1, 100, 10, 1, 'A', '2026-10-05', '10:00', 200, 250, 50, 'gateway', 'booking', 'pending'),
  (2, 101, 10, 2, 'B', '2026-10-21', '11:00', 150, 150, 0, 'pay_at_cafe', 'pay_at_cafe', 'pending'),
  (3, 102, 11, 1, 'A', '2026-11-06', '12:00', 300, 300, 0, 'Wallet', 'booking', 'settled'),
  (4, 103, 11, 3, 'C', '2026-11-08', '13:00', 100, 100, 0, 'cash', 'direct', 'pending'),
  (5, 104, 10, 4, 'D', '2026-12-01', '14:00', 120, 120, 0, 'online', 'booking', 'pending'),
  (6, 102, 11, 1, 'A', '2026-11-06', '12:30', 40, 40, 0, 'cash', 'extra', 'pending');
INSERT INTO booking_extra_services (booking_id, total_price, quantity) VALUES (102, 40, 2), (100, 30, 1);
INSERT INTO hash_wallet_transactions (user_id, "timestamp") VALUES (1, '2026-11-09'), (3, '2026-11-10');
INSERT INTO fcm_tokens (user_id, platform, created_at) VALUES (1, 'android', '2026-10-03'), (1, 'ios', '2026-10-04'), (3, 'android', '2026-11-02');
INSERT INTO monthly_credit_accounts (user_id, city, is_active) VALUES (1, 'Pune', true), (2, '', true);
"""


@pytest.fixture
def pg():
    url = os.getenv('ANALYTICS_TEST_DATABASE_URL')
    if not url:
        pytest.skip('ANALYTICS_TEST_DATABASE_URL not configured')
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text('DROP SCHEMA IF EXISTS analytics_test CASCADE'))
        conn.execute(text('CREATE SCHEMA analytics_test'))
    engine = create_engine(url, connect_args={'options': '-csearch_path=analytics_test'})
    with engine.begin() as conn:
        for statement in SCHEMA.split(';'):
            if statement.strip():
                conn.execute(text(statement))
    connection = engine.connect()
    yield connection
    connection.close()
    engine.dispose()
    with admin.begin() as conn:
        conn.execute(text('DROP SCHEMA IF EXISTS analytics_test CASCADE'))
    admin.dispose()


def run(pg, name, **args):
    params = analytics.parse_params({'start': '2026-10-01', 'end': '2026-12-31', **args}, today=date(2026, 12, 31))
    return analytics.run_report(name, params, session=pg)


def test_pg_every_report_runs(pg):
    for name in analytics.REPORTS:
        result = run(pg, name)
        assert 'range' in result, name


def test_pg_overview_and_channel_filter(pg):
    current = run(pg, 'overview')['current']
    assert current['revenue'] == 910 and current['bookings'] == 5 and current['new_users'] == 4
    assert current['active_cafes'] == 2
    app_only = run(pg, 'overview', channel='app')['current']
    assert app_only['revenue'] == 640 and app_only['active_gamers'] == 2
    unknown = run(pg, 'overview', channel='unknown')['current']
    assert unknown['revenue'] == 120


def test_pg_monthly_zero_fills_and_bases(pg):
    rows = {r['month_start']: r for r in run(pg, 'monthly')['rows']}
    assert list(rows) == ['2026-10-01', '2026-11-01', '2026-12-01']
    assert rows['2026-11-01']['revenue'] == 440 and rows['2026-11-01']['bookings'] == 2
    assert rows['2026-11-01']['mau'] == 2 and rows['2026-10-01']['new_users'] == 2
    wallet = {r['month_start']: r['mau'] for r in run(pg, 'monthly', basis='wallet')['rows']}
    assert wallet == {'2026-10-01': 0, '2026-11-01': 2, '2026-12-01': 0}


def test_pg_retention_and_cohorts(pg):
    retention = {r['signup_month']: r for r in run(pg, 'retention')['rows']}
    october = retention['2026-10-01']
    assert october['cohort_size'] == 2 and october['active_m1'] == 1 and october['retention_m1_pct'] == 50
    cohorts = run(pg, 'cohorts')['rows']
    assert {'signup_month': '2026-10-01', 'month_offset': 1, 'active_users': 1} .items() <= cohorts[1].items()


def test_pg_extras_attach_and_paging(pg):
    result = run(pg, 'extras', per_page='1')
    assert len(result['rows']) == 1 and result['has_more'] is True
    top = result['rows'][0]
    assert top['cafe_name'] == 'Beta Base' and top['extras_revenue'] == 40 and top['bookings_with_extras'] == 1


def test_pg_transactions_payment_origin(pg):
    result = run(pg, 'transactions')
    assert result['total'] == 6
    origins = {r['transaction_id']: r['payment_origin'] for r in result['rows']}
    assert origins[1] == 'hash_app' and origins[3] == 'hash_app' and origins[4] == 'cafe'


def test_pg_signups_daily_uses_latest_token(pg):
    rows = {r['created_date']: r for r in run(pg, 'signups-daily')['rows']}
    assert rows['2026-10-03']['ios'] == 1 and rows['2026-10-03']['android'] == 0
    assert rows['2026-11-15']['no_device'] == 1


def test_pg_vendor_adoption(pg):
    rows = {r['vendor_id']: r for r in run(pg, 'vendor-adoption')['rows']}
    assert rows[10]['adoption_channel'] == 'app_first'


def test_pg_report_is_read_only(pg):
    with pytest.raises(Exception):
        params = analytics.parse_params({}, today=date(2026, 12, 31))
        analytics.REPORTS['__write__'] = lambda session, p: session.execute(text('DELETE FROM users')) and {}
        try:
            analytics.run_report('__write__', params, session=pg)
        finally:
            analytics.REPORTS.pop('__write__', None)
    pg.rollback()
    assert pg.execute(text('SELECT COUNT(*) FROM users')).scalar_one() == 4


def test_pg_retention_blanks_months_after_range(pg):
    rows = {r['signup_month']: r for r in run(pg, 'retention', end='2026-11-30')['rows']}
    assert rows['2026-11-01']['retention_m1_pct'] is None and rows['2026-10-01']['retention_m2_pct'] is None
    assert rows['2026-10-01']['retention_m1_pct'] == 50
