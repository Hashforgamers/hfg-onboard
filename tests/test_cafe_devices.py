"""Super admin > cafe devices: forwarding to hfg-dashboard and role checks."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from flask import Flask

from controllers import cafe_devices_controller as controller
from services import admin_auth

KEY = 'k' * 40
H = {'x-admin-key': KEY}
URL = '/api/admin/vendors/7/devices'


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
    app.register_blueprint(controller.cafe_devices_bp, url_prefix='/api')
    return app.test_client()


def respond(http, status, body):
    http.request.return_value = SimpleNamespace(status_code=status, json=lambda: body)


def test_needs_the_admin_key(client, http):
    assert client.get(URL).status_code == 401
    assert client.post(URL + '/unlink', json={'all': True}).status_code == 401
    http.request.assert_not_called()


def test_lists_and_unlinks_through_the_dashboard_service(client, http):
    respond(http, 200, {'success': True, 'devices': []})
    assert client.get(URL, headers=H).json['devices'] == []
    assert http.request.call_args.args == ('GET', 'https://dashboard.invalid/api/admin/devices/cafes/7')
    client.post(URL + '/unlink', json={'console_ids': [5], 'actor': 'forged'}, headers={**H, 'x-admin-user': 'Asha'})
    sent = http.request.call_args
    assert sent.args == ('POST', 'https://dashboard.invalid/api/admin/devices/cafes/7/unlink')
    assert sent.kwargs['json'] == {'console_ids': [5], 'actor': 'Asha'}
    assert sent.kwargs['headers']['x-admin-key'] == KEY and sent.kwargs['allow_redirects'] is False
    assert admin_auth.audit_request.call_args.args[1:4] == ('POST', '/admin/vendors/7/devices/unlink', 200)


def test_failures_are_readable(client, http):
    respond(http, 400, {'success': False, 'message': 'Choose the devices to unlink'})
    r = client.post(URL + '/unlink', json={}, headers=H)
    assert (r.status_code, r.json['message']) == (400, 'Choose the devices to unlink')
    for upstream, status in ((401, 503), (404, 502), (500, 502)):
        respond(http, upstream, {'error': 'secret detail'})
        r = client.get(URL, headers=H)
        assert r.status_code == status and 'secret' not in r.json['message']
    http.request.side_effect = requests.ConnectionError()
    assert client.get(URL, headers=H).status_code == 503


def test_roles():
    write = admin_auth.permission_for('POST', '/admin/vendors/7/devices/unlink')
    assert [r for r in ('owner', 'admin', 'operations', 'finance', 'viewer') if admin_auth.can(r, write)] == ['owner', 'admin', 'operations']
    assert admin_auth.permission_for('GET', '/admin/vendors/7/devices') is None
