"""Rolling slot window for the public demo cafes (DEMO_VENDOR_IDS, default 41 and 98).

Each run, per demo cafe and in IST:
  1. deletes VENDOR_<id>_SLOT rows dated before today or after today + DAYS_AHEAD,
     and past QR slot reservations (cafe_slot_reservations),
  2. clears today .. today + DAYS_AHEAD and rebuilds it at full capacity from the
     cafe's saved schedule, using the same generator as the nightly slot cron
     (VendorService.extend_vendor_slot_window).

Only demo cafes are touched; setup tables (slots, schedules, games) are read, never
changed. Without apply=True everything runs inside a transaction that is rolled
back, so the report shows exactly what a real run would delete and create.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from db.extensions import db
from services.demo_mode import demo_vendor_ids

IST = ZoneInfo("Asia/Kolkata")
DAYS_AHEAD = 2


def slots_enabled() -> bool:
    return (os.getenv("DEMO_CLEANUP_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def _exists(name: str) -> bool:
    return bool(db.session.execute(text("SELECT to_regclass(:t)"), {"t": name}).scalar())


def _count(sql: str, params: dict) -> int:
    return int(db.session.execute(text(sql), params).scalar() or 0)


def refresh_vendor(vendor_id: int, today: date, last: date, generate) -> dict:
    vid = int(vendor_id)
    table = f"vendor_{vid}_slot"
    params = {"v": vid, "today": today, "last": last}
    out = {"vendor_id": vid, "window": [today.isoformat(), last.isoformat()]}
    if not _exists(table):
        from services.services import VendorService
        VendorService.create_vendor_slot_table(vid, commit=False)
        out["created_table"] = True
    out["deleted_past"] = db.session.execute(text(
        f"DELETE FROM {table} WHERE vendor_id=:v AND date < :today"), params).rowcount
    out["deleted_beyond_window"] = db.session.execute(text(
        f"DELETE FROM {table} WHERE vendor_id=:v AND date > :last"), params).rowcount
    out["reset_window_rows"] = db.session.execute(text(
        f"DELETE FROM {table} WHERE vendor_id=:v AND date BETWEEN :today AND :last"), params).rowcount
    out["deleted_past_reservations"] = 0
    if _exists("cafe_slot_reservations"):
        out["deleted_past_reservations"] = db.session.execute(text(
            "DELETE FROM cafe_slot_reservations WHERE vendor_id=:v AND date < :today"), params).rowcount
    generate(vid, today, last)
    out["created_rows"] = _count(
        f"SELECT count(*) FROM {table} WHERE vendor_id=:v AND date BETWEEN :today AND :last", params)
    out["rows_after"] = _count(f"SELECT count(*) FROM {table} WHERE vendor_id=:v", params)
    return out


def refresh_demo_slots(apply: bool = False, today: date | None = None, days_ahead: int = DAYS_AHEAD,
                       generate=None) -> dict:
    if generate is None:
        from services.services import VendorService
        generate = VendorService.extend_vendor_slot_window
    today = today or datetime.now(IST).date()
    last = today + timedelta(days=int(days_ahead))
    report = {"applied": bool(apply), "today": today.isoformat(), "vendors": []}
    for vid in sorted(demo_vendor_ids()):
        try:
            if apply:
                result = refresh_vendor(vid, today, last, generate)
                db.session.commit()
            else:
                nested = db.session.begin_nested()
                try:
                    result = refresh_vendor(vid, today, last, generate)
                finally:
                    nested.rollback()
                db.session.rollback()
            result["success"] = True
        except Exception as exc:  # one cafe failing must not stop the other
            db.session.rollback()
            result = {"vendor_id": int(vid), "success": False, "error": str(exc)[:300]}
        report["vendors"].append(result)
    return report
