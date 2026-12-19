"""Public demo cafes (41, 98) never count in admin analytics, payouts, invoices or win-back."""
import os
import re
from datetime import date
from pathlib import Path

os.environ.setdefault("DEMO_VENDOR_IDS", "41,98")

ROOT = Path(__file__).resolve().parents[1] / "services"
EXCLUDED = "NOT IN (41, 98)"


class Capture:
    """Session stand-in that records SQL and returns no rows."""

    def __init__(self):
        self.sql = []

    def execute(self, statement, params=None):
        self.sql.append(str(statement))
        return self

    def mappings(self):
        return self

    def all(self):
        return []

    def first(self):
        return None


def test_every_transactions_query_in_admin_analytics_drops_demo_cafes():
    source = (ROOT / "admin_analytics.py").read_text()
    blocks = re.findall(r'f?"""(.*?)"""', source, re.S)
    tx = [b for b in blocks if "FROM transactions t" in b or "JOIN transactions t" in b]
    assert tx, "expected transaction queries"
    for block in tx:
        assert "{DEMO_T}" in block, block[:200]
    for block in blocks:
        if "FROM bookings b" in block and "transactions t" not in block:
            assert "{DEMO_B}" in block, block[:200]
    from services import admin_analytics
    assert EXCLUDED in admin_analytics.DEMO_T
    assert "IN (41, 98)" in admin_analytics.DEMO_B
    assert EXCLUDED in admin_analytics._KPI_SQL


def test_payout_loaders_drop_demo_cafes(monkeypatch):
    from services import cafe_payouts
    session = Capture()
    monkeypatch.setattr(cafe_payouts, "_transaction_columns", lambda s: set())
    cafe_payouts._load_transactions(session, date(2026, 12, 19))
    cafe_payouts._load_payouts(session)
    assert EXCLUDED in session.sql[0] and "t.vendor_id" in session.sql[0]
    assert EXCLUDED in session.sql[1] and "p.vendor_id" in session.sql[1]


def test_invoice_list_and_winback_base_drop_demo_cafes():
    from services import cafe_invoices, cafe_winback
    assert 'not_demo_sql("vendor_id")' in (ROOT / "cafe_invoices.py").read_text()
    assert '{not_demo_sql("v.id")} AND (w.vendor_id IS NOT NULL' in (ROOT / "cafe_winback.py").read_text()
    assert cafe_invoices and cafe_winback
