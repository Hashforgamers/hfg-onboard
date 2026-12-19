"""End-of-day cafe payouts for the super admin dashboard.

Source of truth
- What Hash owes a cafe per transaction comes from services.settlement_math
  (a verbatim copy of hfg-dashboard app/services/settlement_math.py), the
  same rules the cafe dashboard settlement report uses.
- Payouts are rows in payout_transactions (status SUCCESS = paid by Hash), the
  table the cafe dashboard reads, so a payout recorded here shows up for the cafe.
- cafe_payout_items links each transaction to the payout that covered it, so the
  super admin can see per booking what is paid and what is still due.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import text

from services import payout_secrets
from services.razorpayx_client import RazorpayXClient, RazorpayXError
from services.settlement_math import settle_row
from services.demo_mode import not_demo_sql

try:
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    import pytz

    IST = pytz.timezone("Asia/Kolkata")

LIVE_STATUSES = ("SUCCESS", "PENDING")
TRANSFER_MODES = {"BANK", "UPI"}
PAYOUT_MODES = {"IMPS", "NEFT", "RTGS", "UPI"}
UTR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_-]{3,39}$")
EOD_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
RZP_SUCCESS = {"processed"}
RZP_FAILED = {"reversed", "cancelled", "rejected", "failed"}
LOCK_NAMESPACE = 7_301_000_000  # advisory lock key space for per-cafe payout locks
# Booking statuses that still read as "pending" on the cafe dashboard.
PENDING_BOOKING_STATUSES = ["", "pending", "due", "unpaid"]
SETTLED_BOOKING_STATUS = "completed"
# Link kinds: a payout (SUCCESS / PENDING) or a fee invoice (INVOICED open, INVOICE_PAID paid).
SETTLED_LINKS = {"SUCCESS", "INVOICE_PAID"}
SQL_FILE = Path(__file__).resolve().parents[1] / "sql" / "20261201_cafe_payouts.sql"

class PayoutError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _session(session=None):
    if session is not None:
        return session
    from db.extensions import db

    return db.session


def now_ist() -> datetime:
    return datetime.now(timezone.utc).astimezone(IST).replace(tzinfo=None)


def r2(value: float) -> float:
    return round(float(value or 0) + 0.0, 2)


def money(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def local_stamp(row: Dict[str, Any]) -> Optional[datetime]:
    """IST wall time of a transaction, same as hfg-dashboard routes._transaction_local_stamp."""
    booking_date = row.get("booking_date")
    if not booking_date:
        return None
    moment = datetime.combine(booking_date, row.get("booking_time") or datetime.min.time())
    if str(row.get("source_channel") or "") == "excel_import":
        return moment
    return moment.replace(tzinfo=timezone.utc).astimezone(IST).replace(tzinfo=None)


# --------------------------------------------------------------------------- schema

_tables_ready = False


def ensure_tables(session=None) -> None:
    global _tables_ready
    if _tables_ready:
        return
    s = _session(session)
    for statement in SQL_FILE.read_text().split(";"):
        lines = [ln for ln in statement.splitlines() if ln.strip() and not ln.strip().startswith("--")]
        if lines:
            s.execute(text("\n".join(lines)))
    s.execute(text("INSERT INTO cafe_payout_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING"))
    # Payouts recorded before booking statuses were synced: settle their bookings too.
    _settle_bookings(s)
    s.commit()
    _tables_ready = True


def _settle_bookings(s, payout_id: Optional[int] = None) -> int:
    """Hash-collected bookings covered by a successful payout read "completed" on the
    cafe dashboard (its Pending card and Settlement Status column use this column).
    Cafe-collected bookings are left alone: their pending means the gamer still owes the cafe."""
    scope = "AND i.payout_transaction_id = :p" if payout_id else ""
    params = {"pend": PENDING_BOOKING_STATUSES, "p": payout_id, "done": SETTLED_BOOKING_STATUS}
    s.execute(text(f"""
        UPDATE cafe_payout_items i SET prev_settlement_status = COALESCE(t.settlement_status, '')
        FROM transactions t, payout_transactions p
        WHERE t.id = i.transaction_id AND p.id = i.payout_transaction_id AND p.status = 'SUCCESS'
          AND i.amount > 0 AND i.prev_settlement_status IS NULL
          AND lower(COALESCE(t.settlement_status, '')) = ANY(:pend) {scope}
    """), params)
    return s.execute(text(f"""
        UPDATE transactions t SET settlement_status = :done
        FROM cafe_payout_items i JOIN payout_transactions p ON p.id = i.payout_transaction_id
        WHERE t.id = i.transaction_id AND p.status = 'SUCCESS' AND i.prev_settlement_status IS NOT NULL
          AND lower(COALESCE(t.settlement_status, '')) = ANY(:pend) {scope}
    """), params).rowcount or 0


def _unsettle_bookings(s, payout_id: int) -> None:
    """Undo _settle_bookings for one payout (it was undone or failed)."""
    s.execute(text("""
        UPDATE transactions t SET settlement_status = i.prev_settlement_status
        FROM cafe_payout_items i
        WHERE i.payout_transaction_id = :p AND t.id = i.transaction_id AND i.prev_settlement_status IS NOT NULL
          AND lower(COALESCE(t.settlement_status, '')) = :done
    """), {"p": payout_id, "done": SETTLED_BOOKING_STATUS})


_tx_columns_cache: Optional[set] = None


def _transaction_columns(session) -> set:
    global _tx_columns_cache
    if _tx_columns_cache is None:
        rows = session.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'transactions' AND table_schema = current_schema()"
        )).scalars().all()
        _tx_columns_cache = set(rows)
    return _tx_columns_cache


def _col(cols: set, name: str, cast: str) -> str:
    return f"t.{name}" if name in cols else f"NULL::{cast} AS {name}"


# --------------------------------------------------------------------------- loading


def _load_transactions(session, until_day: date, vendor_ids: Optional[Iterable[int]] = None) -> List[Dict[str, Any]]:
    cols = _transaction_columns(session)
    select = ", ".join([
        "t.id", "t.booking_id", "t.vendor_id", "t.user_name", "t.booking_date", "t.booking_time",
        "t.amount", "t.mode_of_payment", "t.booking_type", "t.settlement_status",
        _col(cols, "app_fee_amount", "double precision"),
        _col(cols, "payment_use_case", "text"),
        _col(cols, "source_channel", "text"),
    ])
    params: Dict[str, Any] = {"until": until_day + timedelta(days=1)}
    where = "t.vendor_id IS NOT NULL AND t.booking_date <= :until AND " + not_demo_sql("t.vendor_id")
    if vendor_ids is not None:
        ids = [int(v) for v in vendor_ids]
        if not ids:
            return []
        where += " AND t.vendor_id = ANY(:vids)"
        params["vids"] = ids
    rows = session.execute(text(f"SELECT {select} FROM transactions t WHERE {where} ORDER BY t.id"), params).mappings().all()
    out = []
    for row in rows:
        row = dict(row)
        stamp = local_stamp(row)
        if stamp is None or stamp.date() > until_day:
            continue
        row["local_stamp"] = stamp
        row["local_day"] = stamp.date()
        settled = settle_row(row.get("amount"), row.get("app_fee_amount"), row.get("payment_use_case"),
                             row.get("mode_of_payment"), row.get("settlement_status"), row.get("source_channel"))
        row["hash_collected"] = settled["collectedBy"] == "hash"
        row["owes"] = settled["hashOwesCafe"]
        row["method_label"] = settled["methodLabel"]
        out.append(row)
    return out


def _load_links(session, vendor_ids: Optional[Iterable[int]] = None) -> Dict[int, Dict[str, Any]]:
    params: Dict[str, Any] = {"live": list(LIVE_STATUSES)}
    where = "p.status = ANY(:live)"
    if vendor_ids is not None:
        where += " AND i.vendor_id = ANY(:vids)"
        params["vids"] = [int(v) for v in vendor_ids]
    rows = session.execute(text(f"""
        SELECT i.transaction_id, i.payout_transaction_id, p.status, p.utr_number, NULL::int AS invoice_id,
               NULL::text AS invoice_number
        FROM cafe_payout_items i JOIN payout_transactions p ON p.id = i.payout_transaction_id
        WHERE {where}
    """), params).mappings().all()
    links = {int(r["transaction_id"]): dict(r) for r in rows}
    # Fees billed on an open or paid invoice are collected through the invoice, not netted from payouts.
    inv_where = "v.status IN ('ISSUED', 'PAID')"
    if vendor_ids is not None:
        inv_where += " AND v.vendor_id = ANY(:vids)"
    for r in session.execute(text(f"""
        SELECT ii.transaction_id, v.id AS invoice_id, v.invoice_number, v.status, v.paid_reference
        FROM cafe_fee_invoice_items ii JOIN cafe_fee_invoices v ON v.id = ii.invoice_id
        WHERE {inv_where}
    """), params).mappings().all():
        tid = int(r["transaction_id"])
        if tid in links:
            continue
        links[tid] = {"transaction_id": tid, "payout_transaction_id": None,
                      "status": "INVOICE_PAID" if r["status"] == "PAID" else "INVOICED",
                      "utr_number": r["paid_reference"], "invoice_id": int(r["invoice_id"]),
                      "invoice_number": r["invoice_number"]}
    return links


def _load_payouts(session, vendor_ids: Optional[Iterable[int]] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {}
    where = not_demo_sql("p.vendor_id")  # public demo cafes never get payouts
    if vendor_ids is not None:
        where += " AND p.vendor_id = ANY(:vids)"
        params["vids"] = [int(v) for v in vendor_ids]
    sql = f"""
        SELECT p.id, p.vendor_id, p.amount, p.transfer_mode, p.utr_number, p.payout_date, p.status, p.remarks,
               d.settlement_date, d.method, d.razorpay_payout_id, d.razorpay_status, d.failure_reason, d.created_by,
               (SELECT count(*) FROM cafe_payout_items i WHERE i.payout_transaction_id = p.id) AS item_count
        FROM payout_transactions p LEFT JOIN cafe_payout_details d ON d.payout_transaction_id = p.id
        WHERE {where}
        ORDER BY p.payout_date DESC NULLS LAST, p.id DESC
    """
    if limit:
        sql += " LIMIT :lim"
        params["lim"] = int(limit)
    return [dict(r) for r in session.execute(text(sql), params).mappings().all()]


def _load_vendors(session, vendor_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    ids = [int(v) for v in vendor_ids]
    if not ids:
        return {}
    rows = session.execute(text("""
        SELECT v.id AS vendor_id, v.cafe_name,
               b.account_holder_name, b.bank_name, b.account_number, b.ifsc_code, b.upi_id,
               COALESCE(b.is_verified, FALSE) AS bank_verified, b.id AS bank_id
        FROM vendors v LEFT JOIN bank_transfer_details b ON b.vendor_id = v.id
        WHERE v.id = ANY(:ids)
    """), {"ids": ids}).mappings().all()
    return {int(r["vendor_id"]): dict(r) for r in rows}


def _bank_payload(vendor: Dict[str, Any]) -> Dict[str, Any]:
    has_account = bool(vendor.get("account_number") and vendor.get("ifsc_code"))
    has_upi = bool(vendor.get("upi_id"))
    return {
        "configured": has_account or has_upi,
        "verified": bool(vendor.get("bank_verified")),
        "account_holder_name": vendor.get("account_holder_name"),
        "bank_name": vendor.get("bank_name"),
        "account_number": vendor.get("account_number"),
        "ifsc_code": vendor.get("ifsc_code"),
        "upi_id": vendor.get("upi_id"),
        "preferred_mode": "BANK" if has_account else ("UPI" if has_upi else None),
    }


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat()


def _payout_wall_time(stamp) -> Optional[datetime]:
    """payout_transactions.payout_date holds IST wall time in a timestamptz
    (its default is TIMEZONE('Asia/Kolkata', now())), so read it back as IST."""
    if stamp is None:
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp.replace(tzinfo=IST)


def _payout_payload(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": int(p["id"]),
        "vendor_id": int(p["vendor_id"]),
        "amount": r2(money(p["amount"])),
        "transfer_mode": p.get("transfer_mode"),
        "utr": p.get("utr_number"),
        "status": p.get("status"),
        "paid_at": _iso(_payout_wall_time(p.get("payout_date"))),
        "remarks": p.get("remarks"),
        "settlement_date": _iso(p.get("settlement_date")),
        "method": p.get("method") or "legacy",
        "razorpay_payout_id": p.get("razorpay_payout_id"),
        "razorpay_status": p.get("razorpay_status"),
        "failure_reason": p.get("failure_reason"),
        "created_by": p.get("created_by"),
        "booking_count": int(p.get("item_count") or 0),
    }


def _payout_ist_day(p: Dict[str, Any]) -> Optional[date]:
    stamp = _payout_wall_time(p.get("payout_date"))
    return stamp.date() if stamp else None


# --------------------------------------------------------------------------- overview


def _load_invoices(session, vendor_ids: Optional[Iterable[int]] = None) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {}
    where = "status IN ('ISSUED', 'PAID')"
    if vendor_ids is not None:
        where += " AND vendor_id = ANY(:vids)"
        params["vids"] = [int(v) for v in vendor_ids]
    return [dict(r) for r in session.execute(text(f"""
        SELECT id, vendor_id, invoice_number, status, total, amount_paid, due_date FROM cafe_fee_invoices
        WHERE {where} ORDER BY id DESC
    """), params).mappings().all()]


def _vendor_rollup(day: date, rows: List[Dict[str, Any]], links: Dict[int, Dict[str, Any]],
                   payouts: List[Dict[str, Any]], invoices: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    day_rows = [r for r in rows if r["local_day"] == day]
    bookings = {r["booking_id"] for r in day_rows if r.get("booking_id") is not None}
    other_sales = sum(1 for r in day_rows if r.get("booking_id") is None)

    paid_day = processing_day = 0.0
    for r in day_rows:
        link = links.get(int(r["id"]))
        if link and link["status"] in SETTLED_LINKS:
            paid_day += r["owes"]
        elif link and link["status"] == "PENDING":
            processing_day += r["owes"]
    invoiced_open = sum(r["owes"] for r in rows if (links.get(int(r["id"])) or {}).get("status") == "INVOICED")

    unpaid = [r for r in rows if int(r["id"]) not in links and abs(r["owes"]) >= 0.005]
    due_now = sum(r["owes"] for r in unpaid)
    carried = [r for r in unpaid if r["local_day"] < day]

    payable_to_date = sum(r["owes"] for r in rows)
    # Balance as of now: everything owed up to this day minus every payout made so far.
    success_to_date = sum(money(p["amount"]) for p in payouts if p["status"] == "SUCCESS")
    processing_now = sum(money(p["amount"]) for p in payouts if p["status"] == "PENDING")
    invoices_paid = sum(money(v.get("amount_paid")) for v in (invoices or []) if v.get("status") == "PAID")
    # Payouts made on this day, whichever bookings they covered (an EOD payout usually
    # clears earlier days too).
    day_payouts = [p for p in payouts if _payout_ist_day(p) == day or (p.get("settlement_date") == day and p["status"] != "FAILED")]
    paid_today = [p for p in day_payouts if p["status"] == "SUCCESS" and _payout_ist_day(p) == day]
    last_paid = next((p for p in payouts if p["status"] == "SUCCESS"), None)

    payable_day = sum(r["owes"] for r in day_rows)
    if processing_now > 0.005:
        status = "processing"
    elif due_now > 0.005:
        status = "due"
    elif due_now < -0.005:
        status = "recover"
    elif invoiced_open < -0.005:
        status = "invoiced"
    elif paid_today:
        status = "paid"
    elif day_rows:
        status = "paid" if any(int(r["id"]) in links for r in day_rows) else "settled"
    else:
        status = "nothing_due"

    return {
        "bookings": len(bookings),
        "other_sales": other_sales,
        "transactions": len(day_rows),
        "gross": r2(sum(money(r["amount"]) for r in day_rows)),
        "collected_by_hash": r2(sum(money(r["amount"]) for r in day_rows if r["hash_collected"])),
        "collected_by_cafe": r2(sum(money(r["amount"]) for r in day_rows if not r["hash_collected"])),
        "app_fee": r2(sum(money(r.get("app_fee_amount")) for r in day_rows)),
        "payable_for_day": r2(payable_day),
        "paid_for_day": r2(paid_day),
        "processing_for_day": r2(processing_day),
        "carried_forward": r2(sum(r["owes"] for r in carried)),
        "carried_forward_count": len(carried),
        "due_now": r2(due_now),
        "due_now_count": len(unpaid),
        "ledger_balance": r2(payable_to_date - success_to_date - processing_now + invoices_paid),
        "processing": r2(processing_now),
        "invoiced_open": r2(-invoiced_open),
        "open_invoices": [{"id": v["id"], "invoice_number": v["invoice_number"], "total": r2(money(v["total"])),
                           "due_date": _iso(v.get("due_date"))} for v in (invoices or []) if v.get("status") == "ISSUED"],
        "paid_today": r2(sum(money(p["amount"]) for p in paid_today)),
        "paid_today_count": len(paid_today),
        "last_paid": _payout_payload(last_paid) if last_paid else None,
        "status": status,
        "day_payouts": [_payout_payload(p) for p in day_payouts],
    }


def eod_overview(day: date, include_idle: bool = False, session=None) -> Dict[str, Any]:
    s = _session(session)
    ensure_tables(s)
    tx_rows = _load_transactions(s, day)
    links = _load_links(s)
    payouts = _load_payouts(s)
    invoices_by_vendor: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for v in _load_invoices(s):
        invoices_by_vendor[int(v["vendor_id"])].append(v)

    by_vendor: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for r in tx_rows:
        by_vendor[int(r["vendor_id"])].append(r)
    payouts_by_vendor: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for p in payouts:
        payouts_by_vendor[int(p["vendor_id"])].append(p)

    vendor_ids = set(by_vendor) | set(payouts_by_vendor)
    vendors = _load_vendors(s, vendor_ids)
    items = []
    for vid in sorted(vendor_ids):
        roll = _vendor_rollup(day, by_vendor.get(vid, []), links, payouts_by_vendor.get(vid, []), invoices_by_vendor.get(vid, []))
        if (not include_idle and roll["transactions"] == 0 and abs(roll["due_now"]) < 0.005 and not roll["day_payouts"]
                and roll["processing"] < 0.005 and roll["invoiced_open"] < 0.005):
            continue
        vendor = vendors.get(vid, {"cafe_name": None})
        items.append({"vendor_id": vid, "cafe_name": vendor.get("cafe_name") or f"Cafe #{vid}",
                      "bank": _bank_payload(vendor), **roll})

    order = {"due": 0, "recover": 1, "processing": 2, "invoiced": 3, "paid": 4, "settled": 5, "nothing_due": 6}
    items.sort(key=lambda x: (order.get(x["status"], 9), -x["due_now"], x["cafe_name"].lower()))

    def total(key):
        return r2(sum(i[key] for i in items))

    return {
        "date": day.isoformat(),
        "generated_at": now_ist().replace(tzinfo=IST).isoformat(timespec="seconds"),
        "summary": {
            "cafes": len(items),
            "cafes_due": sum(1 for i in items if i["status"] == "due"),
            "bookings": sum(i["bookings"] for i in items),
            "transactions": sum(i["transactions"] for i in items),
            "gross": total("gross"),
            "collected_by_hash": total("collected_by_hash"),
            "collected_by_cafe": total("collected_by_cafe"),
            "app_fee": total("app_fee"),
            "payable_for_day": total("payable_for_day"),
            "paid_for_day": total("paid_for_day"),
            "paid_today": total("paid_today"),
            "paid_today_count": sum(i["paid_today_count"] for i in items),
            "cafes_paid_today": sum(1 for i in items if i["paid_today_count"]),
            "invoiced_open": total("invoiced_open"),
            "due_now": r2(sum(i["due_now"] for i in items if i["due_now"] > 0)),
            "to_recover": r2(-sum(i["due_now"] for i in items if i["due_now"] < 0)),
            "processing": total("processing"),
        },
        "rows": items,
        "auto_payout": public_settings(s)["auto_payout"],
    }


LINE_STATUS = {"SUCCESS": "paid", "PENDING": "processing", "INVOICED": "invoiced", "INVOICE_PAID": "invoice_paid"}


def vendor_detail(vendor_id: int, day: date, session=None) -> Dict[str, Any]:
    s = _session(session)
    ensure_tables(s)
    vendor = _load_vendors(s, [vendor_id]).get(int(vendor_id))
    if not vendor:
        raise PayoutError("Cafe not found", 404)
    rows = _load_transactions(s, day, [vendor_id])
    links = _load_links(s, [vendor_id])
    payouts = _load_payouts(s, [vendor_id])
    roll = _vendor_rollup(day, rows, links, payouts, _load_invoices(s, [vendor_id]))

    # Payouts made on this day: show the bookings they covered, even from earlier days.
    day_payout_ids = {p["id"] for p in roll["day_payouts"]}
    lines = []
    for r in rows:
        link = links.get(int(r["id"]))
        if r["local_day"] != day and link is not None and link.get("payout_transaction_id") not in day_payout_ids:
            continue  # earlier days only show what is still unpaid or paid on this day
        if r["local_day"] != day and abs(r["owes"]) < 0.005:
            continue
        lines.append({
            "transaction_id": int(r["id"]),
            "booking_id": r.get("booking_id"),
            "day": r["local_day"].isoformat(),
            "time": r["local_stamp"].strftime("%H:%M"),
            "carried_forward": r["local_day"] != day,
            "customer": r.get("user_name"),
            "type": r.get("booking_type") or "booking",
            "payment": r["method_label"],
            "collected_by": "hash" if r["hash_collected"] else "cafe",
            "gross": r2(money(r["amount"])),
            "app_fee": r2(money(r.get("app_fee_amount"))),
            "hash_owes": r2(r["owes"]),
            "payout_status": LINE_STATUS[link["status"]] if link
            else ("unpaid" if abs(r["owes"]) >= 0.005 else "nothing_due"),
            "payout_id": link["payout_transaction_id"] if link else None,
            "invoice_id": link.get("invoice_id") if link else None,
            "invoice_number": link.get("invoice_number") if link else None,
            "utr": link["utr_number"] if link else None,
            "booking_status": r.get("settlement_status"),
        })
    lines.sort(key=lambda x: (x["day"], x["time"], x["transaction_id"]))
    return {
        "date": day.isoformat(),
        "vendor_id": int(vendor_id),
        "cafe_name": vendor.get("cafe_name"),
        "bank": _bank_payload(vendor),
        **roll,
        "lines": lines,
        "payouts": [_payout_payload(p) for p in payouts[:30]],
    }


# --------------------------------------------------------------------------- manual payouts


def _lock_vendor(s, vendor_id: int) -> None:
    s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_NAMESPACE + int(vendor_id)})


def _unpaid_rows(s, vendor_id: int, day: date, transaction_ids: Optional[List[int]] = None):
    rows = _load_transactions(s, day, [vendor_id])
    links = _load_links(s, [vendor_id])
    unpaid = [r for r in rows if int(r["id"]) not in links and abs(r["owes"]) >= 0.005]
    if transaction_ids:
        wanted = {int(t) for t in transaction_ids}
        unknown = wanted - {int(r["id"]) for r in unpaid}
        if unknown:
            raise PayoutError("Some selected bookings are already paid or not payable. Refresh and try again.", 409)
        unpaid = [r for r in unpaid if int(r["id"]) in wanted]
    return unpaid


def _insert_payout(s, vendor_id: int, day: date, amount: float, transfer_mode: str, status: str,
                   utr: Optional[str], remarks: Optional[str], method: str, actor: str,
                   rows: List[Dict[str, Any]]) -> int:
    payout_id = s.execute(text("""
        INSERT INTO payout_transactions (vendor_id, amount, transfer_mode, utr_number, payout_date, status, remarks, created_at, updated_at)
        VALUES (:v, :a, :m, :u, :now, :st, :r, :now, :now) RETURNING id
    """), {"v": vendor_id, "a": round(amount, 2), "m": transfer_mode, "u": utr, "st": status,
           "r": remarks, "now": now_ist()}).scalar()
    s.execute(text("""
        INSERT INTO cafe_payout_details (payout_transaction_id, vendor_id, settlement_date, method, created_by)
        VALUES (:p, :v, :d, :m, :c)
    """), {"p": payout_id, "v": vendor_id, "d": day, "m": method, "c": actor[:120]})
    for r in rows:
        s.execute(text("""
            INSERT INTO cafe_payout_items (transaction_id, payout_transaction_id, vendor_id, amount)
            VALUES (:t, :p, :v, :a)
        """), {"t": int(r["id"]), "p": payout_id, "v": vendor_id, "a": r["owes"]})
    return int(payout_id)


def mark_paid(vendor_id: int, day: date, utr: str, transfer_mode: str, actor: str,
              remarks: Optional[str] = None, transaction_ids: Optional[List[int]] = None,
              expected_amount: Optional[float] = None, session=None) -> Dict[str, Any]:
    s = _session(session)
    ensure_tables(s)
    utr = str(utr or "").strip()
    if not UTR_RE.match(utr):
        raise PayoutError("Enter the UTR or bank reference (4 to 40 letters or numbers).")
    transfer_mode = str(transfer_mode or "BANK").strip().upper()
    if transfer_mode not in TRANSFER_MODES:
        raise PayoutError("Transfer mode must be BANK or UPI.")
    if day > now_ist().date():
        raise PayoutError("You can't pay out a future day.")
    remarks = (str(remarks).strip()[:500] or None) if remarks else None
    try:
        _lock_vendor(s, vendor_id)
        if not _load_vendors(s, [vendor_id]):
            raise PayoutError("Cafe not found", 404)
        dup = s.execute(text("""
            SELECT id FROM payout_transactions WHERE vendor_id = :v AND upper(utr_number) = upper(:u) AND status = ANY(:live)
        """), {"v": vendor_id, "u": utr, "live": list(LIVE_STATUSES)}).scalar()
        if dup:
            raise PayoutError(f"UTR {utr} is already recorded on payout #{dup} for this cafe.", 409)
        rows = _unpaid_rows(s, vendor_id, day, transaction_ids)
        amount = round(sum(r["owes"] for r in rows), 2)
        if not rows or amount <= 0:
            raise PayoutError("Nothing is due to this cafe up to this day." if amount == 0 else
                              f"This cafe owes Hash ₹{-amount:,.2f} in app fees, so there is nothing to pay out.", 409)
        if expected_amount is not None and abs(float(expected_amount) - amount) > 0.009:
            raise PayoutError(f"The amount due changed to ₹{amount:,.2f}. Refresh and check before marking paid.", 409)
        payout_id = _insert_payout(s, vendor_id, day, amount, transfer_mode, "SUCCESS", utr, remarks, "manual", actor, rows)
        settled = _settle_bookings(s, payout_id)
        s.commit()
    except Exception:
        s.rollback()
        raise
    return {"payout_id": payout_id, "vendor_id": vendor_id, "amount": amount, "utr": utr,
            "transfer_mode": transfer_mode, "booking_count": len(rows), "date": day.isoformat(),
            "bookings_settled": int(settled)}


def void_payout(payout_id: int, reason: str, actor: str, session=None) -> Dict[str, Any]:
    s = _session(session)
    ensure_tables(s)
    reason = str(reason or "").strip()
    if len(reason) < 3:
        raise PayoutError("Say why you are undoing this payout.")
    try:
        row = s.execute(text("""
            SELECT p.id, p.vendor_id, p.status, p.remarks, d.method FROM payout_transactions p
            LEFT JOIN cafe_payout_details d ON d.payout_transaction_id = p.id WHERE p.id = :id FOR UPDATE OF p
        """), {"id": payout_id}).mappings().first()
        if not row:
            raise PayoutError("Payout not found", 404)
        if row["status"] == "FAILED":
            raise PayoutError("This payout is already undone.", 409)
        if row["method"] == "razorpayx" and row["status"] != "FAILED":
            raise PayoutError("RazorpayX payouts can't be undone here. Cancel or reverse it in RazorpayX; the status updates automatically.", 409)
        note = f"Undone by {actor[:60]} on {now_ist():%d %b %Y %H:%M}: {reason[:300]}"
        s.execute(text("""
            UPDATE payout_transactions SET status = 'FAILED', remarks = trim(both ' ' from concat_ws(' | ', remarks, CAST(:n AS TEXT))), updated_at = :now
            WHERE id = :id
        """), {"id": payout_id, "n": note, "now": now_ist()})
        s.execute(text("UPDATE cafe_payout_details SET failure_reason = :n, updated_at = now() WHERE payout_transaction_id = :id"),
                  {"id": payout_id, "n": note})
        _unsettle_bookings(s, payout_id)
        released = s.execute(text("DELETE FROM cafe_payout_items WHERE payout_transaction_id = :id"), {"id": payout_id}).rowcount
        s.commit()
    except Exception:
        s.rollback()
        raise
    return {"payout_id": payout_id, "status": "FAILED", "released_bookings": int(released or 0)}


def verify_bank(vendor_id: int, verified: bool, session=None) -> Dict[str, Any]:
    s = _session(session)
    count = s.execute(text("""
        UPDATE bank_transfer_details SET is_verified = :v, verification_status = :st, updated_at = now()
        WHERE vendor_id = :id
    """), {"v": bool(verified), "st": "VERIFIED" if verified else "PENDING", "id": vendor_id}).rowcount
    if not count:
        s.rollback()
        raise PayoutError("This cafe hasn't added bank details yet.", 404)
    s.commit()
    return {"vendor_id": vendor_id, "verified": bool(verified)}


# --------------------------------------------------------------------------- settings


def _settings_row(s) -> Dict[str, Any]:
    ensure_tables(s)
    return dict(s.execute(text("SELECT * FROM cafe_payout_settings WHERE id = 1")).mappings().one())


def _keys_present(row: Dict[str, Any]) -> bool:
    return bool(row.get("razorpayx_key_id") and row.get("razorpayx_key_secret_enc") and row.get("razorpayx_account_number"))


def public_settings(session=None) -> Dict[str, Any]:
    s = _session(session)
    row = _settings_row(s)
    keys = _keys_present(row)
    enabled = bool(row["auto_payout_enabled"])
    return {
        "secrets_key_configured": payout_secrets.is_configured(),
        "razorpayx": {
            "key_id": payout_secrets.mask(row["razorpayx_key_id"]) if row.get("razorpayx_key_id") else None,
            "key_secret_set": bool(row.get("razorpayx_key_secret_enc")),
            "account_number": payout_secrets.mask(row["razorpayx_account_number"]) if row.get("razorpayx_account_number") else None,
            "webhook_secret_set": bool(row.get("razorpayx_webhook_secret_enc")),
            "configured": keys,
        },
        "auto_payout": {
            "enabled": enabled,
            "active": enabled and keys,
            "eod_run_time": row["eod_run_time"],
            "payout_mode": row["payout_mode"],
            "min_payout_amount": r2(money(row["min_payout_amount"])),
            "last_run_date": _iso(row.get("last_auto_run_date")),
            "last_run_at": _iso(row.get("last_auto_run_at")),
            "last_run_summary": row.get("last_auto_run_summary"),
        },
        "updated_by": row.get("updated_by"),
        "updated_at": _iso(row.get("updated_at")),
    }


def update_settings(data: Dict[str, Any], actor: str, session=None) -> Dict[str, Any]:
    s = _session(session)
    row = _settings_row(s)
    updates: Dict[str, Any] = {}

    def secret(field: str, column: str):
        if field not in data:
            return
        value = str(data.get(field) or "").strip()
        updates[column] = payout_secrets.encrypt(value) if value else None

    if "key_id" in data:
        key_id = str(data.get("key_id") or "").strip()
        if key_id and not re.fullmatch(r"rzp_(live|test)_[A-Za-z0-9]{6,40}", key_id):
            raise PayoutError("Key ID should look like rzp_live_XXXX or rzp_test_XXXX.")
        updates["razorpayx_key_id"] = key_id or None
    if "account_number" in data:
        acct = str(data.get("account_number") or "").strip()
        if acct and not re.fullmatch(r"[0-9A-Za-z]{6,30}", acct):
            raise PayoutError("RazorpayX account number should be 6 to 30 letters or digits.")
        updates["razorpayx_account_number"] = acct or None
    try:
        secret("key_secret", "razorpayx_key_secret_enc")
        secret("webhook_secret", "razorpayx_webhook_secret_enc")
    except payout_secrets.SecretsKeyMissing as exc:
        raise PayoutError(str(exc), 503)
    if "eod_run_time" in data:
        value = str(data.get("eod_run_time") or "").strip()
        if not EOD_TIME_RE.match(value):
            raise PayoutError("EOD time must be HH:MM in 24 hour IST, like 23:45.")
        updates["eod_run_time"] = value
    if "payout_mode" in data:
        mode = str(data.get("payout_mode") or "").strip().upper()
        if mode not in PAYOUT_MODES:
            raise PayoutError("Payout mode must be IMPS, NEFT, RTGS or UPI.")
        updates["payout_mode"] = mode
    if "min_payout_amount" in data:
        try:
            minimum = round(float(data.get("min_payout_amount")), 2)
        except (TypeError, ValueError):
            raise PayoutError("Minimum payout must be a number.")
        if minimum < 1:
            raise PayoutError("Minimum payout must be at least ₹1.")
        updates["min_payout_amount"] = minimum
    if "auto_payout_enabled" in data:
        updates["auto_payout_enabled"] = bool(data.get("auto_payout_enabled"))

    merged = {**row, **updates}
    if merged.get("auto_payout_enabled") and not _keys_present(merged):
        raise PayoutError("Add the RazorpayX key ID, key secret and account number before turning on auto payout.")
    if updates:
        sets = ", ".join(f"{k} = :{k}" for k in updates)
        s.execute(text(f"UPDATE cafe_payout_settings SET {sets}, updated_by = :actor, updated_at = now() WHERE id = 1"),
                  {**updates, "actor": actor[:120]})
        s.commit()
    return public_settings(s)


def _client_from_settings(row: Dict[str, Any]) -> RazorpayXClient:
    if not _keys_present(row):
        raise PayoutError("RazorpayX keys are not configured.", 409)
    try:
        secret_value = payout_secrets.decrypt(row["razorpayx_key_secret_enc"])
    except payout_secrets.SecretsKeyMissing as exc:
        raise PayoutError(str(exc), 503)
    return RazorpayXClient(row["razorpayx_key_id"], secret_value, row["razorpayx_account_number"])


def test_connection(session=None) -> Dict[str, Any]:
    s = _session(session)
    client = _client_from_settings(_settings_row(s))
    try:
        client.verify_credentials()
    except RazorpayXError as exc:
        raise PayoutError(f"RazorpayX rejected the keys: {exc}", 400)
    return {"ok": True}


# --------------------------------------------------------------------------- RazorpayX auto payout


def _fingerprint(vendor: Dict[str, Any]) -> str:
    raw = "|".join(str(vendor.get(k) or "").strip().upper() for k in ("account_number", "ifsc_code", "upi_id", "account_holder_name"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _fund_account(s, client: RazorpayXClient, vendor: Dict[str, Any]) -> str:
    vid = int(vendor["vendor_id"])
    fp = _fingerprint(vendor)
    row = s.execute(text("SELECT * FROM cafe_razorpayx_accounts WHERE vendor_id = :v"), {"v": vid}).mappings().first()
    if row and row["bank_fingerprint"] == fp:
        return row["fund_account_id"]
    contact_id = row["contact_id"] if row else client.create_contact(vendor.get("cafe_name") or f"Cafe {vid}", f"hash_vendor_{vid}")
    fund_id = client.create_fund_account(contact_id, vendor)
    s.execute(text("""
        INSERT INTO cafe_razorpayx_accounts (vendor_id, contact_id, fund_account_id, bank_fingerprint, updated_at)
        VALUES (:v, :c, :f, :fp, now())
        ON CONFLICT (vendor_id) DO UPDATE SET contact_id = EXCLUDED.contact_id, fund_account_id = EXCLUDED.fund_account_id,
            bank_fingerprint = EXCLUDED.bank_fingerprint, updated_at = now()
    """), {"v": vid, "c": contact_id, "f": fund_id, "fp": fp})
    s.commit()
    return fund_id


def _apply_razorpay_status(s, payout_id: int, entity: Dict[str, Any]) -> str:
    rzp_status = str(entity.get("status") or "").lower()
    utr = entity.get("utr")
    if rzp_status in RZP_SUCCESS:
        s.execute(text("UPDATE payout_transactions SET status = 'SUCCESS', utr_number = COALESCE(:u, utr_number), payout_date = :now, updated_at = :now WHERE id = :id"),
                  {"u": utr, "id": payout_id, "now": now_ist()})
        _settle_bookings(s, payout_id)
        final = "SUCCESS"
    elif rzp_status in RZP_FAILED:
        reason = ((entity.get("status_details") or {}).get("description") or entity.get("failure_reason") or rzp_status)
        s.execute(text("UPDATE payout_transactions SET status = 'FAILED', remarks = concat_ws(' | ', remarks, CAST(:r AS TEXT)), updated_at = :now WHERE id = :id"),
                  {"r": f"RazorpayX {rzp_status}: {reason}"[:300], "id": payout_id, "now": now_ist()})
        s.execute(text("UPDATE cafe_payout_details SET failure_reason = :r WHERE payout_transaction_id = :id"),
                  {"r": str(reason)[:500], "id": payout_id})
        _unsettle_bookings(s, payout_id)
        s.execute(text("DELETE FROM cafe_payout_items WHERE payout_transaction_id = :id"), {"id": payout_id})
        final = "FAILED"
    else:
        final = "PENDING"
    s.execute(text("UPDATE cafe_payout_details SET razorpay_status = :st, razorpay_payout_id = COALESCE(razorpay_payout_id, :pid), updated_at = now() WHERE payout_transaction_id = :id"),
              {"st": rzp_status or None, "pid": entity.get("id"), "id": payout_id})
    return final


def _pay_vendor_via_razorpayx(s, client: RazorpayXClient, settings: Dict[str, Any], vendor: Dict[str, Any],
                              day: date, actor: str) -> Dict[str, Any]:
    vid = int(vendor["vendor_id"])
    bank = _bank_payload(vendor)
    if not bank["configured"]:
        return {"vendor_id": vid, "result": "skipped", "reason": "No bank details"}
    if not bank["verified"]:
        return {"vendor_id": vid, "result": "skipped", "reason": "Bank details not verified"}
    try:
        _lock_vendor(s, vid)
        rows = _unpaid_rows(s, vid, day)
        amount = round(sum(r["owes"] for r in rows), 2)
        if amount < float(settings["min_payout_amount"] or 1):
            s.rollback()
            return {"vendor_id": vid, "result": "skipped", "reason": "Below minimum" if amount > 0 else "Nothing due", "amount": amount}
        mode = _rzp_mode(settings, bank)
        payout_id = _insert_payout(s, vid, day, amount, "UPI" if mode == "UPI" else "BANK", "PENDING", None,
                                   "RazorpayX auto payout", "razorpayx", actor, rows)
        s.commit()
    except Exception:
        s.rollback()
        raise

    result = _submit_payout(s, client, vendor, payout_id, amount, mode, day)
    return {"vendor_id": vid, "amount": amount, "payout_id": payout_id, **result}


def _rzp_mode(settings: Dict[str, Any], bank: Dict[str, Any]) -> str:
    if bank["preferred_mode"] == "UPI":
        return "UPI"
    mode = settings["payout_mode"]
    return "IMPS" if mode == "UPI" else mode


def _submit_payout(s, client: RazorpayXClient, vendor: Dict[str, Any], payout_id: int, amount: float,
                   mode: str, day: date) -> Dict[str, Any]:
    """Sends one payout to RazorpayX. Safe to repeat: the idempotency key is the payout id."""
    try:
        fund_id = _fund_account(s, client, vendor)
        entity = client.create_payout(fund_id, int(round(amount * 100)), mode, f"hash-payout-{payout_id}",
                                      f"Hash payout {day:%d %b}", f"hash-payout-{payout_id}")
        final = _apply_razorpay_status(s, payout_id, entity)
        s.commit()
        return {"result": final.lower()}
    except RazorpayXError as exc:
        s.rollback()
        if exc.status is None:
            # Network trouble: we can't tell if RazorpayX created it. Keep it pending and retry with the same key.
            s.execute(text("UPDATE cafe_payout_details SET failure_reason = :r, updated_at = now() WHERE payout_transaction_id = :id"),
                      {"r": f"Retrying: {exc}"[:500], "id": payout_id})
            s.commit()
            return {"result": "pending", "reason": str(exc)}
        _apply_razorpay_status(s, payout_id, {"status": "failed", "failure_reason": str(exc)})
        s.commit()
        return {"result": "failed", "reason": str(exc)}


def sync_pending(session=None, client: Optional[RazorpayXClient] = None) -> int:
    s = _session(session)
    rows = s.execute(text("""
        SELECT p.id, p.vendor_id, p.amount, p.transfer_mode, d.settlement_date, d.razorpay_payout_id
        FROM payout_transactions p JOIN cafe_payout_details d ON d.payout_transaction_id = p.id
        WHERE d.method = 'razorpayx' AND p.status = 'PENDING'
    """)).mappings().all()
    if not rows:
        return 0
    settings = _settings_row(s)
    client = client or _client_from_settings(settings)
    changed = 0
    for row in rows:
        if not row["razorpay_payout_id"]:
            vendor = _load_vendors(s, [row["vendor_id"]]).get(int(row["vendor_id"]))
            if vendor:
                mode = "UPI" if row["transfer_mode"] == "UPI" else _rzp_mode(settings, {"preferred_mode": "BANK"})
                if _submit_payout(s, client, vendor, int(row["id"]), money(row["amount"]), mode, row["settlement_date"])["result"] != "pending":
                    changed += 1
            continue
        try:
            entity = client.fetch_payout(row["razorpay_payout_id"])
        except RazorpayXError:
            continue
        if _apply_razorpay_status(s, int(row["id"]), entity) != "PENDING":
            changed += 1
        s.commit()
    return changed


def run_auto_payout(day: date, actor: str, vendor_ids: Optional[List[int]] = None, trigger: str = "cron",
                    session=None, client: Optional[RazorpayXClient] = None) -> Dict[str, Any]:
    s = _session(session)
    settings = _settings_row(s)
    if trigger == "cron" and not settings["auto_payout_enabled"]:
        raise PayoutError("Auto payout is turned off.", 409)
    client = client or _client_from_settings(settings)
    synced = sync_pending(s, client)

    if vendor_ids is None:
        due = [r for r in eod_overview(day, session=s)["rows"] if r["due_now"] > 0]
        vendor_ids = [r["vendor_id"] for r in due]
    vendors = _load_vendors(s, vendor_ids)
    results = []
    for vid in vendor_ids:
        vendor = vendors.get(int(vid))
        if not vendor:
            results.append({"vendor_id": vid, "result": "skipped", "reason": "Cafe not found"})
            continue
        results.append(_pay_vendor_via_razorpayx(s, client, settings, vendor, day, actor))

    summary = {
        "date": day.isoformat(),
        "trigger": trigger,
        "ran_at": now_ist().replace(tzinfo=IST).isoformat(timespec="seconds"),
        "paid": sum(1 for r in results if r["result"] in ("success", "pending")),
        "failed": sum(1 for r in results if r["result"] == "failed"),
        "skipped": sum(1 for r in results if r["result"] == "skipped"),
        "amount": r2(sum(r.get("amount", 0) for r in results if r["result"] in ("success", "pending"))),
        "synced": synced,
        "results": results,
    }
    if trigger == "cron":
        s.execute(text("""
            UPDATE cafe_payout_settings SET last_auto_run_date = :d, last_auto_run_at = now(), last_auto_run_summary = CAST(:j AS JSONB) WHERE id = 1
        """), {"d": day, "j": json.dumps(summary)})
        s.commit()
    return summary


def cron_tick(session=None, now: Optional[datetime] = None, client: Optional[RazorpayXClient] = None) -> Dict[str, Any]:
    """Call every 10 to 15 minutes. Pays out once per IST day after the EOD time."""
    s = _session(session)
    settings = _settings_row(s)
    if not settings["auto_payout_enabled"]:
        return {"ran": False, "reason": "Auto payout is turned off"}
    if not _keys_present(settings):
        return {"ran": False, "reason": "RazorpayX keys are not configured"}
    now = now or now_ist()
    hh, mm = (int(x) for x in settings["eod_run_time"].split(":"))
    client = client or _client_from_settings(settings)
    if (now.hour, now.minute) < (hh, mm) or settings.get("last_auto_run_date") == now.date():
        return {"ran": False, "reason": "Not time yet" if settings.get("last_auto_run_date") != now.date() else "Already ran today",
                "synced": sync_pending(s, client)}
    return {"ran": True, **run_auto_payout(now.date(), "auto_payout", trigger="cron", session=s, client=client)}


def handle_webhook(raw_body: bytes, signature: str, session=None) -> Dict[str, Any]:
    from services.razorpayx_client import verify_webhook_signature

    s = _session(session)
    settings = _settings_row(s)
    if not settings.get("razorpayx_webhook_secret_enc"):
        raise PayoutError("Webhook secret is not configured", 503)
    try:
        secret_value = payout_secrets.decrypt(settings["razorpayx_webhook_secret_enc"])
    except payout_secrets.SecretsKeyMissing as exc:
        raise PayoutError(str(exc), 503)
    if not verify_webhook_signature(raw_body, signature, secret_value):
        raise PayoutError("Invalid signature", 401)
    event = json.loads(raw_body or b"{}")
    entity = (((event.get("payload") or {}).get("payout") or {}).get("entity")) or {}
    if not str(event.get("event") or "").startswith("payout.") or not entity.get("id"):
        return {"handled": False}
    payout_id = s.execute(text("SELECT payout_transaction_id FROM cafe_payout_details WHERE razorpay_payout_id = :id"),
                          {"id": entity["id"]}).scalar()
    if not payout_id:
        ref = str(entity.get("reference_id") or "")
        if ref.startswith("hash-payout-") and ref[12:].isdigit():
            payout_id = int(ref[12:])
    if not payout_id:
        return {"handled": False}
    final = _apply_razorpay_status(s, int(payout_id), entity)
    s.commit()
    return {"handled": True, "payout_id": int(payout_id), "status": final}
