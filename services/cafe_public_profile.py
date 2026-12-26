"""The "about" text and social accounts a cafe saved in Hash-dashboard, for the website and the Hash app.

hfg-dashboard writes and checks them (sql/20261229_cafe_public_profile.sql there). The list must
keep working without them, so any problem here means empty values, never an error.
"""
import re

from flask import current_app
from sqlalchemy import text

from db.extensions import db

PLATFORMS = ("instagram", "whatsapp", "youtube", "facebook", "discord", "x", "google")


def _website(url):
    """The cafe's own site. Many cafes have Hash's address there, which says nothing new."""
    url = str(url or "").strip()
    if not url:
        return None
    url = url if re.match(r"^https?://", url, re.I) else f"https://{url}"
    if not re.match(r"^https?://[\w-]+(\.[\w-]+)+([/?#:][^\s<>\"']*)?$", url, re.I) or re.search(r"//([\w-]+\.)*hashforgamers\.", url, re.I):
        return None
    return url


def public_profiles(vendor_ids):
    """{vendor_id: {"about": str, "social_links": {platform: url}}} for cafes that saved something."""
    out = {}
    try:
        with db.session.begin_nested():
            if db.session.execute(text("SELECT to_regclass('cafe_public_profiles')")).scalar():
                for vendor_id, about, links in db.session.execute(text(
                        "SELECT vendor_id, about, social_links FROM cafe_public_profiles WHERE vendor_id = ANY(:ids)"), {"ids": list(vendor_ids)}):
                    out[vendor_id] = {"about": about or "", "social_links": {
                        p: links[p] for p in PLATFORMS if str((links or {}).get(p) or "").startswith("https://")}}
            if db.session.execute(text("SELECT to_regclass('website')")).scalar():
                for vendor_id, url in db.session.execute(text(
                        "SELECT vendor_id, url FROM website WHERE vendor_id = ANY(:ids)"), {"ids": list(vendor_ids)}):
                    if _website(url):
                        out.setdefault(vendor_id, {"about": "", "social_links": {}})["social_links"]["website"] = _website(url)
    except Exception:
        current_app.logger.exception("Cafe public profiles unavailable")
        return {}
    return out
