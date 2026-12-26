"""Removing a cafe needs the super admin key."""
import pytest
from flask import Flask

from controllers import controllers
from services import admin_auth

KEY = "test-super-admin-key"


@pytest.fixture
def client(monkeypatch):
    removed = []
    monkeypatch.setenv("SUPER_ADMIN_API_KEY", KEY)
    monkeypatch.setattr(admin_auth, "audit_request", lambda *a, **k: None)
    monkeypatch.setattr(controllers.VendorService, "deboard_vendor", lambda vendor_id: removed.append(vendor_id))
    app = Flask(__name__)
    app.register_blueprint(controllers.vendor_bp, url_prefix="/api")
    client = app.test_client()
    client.removed = removed
    return client


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Key": "wrong"}])
def test_a_stranger_cannot_remove_a_cafe(client, headers):
    assert client.delete("/api/deboard/7", headers=headers).status_code == 401
    assert client.removed == []


def test_the_super_admin_still_can(client):
    assert client.delete("/api/deboard/7", headers={"X-Admin-Key": KEY}).status_code == 200
    assert client.removed == [7]
