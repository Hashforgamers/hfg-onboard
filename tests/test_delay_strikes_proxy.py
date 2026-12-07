"""Super admin > Session delay strikes: forwarding to hfg-dashboard and role checks."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from flask import Flask

from controllers import delay_strikes_controller as controller
from services import admin_auth

KEY = 'k' * 40
H = {'x-admin-key': KEY}


@pytest.fixture
def http(monkeypatch):
    fake = SimpleNamespace(request=Mock(), RequestException=requests.RequestException)
    monkeypatch.setattr(controller, 'requests', fake)
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY)
    monkeypatch.setenv('DASHBOARD_SERVICE_URL', 'https://dashboard.invalid/')
    return fake


@pytest.fixture
def client(http):
    app = Flask(__name__)
    app.register_blueprint(controller.delay_strikes_bp, url_prefix='/api')
    return app.test_client()


def respond(http, status, body):
    http.request.return_value = SimpleNamespace(status_code=status, json=lambda: body)


def test_needs_the_admin_key(client, http):
    assert client.get('/api/admin/delay-strikes/policy').status_code == 401
    http.request.assert_not_called()


def test_forwards_with_server_key_and_actor(client, http):
    respond(http, 200, {'success': True, 'global': {'max_strikes': 5}})
    response = client.get('/api/admin/delay-strikes/policy', headers=H)
    assert response.status_code == 200 and response.json['global']['max_strikes'] == 5
    args = http.request.call_args
    assert args.args == ('GET', 'https://dashboard.invalid/api/admin/delay-strikes/policy')
    assert args.kwargs['headers']['x-admin-key'] == KEY and args.kwargs['allow_redirects'] is False
    respond(http, 200, {'success': True})
    client.put('/api/admin/delay-strikes/cafes/7/policy', json={'max_strikes': 3}, headers={**H, 'x-admin-user': 'Asha'})
    sent = http.request.call_args
    assert sent.args[1].endswith('/cafes/7/policy') and sent.kwargs['json'] == {'max_strikes': 3, 'actor': 'Asha'}
    client.post('/api/admin/delay-strikes/strikes/abc-123/forgive', json={'reason': 'Power cut'}, headers=H)
    assert http.request.call_args.args[1].endswith('/strikes/abc-123/forgive')
    client.get('/api/admin/delay-strikes/cafes?q=arena', headers=H)
    assert http.request.call_args.kwargs['params'] == {'q': 'arena'}


def test_validation_errors_pass_through_and_upstream_failures_are_readable(client, http):
    respond(http, 400, {'success': False, 'message': 'max_strikes must be a whole number from 1 to 100'})
    response = client.put('/api/admin/delay-strikes/policy', json={'max_strikes': 0}, headers=H)
    assert response.status_code == 400 and 'max_strikes' in response.json['message']
    respond(http, 401, {'message': 'private upstream output'})
    response = client.get('/api/admin/delay-strikes/policy', headers=H)
    assert response.status_code == 503 and 'SUPER_ADMIN_API_KEY' in response.json['message']
    assert 'private' not in response.json['message']
    respond(http, 404, {})
    assert client.get('/api/admin/delay-strikes/cafes', headers=H).status_code == 502
    respond(http, 500, {})
    assert client.get('/api/admin/delay-strikes/cafes/7', headers=H).status_code == 502
    http.request.side_effect = requests.Timeout()
    assert client.get('/api/admin/delay-strikes/policy', headers=H).status_code == 503


def test_bad_input_is_rejected_locally(client, http):
    assert client.put('/api/admin/delay-strikes/policy', data='nope', headers=H).status_code == 400
    assert client.post('/api/admin/delay-strikes/strikes/x;drop/forgive', json={'reason': 'abc'}, headers=H).status_code == 404
    http.request.assert_not_called()


def test_permissions():
    assert admin_auth.permission_for('GET', '/admin/delay-strikes/cafes') is None
    assert admin_auth.permission_for('PUT', '/admin/delay-strikes/policy') == 'settings.write'
    assert admin_auth.permission_for('PUT', '/admin/delay-strikes/cafes/7/policy') == 'settings.write'
    assert admin_auth.permission_for('DELETE', '/admin/delay-strikes/cafes/7/policy') == 'settings.write'
    assert admin_auth.permission_for('POST', '/admin/delay-strikes/strikes/abc/forgive') == 'cafes.write'
    assert not admin_auth.can('operations', 'settings.write') and admin_auth.can('operations', 'cafes.write')
