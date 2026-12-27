"""Super admin > cafe bookings: forwarding to hfg-booking and role checks."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from flask import Flask

from controllers import cafe_bookings_controller as controller
from services import admin_auth

KEY = 'k' * 40
H = {'x-admin-key': KEY, 'x-admin-user': 'Asha'}
URL = '/api/admin/vendors/7/bookings'
UPSTREAM = 'https://booking.invalid/api/admin/cafes/7/bookings'


@pytest.fixture
def http(monkeypatch):
    fake = SimpleNamespace(request=Mock(), RequestException=requests.RequestException)
    monkeypatch.setattr(controller, 'requests', fake)
    monkeypatch.setattr(admin_auth, 'audit_request', Mock())
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY)
    monkeypatch.setenv('BOOKING_SERVICE_URL', 'https://booking.invalid/')
    return fake


@pytest.fixture
def client(http):
    app = Flask(__name__)
    app.register_blueprint(controller.cafe_bookings_bp, url_prefix='/api')
    return app.test_client()


def respond(http, status, body):
    http.request.return_value = SimpleNamespace(status_code=status, json=lambda: body)


def test_needs_the_admin_key(client, http):
    assert client.get(URL).status_code == 401
    assert client.get(URL + '/5/options').status_code == 401
    assert client.patch(URL + '/5', json={'slot_id': 1}).status_code == 401
    assert client.post(URL + '/discard', json={'booking_ids': [5]}).status_code == 401
    http.request.assert_not_called()


def test_forwards_reads(client, http):
    respond(http, 200, {'success': True, 'bookings': []})
    assert client.get(URL + '?view=past&search=asha&junk=1', headers=H).json['bookings'] == []
    assert http.request.call_args.args == ('GET', UPSTREAM)
    assert http.request.call_args.kwargs['params'] == {'view': 'past', 'search': 'asha'}
    client.get(URL + '/5/options?date=2026-12-24', headers=H)
    assert http.request.call_args.args == ('GET', UPSTREAM + '/5/options')
    assert http.request.call_args.kwargs['params'] == {'refresh': '1', 'date': '2026-12-24'}


def test_forwards_changes_with_the_signed_in_name(client, http):
    respond(http, 200, {'success': True})
    client.patch(URL + '/5', json={'slot_id': 9, 'date': '2026-12-24', 'actor': 'forged', 'status': 'x'}, headers=H)
    sent = http.request.call_args
    assert sent.args == ('PATCH', UPSTREAM + '/5')
    assert sent.kwargs['json'] == {'slot_id': 9, 'date': '2026-12-24', 'actor': 'Asha'}
    assert sent.kwargs['headers']['x-admin-key'] == KEY and sent.kwargs['allow_redirects'] is False
    client.post(URL + '/discard', json={'booking_ids': [5], 'refund': 'none', 'reason': 'Test'}, headers=H)
    assert http.request.call_args.args == ('POST', UPSTREAM + '/discard')
    assert http.request.call_args.kwargs['json'] == {'booking_ids': [5], 'refund': 'none', 'reason': 'Test', 'actor': 'Asha'}
    assert admin_auth.audit_request.call_args.args[1:4] == ('POST', '/admin/vendors/7/bookings/discard', 200)


def test_failures_are_readable(client, http):
    respond(http, 409, {'success': False, 'code': 'station_busy', 'message': 'PS02 is busy.'})
    r = client.patch(URL + '/5', json={'console_id': 2}, headers=H)
    assert (r.status_code, r.json['message'], r.json['code']) == (409, 'PS02 is busy.', 'station_busy')
    respond(http, 404, {'code': 'not_found', 'message': 'Booking not found for this cafe.'})
    assert client.get(URL + '/5/options', headers=H).status_code == 404
    for upstream, status in ((401, 503), (404, 502), (500, 502)):
        respond(http, upstream, {'error': 'secret detail'})
        r = client.get(URL, headers=H)
        assert r.status_code == status and 'secret' not in r.json['message']
    http.request.side_effect = requests.ConnectionError()
    assert client.get(URL, headers=H).status_code == 503
    assert 'before you retry' in client.post(URL + '/discard', json={}, headers=H).json['message']


def test_roles():
    for method, path in (('PATCH', '/admin/vendors/7/bookings/5'), ('POST', '/admin/vendors/7/bookings/discard')):
        write = admin_auth.permission_for(method, path)
        assert [r for r in ('owner', 'admin', 'operations', 'finance', 'viewer') if admin_auth.can(r, write)] == ['owner', 'admin', 'operations']
    assert admin_auth.permission_for('GET', '/admin/vendors/7/bookings') is None


def test_bookings_of_every_cafe_and_refunds(client, http):
    base = 'https://booking.invalid/api/admin/'
    for path in ('bookings', 'booking-refunds'):
        assert client.get(f'/api/admin/{path}').status_code == 401
    assert client.post('/api/admin/booking-refunds/9/sent', json={'reference': 'rfnd_1'}).status_code == 401
    http.request.assert_not_called()
    respond(http, 200, {'success': True})
    client.get('/api/admin/bookings?date=2026-12-24&state=active&junk=1', headers=H)
    assert http.request.call_args.args == ('GET', base + 'bookings') and http.request.call_args.kwargs['params'] == {'date': '2026-12-24', 'state': 'active'}
    client.get('/api/admin/booking-refunds?holder=cafe&status=sent', headers=H)
    assert http.request.call_args.kwargs['params'] == {'holder': 'cafe', 'status': 'sent'}
    client.post('/api/admin/booking-refunds/9/sent', json={'reference': 'rfnd_1', 'actor': 'forged', 'amount': 1}, headers=H)
    assert http.request.call_args.args == ('POST', base + 'booking-refunds/9/sent')
    assert http.request.call_args.kwargs['json'] == {'reference': 'rfnd_1', 'actor': 'Asha'}
    client.post('/api/admin/booking-refunds/9/reopen', json={'reason': 'Bounced'}, headers=H)
    assert http.request.call_args.kwargs['json'] == {'reason': 'Bounced', 'actor': 'Asha'}
    assert admin_auth.permission_for('POST', '/admin/booking-refunds/9/sent') == 'money.write'
    assert admin_auth.permission_for('GET', '/admin/booking-refunds') is None
    assert not admin_auth.can('operations', 'money.write') and admin_auth.can('finance', 'money.write')


def test_whatsapp_credits(client, http):
    url, upstream = '/api/admin/vendors/7/whatsapp-credits', 'https://booking.invalid/api/admin/cafes/7/whatsapp-credits'
    assert client.get(url).status_code == client.post(url, json={'credits': 5}).status_code == 401
    http.request.assert_not_called()
    respond(http, 200, {'success': True, 'credits': 120})
    assert client.get(url, headers=H).json['credits'] == 120
    assert http.request.call_args.args == ('GET', upstream)
    client.post(url, json={'credits': 50, 'idempotency_key': 'k', 'actor': 'forged'}, headers=H)
    assert http.request.call_args.args == ('POST', upstream)
    assert http.request.call_args.kwargs['json'] == {'credits': 50, 'idempotency_key': 'k', 'actor': 'Asha'}
    assert admin_auth.audit_request.call_args.args[1:4] == ('POST', '/admin/vendors/7/whatsapp-credits', 200)
    respond(http, 404, {})
    assert client.get(url, headers=H).json['message'] == 'WhatsApp credits need the latest booking service deploy.'
    write = admin_auth.permission_for('POST', '/admin/vendors/7/whatsapp-credits')
    assert [r for r in admin_auth.ROLES if admin_auth.can(r, write)] == ['owner', 'admin', 'finance']
    assert admin_auth.permission_for('GET', '/admin/vendors/7/whatsapp-credits') is None
    assert admin_auth.permission_for('POST', '/admin/vendors/7/subscriptions/change') == 'money.write'
