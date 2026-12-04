"""Document requests from Verification, sent to the cafe as one email.

Rejecting a document ("Reject, ask re-upload") or asking for a document the cafe never
uploaded adds a request to the cafe's list instead of emailing straight away. When the
reviewer is done with the cafe, "Send to cafe" emails the owner once
(template vendor.documents_requested) with every document and its reason.

A re-upload request marks the document rejected and adds a cafe_requests row at once,
so it shows in the cafe dashboard even before the email goes out.
"""
from typing import Optional

from sqlalchemy import text

from services.admin_auth import AdminAuthError, _session, ensure_tables

TEMPLATE_KEY = "vendor.documents_requested"
REQUIRED_TYPES = ("business_registration", "owner_identification_proof", "tax_identification_number", "bank_acc_details")
LABELS = {
    "business_registration": "Business registration",
    "owner_identification_proof": "Owner ID proof",
    "tax_identification_number": "Tax ID (GST / PAN)",
    "bank_acc_details": "Bank account details",
}
_PENDING = "sent_at IS NULL AND cancelled_at IS NULL"


def label(document_type: Optional[str]) -> str:
    key = (document_type or "").strip().lower()
    return LABELS.get(key) or (key.replace("_", " ").capitalize() or "Document")


def _reason(value) -> str:
    reason = value.strip() if isinstance(value, str) else ""
    if not 5 <= len(reason) <= 2000:
        raise AdminAuthError("Enter a reason between 5 and 2000 characters")
    return reason


def _has_table(s, name: str) -> bool:
    return bool(s.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}).scalar())


def _drop_settled(s, vendor_id: int) -> None:
    """Cancel requests that no longer apply: the rejected file was approved after all, or the
    missing document has since been uploaded."""
    s.execute(text("""
        UPDATE admin_document_requests r SET cancelled_at = now()
        WHERE r.vendor_id = :v AND r.sent_at IS NULL AND r.cancelled_at IS NULL AND (
            (r.kind = 'reupload' AND EXISTS (SELECT 1 FROM documents d WHERE d.id = r.document_id AND lower(COALESCE(d.status, '')) = 'verified'))
            OR (r.kind = 'missing' AND EXISTS (SELECT 1 FROM documents d WHERE d.vendor_id = r.vendor_id
                                              AND lower(d.document_type) = r.document_type AND lower(COALESCE(d.status, '')) <> 'rejected'))
        )
    """), {"v": vendor_id})


def pending(vendor_id: int, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    _drop_settled(s, vendor_id)
    s.commit()
    rows = s.execute(text(f"""
        SELECT id, kind, document_type, document_id, reason, requested_by, created_at
        FROM admin_document_requests WHERE vendor_id = :v AND {_PENDING} ORDER BY created_at, id
    """), {"v": vendor_id}).mappings().all()
    last = s.execute(text("""
        SELECT max(sent_at) AS sent_at, count(*) FILTER (WHERE sent_at = (SELECT max(sent_at) FROM admin_document_requests WHERE vendor_id = :v)) AS count
        FROM admin_document_requests WHERE vendor_id = :v AND sent_at IS NOT NULL
    """), {"v": vendor_id}).mappings().first()
    return {
        "requests": [{**dict(r), "label": label(r["document_type"]),
                      "created_at": r["created_at"].isoformat() if r["created_at"] else None} for r in rows],
        "last_sent_at": last["sent_at"].isoformat() if last and last["sent_at"] else None,
        "last_sent_count": int(last["count"] or 0) if last else 0,
    }


def _upsert(s, vendor_id, kind, document_type, document_id, cafe_request_id, reason, actor) -> int:
    """One open request per document type: asking again replaces the earlier reason."""
    existing = s.execute(text(f"""
        SELECT id FROM admin_document_requests WHERE vendor_id = :v AND document_type = :t AND {_PENDING} ORDER BY id LIMIT 1
    """), {"v": vendor_id, "t": document_type}).scalar()
    params = {"v": vendor_id, "k": kind, "t": document_type, "d": document_id, "c": cafe_request_id, "r": reason, "a": (actor or "")[:254]}
    if existing:
        s.execute(text("""
            UPDATE admin_document_requests SET kind = :k, document_id = :d, cafe_request_id = COALESCE(:c, cafe_request_id),
                   reason = :r, requested_by = :a, created_at = now() WHERE id = :i
        """), {**params, "i": existing})
        return int(existing)
    return int(s.execute(text("""
        INSERT INTO admin_document_requests (vendor_id, kind, document_type, document_id, cafe_request_id, reason, requested_by)
        VALUES (:v, :k, :t, :d, :c, :r, :a) RETURNING id
    """), params).scalar_one())


def queue_reupload(vendor_id: int, document_id: int, reason, actor: str, session=None) -> dict:
    """Reject a document and add it to the cafe's request list (no email yet)."""
    s = _session(session)
    ensure_tables(s)
    reason = _reason(reason)
    doc = s.execute(text("SELECT id, document_type FROM documents WHERE id = :d AND vendor_id = :v"),
                    {"d": document_id, "v": vendor_id}).mappings().first()
    if not doc:
        raise AdminAuthError("Document not found", 404)
    document_type = (doc["document_type"] or "document").strip().lower()
    cafe_request_id = None
    if _has_table(s, "cafe_requests"):
        s.execute(text("""
            UPDATE cafe_requests SET status = 'closed' WHERE vendor_id = :v AND document_id = :d AND kind = 'document_reupload' AND status = 'open'
        """), {"v": vendor_id, "d": document_id})
        cafe_request_id = s.execute(text("""
            INSERT INTO cafe_requests (vendor_id, document_id, kind, message) VALUES (:v, :d, 'document_reupload', :m) RETURNING id
        """), {"v": vendor_id, "d": document_id, "m": reason}).scalar_one()
    s.execute(text("UPDATE documents SET status = 'rejected' WHERE id = :d"), {"d": document_id})
    request_id = _upsert(s, vendor_id, "reupload", document_type, document_id, cafe_request_id, reason, actor)
    s.commit()
    from services.cafe_winback import record_document_review
    record_document_review(s, vendor_id, [document_id], actor)
    return {"request_id": request_id, "cafe_request_id": cafe_request_id, **pending(vendor_id, s)}


def queue_missing(vendor_id: int, document_type, reason, actor: str, session=None) -> dict:
    """Ask for a document the cafe has not uploaded (no email yet)."""
    s = _session(session)
    ensure_tables(s)
    document_type = (document_type or "").strip().lower() if isinstance(document_type, str) else ""
    if document_type not in REQUIRED_TYPES:
        raise AdminAuthError("Pick one of the four required documents")
    reason = _reason(reason)
    if not s.execute(text("SELECT 1 FROM vendors WHERE id = :v"), {"v": vendor_id}).scalar():
        raise AdminAuthError("Cafe not found", 404)
    uploaded = s.execute(text("""
        SELECT 1 FROM documents WHERE vendor_id = :v AND lower(document_type) = :t AND lower(COALESCE(status, '')) <> 'rejected' LIMIT 1
    """), {"v": vendor_id, "t": document_type}).scalar()
    if uploaded:
        raise AdminAuthError(f"{label(document_type)} is already uploaded. Review it, and reject it if it needs replacing.", 409)
    request_id = _upsert(s, vendor_id, "missing", document_type, None, None, reason, actor)
    s.commit()
    return {"request_id": request_id, **pending(vendor_id, s)}


def remove(vendor_id: int, request_id: int, actor: str, session=None) -> dict:
    """Take a request off the list before it is sent. A rejected document goes back to review."""
    s = _session(session)
    ensure_tables(s)
    row = s.execute(text(f"""
        SELECT id, kind, document_id, cafe_request_id FROM admin_document_requests WHERE id = :i AND vendor_id = :v AND {_PENDING}
    """), {"i": request_id, "v": vendor_id}).mappings().first()
    if not row:
        raise AdminAuthError("This request was already sent or removed.", 404)
    s.execute(text("UPDATE admin_document_requests SET cancelled_at = now() WHERE id = :i"), {"i": request_id})
    if row["kind"] == "reupload" and row["document_id"]:
        s.execute(text("UPDATE documents SET status = 'unverified' WHERE id = :d AND lower(COALESCE(status, '')) = 'rejected'"),
                  {"d": row["document_id"]})
        if row["cafe_request_id"] and _has_table(s, "cafe_requests"):
            s.execute(text("UPDATE cafe_requests SET status = 'closed' WHERE id = :c"), {"c": row["cafe_request_id"]})
    s.commit()
    if row["kind"] == "reupload" and row["document_id"]:
        from services.cafe_winback import record_document_review
        record_document_review(s, vendor_id, [row["document_id"]], None)
    return pending(vendor_id, s)


def _owner_first_name(name: Optional[str]) -> str:
    first = (name or "").strip().split(" ")[0]
    return first or "there"


def send(vendor_id: int, actor: Optional[dict], note=None, session=None, sender=None) -> dict:
    """Email the owner one message with every open request, then mark them sent."""
    from services import admin_console, hash_mail
    s = _session(session)
    ensure_tables(s)
    actor = actor or {}
    actor_email = actor.get("email") or "super_admin"
    note = note.strip()[:2000] if isinstance(note, str) else ""
    items = pending(vendor_id, s)["requests"]
    if not items:
        raise AdminAuthError("There is nothing to send. Reject a document or ask for a missing one first.", 409)
    values = admin_console._vendor_values(s, vendor_id)
    to = (values.get("recipient") or "").strip()
    if not to:
        raise AdminAuthError("This cafe has no email address on file.")
    ctx = {
        "owner_name": _owner_first_name(values.get("owner_name")),
        "cafe_name": values.get("cafe_name") or "your cafe",
        "document_count": str(len(items)),
        "documents_word": "document" if len(items) == 1 else "documents",
        "note": note,
        "dashboard_url": admin_console._base_values({})["dashboard_url"],
        "sender_name": actor.get("name") or "The Hash For Gamers team",
        "documents": [{"document": i["label"], "reason": i["reason"],
                       "action": "Upload again" if i["kind"] == "reupload" else "Not uploaded yet"} for i in items],
    }
    subject = hash_mail.render(TEMPLATE_KEY, ctx, recipient=to).subject
    reply_to = actor_email if "@" in actor_email else None
    try:
        (sender or hash_mail.send_template)(TEMPLATE_KEY, [to], ctx, reply_to=reply_to, raise_errors=True)
    except Exception as exc:
        s.rollback()
        admin_console._log_email(s, TEMPLATE_KEY, vendor_id, None, None, to, subject[:200], "failed", str(exc)[:2000], actor_email)
        s.commit()
        raise AdminAuthError("The email could not be sent. Check Settings > System emails > Sender and try again. Your list is kept.", 502)
    ids = [i["id"] for i in items]
    s.execute(text("UPDATE admin_document_requests SET sent_at = now() WHERE id = ANY(CAST(:ids AS bigint[]))"), {"ids": ids})
    admin_console._log_email(s, TEMPLATE_KEY, vendor_id, None, None, to, subject[:200], "sent", None, actor_email)
    s.commit()
    return {"sent_to": to, "subject": subject, "sent_count": len(ids), "sent_labels": [i["label"] for i in items], **pending(vendor_id, s)}
