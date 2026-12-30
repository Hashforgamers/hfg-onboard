"""Super admin > Streaming: forwarding to hfg-user-onboard."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from flask import Flask

from controllers import live_controller as controller
from services.admin_auth import permission_for

KEY = 'k' * 40
H = {'x-admin-key': KEY}


@pytest.fixture
def http(monkeypatch):
    fake = SimpleNamespace(request=Mock(), RequestException=requests.RequestException)
    monkeypatch.setattr(controller, 'requests', fake)
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY)
    monkeypatch.setenv('USER_ONBOARD_BACKEND_URL', 'https://users.invalid/')
    fake.request.return_value = SimpleNamespace(status_code=200, json=lambda: {'success': True})
    return fake


@pytest.fixture
def client(http):
    app = Flask(__name__)
    app.register_blueprint(controller.live_bp, url_prefix='/api')
    return app.test_client()


def test_needs_the_admin_key(client, http):
    assert client.get('/api/admin/live').status_code == 401
    http.request.assert_not_called()


def test_forwards_known_calls_with_the_real_actor(client, http):
    client.post('/api/admin/live/streams/s1/end', json={'reason': 'Not gaming', 'actor': 'faked'}, headers={**H, 'x-admin-user': 'Asha'})
    sent = http.request.call_args
    assert sent.args == ('POST', 'https://users.invalid/api/admin/live/streams/s1/end')
    assert sent.kwargs['json'] == {'reason': 'Not gaming', 'actor': 'Asha'} and sent.kwargs['headers'] == {'x-admin-key': KEY}
    for method, path in (('get', ''), ('get', '/stats'), ('patch', '/settings'), ('get', '/streams/s1'), ('post', '/streams/s1/visibility'),
                         ('post', '/streams/s1/messages/m1/delete'), ('post', '/scheduled/u1/cancel'), ('post', '/hosts/h1/block'),
                         ('post', '/hosts/h1/unblock')):
        assert client.open('/api/admin/live' + path, method=method, json={}, headers=H).status_code == 200, path


def test_refuses_everything_else(client, http):
    for method, path in (('post', '/settings'), ('get', '/streams/a.b'), ('post', '/streams/s1'), ('get', '/../whatsapp/config'),
                         ('post', '/hosts/h1/delete')):
        assert client.open('/api/admin/live' + path, method=method, json={}, headers=H).status_code in (404, 405), path
    assert client.post('/api/admin/live/streams/s1/end', headers=H).status_code == 400
    http.request.assert_not_called()


def test_problems_are_explained(client, http):
    def answer(status, body):
        http.request.return_value = SimpleNamespace(status_code=status, json=lambda: body)
        return client.get('/api/admin/live', headers=H)
    assert answer(401, {}).status_code == 503
    assert 'latest hfg-user-onboard deploy' in answer(404, {'message': 'x'}).json['message']
    assert answer(409, {'code': 'live', 'message': 'This stream has already ended.'}).json['message'] == 'This stream has already ended.'
    assert answer(500, {'message': 'Traceback'}).json['message'] == 'Hash Live could not be reached. Try again in a minute.'
    http.request.side_effect = requests.ConnectionError()
    assert client.get('/api/admin/live', headers=H).status_code == 503


def test_rules_need_settings_write():
    assert permission_for('PATCH', '/admin/live/settings') == 'settings.write'
    assert permission_for('POST', '/admin/live/hosts/h1/block') == 'cafes.write'
    assert permission_for('GET', '/admin/live') is None
