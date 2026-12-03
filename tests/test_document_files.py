"""Cafe document files: upload checks, stored-link parsing, preview streaming and the routes.

Unit tests always run. Route tests need a disposable PostgreSQL database with the app
schema in DOCUMENTS_TEST_DATABASE_URL (they create and delete their own rows).
"""
import io
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest
from werkzeug.datastructures import FileStorage

from services import document_files as df

PDF = b"%PDF-1.4\n%test\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
DOCX = b"PK\x03\x04" + b"\x00" * 32


def upload(name, data):
    return FileStorage(stream=io.BytesIO(data), filename=name)


# --- upload checks -----------------------------------------------------------------------

def test_validate_accepts_real_files():
    assert df.validate_document_file(upload("licence.PDF", PDF)) == "pdf"
    assert df.validate_document_file(upload("id.jpeg", b"\xff\xd8\xff\xe0" + b"0" * 20)) == "jpg"
    assert df.validate_document_file(upload("bank.png", PNG)) == "png"
    assert df.validate_document_file(upload("gst.docx", DOCX)) == "docx"


@pytest.mark.parametrize("name,data,status", [
    ("licence.pdf", b"", 400),
    ("licence.exe", PDF, 400),
    ("licence.pdf", PNG, 400),            # renamed image
    ("licence.pdf", b"<html>nope</html>", 400),
    ("licence.pdf", PDF + b"0" * (8 * 1024 * 1024), 413),
])
def test_validate_rejects_bad_files(name, data, status):
    with pytest.raises(df.DocumentFileError) as err:
        df.validate_document_file(upload(name, data))
    assert err.value.status == status


def test_validate_leaves_stream_at_start():
    f = upload("licence.pdf", PDF)
    df.validate_document_file(f)
    assert f.stream.read() == PDF


def test_upload_options_keep_word_extension_and_no_quality_transform():
    raw = df.cloudinary_upload_options("docx", "bank_acc_details", "VENDOR_DOCUMENTS/x_ID_1", "abc")
    assert raw == {"folder": "VENDOR_DOCUMENTS/x_ID_1", "public_id": "bank_acc_details_abc.docx", "resource_type": "raw", "overwrite": False}
    pdf = df.cloudinary_upload_options("pdf", "business_registration", "F", "abc")
    assert pdf["resource_type"] == "image" and pdf["public_id"] == "business_registration_abc" and "quality" not in pdf


# --- stored links ------------------------------------------------------------------------

def test_parse_cloudinary_image_pdf():
    s = df.parse_stored_url("https://res.cloudinary.com/demo/image/upload/v1712/VENDOR_DOCUMENTS/neon_ID_4/business_registration_ab12.pdf")
    assert (s.provider, s.cloud_name, s.resource_type, s.delivery_type) == ("cloudinary", "demo", "image", "upload")
    assert s.public_id == "VENDOR_DOCUMENTS/neon_ID_4/business_registration_ab12" and s.ext == "pdf"


def test_parse_cloudinary_raw_keeps_extension():
    s = df.parse_stored_url("https://res.cloudinary.com/demo/raw/upload/v1/VENDOR_DOCUMENTS/a/bank_x.docx")
    assert s.resource_type == "raw" and s.public_id == "VENDOR_DOCUMENTS/a/bank_x.docx" and s.ext == "docx"


def test_parse_prefers_stored_public_id_and_reads_drive_links():
    s = df.parse_stored_url("https://res.cloudinary.com/demo/image/upload/v1/a/b.png", public_id="a/b")
    assert s.public_id == "a/b"
    d = df.parse_stored_url("https://drive.google.com/file/d/1AbCdEfGhIjKlMn/view?usp=sharing")
    assert d.provider == "drive" and d.drive_id == "1AbCdEfGhIjKlMn"
    assert df.parse_stored_url("https://drive.google.com/open?id=1AbCdEfGhIjKlMn").drive_id == "1AbCdEfGhIjKlMn"


def test_preview_kind():
    doc = lambda url: SimpleNamespace(document_url=url)
    assert df.preview_kind(doc("https://res.cloudinary.com/d/image/upload/v1/x.pdf")) == "pdf"
    assert df.preview_kind(doc("https://res.cloudinary.com/d/image/upload/v1/x.jpg")) == "image"
    assert df.preview_kind(doc("https://res.cloudinary.com/d/raw/upload/v1/x.docx")) == "file"
    assert df.preview_kind(doc("")) == "none"


# --- fetching ----------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status, content=b"", ctype="application/octet-stream"):
        self.status_code, self.content, self.headers = status, content, {"Content-Type": ctype}


def test_fetch_uses_signed_download_when_public_link_is_blocked():
    doc = SimpleNamespace(id=9, document_type="business_registration", public_id="F/business_registration_ab",
                          document_url="https://res.cloudinary.com/demo/image/upload/v1/F/business_registration_ab.pdf")
    calls = []

    def fake_get(url, **_):
        calls.append(url)
        return FakeResponse(200, PDF) if "api.cloudinary.com" in url else FakeResponse(401)

    with patch.dict(os.environ, {"CLOUDINARY_CLOUD_NAME": "demo", "CLOUDINARY_API_KEY": "k", "CLOUDINARY_API_SECRET": "s"}), \
            patch.object(df.requests, "get", side_effect=fake_get):
        content, mime, name = df.fetch_document(doc)
    assert content == PDF and mime == "application/pdf" and name == "business_registration_9.pdf"
    assert "api.cloudinary.com/v1_1/demo/image/download" in calls[0]


def test_fetch_falls_back_to_public_link_and_sniffs_type():
    doc = SimpleNamespace(id=3, document_type="owner_identification_proof", public_id=None,
                          document_url="https://res.cloudinary.com/demo/image/upload/v1/F/id_card")
    with patch.object(df, "_cloudinary_download_url", return_value=None), \
            patch.object(df.requests, "get", return_value=FakeResponse(200, PNG, "image/png")):
        content, mime, name = df.fetch_document(doc)
    assert mime == "image/png" and name.endswith(".png")


def test_fetch_reports_a_clear_error_when_nothing_works():
    doc = SimpleNamespace(id=3, document_type="x", public_id=None, document_url="https://res.cloudinary.com/d/image/upload/v1/x.pdf")
    with patch.object(df, "_cloudinary_download_url", return_value=None), \
            patch.object(df.requests, "get", return_value=FakeResponse(404)):
        with pytest.raises(df.DocumentFileError) as err:
            df.fetch_document(doc)
    assert err.value.status == 502
    with pytest.raises(df.DocumentFileError) as err:
        df.fetch_document(SimpleNamespace(id=1, document_type="x", public_id=None, document_url=""))
    assert err.value.status == 404


def test_file_response_headers():
    from flask import Flask
    doc = SimpleNamespace(id=1, document_type="bank_acc_details", public_id=None, document_url="https://res.cloudinary.com/d/raw/upload/v1/a.docx")
    with Flask(__name__).test_request_context(), \
            patch.object(df, "fetch_document", return_value=(DOCX, df.MIME_BY_EXT["docx"], "bank_acc_details_1.docx")):
        word = df.file_response(doc)
    assert word.headers["Content-Disposition"].startswith("attachment;")
    assert word.headers["X-Content-Type-Options"] == "nosniff" and "no-store" in word.headers["Cache-Control"]
    with Flask(__name__).test_request_context(), \
            patch.object(df, "fetch_document", return_value=(PDF, "application/pdf", "b_1.pdf")):
        assert df.file_response(doc).headers["Content-Disposition"].startswith("inline;")


# --- routes (database) -------------------------------------------------------------------

DB_URL = os.getenv("DOCUMENTS_TEST_DATABASE_URL")
KEY = "k" * 40
JWT_KEY = "documents-test-key-" * 3
needs_db = pytest.mark.skipif(not DB_URL, reason="set DOCUMENTS_TEST_DATABASE_URL")


@pytest.fixture
def client():
    from sqlalchemy import text
    os.environ.update(DATABASE_URI=DB_URL, SUPER_ADMIN_API_KEY=KEY, SECRET_KEY="t", JWT_SECRET_KEY=JWT_KEY)
    from app import create_app
    from db.extensions import db
    app = create_app()
    app.config.update(TESTING=True, JWT_SECRET_KEY=JWT_KEY)
    with app.app_context():
        vid = db.session.execute(text("SELECT MIN(id) FROM vendors")).scalar()
        doc_id = db.session.execute(text(
            "INSERT INTO documents (vendor_id, document_type, document_url, public_id, status, uploaded_at) "
            "VALUES (:v, 'business_registration', 'https://res.cloudinary.com/demo/image/upload/v1/F/br.pdf', 'F/br', 'unverified', now()) RETURNING id"
        ), {"v": vid}).scalar()
        db.session.commit()
    yield app.test_client(), vid, doc_id
    with app.app_context():
        db.session.execute(text("DELETE FROM documents WHERE id = :d"), {"d": doc_id})
        db.session.commit()


def owner_token(vendor_id):
    return jwt.encode({"sub": {"type": "vendor", "id": vendor_id}, "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
                      JWT_KEY, algorithm="HS256")


@needs_db
def test_admin_file_route_streams_document(client):
    c, vid, doc_id = client
    assert c.get(f"/api/admin/vendors/{vid}/documents/{doc_id}/file").status_code == 401
    with patch.object(df, "fetch_document", return_value=(PDF, "application/pdf", "br.pdf")):
        r = c.get(f"/api/admin/vendors/{vid}/documents/{doc_id}/file", headers={"X-Admin-Key": KEY})
    assert r.status_code == 200 and r.data == PDF and r.mimetype == "application/pdf"
    assert c.get(f"/api/admin/vendors/{vid + 99999}/documents/{doc_id}/file", headers={"X-Admin-Key": KEY}).status_code == 404


@needs_db
def test_owner_file_route_needs_that_owner(client):
    c, vid, doc_id = client
    url = f"/api/vendor/{vid}/documents/{doc_id}/file"
    assert c.get(url).status_code == 401
    assert c.get(url, headers={"Authorization": f"Bearer {owner_token(vid + 1)}"}).status_code == 403
    with patch.object(df, "fetch_document", return_value=(PNG, "image/png", "br.png")):
        r = c.get(url, headers={"Authorization": f"Bearer {owner_token(vid)}"})
    assert r.status_code == 200 and r.mimetype == "image/png"


@needs_db
def test_owner_upload_routes_need_login_and_a_real_file(client):
    c, vid, doc_id = client
    form = lambda data, name="licence.pdf": {"document_type": "business_registration", "document": (io.BytesIO(data), name)}
    assert c.post(f"/api/vendor/{vid}/documents", data=form(PDF), content_type="multipart/form-data").status_code == 401
    auth = {"Authorization": f"Bearer {owner_token(vid)}"}
    bad = c.put(f"/api/vendor/{vid}/documents/{doc_id}", data={"document": (io.BytesIO(PNG), "licence.pdf")},
                content_type="multipart/form-data", headers=auth)
    assert bad.status_code == 400 and "does not look like" in bad.get_json()["message"]
    fake = {"success": True, "url": "https://res.cloudinary.com/demo/image/upload/v2/F/new.pdf", "public_id": "F/new", "resource_type": "image"}
    with patch("services.cloudinary_services.CloudinaryGameImageService.upload_vendor_document", return_value=fake), \
            patch("controllers.controllers._delete_document_asset") as cleanup:
        ok = c.put(f"/api/vendor/{vid}/documents/{doc_id}", data={"document": (io.BytesIO(PDF), "licence.pdf")},
                   content_type="multipart/form-data", headers=auth)
    assert ok.status_code == 200 and ok.get_json()["document"]["status"] == "unverified"
    cleanup.assert_called_once()
