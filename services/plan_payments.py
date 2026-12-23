"""Has a cafe really paid for its Hash plan, and is it using Hash?

Used by the two sales boards in super admin: Onboarding leads (first plan paid) and
Win-back (paid again).

Only money Razorpay captured counts: a paid row in ``subscription_checkouts`` or a
``subscriptions`` row whose ``external_ref`` is a Razorpay payment (pay_...) or autopay
(sub_...). Free plans, ₹1 trial offers and plans a team member set from super admin (which
carry a price even when nothing was collected) do not count; the team moves those by hand.
"""
from sqlalchemy import text

USAGE_DAYS = 7


def _has_table(session, name):
    return bool(session.execute(text('SELECT to_regclass(:name) IS NOT NULL'), {'name': name}).scalar())


def paid_columns_ready(session, table):
    """True once sql/20261223_paid_stage.sql has run for this table."""
    return bool(session.execute(text("""
        SELECT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name = :table_name AND column_name = 'paid_source')
    """), {'table_name': table}).scalar())


def payments_sql(session):
    """A subquery of (vendor_id, paid_at, amount), one row per captured plan payment, or None
    when this database has no billing tables."""
    parts = []
    if _has_table(session, 'subscription_checkouts'):
        parts.append("""
            SELECT c.vendor_id, c.paid_at, (c.snapshot->>'amount_paise')::numeric / 100 AS amount
            FROM subscription_checkouts c
            WHERE c.state IN ('paid', 'paid_unapplied') AND c.payment_id IS NOT NULL AND c.paid_at IS NOT NULL
              AND (c.snapshot->>'amount_paise')::numeric > 100""")
    if _has_table(session, 'subscriptions'):
        parts.append("""
            SELECT s.vendor_id, s.created_at AS paid_at, s.unit_amount AS amount
            FROM subscriptions s
            WHERE (s.external_ref LIKE 'pay\\_%' OR s.external_ref LIKE 'sub\\_%') AND s.unit_amount > 1""")
    return '(' + ' UNION ALL '.join(parts) + ')' if parts else None


def signals(session, vendor_ids):
    """{vendor_id: {bookings_7d, last_used_on, team_plan_amount}} for the cards.

    team_plan_amount is the price of a running plan that was set from super admin, so the
    team can see which cafes may have paid offline."""
    ids = sorted({int(v) for v in vendor_ids if v})
    out = {v: {'bookings_7d': 0, 'last_used_on': None, 'team_plan_amount': None} for v in ids}
    if not ids:
        return out
    if _has_table(session, 'transactions'):
        for r in session.execute(text("""
            SELECT t.vendor_id, max(t.booked_date) AS last_used_on,
                   count(DISTINCT t.booking_id) FILTER (WHERE t.booked_date > CURRENT_DATE - CAST(:days AS integer)) AS bookings
            FROM transactions t WHERE t.vendor_id = ANY(CAST(:ids AS integer[])) GROUP BY t.vendor_id
        """), {'ids': ids, 'days': USAGE_DAYS}).mappings():
            out[int(r['vendor_id'])].update(
                bookings_7d=int(r['bookings'] or 0),
                last_used_on=r['last_used_on'].isoformat() if r['last_used_on'] else None)
    if _has_table(session, 'subscriptions'):
        for r in session.execute(text("""
            SELECT DISTINCT ON (s.vendor_id) s.vendor_id, s.unit_amount, s.external_ref
            FROM subscriptions s
            WHERE s.vendor_id = ANY(CAST(:ids AS integer[])) AND s.status::text IN ('active', 'trialing', 'past_due')
              AND s.current_period_end > now()
            ORDER BY s.vendor_id, s.created_at DESC NULLS LAST, s.id DESC
        """), {'ids': ids}).mappings():
            online = str(r['external_ref'] or '').startswith(('pay_', 'sub_'))
            if not online and float(r['unit_amount'] or 0) > 1:
                out[int(r['vendor_id'])]['team_plan_amount'] = float(r['unit_amount'])
    return out
