"""Super admin console data: overview counts, the verification queue, follow-ups and email setup.

Every list here is paginated and does one or two SQL queries, so console screens
load in small pieces instead of pulling every cafe at once.
"""
import os
import re
from services.demo_mode import not_demo_sql
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import text
from flask import current_app, has_app_context

from services.admin_auth import AdminAuthError, _session, ensure_tables, now_utc

ONBOARDING_STATUSES = ("pending_verification", "pending", "submitted", "")
FOLLOWUP_KINDS = ("document", "onboarding", "payment", "general")
FOLLOWUP_CHANNELS = ("email", "call", "whatsapp", "visit")
REVIEW_DOC_STATUSES = ("unverified", "pending", "submitted", "uploaded", "")

# Latest status per cafe. Cafes without a status row are still onboarding.
LATEST_STATUS_SQL = """
    SELECT DISTINCT ON (vendor_id) vendor_id, status, updated_at
    FROM vendor_statuses ORDER BY vendor_id, updated_at DESC NULLS LAST, id DESC
"""

DEFAULT_TEMPLATES = {
    "document_reupload": {
        "name": "Document re-upload request",
        "description": "Sent when a document is rejected and the cafe has to upload it again.",
        "subject": "Action required: please re-upload your {{document}} | Hash For Gamers",
        "body": (
            "Hello {{owner_name}},\n\n"
            "We reviewed the documents for {{cafe_name}} and need a new copy of your {{document}}.\n\n"
            "Reason: {{reason}}\n\n"
            "Open Account Settings → Verified Documents in your dashboard ({{dashboard_url}}) to preview and replace the file.\n\n"
            "{{signature}}"
        ),
        "placeholders": ["owner_name", "cafe_name", "document", "reason", "dashboard_url", "signature"],
    },
    "document_reminder": {
        "name": "Document reminder",
        "description": "Follow-up reminder while documents are still missing or rejected.",
        "subject": "Reminder: documents pending for {{cafe_name}} | Hash For Gamers",
        "body": (
            "Hello {{owner_name}},\n\n"
            "A quick reminder that we're still waiting on these documents for {{cafe_name}}:\n"
            "{{pending_documents}}\n\n"
            "Once they're uploaded we'll verify them and switch your cafe live on Hash. "
            "You can upload them from your dashboard: {{dashboard_url}}\n\n"
            "Reply to this email if you need any help.\n\n"
            "{{signature}}"
        ),
        "placeholders": ["owner_name", "cafe_name", "pending_documents", "dashboard_url", "signature"],
    },
    "onboarding_followup": {
        "name": "Onboarding follow-up",
        "description": "For cafes that started onboarding but haven't finished.",
        "subject": "Let's get {{cafe_name}} live on Hash For Gamers",
        "body": (
            "Hello {{owner_name}},\n\n"
            "Thanks for starting your onboarding with Hash For Gamers. You're a few steps away from taking bookings "
            "from gamers near you.\n\n"
            "{{note}}\n\n"
            "Continue where you left off: {{onboarding_url}}\n\n"
            "{{signature}}"
        ),
        "placeholders": ["owner_name", "cafe_name", "note", "onboarding_url", "signature"],
    },
    "verification_complete": {
        "name": "Verification complete",
        "description": "Sent when every document is verified and the cafe goes live.",
        "subject": "{{cafe_name}} is verified and live on Hash For Gamers",
        "body": (
            "Hello {{owner_name}},\n\n"
            "All documents for {{cafe_name}} are verified and your cafe is now live on Hash For Gamers.\n\n"
            "Sign in to your dashboard to set prices, slots and offers: {{dashboard_url}}\n\n"
            "{{signature}}"
        ),
        "placeholders": ["owner_name", "cafe_name", "dashboard_url", "signature"],
    },
    "general_followup": {
        "name": "General follow-up",
        "description": "A free-form note to a cafe owner, with your signature.",
        "subject": "{{subject}} | Hash For Gamers",
        "body": "Hello {{owner_name}},\n\n{{note}}\n\n{{signature}}",
        "placeholders": ["owner_name", "cafe_name", "subject", "note", "signature"],
    },
}

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _row(r) -> dict:
    return {k: _iso(v) for k, v in dict(r).items()}


def _has_table(s, name: str) -> bool:
    return bool(s.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}).scalar())


def _pagination(page, per_page, total):
    return {"page": page, "per_page": per_page, "total": total, "total_pages": (total + per_page - 1) // per_page if per_page else 1}


# --- overview ---------------------------------------------------------------------------

def summary(session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    from services.cafe_listing import LATEST_DOCUMENTS_SQL, has_subscriptions, live_sql
    live = live_sql("v", "ls.status", has_subscriptions(s))
    cafes = s.execute(text(f"""
        WITH ls AS ({LATEST_STATUS_SQL})
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE {live}) AS live,
               COUNT(*) FILTER (WHERE ls.status = 'active' AND NOT {live}) AS hidden,
               COUNT(*) FILTER (WHERE ls.status = 'active') AS active,
               COUNT(*) FILTER (WHERE COALESCE(ls.status, '') = ANY(:onb)) AS onboarding,
               COUNT(*) FILTER (WHERE ls.status IN ('suspended', 'inactive')) AS paused,
               COUNT(*) FILTER (WHERE ls.status = 'rejected') AS rejected,
               COUNT(*) FILTER (WHERE v.created_at >= now() - interval '7 days') AS new_7d,
               COUNT(*) FILTER (WHERE ls.status = 'active' AND ls.updated_at >= date_trunc('month', now())) AS live_this_month
        FROM vendors v LEFT JOIN ls ON ls.vendor_id = v.id
        WHERE {not_demo_sql("v.id")}
    """), {"onb": list(ONBOARDING_STATUSES)}).mappings().one()
    docs = s.execute(text(f"""
        SELECT COUNT(DISTINCT vendor_id) FILTER (WHERE COALESCE(lower(status), '') = ANY(:review)) AS cafes_to_review,
               COUNT(*) FILTER (WHERE COALESCE(lower(status), '') = ANY(:review)) AS documents_to_review,
               COUNT(DISTINCT vendor_id) FILTER (WHERE lower(status) = 'rejected') AS cafes_awaiting_reupload
        FROM ({LATEST_DOCUMENTS_SQL}) d
        WHERE NOT (d.vendor_id = ANY(CAST(:parked AS integer[])))
    """), {"review": list(REVIEW_DOC_STATUSES), "parked": _parked_ids(s)}).mappings().one()
    followups = s.execute(text("""
        SELECT COUNT(*) FILTER (WHERE status = 'open') AS open,
               COUNT(*) FILTER (WHERE status = 'open' AND due_at < date_trunc('day', now())) AS overdue,
               COUNT(*) FILTER (WHERE status = 'open' AND due_at >= date_trunc('day', now()) AND due_at < date_trunc('day', now()) + interval '1 day') AS due_today,
               COUNT(*) FILTER (WHERE status = 'done' AND completed_at >= now() - interval '7 days') AS done_7d
        FROM admin_followups
    """)).mappings().one()
    leads = {"open": 0, "new_7d": 0, "submitted": 0}
    if _has_table(s, "onboarding_leads"):
        leads = dict(s.execute(text("""
            SELECT COUNT(*) FILTER (WHERE status IN ('in_progress', 'submitted', 'contacted')) AS open,
                   COUNT(*) FILTER (WHERE created_at >= now() - interval '7 days') AS new_7d,
                   COUNT(*) FILTER (WHERE status = 'submitted') AS submitted
            FROM onboarding_leads
        """)).mappings().one())
    emails = s.execute(text("""
        SELECT COUNT(*) FILTER (WHERE status = 'sent') AS sent_7d, COUNT(*) FILTER (WHERE status = 'failed') AS failed_7d
        FROM admin_email_log WHERE created_at >= now() - interval '7 days'
    """)).mappings().one()
    return {
        "cafes": {k: int(v or 0) for k, v in dict(cafes).items()},
        "documents": {k: int(v or 0) for k, v in dict(docs).items()},
        "followups": {k: int(v or 0) for k, v in dict(followups).items()},
        "leads": {k: int(v or 0) for k, v in leads.items()},
        "emails": {k: int(v or 0) for k, v in dict(emails).items()},
        "generated_at": now_utc().isoformat(),
    }


def recent_cafes(limit: int = 6, session=None) -> list:
    s = _session(session)
    rows = s.execute(text(f"""
        WITH ls AS ({LATEST_STATUS_SQL})
        SELECT v.id AS vendor_id, v.cafe_name, NULLIF(TRIM(v.display_name), '') AS display_name, v.owner_name, v.created_at, COALESCE(ls.status, 'pending_verification') AS status,
               (SELECT COUNT(*) FROM documents d WHERE d.vendor_id = v.id) AS documents_total,
               (SELECT COUNT(*) FROM documents d WHERE d.vendor_id = v.id AND d.status = 'verified') AS documents_verified
        FROM vendors v LEFT JOIN ls ON ls.vendor_id = v.id
        WHERE {not_demo_sql("v.id")}
        ORDER BY v.created_at DESC NULLS LAST, v.id DESC LIMIT :lim
    """), {"lim": max(1, min(limit, 20))}).mappings().all()
    return [_row(r) for r in rows]


# --- verification queue -----------------------------------------------------------------

def _parked_ids(session) -> list:
    """Win-back cafes not yet ready for a document review (see cafe_winback.PARKED_STAGES)."""
    from services import cafe_winback
    try:
        with session.begin_nested():
            return cafe_winback.parked_vendor_ids(session)
    except Exception as exc:
        if has_app_context():
            current_app.logger.warning("winback_parked_lookup_failed exception_type=%s", type(exc).__name__)
        return []


def verification_queue(page=1, per_page=20, filter_by="needs_review", search="", session=None) -> dict:
    """Cafes whose documents need attention, oldest upload first, with their open follow-up."""
    s = _session(session)
    ensure_tables(s)
    having = {
        "needs_review": "COUNT(*) FILTER (WHERE COALESCE(lower(d.status), '') = ANY(:review)) > 0",
        "awaiting_reupload": "COUNT(*) FILTER (WHERE lower(d.status) = 'rejected') > 0",
        "all": "COUNT(*) FILTER (WHERE COALESCE(lower(d.status), '') <> 'verified') > 0",
    }.get(filter_by)
    if not having:
        raise AdminAuthError("filter must be needs_review, awaiting_reupload or all")
    params = {"review": list(REVIEW_DOC_STATUSES), "lim": per_page, "off": (page - 1) * per_page, "parked": _parked_ids(s)}
    search_sql = ""
    if search:
        search_sql = "AND (v.cafe_name ILIKE :q OR v.display_name ILIKE :q OR v.owner_name ILIKE :q OR CAST(v.id AS TEXT) = :raw)"
        params.update(q=f"%{search.strip()}%", raw=search.strip())
    from services.cafe_listing import LATEST_DOCUMENTS_SQL
    base = f"""
        WITH ls AS ({LATEST_STATUS_SQL}),
        q AS (
            SELECT v.id AS vendor_id, v.cafe_name, NULLIF(TRIM(v.display_name), '') AS display_name, v.owner_name, v.created_at, COALESCE(ls.status, 'pending_verification') AS status,
                   COUNT(d.id) AS documents_total,
                   COUNT(*) FILTER (WHERE lower(d.status) = 'verified') AS documents_verified,
                   COUNT(*) FILTER (WHERE COALESCE(lower(d.status), '') = ANY(:review)) AS documents_to_review,
                   COUNT(*) FILTER (WHERE lower(d.status) = 'rejected') AS documents_rejected,
                   MIN(d.uploaded_at) FILTER (WHERE COALESCE(lower(d.status), '') = ANY(:review)) AS oldest_upload,
                   MAX(d.uploaded_at) AS last_upload,
                   (v.id = ANY(CAST(:parked AS integer[]))) AS winback_parked
            FROM vendors v JOIN ({LATEST_DOCUMENTS_SQL}) d ON d.vendor_id = v.id LEFT JOIN ls ON ls.vendor_id = v.id
            WHERE {not_demo_sql("v.id")} {search_sql}
            GROUP BY v.id, v.cafe_name, v.display_name, v.owner_name, v.created_at, ls.status
            HAVING {having}
        )
    """
    counted = s.execute(text(base + "SELECT COUNT(*) FILTER (WHERE NOT winback_parked) AS shown, COUNT(*) FILTER (WHERE winback_parked) AS parked FROM q"), params).mappings().one()
    total = int(counted["shown"] or 0)
    rows = s.execute(text(base + """
        SELECT q.*, f.id AS followup_id, f.due_at AS followup_due_at, f.reminder_count AS followup_reminders,
               f.last_reminder_at AS followup_last_reminder_at
        FROM q LEFT JOIN LATERAL (
            SELECT id, due_at, reminder_count, last_reminder_at FROM admin_followups
            WHERE vendor_id = q.vendor_id AND status = 'open' AND kind = 'document' ORDER BY due_at LIMIT 1
        ) f ON TRUE
        WHERE NOT q.winback_parked
        ORDER BY COALESCE(q.oldest_upload, q.last_upload) ASC NULLS LAST, q.vendor_id
        LIMIT :lim OFFSET :off
    """), params).mappings().all()
    # Lost cafes wait in win-back (Identified / Contacted / Not interested) instead of filling
    # this queue; the console links to them.
    return {"cafes": [_row(r) for r in rows], "pagination": _pagination(page, per_page, total),
            "winback_parked": int(counted["parked"] or 0)}


# --- follow-ups -------------------------------------------------------------------------

def _clean_followup(data: dict, partial=False) -> dict:
    out = {}
    if not partial or "title" in data:
        title = re.sub(r"\s+", " ", str(data.get("title") or "")).strip()
        if not 3 <= len(title) <= 200:
            raise AdminAuthError("Give the follow-up a title (3 to 200 characters).")
        out["title"] = title
    if "note" in data:
        out["note"] = str(data.get("note") or "").strip()[:4000]
    if not partial or "kind" in data:
        kind = str(data.get("kind") or "general").strip().lower()
        if kind not in FOLLOWUP_KINDS:
            raise AdminAuthError(f"kind must be one of: {', '.join(FOLLOWUP_KINDS)}")
        out["kind"] = kind
    if not partial or "channel" in data:
        channel = str(data.get("channel") or "email").strip().lower()
        if channel not in FOLLOWUP_CHANNELS:
            raise AdminAuthError(f"channel must be one of: {', '.join(FOLLOWUP_CHANNELS)}")
        out["channel"] = channel
    if "due_at" in data or not partial:
        raw = data.get("due_at")
        if raw:
            try:
                due = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                raise AdminAuthError("due_at must be a date or ISO date-time.")
            if due.tzinfo is None:
                # Console times are India time; a bare date means 6:30 PM that day.
                if len(str(raw).strip()) <= 10:
                    due = due.replace(hour=18, minute=30)
                due = (due - timedelta(hours=5, minutes=30)).replace(tzinfo=timezone.utc)
            out["due_at"] = due
        elif not partial:
            out["due_at"] = None
    if "assigned_to" in data:
        out["assigned_to"] = int(data["assigned_to"]) if data.get("assigned_to") not in (None, "", 0) else None
    if "auto_reminders" in data:
        out["auto_reminders"] = bool(data["auto_reminders"])
    return out


def create_followup(actor_email: str, data: dict, session=None, commit=True) -> dict:
    s = _session(session)
    ensure_tables(s)
    clean = _clean_followup(data)
    vendor_id = int(data["vendor_id"]) if data.get("vendor_id") else None
    lead_id = int(data["lead_id"]) if data.get("lead_id") else None
    if vendor_id and not s.execute(text("SELECT 1 FROM vendors WHERE id = :v"), {"v": vendor_id}).first():
        raise AdminAuthError("Cafe not found.", 404)
    if clean.get("due_at") is None:
        days = int(email_settings(s)["default_followup_days"] or 2)
        clean["due_at"] = now_utc() + timedelta(days=days)
    row = s.execute(text("""
        INSERT INTO admin_followups (vendor_id, lead_id, kind, title, note, channel, due_at, assigned_to, auto_reminders, created_by)
        VALUES (:v, :l, :kind, :title, :note, :channel, :due, :assigned, :auto, :by) RETURNING id
    """), {"v": vendor_id, "l": lead_id, "kind": clean["kind"], "title": clean["title"], "note": clean.get("note", ""),
           "channel": clean["channel"], "due": clean["due_at"], "assigned": clean.get("assigned_to"),
           "auto": clean.get("auto_reminders", True), "by": actor_email}).scalar_one()
    if commit:
        s.commit()
    return get_followup(row, s)


def get_followup(followup_id: int, session=None) -> dict:
    s = _session(session)
    row = s.execute(text("""
        SELECT f.*, v.cafe_name, NULLIF(TRIM(v.display_name), '') AS display_name, v.owner_name, u.name AS assigned_name
        FROM admin_followups f LEFT JOIN vendors v ON v.id = f.vendor_id LEFT JOIN admin_users u ON u.id = f.assigned_to
        WHERE f.id = :i
    """), {"i": followup_id}).mappings().first()
    if not row:
        raise AdminAuthError("Follow-up not found.", 404)
    return _row(row)


def list_followups(page=1, per_page=25, status="open", due="", kind="", vendor_id=None, assigned_to=None, search="", session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    where, params = [], {"lim": per_page, "off": (page - 1) * per_page}
    if status in ("open", "done", "cancelled"):
        where.append("f.status = :st")
        params["st"] = status
    if due == "overdue":
        where.append("f.due_at < date_trunc('day', now())")
    elif due == "today":
        where.append("f.due_at >= date_trunc('day', now()) AND f.due_at < date_trunc('day', now()) + interval '1 day'")
    elif due == "upcoming":
        where.append("f.due_at >= date_trunc('day', now()) + interval '1 day'")
    if kind in FOLLOWUP_KINDS:
        where.append("f.kind = :kind")
        params["kind"] = kind
    if vendor_id:
        where.append("f.vendor_id = :v")
        params["v"] = int(vendor_id)
    if assigned_to:
        where.append("f.assigned_to = :a")
        params["a"] = int(assigned_to)
    if search:
        where.append("(f.title ILIKE :q OR v.cafe_name ILIKE :q OR v.display_name ILIKE :q OR v.owner_name ILIKE :q)")
        params["q"] = f"%{search.strip()}%"
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    joins = "FROM admin_followups f LEFT JOIN vendors v ON v.id = f.vendor_id LEFT JOIN admin_users u ON u.id = f.assigned_to"
    total = int(s.execute(text(f"SELECT COUNT(*) {joins} {clause}"), params).scalar() or 0)
    order = "f.due_at ASC, f.id" if status == "open" else "COALESCE(f.completed_at, f.updated_at) DESC, f.id DESC"
    rows = s.execute(text(f"""
        SELECT f.*, v.cafe_name, NULLIF(TRIM(v.display_name), '') AS display_name, v.owner_name, u.name AS assigned_name {joins} {clause}
        ORDER BY {order} LIMIT :lim OFFSET :off
    """), params).mappings().all()
    return {"followups": [_row(r) for r in rows], "pagination": _pagination(page, per_page, total)}


def update_followup(actor_email: str, followup_id: int, data: dict, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    current = get_followup(followup_id, s)
    clean = _clean_followup(data, partial=True)
    sets, params = [], {"i": followup_id}
    for key, value in clean.items():
        sets.append(f"{key} = :{key}")
        params[key] = value
    action = str(data.get("action") or "").lower()
    if action == "done":
        sets += ["status = 'done'", "completed_at = now()", "completed_by = :by"]
        params["by"] = actor_email
    elif action == "cancel":
        sets += ["status = 'cancelled'", "completed_at = now()", "completed_by = :by"]
        params["by"] = actor_email
    elif action == "reopen":
        sets += ["status = 'open'", "completed_at = NULL", "completed_by = NULL"]
    elif action == "snooze":
        days = max(1, min(int(data.get("days") or 1), 30))
        sets.append("due_at = GREATEST(due_at, now()) + make_interval(days => :days)")
        params["days"] = days
    elif action:
        raise AdminAuthError("action must be done, cancel, reopen or snooze")
    if not sets:
        return current
    s.execute(text(f"UPDATE admin_followups SET {', '.join(sets)}, updated_at = now() WHERE id = :i"), params)
    s.commit()
    return get_followup(followup_id, s)


def open_document_followup(vendor_id: int, actor_email: str, title: str, note: str = "", session=None) -> Optional[int]:
    """Keep one open document follow-up per cafe; push its due date out when asked again."""
    s = _session(session)
    ensure_tables(s)
    existing = s.execute(text("""
        SELECT id FROM admin_followups WHERE vendor_id = :v AND kind = 'document' AND status = 'open' ORDER BY id LIMIT 1
    """), {"v": vendor_id}).scalar()
    days = int(email_settings(s)["default_followup_days"] or 2)
    if existing:
        s.execute(text("""
            UPDATE admin_followups SET due_at = now() + make_interval(days => :d), note = CASE WHEN :n = '' THEN note ELSE :n END,
                   updated_at = now() WHERE id = :i
        """), {"d": days, "n": note[:4000], "i": existing})
        s.commit()
        return existing
    return create_followup(actor_email, {"vendor_id": vendor_id, "kind": "document", "title": title, "note": note,
                                          "channel": "email", "due_at": None}, s)["id"]


def close_document_followups(vendor_id: int, actor_email: str, session=None) -> int:
    s = _session(session)
    ensure_tables(s)
    result = s.execute(text("""
        UPDATE admin_followups SET status = 'done', completed_at = now(), completed_by = :by, updated_at = now()
        WHERE vendor_id = :v AND kind = 'document' AND status = 'open'
    """), {"v": vendor_id, "by": actor_email})
    s.commit()
    return result.rowcount or 0


# --- email setup ------------------------------------------------------------------------

def email_settings(session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    row = s.execute(text("SELECT * FROM admin_email_settings WHERE id = 1")).mappings().first()
    data = _row(row) if row else {}
    env_sender = (os.getenv("MAIL_DEFAULT_SENDER") or "no-reply@hashforgamers.co.in").strip()
    data["effective_sender_email"] = data.get("sender_email") or env_sender
    data["effective_reply_to"] = data.get("reply_to") or (os.getenv("MAIL_REPLY_TO") or "").strip() or data["effective_sender_email"]
    data["effective_sender_name"] = data.get("sender_name") or "Hash For Gamers"
    server = os.getenv("MAIL_SERVER") or ""
    data["smtp"] = {
        "configured": bool(server and os.getenv("MAIL_USERNAME") and os.getenv("MAIL_PASSWORD")),
        "server": server,
        "port": int(os.getenv("MAIL_PORT", "587") or 587),
        "tls": (os.getenv("MAIL_USE_TLS", "true").lower() in ("true", "1", "t")),
        "username_set": bool(os.getenv("MAIL_USERNAME")),
        "env_sender": env_sender,
    }
    return data


def _optional_email(raw, label):
    value = str(raw or "").strip().lower()
    if value and (len(value) > 254 or not _EMAIL_RE.match(value)):
        raise AdminAuthError(f"{label} must be a valid email address.")
    return value or None


def update_email_settings(actor_email: str, data: dict, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    params = {
        "sn": (str(data.get("sender_name") or "").strip()[:120] or None),
        "se": _optional_email(data.get("sender_email"), "Sender email"),
        "rt": _optional_email(data.get("reply_to"), "Reply-to"),
        "bcc": _optional_email(data.get("bcc_email"), "BCC"),
        "sig": str(data.get("signature") or "").strip()[:1000] or None,
        "auto": bool(data.get("auto_reminders_enabled")),
        "interval": max(1, min(int(data.get("reminder_interval_days") or 2), 30)),
        "max": max(1, min(int(data.get("max_reminders") or 3), 10)),
        "fdays": max(1, min(int(data.get("default_followup_days") or 2), 30)),
        "by": actor_email,
    }
    s.execute(text("""
        UPDATE admin_email_settings SET sender_name = :sn, sender_email = :se, reply_to = :rt, bcc_email = :bcc, signature = :sig,
               auto_reminders_enabled = :auto, reminder_interval_days = :interval, max_reminders = :max,
               default_followup_days = :fdays, updated_by = :by, updated_at = now()
        WHERE id = 1
    """), params)
    s.commit()
    return email_settings(s)


def list_templates(session=None) -> list:
    s = _session(session)
    ensure_tables(s)
    saved = {r["key"]: r for r in s.execute(text("SELECT * FROM admin_email_templates")).mappings().all()}
    out = []
    for key, default in DEFAULT_TEMPLATES.items():
        row = saved.get(key)
        out.append({
            "key": key,
            "name": default["name"],
            "description": default["description"],
            "placeholders": default["placeholders"],
            "subject": row["subject"] if row else default["subject"],
            "body": row["body"] if row else default["body"],
            "enabled": bool(row["enabled"]) if row else True,
            "customized": bool(row),
            "updated_by": row["updated_by"] if row else None,
            "updated_at": _iso(row["updated_at"]) if row else None,
        })
    return out


def get_template(key: str, session=None) -> dict:
    for template in list_templates(session):
        if template["key"] == key:
            return template
    raise AdminAuthError("Template not found.", 404)


def update_template(actor_email: str, key: str, data: dict, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    if key not in DEFAULT_TEMPLATES:
        raise AdminAuthError("Template not found.", 404)
    if data.get("reset"):
        s.execute(text("DELETE FROM admin_email_templates WHERE key = :k"), {"k": key})
        s.commit()
        return get_template(key, s)
    subject = str(data.get("subject") or "").strip()
    body = str(data.get("body") or "").strip()
    if not 3 <= len(subject) <= 200:
        raise AdminAuthError("Subject must be 3 to 200 characters.")
    if not 10 <= len(body) <= 8000:
        raise AdminAuthError("Body must be 10 to 8000 characters.")
    allowed = set(DEFAULT_TEMPLATES[key]["placeholders"])
    unknown = sorted({m for m in _PLACEHOLDER_RE.findall(subject + body)} - allowed)
    if unknown:
        raise AdminAuthError(f"Unknown placeholder: {', '.join('{{' + u + '}}' for u in unknown)}")
    s.execute(text("""
        INSERT INTO admin_email_templates (key, subject, body, enabled, updated_by) VALUES (:k, :s, :b, :e, :by)
        ON CONFLICT (key) DO UPDATE SET subject = EXCLUDED.subject, body = EXCLUDED.body, enabled = EXCLUDED.enabled,
            updated_by = EXCLUDED.updated_by, updated_at = now()
    """), {"k": key, "s": subject, "b": body, "e": bool(data.get("enabled", True)), "by": actor_email})
    s.commit()
    return get_template(key, s)


def render(template: dict, values: dict) -> dict:
    def fill(raw):
        return _PLACEHOLDER_RE.sub(lambda m: str(values.get(m.group(1), "") or "").strip(), raw)

    subject = re.sub(r"\s+", " ", fill(template["subject"])).strip()
    body = re.sub(r"\n{3,}", "\n\n", fill(template["body"])).strip()
    return {"subject": subject, "body": body}


def _vendor_values(s, vendor_id: int) -> dict:
    row = s.execute(text("""
        SELECT v.id, COALESCE(NULLIF(TRIM(v.display_name), ''), v.cafe_name) AS cafe_name, v.owner_name, c.email AS contact_email, va.email AS account_email
        FROM vendors v
        LEFT JOIN contact_info c ON c.parent_id = v.id AND c.parent_type = 'vendor'
        LEFT JOIN vendor_accounts va ON va.id = v.account_id
        WHERE v.id = :v LIMIT 1
    """), {"v": vendor_id}).mappings().first()
    if not row:
        raise AdminAuthError("Cafe not found.", 404)
    pending = s.execute(text("""
        SELECT document_type, status FROM documents WHERE vendor_id = :v AND COALESCE(lower(status), '') <> 'verified' ORDER BY id
    """), {"v": vendor_id}).mappings().all()
    return {
        "recipient": row["account_email"] or row["contact_email"],
        "owner_name": row["owner_name"] or "Partner",
        "cafe_name": row["cafe_name"] or "your cafe",
        "pending_documents": "\n".join(
            f"• {(d['document_type'] or '').replace('_', ' ').title()} ({'needs re-upload' if (d['status'] or '').lower() == 'rejected' else 'under review'})"
            for d in pending
        ) or "• No documents pending",
    }


def _base_values(settings: dict) -> dict:
    return {
        "dashboard_url": (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/"),
        "onboarding_url": (os.getenv("HASH_ONBOARDING_URL") or "https://onboard.hashforgamers.com").rstrip("/"),
        "signature": settings.get("signature") or "The Hash For Gamers team",
    }


def preview_email(key: str, vendor_id: Optional[int], extra: dict, override: Optional[dict] = None, session=None) -> dict:
    """Render a template (or unsaved edits in ``override``) with sample or real cafe values."""
    s = _session(session)
    settings = email_settings(s)
    template = get_template(key, s)
    if override and override.get("subject") and override.get("body"):
        template = {**template, "subject": str(override["subject"])[:200], "body": str(override["body"])[:8000]}
    values = {**_base_values(settings), "owner_name": "Cafe owner", "cafe_name": "Your Cafe", "pending_documents": "• Business license (under review)",
              "document": "business license", "reason": "The photo is blurry.", "note": "", "subject": "An update"}
    if vendor_id:
        values.update(_vendor_values(s, vendor_id))
    values.update({k: str(v)[:2000] for k, v in (extra or {}).items() if k in template["placeholders"]})
    rendered = render(template, values)
    return {**rendered, "recipient": values.get("recipient"), "sender": settings["effective_sender_email"],
            "reply_to": settings["effective_reply_to"], "enabled": template["enabled"]}


def _log_email(s, key, vendor_id, lead_id, followup_id, recipient, subject, status, error, sent_by):
    s.execute(text("""
        INSERT INTO admin_email_log (template_key, vendor_id, lead_id, followup_id, recipient, subject, status, error, sent_by)
        VALUES (:k, :v, :l, :f, :r, :s, :st, :e, :by)
    """), {"k": key, "v": vendor_id, "l": lead_id, "f": followup_id, "r": recipient[:254], "s": subject[:200],
           "st": status, "e": (error or "")[:2000] or None, "by": sent_by})


def deliver(subject: str, body: str, recipient: str, settings: dict) -> None:
    from flask_mail import Message

    from db.extensions import mail
    from services.email_template import build_hfg_email_html

    sender = (settings["effective_sender_name"], settings["effective_sender_email"])
    msg = Message(subject=subject, recipients=[recipient], sender=sender, reply_to=settings["effective_reply_to"],
                  bcc=[settings["bcc_email"]] if settings.get("bcc_email") else None)
    msg.body = body
    msg.html = build_hfg_email_html(subject=subject, body_text=body, preview_text=body.split("\n\n")[1] if "\n\n" in body else body)
    mail.send(msg)


def send_template(key: str, *, vendor_id: Optional[int] = None, lead_id: Optional[int] = None, followup_id: Optional[int] = None,
                  recipient: Optional[str] = None, extra: Optional[dict] = None, sent_by: str = "super_admin", session=None,
                  sender=deliver) -> dict:
    s = _session(session)
    settings = email_settings(s)
    template = get_template(key, s)
    if not template["enabled"]:
        raise AdminAuthError("This email template is turned off in Settings → Email.", 409)
    values = {**_base_values(settings), "note": "", "subject": "An update", "document": "document", "reason": ""}
    if vendor_id:
        values.update(_vendor_values(s, vendor_id))
    if lead_id and _has_table(s, "onboarding_leads"):
        lead = s.execute(text("SELECT contact_name, email, cafe_name FROM onboarding_leads WHERE id = :i"), {"i": lead_id}).mappings().first()
        if not lead:
            raise AdminAuthError("Lead not found.", 404)
        values.update(owner_name=lead["contact_name"] or "there", cafe_name=lead["cafe_name"] or "your cafe", recipient=lead["email"])
    values.update({k: str(v)[:2000] for k, v in (extra or {}).items() if k in template["placeholders"]})
    to = _optional_email(recipient, "Recipient") if recipient else values.get("recipient")
    if not to:
        raise AdminAuthError("This cafe has no email address on file.")
    rendered = render(template, values)
    try:
        sender(rendered["subject"], rendered["body"], to, settings)
    except Exception as exc:
        _log_email(s, key, vendor_id, lead_id, followup_id, to, rendered["subject"], "failed", str(exc), sent_by)
        s.commit()
        raise AdminAuthError("The email could not be sent. Check the mail server settings and try again.", 502)
    _log_email(s, key, vendor_id, lead_id, followup_id, to, rendered["subject"], "sent", None, sent_by)
    if followup_id:
        s.execute(text("""
            UPDATE admin_followups SET reminder_count = reminder_count + 1, last_reminder_at = now(), updated_at = now() WHERE id = :i
        """), {"i": followup_id})
    s.commit()
    return {"sent_to": to, "subject": rendered["subject"]}


def send_test_email(actor_email: str, recipient: Optional[str], session=None, sender=deliver) -> dict:
    s = _session(session)
    settings = email_settings(s)
    to = _optional_email(recipient, "Recipient") or actor_email
    subject = "Test email from the Hash super admin console"
    body = (f"This is a test sent by {actor_email}.\n\nSender: {settings['effective_sender_name']} <{settings['effective_sender_email']}>\n"
            f"Reply-to: {settings['effective_reply_to']}\n\n{settings.get('signature') or 'The Hash For Gamers team'}")
    try:
        sender(subject, body, to, settings)
    except Exception as exc:
        _log_email(s, None, None, None, None, to, subject, "failed", str(exc), actor_email)
        s.commit()
        raise AdminAuthError(f"Sending failed: {str(exc)[:200]}", 502)
    _log_email(s, None, None, None, None, to, subject, "sent", None, actor_email)
    s.commit()
    return {"sent_to": to}


def send_followup_reminder(actor_email: str, followup_id: int, data: dict, session=None, sender=deliver) -> dict:
    s = _session(session)
    followup = get_followup(followup_id, s)
    if followup["status"] != "open":
        raise AdminAuthError("This follow-up is closed.", 409)
    key = data.get("template") or {"document": "document_reminder", "onboarding": "onboarding_followup"}.get(followup["kind"], "general_followup")
    extra = {"note": data.get("note") or followup.get("note") or "", "subject": followup["title"]}
    return send_template(key, vendor_id=followup.get("vendor_id"), lead_id=followup.get("lead_id"), followup_id=followup_id,
                         extra=extra, sent_by=actor_email, session=s, sender=sender)


def email_log(page=1, per_page=25, vendor_id=None, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    where, params = "", {"lim": per_page, "off": (page - 1) * per_page}
    if vendor_id:
        where, params["v"] = "WHERE l.vendor_id = :v", int(vendor_id)
    total = int(s.execute(text(f"SELECT COUNT(*) FROM admin_email_log l {where}"), params).scalar() or 0)
    rows = s.execute(text(f"""
        SELECT l.*, v.cafe_name, NULLIF(TRIM(v.display_name), '') AS display_name FROM admin_email_log l LEFT JOIN vendors v ON v.id = l.vendor_id {where}
        ORDER BY l.created_at DESC, l.id DESC LIMIT :lim OFFSET :off
    """), params).mappings().all()
    return {"emails": [_row(r) for r in rows], "pagination": _pagination(page, per_page, total)}


def run_auto_reminders(session=None, sender=deliver, limit: int = 50) -> dict:
    """Email cafes whose document follow-ups are overdue, if auto reminders are on."""
    s = _session(session)
    settings = email_settings(s)
    if not settings.get("auto_reminders_enabled"):
        return {"enabled": False, "sent": 0, "failed": 0, "skipped": 0}
    rows = s.execute(text("""
        SELECT id FROM admin_followups
        WHERE status = 'open' AND kind IN ('document', 'onboarding') AND channel = 'email' AND auto_reminders
          AND (vendor_id IS NOT NULL OR lead_id IS NOT NULL)
          AND due_at <= now() AND reminder_count < :max
          AND (last_reminder_at IS NULL OR last_reminder_at <= now() - make_interval(days => :interval))
        ORDER BY due_at LIMIT :lim
    """), {"max": settings["max_reminders"], "interval": settings["reminder_interval_days"], "lim": limit}).scalars().all()
    sent = failed = 0
    for followup_id in rows:
        try:
            send_followup_reminder("auto_reminder", followup_id, {}, s, sender=sender)
            sent += 1
        except AdminAuthError:
            failed += 1
            s.rollback()
            # Don't retry a broken address every run: count it as a reminder attempt.
            s.execute(text("UPDATE admin_followups SET reminder_count = reminder_count + 1, last_reminder_at = now() WHERE id = :i"), {"i": followup_id})
            s.commit()
    s.execute(text("UPDATE admin_email_settings SET last_reminder_run_at = now() WHERE id = 1"))
    s.commit()
    return {"enabled": True, "sent": sent, "failed": failed, "skipped": 0, "considered": len(rows)}


def vendor_timeline(vendor_id: int, limit: int = 30, session=None) -> list:
    """Follow-ups, emails and console changes for one cafe, newest first."""
    s = _session(session)
    ensure_tables(s)
    rows = s.execute(text("""
        (SELECT 'followup' AS type, f.created_at AS at, f.title AS title, f.status AS status, f.created_by AS actor, f.id AS ref
           FROM admin_followups f WHERE f.vendor_id = :v)
        UNION ALL
        (SELECT 'email', l.created_at, l.subject, l.status, l.sent_by, l.id FROM admin_email_log l WHERE l.vendor_id = :v)
        UNION ALL
        (SELECT 'change', a.created_at, a.action, CAST(a.status_code AS TEXT), a.actor_email, a.id
           FROM admin_audit_log a WHERE a.target_type = 'vendor' AND a.target_id = :vs)
        ORDER BY at DESC LIMIT :lim
    """), {"v": vendor_id, "vs": str(vendor_id), "lim": max(1, min(limit, 100))}).mappings().all()
    return [_row(r) for r in rows]
