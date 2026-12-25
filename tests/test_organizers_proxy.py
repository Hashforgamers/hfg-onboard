"""Super admin > Tournament hosts: forwarding to hfg-dashboard and role checks."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from flask import Flask

from controllers import organizers_controller as controller
from services import admin_auth

KEY = 'k' * 40
H = {'x-admin-key': KEY}
EVENT = '0b6f2f0a-1111-4222-8333-444455556666'


@pytest.fixture
def http(monkeypatch):
    fake = SimpleNamespace(request=Mock(), RequestException=requests.RequestException)
    monkeypatch.setattr(controller, 'requests', fake)
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY)
    monkeypatch.setenv('DASHBOARD_SERVICE_URL', 'https://dashboard.invalid/')
    fake.request.return_value = SimpleNamespace(status_code=200, json=lambda: {'success': True, 'data': []})
    return fake


@pytest.fixture
def client(http):
    app = Flask(__name__)
    app.register_blueprint(controller.organizers_bp, url_prefix='/api')
    return app.test_client()


def test_needs_the_admin_key(client, http):
    assert client.get('/api/admin/organizers').status_code == 401
    http.request.assert_not_called()


def test_forwards_known_calls_with_the_actor(client, http):
    assert client.get('/api/admin/organizers?status=submitted&q=owls&x=1', headers=H).status_code == 200
    sent = http.request.call_args
    assert sent.args == ('GET', 'https://dashboard.invalid/api/admin/organizers')
    assert sent.kwargs['params'] == {'status': 'submitted', 'q': 'owls'} and sent.kwargs['headers'] == {'x-admin-key': KEY}
    client.post('/api/admin/organizers/7/decision', json={'action': 'verify', 'actor': 'faked'}, headers={**H, 'x-admin-user': 'Asha'})
    assert http.request.call_args.kwargs['json'] == {'action': 'verify', 'actor': 'Asha'}
    for method, path in (('post', ''), ('patch', '/7'), ('delete', '/7'), ('post', '/7/team'), ('delete', '/7/team/3'),
                         ('get', '/tournaments'), ('get', '/money'), ('get', '/disputes'), ('post', f'/disputes/{EVENT}'),
                         ('patch', '/settings'), ('put', '/7/payment-details'), ('post', f'/refunds/{EVENT}'),
                         ('post', f'/7/documents/{EVENT}'), ('post', f'/7/documents/{EVENT}/open'), ('post', f'/7/tournaments/{EVENT}/cancel'),
                         ('get', f'/tournaments/{EVENT}'), ('post', f'/tournaments/{EVENT}/cancel'), ('post', f'/tournaments/{EVENT}/visibility')):
        assert getattr(client, method)('/api/admin/organizers' + path, json={}, headers=H).status_code == 200, path


def test_tournament_filters_are_forwarded(client, http):
    client.get('/api/admin/organizers/tournaments?page=2&run_by=cafe&prize=overdue&status=ongoing&q=cup&x=1', headers=H)
    assert http.request.call_args.kwargs['params'] == {'page': '2', 'run_by': 'cafe', 'prize': 'overdue', 'status': 'ongoing', 'q': 'cup'}


def test_refuses_everything_else(client, http):
    for method, path in (('get', '/../delay-strikes/policy'), ('get', '/7/secrets'), ('delete', '/7/tournaments/1'),
                         ('post', '/7'), ('get', '/7%0a'), ('get', '//evil.invalid')):
        assert getattr(client, method)('/api/admin/organizers' + path, json={}, headers=H).status_code in (301, 308, 404, 405), path
    http.request.assert_not_called()


def test_errors_are_readable(client, http):
    def reply(status, body):
        http.request.return_value = SimpleNamespace(status_code=status, json=lambda: body)
        return client.get('/api/admin/organizers', headers=H)
    r = reply(409, {'success': False, 'message': 'Suspend it instead.', 'code': 'has_tournaments'})
    assert r.status_code == 409 and r.json['message'] == 'Suspend it instead.' and r.json['code'] == 'has_tournaments'
    assert reply(401, {'message': 'x'}).status_code == 503
    assert reply(500, {'message': 'trace'}).json['message'].endswith('(sql/20261228_host_platform.sql).')
    http.request.side_effect = requests.Timeout()
    assert client.get('/api/admin/organizers', headers=H).status_code == 503


def test_roles():
    for method in ('POST', 'PATCH', 'DELETE'):
        assert admin_auth.permission_for(method, '/admin/organizers/7') == 'cafes.write'
    assert admin_auth.permission_for('GET', '/admin/organizers') is None
    assert admin_auth.permission_for('PATCH', '/admin/organizers/settings') == 'settings.write'
    assert admin_auth.permission_for('PUT', '/admin/organizers/7/payment-details') == 'money.write'
    assert admin_auth.permission_for('POST', f'/admin/organizers/refunds/{EVENT}') == 'money.write'
    assert admin_auth.permission_for('POST', f'/admin/organizers/7/documents/{EVENT}/open') == 'cafes.write'
    assert not admin_auth.can('viewer', 'cafes.write') and admin_auth.can('operations', 'cafes.write')
