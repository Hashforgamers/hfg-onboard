"""Invoices for what a cafe owes Hash.

When the cafe collects the money itself (cash, UPI at the desk, pay at cafe), Hash's
platform fee on that booking is owed by the cafe. By default those fees are netted
from the cafe's next payout. Issuing an invoice moves them out of payout netting and
bills the cafe instead, so a fee is never collected twice:

- open invoice (ISSUED): its fees are excluded from payouts until it is paid or voided
- PAID: the fees count as settled
- VOID: the fees go back to being netted from payouts (or can be invoiced again)

Fee amounts are treated as GST inclusive. With a GST rate set in the invoice profile
the invoice shows the taxable value and CGST + SGST (same state) or IGST.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from services import cafe_payouts as cp
from services.cafe_payouts import PayoutError, r2, money
from services.demo_mode import not_demo_sql

INVOICE_LOCK = cp.LOCK_NAMESPACE - 1
PAY_MODES = {"BANK", "UPI", "CASH"}
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z0-9]{13}$")
PREFIX_RE = re.compile(r"^[A-Z0-9]{2,8}$")

DEFAULT_PROFILE: Dict[str, Any] = {
    "business_name": "Hash For Gamers",
    "address": "",
    "state": "",
    "gstin": "",
    "pan": "",
    "email": "",
    "phone": "",
    "payment_details": "",
    "prefix": "HFG",
    "gst_rate": 0,
    "due_days": 7,
    "footer_note": "Platform fees on bookings collected directly by the cafe.",
}


def _fiscal_year(day: date) -> str:
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


# --------------------------------------------------------------------------- profile


def profile(session=None) -> Dict[str, Any]:
    s = cp._session(session)
    row = cp._settings_row(s)
    stored = row.get("invoice_profile") or {}
    return {**DEFAULT_PROFILE, **{k: v for k, v in stored.items() if k in DEFAULT_PROFILE}}


def update_profile(data: Dict[str, Any], actor: str, session=None) -> Dict[str, Any]:
    import json

    s = cp._session(session)
    current = profile(s)
    for key in ("business_name", "address", "state", "pan", "email", "phone", "payment_details", "footer_note"):
        if key in data:
            current[key] = str(data.get(key) or "").strip()[:600 if key in ("address", "payment_details", "footer_note") else 160]
    if not current["business_name"]:
        raise PayoutError("Business name is required on invoices.")
    if "gstin" in data:
        gstin = str(data.get("gstin") or "").strip().upper()
        if gstin and not GSTIN_RE.match(gstin):
            raise PayoutError("GSTIN should be 15 characters, like 29ABCDE1234F1Z5.")
        current["gstin"] = gstin
    if "prefix" in data:
        prefix = str(data.get("prefix") or "").strip().upper()
        if not PREFIX_RE.match(prefix):
            raise PayoutError("Invoice prefix should be 2 to 8 letters or digits, like HFG.")
        current["prefix"] = prefix
    if "gst_rate" in data:
        try:
            rate = round(float(data.get("gst_rate") or 0), 2)
        except (TypeError, ValueError):
            raise PayoutError("GST rate must be a number.")
        if rate < 0 or rate > 28:
            raise PayoutError("GST rate must be between 0 and 28.")
        current["gst_rate"] = rate
    if "due_days" in data:
        try:
            days = int(data.get("due_days"))
        except (TypeError, ValueError):
            raise PayoutError("Payment terms must be a number of days.")
        if days < 0 or days > 90:
            raise PayoutError("Payment terms must be 0 to 90 days.")
        current["due_days"] = days
    s.execute(text("UPDATE cafe_payout_settings SET invoice_profile = CAST(:j AS JSONB), updated_by = :a, updated_at = now() WHERE id = 1"),
              {"j": json.dumps(current), "a": actor[:120]})
    s.commit()
    return current


# --------------------------------------------------------------------------- unbilled fees


def _cafe_snapshot(s, vendor_id: int) -> Dict[str, Any]:
    row = s.execute(text("""
        SELECT v.id, v.cafe_name, v.owner_name,
               (SELECT concat_ws(', ', NULLIF(a."addressLine1", ''), NULLIF(a."addressLine2", ''), NULLIF(a.state, ''), NULLIF(a.pincode, ''))
                  FROM physical_address a WHERE a.parent_id = v.id AND a.parent_type = 'vendor' ORDER BY a.is_active DESC NULLS LAST, a.id DESC LIMIT 1) AS address,
               (SELECT a.state FROM physical_address a WHERE a.parent_id = v.id AND a.parent_type = 'vendor' ORDER BY a.is_active DESC NULLS LAST, a.id DESC LIMIT 1) AS state,
               (SELECT c.email FROM contact_info c WHERE c.parent_id = v.id AND c.parent_type = 'vendor' ORDER BY c.id DESC LIMIT 1) AS email,
               (SELECT c.phone FROM contact_info c WHERE c.parent_id = v.id AND c.parent_type = 'vendor' ORDER BY c.id DESC LIMIT 1) AS phone
        FROM vendors v WHERE v.id = :v
    """), {"v": vendor_id}).mappings().first()
    if not row:
        raise PayoutError("Cafe not found", 404)
    snap = {k: (row[k] if row[k] is not None else "") for k in ("cafe_name", "owner_name", "address", "state", "email", "phone")}
    return {**snap, "vendor_id": int(vendor_id)}


def _safe_cafe_snapshot(s, vendor_id: int) -> Dict[str, Any]:
    """Address and contact tables are optional in some databases (tests, old schemas)."""
    try:
        with s.begin_nested():
            return _cafe_snapshot(s, vendor_id)
    except PayoutError:
        raise
    except Exception:
        name = s.execute(text("SELECT cafe_name FROM vendors WHERE id = :v"), {"v": vendor_id}).scalar()
        if name is None:
            raise PayoutError("Cafe not found", 404)
        return {"vendor_id": int(vendor_id), "cafe_name": name, "owner_name": "", "address": "", "state": "", "email": "", "phone": ""}


def _unbilled_lines(s, vendor_id: Optional[int], period_from: date, period_to: date) -> List[Dict[str, Any]]:
    rows = cp._load_transactions(s, period_to, [vendor_id] if vendor_id else None)
    links = cp._load_links(s, [vendor_id] if vendor_id else None)
    out = []
    for r in rows:
        if r["local_day"] < period_from or r["owes"] > -0.005 or int(r["id"]) in links:
            continue
        out.append({
            "transaction_id": int(r["id"]),
            "vendor_id": int(r["vendor_id"]),
            "date": r["local_day"],
            "time": r["local_stamp"].strftime("%H:%M"),
            "booking_id": r.get("booking_id"),
            "customer": (r.get("user_name") or "")[:255],
            "description": "Platform fee: " + str(r.get("booking_type") or "booking").replace("_", " "),
            "payment": r["method_label"],
            "booking_amount": r2(money(r["amount"])),
            "fee": r2(-r["owes"]),
        })
    out.sort(key=lambda x: (x["date"], x["time"], x["transaction_id"]))
    return out


def _check_period(period_from: date, period_to: date) -> None:
    if period_from > period_to:
        raise PayoutError("The period start is after its end.")
    if period_to > cp.now_ist().date():
        raise PayoutError("The period can't end in the future.")
    if (period_to - period_from).days > 366:
        raise PayoutError("Pick a period of one year or less.")


def unbilled(period_from: date, period_to: date, vendor_id: Optional[int] = None, session=None) -> Dict[str, Any]:
    """Fees not yet paid, netted or invoiced. With a cafe: its lines and a draft invoice."""
    s = cp._session(session)
    cp.ensure_tables(s)
    _check_period(period_from, period_to)
    lines = _unbilled_lines(s, vendor_id, period_from, period_to)
    if vendor_id:
        prof = profile(s)
        cafe = _safe_cafe_snapshot(s, vendor_id)
        draft = _shape({
            "id": None, "invoice_number": None, "status": "DRAFT", "vendor_id": vendor_id,
            "period_from": period_from, "period_to": period_to, "issue_date": cp.now_ist().date(),
            "due_date": cp.now_ist().date() + timedelta(days=int(prof["due_days"])),
            "total": sum(l["fee"] for l in lines), "gst_rate": prof["gst_rate"], "amount_paid": 0,
            "issuer": prof, "cafe": cafe, "notes": None,
        }, lines)
        return {"vendor_id": vendor_id, "draft": draft}
    per_vendor: Dict[int, Dict[str, Any]] = {}
    for l in lines:
        v = per_vendor.setdefault(l["vendor_id"], {"vendor_id": l["vendor_id"], "lines": 0, "amount": 0.0})
        v["lines"] += 1
        v["amount"] += l["fee"]
    names = cp._load_vendors(s, per_vendor)
    cafes = sorted(({**v, "amount": r2(v["amount"]), "cafe_name": (names.get(k) or {}).get("cafe_name") or f"Cafe #{k}"}
                    for k, v in per_vendor.items()), key=lambda x: -x["amount"])
    return {"from": period_from.isoformat(), "to": period_to.isoformat(), "cafes": cafes,
            "total": r2(sum(c["amount"] for c in cafes))}


# --------------------------------------------------------------------------- invoices


def _tax(total: float, rate: float, issuer_state: str, cafe_state: str) -> Dict[str, Any]:
    rate = float(rate or 0)
    if rate <= 0:
        return {"taxable": r2(total), "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "rate": 0.0, "intra_state": True}
    taxable = r2(total / (1 + rate / 100))
    tax = r2(total - taxable)
    same = bool(issuer_state and cafe_state and issuer_state.strip().lower() == cafe_state.strip().lower())
    if same or not cafe_state:
        cgst = r2(tax / 2)
        return {"taxable": taxable, "cgst": cgst, "sgst": r2(tax - cgst), "igst": 0.0, "rate": rate, "intra_state": True}
    return {"taxable": taxable, "cgst": 0.0, "sgst": 0.0, "igst": tax, "rate": rate, "intra_state": False}


def _shape(inv: Dict[str, Any], lines: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = r2(money(inv["total"]))
    paid = r2(money(inv.get("amount_paid")))
    issuer = inv.get("issuer") or {}
    cafe = inv.get("cafe") or {}
    status = inv["status"]
    today = cp.now_ist().date()
    due = inv.get("due_date")
    return {
        "id": inv.get("id"),
        "invoice_number": inv.get("invoice_number"),
        "status": status,
        "overdue": bool(status == "ISSUED" and due and due < today),
        "vendor_id": int(inv["vendor_id"]),
        "period_from": cp._iso(inv["period_from"]),
        "period_to": cp._iso(inv["period_to"]),
        "issue_date": cp._iso(inv.get("issue_date")),
        "due_date": cp._iso(due),
        "issuer": issuer,
        "cafe": cafe,
        "lines": [{**l, "date": cp._iso(l["date"]) if isinstance(l["date"], date) else l["date"],
                   "booking_amount": r2(money(l["booking_amount"])), "fee": r2(money(l["fee"]))} for l in lines],
        "line_count": len(lines),
        "totals": {"fees": total, **_tax(total, money(inv.get("gst_rate")), issuer.get("state", ""), cafe.get("state", "")),
                   "total": total, "paid": paid, "balance": r2(total - paid) if status != "VOID" else 0.0},
        "paid_at": cp._iso(inv.get("paid_at")),
        "paid_reference": inv.get("paid_reference"),
        "paid_mode": inv.get("paid_mode"),
        "void_reason": inv.get("void_reason"),
        "notes": inv.get("notes"),
        "created_by": inv.get("created_by"),
        "created_at": cp._iso(inv.get("created_at")),
    }


def create_invoice(vendor_id: int, period_from: date, period_to: date, actor: str, notes: Optional[str] = None,
                   due_days: Optional[int] = None, expected_total: Optional[float] = None, session=None) -> Dict[str, Any]:
    import json

    s = cp._session(session)
    cp.ensure_tables(s)
    _check_period(period_from, period_to)
    try:
        cp._lock_vendor(s, vendor_id)
        s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": INVOICE_LOCK})
        prof = profile(s)
        cafe = _safe_cafe_snapshot(s, vendor_id)
        lines = _unbilled_lines(s, vendor_id, period_from, period_to)
        total = r2(sum(l["fee"] for l in lines))
        if not lines or total <= 0:
            raise PayoutError("This cafe has no unbilled platform fees in this period.", 409)
        if expected_total is not None and abs(float(expected_total) - total) > 0.009:
            raise PayoutError(f"The fees for this period changed to ₹{total:,.2f}. Refresh the preview and try again.", 409)
        # The billing period printed is the span the fees actually cover.
        period_from = max(period_from, min(l["date"] for l in lines))
        today = cp.now_ist().date()
        fy = _fiscal_year(today)
        seq = int(s.execute(text("SELECT COALESCE(MAX(seq), 0) + 1 FROM cafe_fee_invoices WHERE fiscal_year = :fy"), {"fy": fy}).scalar())
        number = f"{prof['prefix']}/{fy}/{seq:04d}"
        days = int(prof["due_days"] if due_days is None else due_days)
        if days < 0 or days > 90:
            raise PayoutError("Payment terms must be 0 to 90 days.")
        invoice_id = s.execute(text("""
            INSERT INTO cafe_fee_invoices (invoice_number, fiscal_year, seq, vendor_id, period_from, period_to, issue_date, due_date,
                status, total, gst_rate, notes, issuer, cafe, created_by)
            VALUES (:n, :fy, :seq, :v, :pf, :pt, :iss, :due, 'ISSUED', :tot, :rate, :notes, CAST(:issuer AS JSONB), CAST(:cafe AS JSONB), :by)
            RETURNING id
        """), {"n": number, "fy": fy, "seq": seq, "v": vendor_id, "pf": period_from, "pt": period_to, "iss": today,
               "due": today + timedelta(days=days), "tot": total, "rate": prof["gst_rate"],
               "notes": (str(notes).strip()[:600] or None) if notes else None,
               "issuer": json.dumps(prof), "cafe": json.dumps(cafe), "by": actor[:120]}).scalar()
        for l in lines:
            s.execute(text("""
                INSERT INTO cafe_fee_invoice_items (invoice_id, transaction_id, vendor_id, line_date, line_time, booking_id,
                    customer, description, payment, booking_amount, fee)
                VALUES (:i, :t, :v, :d, :tm, :b, :c, :desc, :pay, :amt, :fee)
            """), {"i": invoice_id, "t": l["transaction_id"], "v": vendor_id, "d": l["date"], "tm": l["time"],
                   "b": l["booking_id"], "c": l["customer"], "desc": l["description"], "pay": l["payment"],
                   "amt": l["booking_amount"], "fee": l["fee"]})
        s.commit()
    except Exception:
        s.rollback()
        raise
    return get_invoice(int(invoice_id), s)


def get_invoice(invoice_id: int, session=None) -> Dict[str, Any]:
    s = cp._session(session)
    cp.ensure_tables(s)
    inv = s.execute(text("SELECT * FROM cafe_fee_invoices WHERE id = :id"), {"id": invoice_id}).mappings().first()
    if not inv:
        raise PayoutError("Invoice not found", 404)
    lines = [{
        "transaction_id": int(r["transaction_id"]), "date": r["line_date"], "time": r["line_time"],
        "booking_id": r["booking_id"], "customer": r["customer"], "description": r["description"],
        "payment": r["payment"], "booking_amount": r["booking_amount"], "fee": r["fee"],
    } for r in s.execute(text("""
        SELECT * FROM cafe_fee_invoice_items WHERE invoice_id = :id ORDER BY line_date, line_time, transaction_id
    """), {"id": invoice_id}).mappings().all()]
    return _shape(dict(inv), lines)


def list_invoices(vendor_id: Optional[int] = None, status: Optional[str] = None, session=None) -> Dict[str, Any]:
    s = cp._session(session)
    cp.ensure_tables(s)
    where, params = ["1=1", not_demo_sql("vendor_id")], {}
    if vendor_id:
        where.append("vendor_id = :v")
        params["v"] = int(vendor_id)
    status = str(status or "").strip().upper()
    if status == "OVERDUE":
        where.append("status = 'ISSUED' AND due_date < :today")
        params["today"] = cp.now_ist().date()
    elif status in {"ISSUED", "PAID", "VOID"}:
        where.append("status = :st")
        params["st"] = status
    rows = s.execute(text(f"""
        SELECT i.*, (SELECT count(*) FROM cafe_fee_invoice_items x WHERE x.invoice_id = i.id) AS line_count
        FROM cafe_fee_invoices i WHERE {' AND '.join(where)} ORDER BY i.issue_date DESC, i.id DESC LIMIT 500
    """), params).mappings().all()
    today = cp.now_ist().date()
    items = []
    for r in rows:
        total, paid = r2(money(r["total"])), r2(money(r["amount_paid"]))
        items.append({
            "id": int(r["id"]), "invoice_number": r["invoice_number"], "vendor_id": int(r["vendor_id"]),
            "cafe_name": (r["cafe"] or {}).get("cafe_name") or f"Cafe #{r['vendor_id']}",
            "period_from": cp._iso(r["period_from"]), "period_to": cp._iso(r["period_to"]),
            "issue_date": cp._iso(r["issue_date"]), "due_date": cp._iso(r["due_date"]),
            "status": r["status"], "overdue": r["status"] == "ISSUED" and r["due_date"] < today,
            "total": total, "paid": paid, "balance": r2(total - paid) if r["status"] != "VOID" else 0.0,
            "line_count": int(r["line_count"] or 0), "paid_at": cp._iso(r["paid_at"]), "paid_reference": r["paid_reference"],
        })
    live = [i for i in items if i["status"] != "VOID"]
    return {
        "invoices": items,
        "summary": {
            "outstanding": r2(sum(i["balance"] for i in live if i["status"] == "ISSUED")),
            "outstanding_count": sum(1 for i in live if i["status"] == "ISSUED"),
            "overdue": r2(sum(i["balance"] for i in live if i["overdue"])),
            "overdue_count": sum(1 for i in live if i["overdue"]),
            "collected": r2(sum(i["paid"] for i in live if i["status"] == "PAID")),
            "billed": r2(sum(i["total"] for i in live)),
        },
    }


def mark_invoice_paid(invoice_id: int, reference: str, mode: str, actor: str, session=None) -> Dict[str, Any]:
    s = cp._session(session)
    cp.ensure_tables(s)
    mode = str(mode or "BANK").strip().upper()
    if mode not in PAY_MODES:
        raise PayoutError("Payment mode must be BANK, UPI or CASH.")
    reference = str(reference or "").strip()
    if mode == "CASH" and not reference:
        reference = "CASH"
    if not cp.UTR_RE.match(reference):
        raise PayoutError("Enter the UTR or payment reference (4 to 40 letters or numbers).")
    try:
        inv = s.execute(text("SELECT id, status, total FROM cafe_fee_invoices WHERE id = :id FOR UPDATE"), {"id": invoice_id}).mappings().first()
        if not inv:
            raise PayoutError("Invoice not found", 404)
        if inv["status"] != "ISSUED":
            raise PayoutError(f"This invoice is already {inv['status'].lower()}.", 409)
        s.execute(text("""
            UPDATE cafe_fee_invoices SET status = 'PAID', amount_paid = total, paid_at = :now, paid_reference = :r, paid_mode = :m,
                updated_at = now() WHERE id = :id
        """), {"id": invoice_id, "now": cp.now_ist(), "r": reference, "m": mode})
        s.commit()
    except Exception:
        s.rollback()
        raise
    return get_invoice(invoice_id, s)


def void_invoice(invoice_id: int, reason: str, actor: str, session=None) -> Dict[str, Any]:
    s = cp._session(session)
    cp.ensure_tables(s)
    reason = str(reason or "").strip()
    if len(reason) < 3:
        raise PayoutError("Say why you are voiding this invoice.")
    try:
        inv = s.execute(text("SELECT id, status FROM cafe_fee_invoices WHERE id = :id FOR UPDATE"), {"id": invoice_id}).mappings().first()
        if not inv:
            raise PayoutError("Invoice not found", 404)
        if inv["status"] == "VOID":
            raise PayoutError("This invoice is already void.", 409)
        note = f"Voided by {actor[:60]} on {cp.now_ist():%d %b %Y %H:%M}: {reason[:300]}"
        s.execute(text("UPDATE cafe_fee_invoices SET status = 'VOID', amount_paid = 0, void_reason = :n, updated_at = now() WHERE id = :id"),
                  {"id": invoice_id, "n": note})
        s.commit()
    except Exception:
        s.rollback()
        raise
    return get_invoice(invoice_id, s)
