"""PS TV app releases (super admin > TV app releases).

Pure checks always run. The PostgreSQL flow (draft, publish, roll back, withdraw,
fleet versions, routes) uses ONBOARDING_LEADS_TEST_DATABASE_URL, a disposable database.
"""
import hashlib
import io
import os
import zipfile
from pathlib import Path

import pytest
from flask import Flask
from sqlalchemy import text

from services import tv_releases as service
from services.tv_releases import ReleaseError

SQL = Path(__file__).resolve().parents[1] / 'sql' / '20261215_console_tv_releases.sql'
ASSET = 'https://github.com/hashforgamers/pstv/releases/download/v1.2.0/hash-pstv-1.2.0.apk'


def apk_bytes(tag=b'1'):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('AndroidManifest.xml', b'\x03\x00' + tag)
        archive.writestr('classes.dex', b'dex')
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, body, status=200, content_type='application/vnd.android.package-archive'):
        self.body, self.status_code, self.headers = body, status, {'Content-Type': content_type}

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def iter_content(self, chunk_size):
        for i in range(0, len(self.body), chunk_size):
            yield self.body[i:i + chunk_size]


def fake_get(body, **kw):
    return lambda url, **_: FakeResponse(body, **kw)


# --- pure -------------------------------------------------------------------------------

def test_validate_accepts_direct_apk_links_and_refuses_the_rest():
    ok = service.validate({'version': '1.2.0', 'download_url': ASSET, 'notes': ' Faster pairing '})
    assert ok == {'version': '1.2.0', 'download_url': ASSET, 'notes': 'Faster pairing', 'required': False, 'auto_update': True}
    assert service.validate({'version': '2.0.0-beta.1', 'download_url': 'https://cdn.example.com/pstv.apk'})['version'] == '2.0.0-beta.1'
    for bad in ({'version': 'v1', 'download_url': ASSET}, {'version': '1.2.0', 'download_url': 'http://x/a.apk'},
                {'version': '1.2.0', 'download_url': 'https://drive.google.com/file/d/abc/view'},
                {'version': '1.2.0', 'download_url': 'https://github.com/hashforgamers/pstv/archive/refs/tags/v1.zip'},
                {'version': '1.2.0', 'download_url': 'https://user:pw@cdn.example.com/a.apk'},
                {'version': '1.2.0', 'download_url': ASSET, 'required': 'yes'}):
        with pytest.raises(ReleaseError):
            service.validate(bad)


def test_version_order_and_minimum_version():
    assert service.version_key('1.10.0') > service.version_key('1.9.9') > service.version_key('1.9.9-beta')
    rows = [{'version': '1.0.0', 'status': 'published', 'required': True, 'is_current': False},
            {'version': '1.1.0', 'status': 'published', 'required': True, 'is_current': True},
            {'version': '1.2.0', 'status': 'withdrawn', 'required': True, 'is_current': False},
            {'version': '1.0.5', 'status': 'published', 'required': False, 'is_current': False}]
    assert service.min_version(rows) == '1.1.0'
    rows[1]['required'] = False
    assert service.min_version(rows) == '1.0.0'
    assert service.min_version([dict(rows[0], is_current=False)]) is None


def test_inspect_apk_fills_checksum_and_refuses_non_apks():
    body = apk_bytes()
    result = service.inspect_apk(ASSET, get=fake_get(body))
    assert result == {'sha256': hashlib.sha256(body).hexdigest(), 'size_bytes': len(body)}
    with pytest.raises(ReleaseError, match='web page'):
        service.inspect_apk(ASSET, get=fake_get(b'<html>', content_type='text/html'))
    with pytest.raises(ReleaseError, match='not an Android app'):
        service.inspect_apk(ASSET, get=fake_get(b'MZ not a zip'))
    plain_zip = io.BytesIO()
    with zipfile.ZipFile(plain_zip, 'w') as z:
        z.writestr('readme.txt', 'hi')
    with pytest.raises(ReleaseError, match='AndroidManifest'):
        service.inspect_apk(ASSET, get=fake_get(plain_zip.getvalue()))
    with pytest.raises(ReleaseError, match='404'):
        service.inspect_apk(ASSET, get=fake_get(b'', status=404))


def test_permission_needs_settings_write():
    from services.admin_auth import permission_for
    assert permission_for('POST', '/admin/tv-releases/3/publish') == 'settings.write'
    assert permission_for('GET', '/admin/tv-releases') is None


# --- PostgreSQL -------------------------------------------------------------------------

@pytest.fixture
def app():
    url = os.getenv('ONBOARDING_LEADS_TEST_DATABASE_URL')
    if not url:
        pytest.skip('ONBOARDING_LEADS_TEST_DATABASE_URL not configured')
    from db.extensions import db
    flask_app = Flask(__name__)
    flask_app.config.update(SQLALCHEMY_DATABASE_URI=url, SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(flask_app)
    with flask_app.app_context():
        db.session.execute(text('DROP TABLE IF EXISTS console_tv_releases, console_link_sessions, device_commands CASCADE'))
        db.session.commit()
        for _ in range(2):  # repeatable
            raw = db.engine.raw_connection()
            raw.cursor().execute(SQL.read_text()); raw.commit(); raw.close()
        yield flask_app
        db.session.rollback()


def test_draft_publish_rollback_withdraw_and_fleet(app):
    from db.extensions import db
    v1, v2 = apk_bytes(b'1'), apk_bytes(b'2')
    draft = service.save_draft({'version': '1.0.0', 'download_url': ASSET, 'notes': 'First'}, 'asha@hash', inspect=lambda u: service.inspect_apk(u, get=fake_get(v1)))
    db.session.commit()
    assert draft['status'] == 'draft' and draft['sha256'] == hashlib.sha256(v1).hexdigest() and draft['checked_at']
    # The file changed after the check: publishing is refused.
    with pytest.raises(ReleaseError, match='changed'):
        service.publish(draft['id'], 'asha@hash', inspect=lambda u: service.inspect_apk(u, get=fake_get(v2)))
    db.session.rollback()
    first = service.publish(draft['id'], 'asha@hash', inspect=lambda u: service.inspect_apk(u, get=fake_get(v1)))
    db.session.commit()
    assert first['release']['is_current'] and first['rollback'] is False
    second = service.save_draft({'version': '1.1.0', 'download_url': ASSET.replace('1.2.0', '1.1.0'), 'required': True},
                                'asha@hash', inspect=lambda u: service.inspect_apk(u, get=fake_get(v2)))
    service.publish(second['id'], 'asha@hash', inspect=lambda u: service.inspect_apk(u, get=fake_get(v2)))
    db.session.commit()
    view = service.overview()
    assert view['current']['version'] == '1.1.0' and view['min_version'] == '1.1.0'
    assert [r['version'] for r in view['releases']] == ['1.1.0', '1.0.0']
    assert view['fleet'] == {'available': False, 'versions': [], 'total': 0}  # dashboard tables not in this database
    # A published file can't be swapped, but its notes can be corrected.
    with pytest.raises(ReleaseError, match='already published'):
        service.save_draft({'version': '1.1.0', 'download_url': ASSET}, 'x', inspect=lambda u: {})
    db.session.rollback()
    fixed = service.save_draft({'version': '1.1.0', 'download_url': ASSET.replace('1.2.0', '1.1.0'), 'notes': 'Fixes lock', 'required': True}, 'x', inspect=lambda u: {})
    assert fixed['notes'] == 'Fixes lock'
    db.session.commit()
    # Roll back to 1.0.0.
    back = service.publish(draft['id'], 'ravi@hash', inspect=lambda u: service.inspect_apk(u, get=fake_get(v1)))
    db.session.commit()
    assert back['rollback'] is True and back['previous'] == '1.1.0'
    assert service.overview()['current']['version'] == '1.0.0'
    # Withdraw the current version: the best remaining published one takes over.
    out = service.withdraw(draft['id'], 'ravi@hash')
    db.session.commit()
    assert out['current'] == '1.1.0' and out['release']['status'] == 'withdrawn'
    with pytest.raises(ReleaseError):
        service.withdraw(draft['id'], 'ravi@hash')
    db.session.rollback()


def test_fleet_counts_tv_versions_when_dashboard_tables_exist(app):
    from db.extensions import db
    db.session.execute(text('''CREATE TABLE device_commands (id int);
        CREATE TABLE console_link_sessions (id serial, status text, device_type text, last_heartbeat jsonb, device_metadata jsonb, last_heartbeat_at timestamptz);
        INSERT INTO console_link_sessions (status, device_type, last_heartbeat, device_metadata, last_heartbeat_at) VALUES
          ('active','CONSOLE_TV','{"appVersion":"1.1.0"}','{}', now()),
          ('active','CONSOLE_TV',NULL,'{"appVersion":"1.0.0"}', now() - interval '5 minutes'),
          ('active','PC_KIOSK','{"appVersion":"9.9.9"}','{}', now()),
          ('closed','CONSOLE_TV','{"appVersion":"0.9.0"}','{}', now());'''))
    fleet = service.fleet()
    assert fleet['total'] == 2
    assert fleet['versions'] == [{'version': '1.1.0', 'tvs': 1, 'online': 1}, {'version': '1.0.0', 'tvs': 1, 'online': 0}]


def test_routes_need_the_admin_key_and_explain_errors(app, monkeypatch):
    from controllers import tv_releases_controller as controller
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'k' * 40)
    app.register_blueprint(controller.tv_releases_bp, url_prefix='/api')
    monkeypatch.setattr(service, 'inspect_apk', lambda url, get=None: {'sha256': 'a' * 64, 'size_bytes': 10})
    client = app.test_client()
    assert client.get('/api/admin/tv-releases').status_code == 401
    key = {'x-admin-key': 'k' * 40}
    bad = client.post('/api/admin/tv-releases', headers=key, json={'version': 'nope', 'download_url': ASSET})
    assert bad.status_code == 400 and 'version' in bad.json['message']
    made = client.post('/api/admin/tv-releases', headers=key, json={'version': '1.0.0', 'download_url': ASSET})
    assert made.status_code == 201 and made.json['data']['sha256'] == 'a' * 64
    listed = client.get('/api/admin/tv-releases', headers=key).json['data']
    assert listed['current'] is None and listed['releases'][0]['version'] == '1.0.0'
    assert client.post('/api/admin/tv-releases/999/publish', headers=key).status_code == 404


PLAY = 'https://play.google.com/store/apps/details?id=com.hashforgamers.pstv'


def test_google_play_links_are_tidied_and_other_play_pages_refused():
    assert service.validate({'version': '1.2.0', 'download_url': PLAY + '&hl=en&gl=IN'})['download_url'] == PLAY
    assert service.play_store_url(ASSET) is None
    for bad in ('https://play.google.com/store/apps/developer?id=Hash', 'https://play.google.com/store/apps/details',
                'https://play.google.com/store/apps/details?id=nodots'):
        with pytest.raises(ReleaseError, match='Google Play'):
            service.validate({'version': '1.2.0', 'download_url': bad})


def test_google_play_release_is_published_without_a_file_check(app):
    from db.extensions import db

    def no_download(_url):
        raise AssertionError('a store page is not a file')
    draft = service.save_draft({'version': '1.2.0', 'download_url': PLAY}, 'asha@hash', inspect=no_download)
    assert draft['store'] == 'google_play' and draft['sha256'] is None
    assert service.recheck(draft['id'], inspect=no_download)['version'] == '1.2.0'
    assert service.publish(draft['id'], 'asha@hash', inspect=no_download)['release']['is_current']
    db.session.commit()
    # The next version on Google Play uses the same link.
    assert service.save_draft({'version': '1.3.0', 'download_url': PLAY}, 'asha@hash')['status'] == 'draft'
