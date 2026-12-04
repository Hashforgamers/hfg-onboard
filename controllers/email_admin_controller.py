"""Super admin > Email: template editor, sender settings, deliverability.

Every backend renders emails with services/hash_mail.py and reads the
templates these endpoints publish (cached for 60 seconds per service).
"""
import copy
import html
import json
import re

from flask import Blueprint, jsonify, make_response, request
from sqlalchemy import text

from controllers.super_admin_controller import current_admin, require_super_admin
from db.extensions import db
from services import hash_mail
from services.hash_mail_templates import DEFAULT_TEMPLATES

email_admin_bp = Blueprint("email_admin", __name__)

MAX_BLOCKS = 80
MAX_DESIGN_BYTES = 200_000
SETTINGS_KEYS = set(hash_mail.DEFAULT_SETTINGS) - {"active"}
EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")


def _actor(data=None):
    data = data or {}
    user = current_admin()
    if user:
        return str(user["email"])[:160]
    return str(data.get("updated_by") or request.headers.get("x-admin-user") or "super_admin")[:160]


def _rows(sql, params=None):
    return [dict(r) for r in db.session.execute(text(sql), params or {}).mappings().all()]


def _tables_ready():
    try:
        db.session.execute(text("SELECT 1 FROM email_templates LIMIT 1"))
        return True
    except Exception:
        db.session.rollback()
        return False


def _not_ready():
    return jsonify({
        "success": False,
        "message": "Email tables are missing. Run sql/20261204_email_templates.sql on Neon, then retry.",
    }), 503


def _json(value):
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return None


def _clean_block(block, depth=0):
    if not isinstance(block, dict) or block.get("type") not in hash_mail.BLOCK_TYPES:
        raise ValueError("Unknown block type")
    out = {}
    for k, v in block.items():
        if k == "columns" and block["type"] == "columns":
            if depth > 0:
                raise ValueError("Columns cannot be nested")
            out[k] = [{"blocks": [_clean_block(b, depth + 1) for b in (c.get("blocks") or [])[:6]]}
                      for c in (v or [])[:3] if isinstance(c, dict)]
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v if not isinstance(v, str) else v[:20000]
        elif isinstance(v, list):
            out[k] = json.loads(json.dumps(v))[:100]
        elif isinstance(v, dict):
            out[k] = json.loads(json.dumps(v))
    return out


def _clean_design(data):
    subject = " ".join(str(data.get("subject") or "").split())[:300]
    preheader = " ".join(str(data.get("preheader") or "").split())[:300]
    blocks = data.get("blocks")
    if not subject:
        raise ValueError("Subject is required")
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("Add at least one block")
    if len(blocks) > MAX_BLOCKS:
        raise ValueError(f"Use at most {MAX_BLOCKS} blocks")
    blocks = [_clean_block(b) for b in blocks]
    if len(json.dumps(blocks)) > MAX_DESIGN_BYTES:
        raise ValueError("Template is too large")
    return {"subject": subject, "preheader": preheader, "blocks": blocks}


def _meta(key):
    d = DEFAULT_TEMPLATES.get(key) or {}
    return {
        "key": key, "name": d.get("name") or key, "category": d.get("category") or "transactional",
        "audience": d.get("audience") or "", "service": d.get("service") or "",
        "description": d.get("description") or "", "variables": d.get("variables") or [],
        "sample_lists": d.get("sample_lists") or {},
    }


def _default_design(key):
    d = DEFAULT_TEMPLATES[key]
    return {"subject": d["subject"], "preheader": d.get("preheader") or "", "blocks": copy.deepcopy(d["blocks"])}


# --------------------------------------------------------------------------- templates
@email_admin_bp.route("/admin/mail/templates", methods=["GET"])
@require_super_admin
def list_templates():
    stored = {}
    ready = _tables_ready()
    if ready:
        for r in _rows("SELECT key, version, updated_at, updated_by, published_at, draft IS NOT NULL AS has_draft FROM email_templates"):
            stored[r["key"]] = r
    out = []
    for key in DEFAULT_TEMPLATES:
        m = _meta(key)
        r = stored.get(key) or {}
        out.append({
            **{k: m[k] for k in ("key", "name", "category", "audience", "service", "description")},
            "source": "custom" if r.get("published_at") else "default",
            "version": r.get("version") or 0,
            "has_draft": bool(r.get("has_draft")),
            "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
            "updated_by": r.get("updated_by"),
        })
    return jsonify({"success": True, "tables_ready": ready, "templates": out})


@email_admin_bp.route("/admin/mail/templates/<key>", methods=["GET"])
@require_super_admin
def get_template(key):
    if key not in DEFAULT_TEMPLATES:
        return jsonify({"success": False, "message": "Unknown template"}), 404
    published, draft, row = _default_design(key), None, {}
    if _tables_ready():
        rows = _rows("SELECT * FROM email_templates WHERE key = :k", {"k": key})
        if rows:
            row = rows[0]
            if row.get("published_at"):
                published = {"subject": row["subject"], "preheader": row["preheader"] or "", "blocks": _json(row["blocks"]) or []}
            draft = _json(row.get("draft"))
    return jsonify({
        "success": True,
        "template": {
            **_meta(key),
            "published": published,
            "draft": draft,
            "default": _default_design(key),
            "version": row.get("version") or 0,
            "source": "custom" if row.get("published_at") else "default",
            "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
            "updated_by": row.get("updated_by"),
        },
    })


def _upsert_row(key, **cols):
    m = _meta(key)
    d = _default_design(key)
    db.session.execute(text(
        "INSERT INTO email_templates (key, name, category, subject, preheader, blocks, version, updated_by, updated_at, published_at) "
        "VALUES (:k, :name, :cat, :subject, :pre, CAST(:blocks AS JSONB), 0, :by, now(), NULL) "
        "ON CONFLICT (key) DO NOTHING"
    ), {"k": key, "name": m["name"], "cat": m["category"], "subject": d["subject"], "pre": d["preheader"],
        "blocks": json.dumps(d["blocks"]), "by": cols.get("by")})


@email_admin_bp.route("/admin/mail/templates/<key>/draft", methods=["PUT"])
@require_super_admin
def save_draft(key):
    if key not in DEFAULT_TEMPLATES:
        return jsonify({"success": False, "message": "Unknown template"}), 404
    if not _tables_ready():
        return _not_ready()
    data = request.get_json(silent=True) or {}
    try:
        design = _clean_design(data)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    _upsert_row(key, by=_actor(data))
    db.session.execute(text(
        "UPDATE email_templates SET draft = CAST(:d AS JSONB), updated_by = :by, updated_at = now() WHERE key = :k"
    ), {"d": json.dumps(design), "by": _actor(data), "k": key})
    db.session.commit()
    return jsonify({"success": True, "message": "Draft saved"})


@email_admin_bp.route("/admin/mail/templates/<key>/draft", methods=["DELETE"])
@require_super_admin
def discard_draft(key):
    if not _tables_ready():
        return _not_ready()
    db.session.execute(text("UPDATE email_templates SET draft = NULL WHERE key = :k"), {"k": key})
    db.session.commit()
    return jsonify({"success": True, "message": "Draft discarded"})


def _publish(key, design, actor, note):
    _upsert_row(key, by=actor)
    current = _rows("SELECT version FROM email_templates WHERE key = :k FOR UPDATE", {"k": key})
    version = int((current[0]["version"] if current else 0) or 0) + 1
    db.session.execute(text(
        "UPDATE email_templates SET subject = :s, preheader = :p, blocks = CAST(:b AS JSONB), draft = NULL, "
        "version = :v, updated_by = :by, updated_at = now(), published_at = now() WHERE key = :k"
    ), {"s": design["subject"], "p": design["preheader"], "b": json.dumps(design["blocks"]), "v": version, "by": actor, "k": key})
    db.session.execute(text(
        "INSERT INTO email_template_versions (template_key, version, subject, preheader, blocks, note, published_by) "
        "VALUES (:k, :v, :s, :p, CAST(:b AS JSONB), :n, :by)"
    ), {"k": key, "v": version, "s": design["subject"], "p": design["preheader"], "b": json.dumps(design["blocks"]),
        "n": (note or "")[:300] or None, "by": actor})
    db.session.commit()
    hash_mail.clear_cache()
    return version


@email_admin_bp.route("/admin/mail/templates/<key>/publish", methods=["POST"])
@require_super_admin
def publish(key):
    if key not in DEFAULT_TEMPLATES:
        return jsonify({"success": False, "message": "Unknown template"}), 404
    if not _tables_ready():
        return _not_ready()
    data = request.get_json(silent=True) or {}
    try:
        design = _clean_design(data)
        hash_mail.render(key, override=design, sample=True)  # refuse designs that cannot render
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:
        return jsonify({"success": False, "message": f"Template could not be rendered: {exc}"}), 400
    version = _publish(key, design, _actor(data), data.get("note"))
    return jsonify({"success": True, "message": f"Published version {version}. Every service uses it within a minute.", "version": version})


@email_admin_bp.route("/admin/mail/templates/<key>/reset", methods=["POST"])
@require_super_admin
def reset_to_default(key):
    if key not in DEFAULT_TEMPLATES:
        return jsonify({"success": False, "message": "Unknown template"}), 404
    if not _tables_ready():
        return _not_ready()
    data = request.get_json(silent=True) or {}
    version = _publish(key, _default_design(key), _actor(data), "Reset to Hash default")
    return jsonify({"success": True, "message": f"Restored the Hash default as version {version}.", "version": version})


@email_admin_bp.route("/admin/mail/templates/<key>/versions", methods=["GET"])
@require_super_admin
def versions(key):
    if not _tables_ready():
        return jsonify({"success": True, "versions": []})
    rows = _rows(
        "SELECT version, subject, preheader, blocks, note, published_by, published_at FROM email_template_versions "
        "WHERE template_key = :k ORDER BY version DESC LIMIT 50", {"k": key})
    for r in rows:
        r["blocks"] = _json(r["blocks"]) or []
        r["published_at"] = r["published_at"].isoformat() if r.get("published_at") else None
    return jsonify({"success": True, "versions": rows})


# --------------------------------------------------------------------------- preview / test
def _context(data, key):
    ctx = {}
    for var in _meta(key)["variables"]:
        ctx[var["name"]] = var.get("sample", "")
    ctx.update(_meta(key)["sample_lists"])
    extra = data.get("context")
    if isinstance(extra, dict):
        ctx.update(extra)
    return ctx


@email_admin_bp.route("/admin/mail/preview", methods=["POST"])
@require_super_admin
def preview():
    data = request.get_json(silent=True) or {}
    key = str(data.get("key") or "")
    if key not in DEFAULT_TEMPLATES:
        return jsonify({"success": False, "message": "Unknown template"}), 404
    override = None
    if data.get("blocks") is not None:
        try:
            override = _clean_design(data)
        except ValueError as exc:
            return jsonify({"success": False, "message": str(exc)}), 400
    settings = hash_mail.load_settings()
    if isinstance(data.get("settings"), dict):  # preview unsaved sender/brand settings
        settings.update({k: v for k, v in data["settings"].items() if k in SETTINGS_KEYS})
    try:
        r = hash_mail.render(key, _context(data, key), override=override, settings=settings, recipient="preview@hashforgamers.com")
    except Exception as exc:
        return jsonify({"success": False, "message": f"Preview failed: {exc}"}), 400
    return jsonify({"success": True, "subject": r.subject, "preheader": r.preheader, "html": r.html,
                    "text": r.text, "warnings": r.warnings, "category": r.category})


@email_admin_bp.route("/admin/mail/test-send", methods=["POST"])
@require_super_admin
def test_send():
    data = request.get_json(silent=True) or {}
    key = str(data.get("key") or "")
    to = str(data.get("to") or "").strip()
    if key not in DEFAULT_TEMPLATES:
        return jsonify({"success": False, "message": "Unknown template"}), 404
    if not EMAIL_RE.match(to):
        return jsonify({"success": False, "message": "Enter one valid email address"}), 400
    override = None
    if data.get("blocks") is not None:
        try:
            override = _clean_design(data)
        except ValueError as exc:
            return jsonify({"success": False, "message": str(exc)}), 400
        override["subject"] = "[Test] " + override["subject"]
    try:
        ok = hash_mail.send_template(key, [to], _context(data, key), override=override, raise_errors=True)
    except Exception as exc:
        return jsonify({"success": False, "message": f"Send failed: {exc}"}), 502
    return jsonify({"success": bool(ok), "message": f"Test email sent to {to}. Check the inbox and the spam folder."})


# --------------------------------------------------------------------------- settings
@email_admin_bp.route("/admin/mail/settings", methods=["GET"])
@require_super_admin
def get_settings():
    import os
    hash_mail.clear_cache()
    s = hash_mail.load_settings()
    return jsonify({
        "success": True, "tables_ready": _tables_ready(), "settings": s, "defaults": hash_mail.DEFAULT_SETTINGS,
        "env_sender": os.getenv("MAIL_DEFAULT_SENDER") or "", "smtp_host": os.getenv("MAIL_SERVER") or "",
    })


@email_admin_bp.route("/admin/mail/settings", methods=["PUT"])
@require_super_admin
def put_settings():
    if not _tables_ready():
        return _not_ready()
    data = request.get_json(silent=True) or {}
    incoming = data.get("settings") if isinstance(data.get("settings"), dict) else data
    clean = {}
    for k in SETTINGS_KEYS:
        if k in incoming:
            clean[k] = str(incoming[k] or "").strip()[:500]
    for k in ("from_email", "marketing_from_email", "reply_to", "support_email"):
        if clean.get(k) and not EMAIL_RE.match(clean[k]):
            return jsonify({"success": False, "message": f"{k.replace('_', ' ').capitalize()} is not a valid email"}), 400
    for k in ("logo_url", "website_url", "unsubscribe_base_url"):
        if clean.get(k) and not clean[k].startswith("https://"):
            return jsonify({"success": False, "message": f"{k.replace('_', ' ').capitalize()} must start with https://"}), 400
    for k in ("accent_color", "button_color"):
        if clean.get(k) and not re.fullmatch(r"#[0-9a-fA-F]{6}", clean[k]):
            return jsonify({"success": False, "message": "Colours must look like #22c55e"}), 400
    if clean.get("theme") and clean["theme"] not in hash_mail.THEMES:
        clean["theme"] = "dark"
    clean["active"] = bool(incoming.get("active"))
    db.session.execute(text(
        "INSERT INTO email_settings (id, settings, updated_by, updated_at) VALUES (1, CAST(:s AS JSONB), :by, now()) "
        "ON CONFLICT (id) DO UPDATE SET settings = EXCLUDED.settings, updated_by = EXCLUDED.updated_by, updated_at = now()"
    ), {"s": json.dumps(clean), "by": _actor(data)})
    db.session.commit()
    hash_mail.clear_cache()
    return jsonify({"success": True, "message": "Sender settings saved. Every service uses them within a minute.",
                    "settings": hash_mail.load_settings()})


@email_admin_bp.route("/admin/mail/deliverability", methods=["GET"])
@require_super_admin
def deliverability():
    domain = (request.args.get("domain") or "hashforgamers.com").strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain):
        return jsonify({"success": False, "message": "Invalid domain"}), 400
    selectors = [s for s in (request.args.get("selectors") or "").split(",") if s.strip()][:5]
    return jsonify({"success": True, "health": hash_mail.dns_health(domain, selectors)})


@email_admin_bp.route("/admin/mail/log", methods=["GET"])
@require_super_admin
def send_log():
    if not _tables_ready():
        return jsonify({"success": True, "log": []})
    limit = max(1, min(int(request.args.get("limit") or 100), 500))
    params = {"limit": limit}
    where = ""
    if request.args.get("key"):
        where = "WHERE template_key = :key"
        params["key"] = request.args["key"]
    rows = _rows(f"SELECT template_key, recipient, status, error, service, created_at FROM email_send_log {where} "
                 "ORDER BY created_at DESC LIMIT :limit", params)
    for r in rows:
        r["created_at"] = r["created_at"].isoformat() if r.get("created_at") else None
    stats = _rows("SELECT status, COUNT(*) AS n FROM email_send_log WHERE created_at > now() - interval '7 days' GROUP BY status")
    return jsonify({"success": True, "log": rows, "last_7_days": {r["status"]: int(r["n"]) for r in stats}})


@email_admin_bp.route("/admin/mail/suppressions", methods=["GET"])
@require_super_admin
def list_suppressions():
    if not _tables_ready():
        return jsonify({"success": True, "suppressions": []})
    rows = _rows("SELECT email, category, reason, created_at FROM email_suppressions ORDER BY created_at DESC LIMIT 500")
    for r in rows:
        r["created_at"] = r["created_at"].isoformat() if r.get("created_at") else None
    return jsonify({"success": True, "suppressions": rows})


@email_admin_bp.route("/admin/mail/suppressions", methods=["DELETE"])
@require_super_admin
def delete_suppression():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    db.session.execute(text("DELETE FROM email_suppressions WHERE email = :e"), {"e": email})
    db.session.commit()
    return jsonify({"success": True, "message": f"{email} can receive updates again"})


# --------------------------------------------------------------------------- public unsubscribe
def _page(title, body, status=200):
    s = hash_mail.load_settings()
    content = (f'<h1 style="margin:0 0 12px;font-size:22px;color:#fff;">{html.escape(title)}</h1>'
               f'<div style="font-size:15px;line-height:1.6;color:#e5e7eb;">{body}</div>')
    resp = make_response(hash_mail.layout(title, title, content, s), status)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


def _suppress(email, category):
    db.session.execute(text(
        "INSERT INTO email_suppressions (email, category, reason) VALUES (:e, :c, 'unsubscribe') ON CONFLICT DO NOTHING"
    ), {"e": email.lower(), "c": category})
    db.session.commit()


@email_admin_bp.route("/email/unsubscribe", methods=["GET", "POST"])
def unsubscribe():
    token = request.args.get("t") or request.form.get("t") or ""
    parsed = hash_mail.verify_unsubscribe_token(token)
    if not parsed:
        return _page("Link not valid", "This unsubscribe link is broken or expired. Reply to any Hash email and we will remove you.", 400)
    email, category = parsed
    # RFC 8058 one-click: mail providers POST "List-Unsubscribe=One-Click" with no user interaction.
    if request.method == "POST":
        try:
            _suppress(email, category)
        except Exception:
            db.session.rollback()
            return _page("Please try again", "We could not save your choice just now. Please try again in a minute.", 503)
        if request.form.get("List-Unsubscribe") == "One-Click":
            return ("", 200)
        return _page("You're unsubscribed", f"{html.escape(email)} will no longer get Hash updates and offers. "
                     "You will still get important account emails such as sign-in codes and booking confirmations.")
    safe_token = html.escape(token, quote=True)
    return _page("Unsubscribe from Hash updates?", (
        f"Stop sending updates and offers to <strong>{html.escape(email)}</strong>.<br/><br/>"
        f'<form method="post" action="?t={safe_token}">'
        '<button type="submit" style="background:#2563eb;color:#fff;border:0;border-radius:8px;padding:12px 20px;font-size:15px;font-weight:700;cursor:pointer;">Unsubscribe</button>'
        "</form>"
    ))
