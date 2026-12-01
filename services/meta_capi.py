"""Fire-and-forget CompleteRegistration to the Meta Conversions API.

Sent after a self-onboarding commits. event_id is onboard-{vendor_id}, the same
eventID the onboarding site's browser pixel sends, so Meta counts one sign-up.

    META_CAPI_ACCESS_TOKEN  when unset, sending is disabled
    META_PIXEL_ID           default 4103343993300652
    META_TEST_EVENT_CODE    optional, shows events in Events Manager > Test events

Email, phone and name leave only as SHA-256 hashes. Never raises and never
blocks the caller.
"""
import hashlib
import ipaddress
import logging
import os
import re
import threading
import time

import requests

logger = logging.getLogger(__name__)

GRAPH_URL = "https://graph.facebook.com/v27.0"
DEFAULT_PIXEL_ID = "4103343993300652"
DEFAULT_SOURCE_URL = "https://onboard.hashforgamers.com/"
TIMEOUT_SECONDS = 5


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest() if value else None


def _matching(value, pattern, limit):
    """Browser-supplied values: keep only well-formed strings of a sane length."""
    if isinstance(value, str) and len(value) <= limit and re.fullmatch(pattern, value):
        return value
    return None


def _client_ip(headers, remote_addr):
    # Render adds proxies to the right, so the visitor is the leftmost address. It can be
    # spoofed, which only affects ad matching.
    for candidate in (headers.get("X-Forwarded-For", "").split(",")[0].strip(), remote_addr):
        try:
            if ipaddress.ip_address(candidate or "").is_global:
                return candidate
        except ValueError:
            pass
    return None


def build_event(vendor_id, data, meta, headers, remote_addr):
    contact = data.get("contact_info") or {}
    email = str(contact.get("email") or "").strip().lower()
    phone = re.sub(r"\D", "", str(contact.get("phone") or ""))[-10:]
    names = re.sub(r"[^\w\s]", "", str(data.get("owner_name") or "").lower()).split()
    user_data = {
        "em": _hash(email),
        "ph": _hash("91" + phone if phone else ""),
        "fn": _hash(names[0] if names else ""),
        "ln": _hash(names[-1] if len(names) > 1 else ""),
        "country": _hash("in"),
        "client_ip_address": _client_ip(headers, remote_addr),
        "client_user_agent": headers.get("User-Agent"),
        "fbp": _matching(meta.get("meta_fbp"), r"fb\.\d+\.\d+\.\S+", 200),
        "fbc": _matching(meta.get("meta_fbc"), r"fb\.\d+\.\d+\.\S+", 1000),
    }
    return {
        "event_name": "CompleteRegistration",
        "event_time": int(time.time()),
        "event_id": f"onboard-{vendor_id}",
        "action_source": "website",
        "event_source_url": _matching(meta.get("meta_event_source_url"), r"https?://\S+", 2048)
        or DEFAULT_SOURCE_URL,
        "user_data": {key: value for key, value in user_data.items() if value},
        "custom_data": {"content_name": "cafe_self_onboard", "status": "active"},
    }


def _post(url, payload, event_id):
    # The token is in the body and neither body nor exception text is logged.
    try:
        response = requests.post(url, json=payload, timeout=TIMEOUT_SECONDS)
        if response.status_code >= 400:
            logger.warning("Meta CAPI returned HTTP %s for %s", response.status_code, event_id)
        else:
            logger.info("Meta CAPI event sent for %s", event_id)
    except Exception as exc:
        logger.warning("Meta CAPI failed for %s: %s", event_id, type(exc).__name__)


def send_registration(vendor_id, data, meta, headers, remote_addr):
    """Returns the started thread, or None when disabled or unschedulable."""
    try:
        token = (os.getenv("META_CAPI_ACCESS_TOKEN") or "").strip()
        if not token:
            return None
        event = build_event(vendor_id, data, meta, headers, remote_addr)
        payload = {"data": [event], "access_token": token}
        test_code = (os.getenv("META_TEST_EVENT_CODE") or "").strip()
        if test_code:
            payload["test_event_code"] = test_code
        pixel_id = (os.getenv("META_PIXEL_ID") or "").strip() or DEFAULT_PIXEL_ID
        thread = threading.Thread(
            target=_post, args=(f"{GRAPH_URL}/{pixel_id}/events", payload, event["event_id"]),
            name="meta-capi", daemon=True,
        )
        thread.start()
        return thread
    except Exception as exc:
        logger.warning("Meta CAPI could not be scheduled: %s", type(exc).__name__)
        return None
