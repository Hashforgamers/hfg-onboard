"""Shared SQL for what the console calls "live" and for counting cafe documents.

A cafe is live in the Hash app only when getAllGamingCafe would list it: its latest
status is active, it has opening hours (timing row), and its latest subscription is
effective (active, trialing or past_due, inside its period). Cafes that are active
but miss a plan are hidden from the app; the console shows them separately.

Owners can upload the same document type more than once. Only the newest upload of
each type counts, so a cafe always shows "x / 4" documents.
"""
from sqlalchemy import text

EFFECTIVE_PLAN_STATUSES = ("active", "trialing", "past_due")

LATEST_DOCUMENTS_SQL = """
    SELECT DISTINCT ON (vendor_id, lower(document_type)) id, vendor_id, document_type, status, uploaded_at
    FROM documents
    ORDER BY vendor_id, lower(document_type), uploaded_at DESC NULLS LAST, id DESC
"""


def has_subscriptions(session) -> bool:
    return bool(session.execute(text("SELECT to_regclass('subscriptions') IS NOT NULL")).scalar())


def effective_plan_sql(vendor_col: str, with_subscriptions: bool = True) -> str:
    if not with_subscriptions:
        return "TRUE"  # the app lists every active cafe when there is no subscriptions table
    return f"""EXISTS (
        SELECT 1 FROM (
            SELECT s.status::text AS status, s.current_period_start, s.current_period_end
            FROM subscriptions s WHERE s.vendor_id = {vendor_col}
            ORDER BY s.created_at DESC NULLS LAST, s.id DESC LIMIT 1
        ) latest_plan
        WHERE lower(COALESCE(latest_plan.status, '')) IN ('active', 'trialing', 'past_due')
          AND (latest_plan.current_period_start IS NULL OR latest_plan.current_period_start <= now())
          AND (latest_plan.current_period_end IS NULL OR latest_plan.current_period_end > now())
    )"""


def live_sql(vendor_alias: str, status_expr: str, with_subscriptions: bool = True) -> str:
    return (f"(lower(COALESCE({status_expr}, '')) = 'active' AND {vendor_alias}.timing_id IS NOT NULL "
            f"AND {effective_plan_sql(vendor_alias + '.id', with_subscriptions)})")
