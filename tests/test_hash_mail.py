"""Shared email engine: every default template renders, headers are standard."""
import sys
from pathlib import Path

import pytest
from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from db.extensions import db, mail
from services import hash_mail
from services.hash_mail_templates import DEFAULT_TEMPLATES


@pytest.fixture
def app():
    app = Flask(__name__)
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI="sqlite://", MAIL_SUPPRESS_SEND=True,
                      MAIL_DEFAULT_SENDER="Hash For Gamers <support@hashforgamers.co.in>")
    db.init_app(app)
    mail.init_app(app)
    hash_mail.clear_cache()
    with app.app_context():
        yield app


@pytest.mark.parametrize("key", sorted(DEFAULT_TEMPLATES))
def test_every_default_renders_with_sample_data(app, key):
    r = hash_mail.render(key, sample=True)
    assert r.subject and "{{" not in r.subject
    assert "{{" not in r.html and "{{" not in r.text
    assert "hashforgamers.com" in r.html and r.text.strip()
    tpl = DEFAULT_TEMPLATES[key]
    assert not [w for w in r.warnings if "postal address" not in w], r.warnings
    assert tpl["category"] in {"transactional", "announcement", "marketing"}


def test_variables_are_escaped(app):
    r = hash_mail.render("vendor.info_request", {"owner_name": "<script>x</script>", "request_message": "<b>hi</b>"})
    assert "<script>x" not in r.html and "&lt;script&gt;" in r.html and "<b>hi</b>" not in r.html


def test_show_if_and_empty_rows(app):
    on = hash_mail.render("vendor.welcome", {"activated": True, "password": "", "pin_code": "1"}).text
    off = hash_mail.render("vendor.welcome", {"activated": False, "pin_code": "1"}).text
    assert "pick a plan" in on and "pick a plan" not in off
    assert "Parent account email" not in on


def test_transactional_headers_and_env_sender_until_activated(app):
    with mail.record_messages() as sent:
        assert hash_mail.send_template("gamer.cafe_signin_code", ["a@example.com"], {"code": "123456", "expiry_minutes": 10})
    msg = sent[0]
    assert msg.sender == "Hash For Gamers <support@hashforgamers.co.in>"
    assert "123456" in msg.subject and msg.body and msg.html
    assert msg.msgId.endswith("@hashforgamers.co.in>")
    assert "List-Unsubscribe" not in msg.extra_headers
    assert msg.extra_headers["Auto-Submitted"] == "auto-generated"


def test_marketing_has_one_click_unsubscribe(app, monkeypatch):
    monkeypatch.setattr(hash_mail, "load_settings", lambda: {**hash_mail.DEFAULT_SETTINGS, "active": True})
    with mail.record_messages() as sent:
        hash_mail.send_template("vendor.newsletter", ["a@example.com"], {"topic": "Update", "content": "Hi"})
    msg = sent[0]
    assert msg.sender == "Hash For Gamers <updates@hashforgamers.com>"
    assert msg.reply_to == "support@hashforgamers.com"
    assert msg.extra_headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "/api/email/unsubscribe?t=" in msg.extra_headers["List-Unsubscribe"]


def test_unsubscribe_token_round_trip(app):
    token = hash_mail.unsubscribe_token("A@Example.com", "marketing")
    assert hash_mail.verify_unsubscribe_token(token) == ("a@example.com", "marketing")
    assert hash_mail.verify_unsubscribe_token(token[:-2] + "xx") is None


def test_failed_send_returns_false(app, monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setattr(mail, "send", Mock(side_effect=RuntimeError("smtp down")))
    assert hash_mail.send_template("gamer.cafe_signin_code", ["a@example.com"], {"code": "1"}) is False
    with pytest.raises(RuntimeError):
        hash_mail.send_template("gamer.cafe_signin_code", ["a@example.com"], {"code": "1"}, raise_errors=True)
