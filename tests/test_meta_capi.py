import hashlib
import json
import logging
from unittest.mock import Mock

import pytest
import requests

from services import meta_capi
from tests.test_self_onboarding_flow import app, payload, submit  # noqa: F401

META = {"meta_fbp": "fb.1.1.2", "meta_fbc": "fb.1.1.XYZ",
        "meta_event_source_url": "https://onboard.hashforgamers.com/?fbclid=XYZ"}


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def post(monkeypatch):
    post = Mock(return_value=Mock(status_code=200))
    monkeypatch.setenv("META_CAPI_ACCESS_TOKEN", "secret-token")
    monkeypatch.delenv("META_PIXEL_ID", raising=False)
    monkeypatch.delenv("META_TEST_EVENT_CODE", raising=False)
    monkeypatch.setattr(meta_capi.requests, "post", post)
    # Run the sender inline.
    monkeypatch.setattr(meta_capi.threading, "Thread",
                        lambda target, args, **kw: Mock(start=lambda: target(*args)))
    return post


def test_onboard_sends_one_deduplicable_event(app, post):
    response = submit(app, {**payload(), **META})
    assert response.status_code == 201
    post.assert_called_once()
    assert post.call_args.args[0] == "https://graph.facebook.com/v27.0/4103343993300652/events"
    body = post.call_args.kwargs["json"]
    event = body["data"][0]
    assert event["event_name"] == "CompleteRegistration"
    assert event["event_id"] == f"onboard-{response.json['vendor_id']}"
    assert event["event_source_url"] == META["meta_event_source_url"]
    user = event["user_data"]
    assert (user["fbp"], user["fbc"]) == ("fb.1.1.2", "fb.1.1.XYZ")
    assert user["em"] == sha("owner@example.test")
    assert user["ph"] == sha("919876543210")
    assert (user["fn"], user["ln"], user["country"]) == (sha("test"), sha("owner"), sha("in"))
    text = json.dumps(body)
    assert "owner@example.test" not in text and "9876543210" not in text and "Test Owner" not in text
    assert "test_event_code" not in body


def test_meta_keys_are_optional(app, post):
    assert submit(app).status_code == 201
    event = post.call_args.kwargs["json"]["data"][0]
    assert event["event_source_url"] == meta_capi.DEFAULT_SOURCE_URL
    assert "fbp" not in event["user_data"] and "fbc" not in event["user_data"]


def test_failed_onboarding_sends_nothing(app, post):
    assert submit(app, {**payload(), "cafe_name": ""}).status_code == 400
    post.assert_not_called()


def test_no_token_sends_nothing(app, post, monkeypatch):
    monkeypatch.delenv("META_CAPI_ACCESS_TOKEN")
    assert submit(app, {**payload(), **META}).status_code == 201
    post.assert_not_called()


def test_meta_outage_never_breaks_onboarding_or_leaks_token(app, post, caplog):
    post.side_effect = requests.ConnectionError("secret-token")
    with caplog.at_level(logging.INFO):
        assert submit(app, {**payload(), **META}).status_code == 201
    assert "secret-token" not in caplog.text


@pytest.mark.parametrize("bad", [123, {"a": 1}, "nonsense", "x" * 5000])
def test_malformed_meta_values_are_dropped(bad):
    event = meta_capi.build_event(1, {}, dict.fromkeys(META, bad), {}, None)
    assert event["event_source_url"] == meta_capi.DEFAULT_SOURCE_URL
    assert event["user_data"] == {"country": sha("in")}


@pytest.mark.parametrize("forwarded,remote,expected", [
    ("8.8.8.8, 10.0.0.1", "10.0.0.1", "8.8.8.8"),
    ("junk", "8.8.4.4", "8.8.4.4"),
    ("", "127.0.0.1", None),
])
def test_client_ip(forwarded, remote, expected):
    assert meta_capi._client_ip({"X-Forwarded-For": forwarded}, remote) == expected
