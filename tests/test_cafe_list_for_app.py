"""The cafe list the Hash app and website open with (getAllGamingCafe).
Run the database part with CAFE_LIST_TEST_DATABASE_URL pointing to a disposable PostgreSQL DB."""
import os
import uuid
from datetime import datetime, time

import pytest

from services.opening_hours import day_key, open_state

HOURS = {"mon": ("10:00:00", "02:00:00"), "tue": ("10:00:00", "22:00:00")}


@pytest.mark.parametrize("day, clock, open_days, expected", [
    (22, (12, 0), {"mon", "tue"}, (True, False)),
    (22, (22, 0), {"mon", "tue"}, (False, False)),      # closes at 22:00
    (22, (1, 59), {"mon", "tue"}, (True, False)),       # Monday night runs to 02:00
    (22, (2, 0), {"mon", "tue"}, (False, False)),
    (22, (12, 0), {"mon"}, (False, True)),              # closed on Tuesdays
    (22, (1, 0), {"mon"}, (True, True)),                # but Monday night is still on
    (22, (1, 0), {"tue"}, (False, False)),              # it never opened on Monday
    (22, (12, 0), set(), (True, False)),                # no days set: open every day
])
def test_open_now(day, clock, open_days, expected):
    state = open_state(datetime(2026, 12, day, *clock), HOURS.get, open_days)
    assert (state["open_now"], state["closed_today"]) == expected


def test_open_now_round_the_clock_and_without_hours():
    now = datetime(2026, 12, 22, 23, 59)
    assert open_state(now, lambda day: ("00:00:00", "24:00:00"), None)["open_now"] is True
    assert open_state(now, lambda day: (None, None), None)["open_now"] is None
    assert day_key("Tuesday") == day_key("tues") == day_key("TUE") == "tue"


@pytest.fixture
def db(monkeypatch):
    uri = os.getenv("CAFE_LIST_TEST_DATABASE_URL")
    if not uri:
        pytest.skip("PostgreSQL test URL not configured")
    from flask import Flask
    from sqlalchemy import text
    import app as _models  # noqa: F401  (loads every model)
    from db.extensions import db as database
    schema = "cafe_list_" + uuid.uuid4().hex
    flask_app = Flask(__name__)
    flask_app.config.update(SQLALCHEMY_DATABASE_URI=uri,
                            SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"options": f"-csearch_path={schema}"}})
    database.init_app(flask_app)
    with flask_app.app_context():
        database.session.execute(text(f"CREATE SCHEMA {schema}"))
        database.session.commit()
        database.create_all()
        yield database
        database.session.rollback()
        database.session.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        database.session.commit()
        database.session.remove()
        database.engine.dispose()


def test_the_list_has_what_the_apps_home_page_reads(db):
    from sqlalchemy import text
    from services.services import VendorService
    run = lambda sql, **p: db.session.execute(text(sql), p)
    run("SET session_replication_role = replica")       # only the tables the list reads
    for table in ("vendors", "physical_address", "timing", "vendor_games", "games", "opening_days", "vendor_statuses"):
        for (column,) in run("""SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema()
                AND table_name=:t AND is_nullable='NO' AND column_name<>'id'""", t=table).all():
            run(f'ALTER TABLE {table} ALTER COLUMN "{column}" DROP NOT NULL')
    run("INSERT INTO timing(id, opening_time, closing_time) VALUES(1, :a, :b)", a=time(10), b=time(22))
    run("INSERT INTO vendors(id, cafe_name, timing_id) VALUES(1,'Arena One',1),(2,'Arena Two',1)")
    run("""INSERT INTO physical_address(parent_id, parent_type, "addressLine1", "addressLine2", state, pincode, latitude, longitude, is_active)
        VALUES(1,'vendor','12 Link Road',' Andheri West','Maharashtra','400053','19.13','72.83',true)""")
    run("INSERT INTO games(id, name) VALUES(1,'Valorant'),(2,'FC 26'),(3,'Tekken 8')")
    run("INSERT INTO vendor_games(vendor_id, game_id, console_id, is_available) VALUES(1,1,1,true),(1,1,2,true),(1,2,3,true),(1,3,3,false)")
    run("INSERT INTO opening_days(vendor_id, day, is_open) VALUES(2,'none',true)")
    db.session.commit()

    one, two = VendorService.get_all_gaming_cafe(include_inactive=True)["vendors"]
    assert one["location"] == {"address": "12 Link Road, Andheri West, Maharashtra, 400053", "latitude": "19.13", "longitude": "72.83"}
    assert one["address"]["addressLine1"] == "12 Link Road"
    assert one["games"] == ["FC 26", "Valorant"]
    assert (one["opening_time"], one["closing_time"], one["closed_today"]) == ("10:00:00", "22:00:00", False)
    assert isinstance(one["open_now"], bool)
    # Before the cafe_public_profiles migration the new fields are there but empty.
    assert (one["about"], one["social_links"]) == ("", {})
    # The shipped app hides cafes when these exist, so they stay out of the list.
    assert "is_open" not in one and "shop_open" not in one
    assert two["location"] is None and two["games"] == [] and two["closed_today"] is True and two["open_now"] is False

    run("""CREATE TABLE cafe_public_profiles(vendor_id integer PRIMARY KEY, about varchar(400) NOT NULL DEFAULT '',
        social_links jsonb NOT NULL DEFAULT '{}')""")
    run("""INSERT INTO cafe_public_profiles VALUES(1, 'RTX PCs', '{"instagram":"https://www.instagram.com/one","x":"javascript:1","other":"https://a.b"}')""")
    run("CREATE TABLE IF NOT EXISTS website(id serial PRIMARY KEY, vendor_id integer, url text)")
    run("INSERT INTO website(vendor_id, url) VALUES(1,'arenaone.in'),(2,'https://www.hashforgamers.com')")
    db.session.commit()
    one, two = VendorService.get_all_gaming_cafe(include_inactive=True)["vendors"]
    assert one["about"] == "RTX PCs"
    assert one["social_links"] == {"instagram": "https://www.instagram.com/one", "website": "https://arenaone.in"}
    assert (two["about"], two["social_links"]) == ("", {})
