"""Partner, product and game catalog writes need the super admin key and a role with cafes.write."""
import importlib
import pkgutil

import pytest
from flask import Flask

import models

# Load every model, as the app does, so relationships such as Collaborator -> Communication
# resolve for the tests that run after this one.
for _module in pkgutil.iter_modules(models.__path__):
    importlib.import_module(f"models.{_module.name}")

from controllers.collaborator_controller import collaborator_bp  # noqa: E402
from controllers.vendor_games import vendor_games_bp  # noqa: E402
from services import admin_auth  # noqa: E402

KEY = "test-super-admin-key"


def _member(role):
    return {"id": 1, "email": f"{role}@hashforgamers.com", "role": role, "role_label": role.title(),
            "permissions": sorted(admin_auth.ROLE_PERMISSIONS[role])}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SUPER_ADMIN_API_KEY", KEY)
    monkeypatch.setattr(admin_auth, "resolve_session", lambda token: _member(token))
    monkeypatch.setattr(admin_auth, "audit_request", lambda *a, **k: None)
    app = Flask(__name__)
    app.register_blueprint(collaborator_bp, url_prefix="/api")
    app.register_blueprint(vendor_games_bp, url_prefix="/api")
    return app.test_client()


WRITES = [
    ("post", "/api/collaborators"),
    ("put", "/api/collaborators/0b6c4f7e-1111-4c1a-9e1e-0123456789ab"),
    ("delete", "/api/collaborators/0b6c4f7e-1111-4c1a-9e1e-0123456789ab"),
    ("post", "/api/collaborators/0b6c4f7e-1111-4c1a-9e1e-0123456789ab/products"),
    ("put", "/api/products/0b6c4f7e-1111-4c1a-9e1e-0123456789ab"),
    ("delete", "/api/products/0b6c4f7e-1111-4c1a-9e1e-0123456789ab"),
    ("post", "/api/games"),
    ("post", "/api/games/batch"),
    ("post", "/api/games/add-image"),
]


@pytest.mark.parametrize("method,path", WRITES)
def test_catalog_writes_need_the_admin_key(client, method, path):
    assert getattr(client, method)(path, json={}).status_code == 401


@pytest.mark.parametrize("role", ["finance", "viewer"])
@pytest.mark.parametrize("method,path", WRITES)
def test_catalog_writes_refuse_roles_without_cafes_write(client, method, path, role):
    response = getattr(client, method)(path, json={}, headers={"X-Admin-Key": KEY, "X-Admin-Session": role})
    assert response.status_code == 403
    assert response.get_json()["code"] == "forbidden"


def test_partner_list_needs_the_key(client):
    assert client.get("/api/collaborators").status_code == 401
