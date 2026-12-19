"""Rolling slot window for the demo cafes: delete old/far dates, rebuild today..today+2."""
import os
from datetime import date, timedelta

import pytest
from flask import Flask
from sqlalchemy import text

os.environ.setdefault("DEMO_VENDOR_IDS", "41,98")

DB_URL = os.getenv("DEMO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="needs DEMO_TEST_DATABASE_URL (throwaway Postgres)")

TODAY = date(2026, 12, 20)


@pytest.fixture
def app():
    from db.extensions import db
    app = Flask("demo_slots_test")
    app.config["SQLALCHEMY_DATABASE_URI"] = DB_URL
    db.init_app(app)
    with app.app_context():
        for vid in (41, 98, 7):
            db.session.execute(text(f"DROP TABLE IF EXISTS vendor_{vid}_slot"))
            db.session.execute(text(f"""CREATE TABLE vendor_{vid}_slot (vendor_id INT NOT NULL, date DATE NOT NULL,
                slot_id INT NOT NULL, is_available BOOLEAN NOT NULL, available_slot INT NOT NULL,
                PRIMARY KEY (vendor_id, date, slot_id))"""))
        db.session.execute(text("DROP TABLE IF EXISTS cafe_slot_reservations"))
        db.session.execute(text("CREATE TABLE cafe_slot_reservations (vendor_id INT, slot_id INT, date DATE, units INT)"))
        rows = []
        for vid, first, last in ((41, TODAY - timedelta(days=5), TODAY + timedelta(days=40)),
                                 (98, date(2026, 3, 18), date(2026, 5, 17)),
                                 (7, TODAY - timedelta(days=5), TODAY + timedelta(days=5))):
            day = first
            while day <= last:
                for slot in (1, 2):
                    # Leftover demo bookings: capacity partly used.
                    rows.append({"v": vid, "d": day, "s": slot, "a": 1})
                day += timedelta(days=1)
        for row in rows:
            db.session.execute(text(f"INSERT INTO vendor_{row['v']}_slot VALUES (:v, :d, :s, true, :a)"), row)
        db.session.execute(text("INSERT INTO cafe_slot_reservations VALUES (41, 1, :d, 1), (41, 1, :t, 1), (7, 1, :d, 1)"),
                           {"d": TODAY - timedelta(days=1), "t": TODAY})
        db.session.commit()
        yield db


def full_capacity(vid, first, last):
    from db.extensions import db
    day = first
    while day <= last:
        for slot in (1, 2, 3):
            db.session.execute(text(f"INSERT INTO vendor_{vid}_slot VALUES (:v, :d, :s, true, 4)"),
                               {"v": vid, "d": day, "s": slot})
        day += timedelta(days=1)
    return 3 * ((last - first).days + 1)


def counts(db, vid):
    return db.session.execute(text(f"SELECT min(date), max(date), count(*), min(available_slot) FROM vendor_{vid}_slot")).one()


def test_dry_run_reports_and_changes_nothing(app):
    from services.demo_slots import refresh_demo_slots
    before = {vid: counts(app, vid) for vid in (41, 98, 7)}
    report = refresh_demo_slots(apply=False, today=TODAY, generate=full_capacity)
    by_id = {v["vendor_id"]: v for v in report["vendors"]}
    assert by_id[41]["deleted_past"] == 10 and by_id[41]["deleted_beyond_window"] == 2 * 38
    assert by_id[98]["deleted_past"] == 2 * 61 and by_id[98]["deleted_beyond_window"] == 0
    assert by_id[41]["created_rows"] == by_id[98]["created_rows"] == 9
    assert by_id[41]["deleted_past_reservations"] == 1
    assert {vid: counts(app, vid) for vid in (41, 98, 7)} == before


def test_apply_keeps_a_full_capacity_rolling_window_for_demo_cafes_only(app):
    from services.demo_slots import refresh_demo_slots
    before_other = counts(app, 7)
    report = refresh_demo_slots(apply=True, today=TODAY, generate=full_capacity)
    assert all(v["success"] for v in report["vendors"])
    for vid in (41, 98):
        first, last, total, lowest = counts(app, vid)
        assert (first, last, total, lowest) == (TODAY, TODAY + timedelta(days=2), 9, 4)
    assert counts(app, 7) == before_other
    left = app.session.execute(text("SELECT vendor_id, date FROM cafe_slot_reservations ORDER BY vendor_id")).all()
    assert [(r[0], r[1]) for r in left] == [(7, TODAY - timedelta(days=1)), (41, TODAY)]
