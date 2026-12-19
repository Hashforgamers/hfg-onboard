"""Super-admin analytics: the reports that used to live in Retool ("Hash for Gamers" app).

Every report is a read-only SQL query over the shared booking tables (transactions, bookings,
users, vendors, available_games, booking_extra_services, hash_wallet_transactions, fcm_tokens,
monthly_credit_accounts). Channel is the gamer's ``users.platform`` ('app' = Hash app,
'dashboard' = booked at the cafe), exactly as the Retool queries defined it.

Reports are small aggregates, except the row-level ones (vendor_daily, vendor_adoption,
settlement, extras, transactions), which page 25 rows at a time.
"""
from datetime import date, timedelta

from sqlalchemy import text

from db.extensions import db
from services.demo_mode import demo_vendor_ids, not_demo_sql

PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
MAX_RANGE_DAYS = 731
DEFAULT_RANGE_DAYS = 30
STATEMENT_TIMEOUT_MS = 20000
CHANNELS = {'app', 'dashboard', 'unknown'}
BASES = {'transactions', 'bookings', 'wallet'}

CONFIRMED = ('confirmed',)
PAY_AT_CAFE_PIPELINE = ('pending_acceptance', 'pending_verified')
FAILED = ('cancelled', 'rejected', 'verification_failed')
FIRST_BOOKING_TYPES = ('booking', 'direct', 'pay_at_cafe', 'extra', 'extra_controller')

# Gamer channel of a transaction row aliased t with users u joined.
# Public demo cafes (DEMO_VENDOR_IDS) never count in platform analytics.
DEMO_T = not_demo_sql("t.vendor_id")
_DEMO_IDS = ", ".join(str(i) for i in sorted(demo_vendor_ids()))
DEMO_B = (f"NOT EXISTS (SELECT 1 FROM available_games demo_ag WHERE demo_ag.id = b.game_id "
          f"AND demo_ag.vendor_id IN ({_DEMO_IDS}))") if _DEMO_IDS else "TRUE"
CHANNEL_SQL = "COALESCE(u.platform, 'unknown')"
CHANNEL_FILTER = f"(CAST(:channel AS text) IS NULL OR {CHANNEL_SQL} = CAST(:channel AS text))"


class ReportError(ValueError):
    pass


def _parse_date(raw, field):
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except (TypeError, ValueError):
        raise ReportError(f'{field} must be YYYY-MM-DD')


def parse_params(args, today=None):
    """Validate the shared query-string filters. Raises ReportError."""
    today = today or date.today()
    end = _parse_date(args['end'], 'end') if args.get('end') else today
    start = _parse_date(args['start'], 'start') if args.get('start') else end - timedelta(days=DEFAULT_RANGE_DAYS - 1)
    if start > end:
        raise ReportError('start must be on or before end')
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise ReportError(f'Date range is limited to {MAX_RANGE_DAYS} days')

    channel = (args.get('channel') or '').strip().lower() or None
    if channel and channel not in CHANNELS:
        raise ReportError('channel must be app, dashboard or unknown')
    basis = (args.get('basis') or 'transactions').strip().lower()
    if basis not in BASES:
        raise ReportError('basis must be transactions, bookings or wallet')
    try:
        page = max(1, int(args.get('page', 1)))
        per_page = min(MAX_PAGE_SIZE, max(1, int(args.get('per_page', PAGE_SIZE))))
    except (TypeError, ValueError):
        raise ReportError('page and per_page must be numbers')
    return {'start': start, 'end': end, 'channel': channel, 'basis': basis, 'page': page, 'per_page': per_page}


def _num(value):
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    as_float = float(value)
    return int(as_float) if as_float.is_integer() else round(as_float, 2)


def _clean(row):
    out = {}
    for key, value in dict(row).items():
        if isinstance(value, date):
            out[key] = value.isoformat()
        elif hasattr(value, 'isoformat'):
            out[key] = value.isoformat()
        elif value is None or isinstance(value, (str, bool)):
            out[key] = value
        else:
            out[key] = _num(value)
    return out


def _rows(session, sql, params):
    return [_clean(row) for row in session.execute(text(sql), params).mappings().all()]


def _base(p):
    return {'start': p['start'], 'end': p['end'], 'channel': p['channel']}


def _paged(session, sql, count_sql, p, extra=None):
    params = {**_base(p), **(extra or {}), 'limit': p['per_page'] + 1, 'offset': (p['page'] - 1) * p['per_page']}
    rows = _rows(session, f'{sql} LIMIT :limit OFFSET :offset', params)
    total = None
    if count_sql:
        total = int(session.execute(text(count_sql), params).scalar_one() or 0)
    has_more = len(rows) > p['per_page']
    return {'rows': rows[:p['per_page']], 'page': p['page'], 'per_page': p['per_page'], 'has_more': has_more, 'total': total}


def _months(start, end):
    current = date(start.year, start.month, 1)
    out = []
    while current <= end:
        out.append(current.isoformat())
        current = date(current.year + (current.month == 12), current.month % 12 + 1, 1)
    return out


# --- Overview (KPI tiles with previous-period comparison) ------------------------------------

_KPI_SQL = f"""
SELECT
  COALESCE(SUM(COALESCE(t.amount, 0)), 0) AS revenue,
  COALESCE(SUM(COALESCE(t.original_amount, 0)), 0) AS revenue_gross,
  COALESCE(SUM(COALESCE(t.discounted_amount, 0)), 0) AS discounts,
  COUNT(DISTINCT t.booking_id) AS bookings,
  COUNT(*) AS transactions,
  COUNT(DISTINCT t.user_id) AS active_gamers,
  COUNT(DISTINCT t.vendor_id) AS active_cafes
FROM transactions t
LEFT JOIN users u ON u.id = t.user_id
WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
"""

_NEW_USERS_SQL = f"""
SELECT COUNT(*) FROM users u
WHERE u.created_at >= :start AND u.created_at < CAST(:end AS date) + 1 AND {CHANNEL_FILTER}
"""


def _kpis(session, start, end, channel):
    params = {'start': start, 'end': end, 'channel': channel}
    row = _clean(session.execute(text(_KPI_SQL), params).mappings().one())
    row['new_users'] = int(session.execute(text(_NEW_USERS_SQL), params).scalar_one() or 0)
    row['avg_booking_value'] = round(row['revenue'] / row['bookings'], 2) if row['bookings'] else 0
    row['platform_fee_estimate'] = round(row['revenue'] * 0.02, 2)
    return row


def report_overview(session, p):
    days = (p['end'] - p['start']).days + 1
    prev_end = p['start'] - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)
    return {
        'current': _kpis(session, p['start'], p['end'], p['channel']),
        'previous': _kpis(session, prev_start, prev_end, p['channel']),
        'previous_range': {'start': prev_start.isoformat(), 'end': prev_end.isoformat()},
    }


# --- Investor dashboard ----------------------------------------------------------------------

_MAU_SQL = {
    'transactions': f"""
        SELECT date_trunc('month', t.booked_date)::date AS month_start, COUNT(DISTINCT t.user_id) AS mau
        FROM transactions t LEFT JOIN users u ON u.id = t.user_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY 1""",
    'bookings': f"""
        SELECT date_trunc('month', b.created_at)::date AS month_start, COUNT(DISTINCT b.user_id) AS mau
        FROM bookings b LEFT JOIN users u ON u.id = b.user_id
        WHERE {DEMO_B} AND b.created_at >= :start AND b.created_at < CAST(:end AS date) + 1 AND {CHANNEL_FILTER}
        GROUP BY 1""",
    'wallet': f"""
        SELECT date_trunc('month', hwt."timestamp")::date AS month_start, COUNT(DISTINCT hwt.user_id) AS mau
        FROM hash_wallet_transactions hwt LEFT JOIN users u ON u.id = hwt.user_id
        WHERE hwt."timestamp" >= :start AND hwt."timestamp" < CAST(:end AS date) + 1 AND {CHANNEL_FILTER}
        GROUP BY 1""",
}

_MONTHLY_NEW_USERS_SQL = f"""
SELECT date_trunc('month', u.created_at)::date AS month_start, COUNT(*) AS new_users
FROM users u
WHERE u.created_at >= :start AND u.created_at < CAST(:end AS date) + 1 AND {CHANNEL_FILTER}
GROUP BY 1
"""

_MONTHLY_REVENUE_SQL = f"""
SELECT date_trunc('month', t.booked_date)::date AS month_start,
  SUM(COALESCE(t.amount, 0)) AS revenue,
  COUNT(DISTINCT t.booking_id) AS bookings
FROM transactions t LEFT JOIN users u ON u.id = t.user_id
WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
GROUP BY 1
"""


def report_monthly(session, p):
    """MAU (by basis), new users, revenue and bookings per month, zero-filled (Retool monthSeries)."""
    params = _base(p)
    mau = {r['month_start']: r['mau'] for r in _rows(session, _MAU_SQL[p['basis']], params)}
    new_users = {r['month_start']: r['new_users'] for r in _rows(session, _MONTHLY_NEW_USERS_SQL, params)}
    revenue = {r['month_start']: r for r in _rows(session, _MONTHLY_REVENUE_SQL, params)}
    rows = []
    for month in _months(p['start'], p['end']):
        rev = revenue.get(month, {})
        rows.append({
            'month_start': month,
            'mau': mau.get(month, 0),
            'new_users': new_users.get(month, 0),
            'revenue': rev.get('revenue', 0),
            'bookings': rev.get('bookings', 0),
        })
    return {'basis': p['basis'], 'rows': rows}


def report_top_cafes(session, p):
    return {'rows': _rows(session, f"""
        SELECT v.id AS vendor_id, v.cafe_name,
          COUNT(DISTINCT t.booking_id) AS bookings,
          SUM(COALESCE(t.amount, 0)) AS revenue
        FROM transactions t
        LEFT JOIN users u ON u.id = t.user_id
        JOIN vendors v ON v.id = t.vendor_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY v.id, v.cafe_name
        ORDER BY revenue DESC NULLS LAST
        LIMIT 10""", _base(p))}


def report_top_cities(session, p):
    # Same proxy Retool used: the gamer's active monthly credit account city.
    return {'rows': _rows(session, f"""
        SELECT COALESCE(NULLIF(mca.city, ''), 'Unknown') AS city,
          COUNT(DISTINCT t.booking_id) AS bookings,
          SUM(COALESCE(t.amount, 0)) AS revenue
        FROM transactions t
        LEFT JOIN users u ON u.id = t.user_id
        LEFT JOIN monthly_credit_accounts mca ON mca.user_id = t.user_id AND mca.is_active = true
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY 1
        ORDER BY revenue DESC NULLS LAST
        LIMIT 10""", _base(p))}


_COHORT_CTES = f"""
WITH signups AS (
  SELECT u.id AS user_id, date_trunc('month', u.created_at)::date AS signup_month
  FROM users u
  WHERE u.created_at >= :start AND u.created_at < CAST(:end AS date) + 1 AND {CHANNEL_FILTER}
), activity AS (
  SELECT DISTINCT t.user_id, date_trunc('month', t.booked_date)::date AS activity_month
  FROM transactions t
  JOIN signups s ON s.user_id = t.user_id
  WHERE {DEMO_T} AND t.booked_date >= :start
)
"""


def report_retention(session, p):
    """Cohort size and share active in month +1, +2, +3 (transactions activity)."""
    month_terms = []
    for n in (1, 2, 3):
        cond = f"a.activity_month = (s.signup_month + INTERVAL '{n} month')::date"
        month_terms.append(f"COUNT(DISTINCT s.user_id) FILTER (WHERE {cond}) AS active_m{n}")
        month_terms.append(
            f"ROUND(100.0 * COUNT(DISTINCT s.user_id) FILTER (WHERE {cond}) / NULLIF(COUNT(DISTINCT s.user_id), 0), 2) AS retention_m{n}_pct"
        )
    sql = _COHORT_CTES + f"""
SELECT s.signup_month, COUNT(DISTINCT s.user_id) AS cohort_size, {', '.join(month_terms)}
FROM signups s LEFT JOIN activity a ON a.user_id = s.user_id
GROUP BY s.signup_month
ORDER BY s.signup_month"""
    rows = _rows(session, sql, _base(p))
    end_month = date(p['end'].year, p['end'].month, 1)
    for row in rows:
        signup = date.fromisoformat(row['signup_month'])
        for n in (1, 2, 3):
            month = date(signup.year + (signup.month - 1 + n) // 12, (signup.month - 1 + n) % 12 + 1, 1)
            if month > end_month:  # that month has not happened yet within the range
                row[f'active_m{n}'] = None
                row[f'retention_m{n}_pct'] = None
    return {'rows': rows}


def report_cohorts(session, p):
    """Long-form cohort matrix: signup month x active month (rendered as a heatmap)."""
    sql = _COHORT_CTES + """
, cohort_sizes AS (SELECT signup_month, COUNT(*) AS cohort_size FROM signups GROUP BY 1)
SELECT s.signup_month, a.activity_month,
  ((EXTRACT(YEAR FROM a.activity_month) - EXTRACT(YEAR FROM s.signup_month)) * 12
    + EXTRACT(MONTH FROM a.activity_month) - EXTRACT(MONTH FROM s.signup_month))::int AS month_offset,
  COUNT(DISTINCT s.user_id) AS active_users,
  cs.cohort_size,
  ROUND(100.0 * COUNT(DISTINCT s.user_id) / NULLIF(cs.cohort_size, 0), 2) AS retention_pct
FROM signups s
JOIN activity a ON a.user_id = s.user_id AND a.activity_month >= s.signup_month
JOIN cohort_sizes cs ON cs.signup_month = s.signup_month
GROUP BY s.signup_month, a.activity_month, cs.cohort_size
ORDER BY s.signup_month, a.activity_month"""
    return {'rows': _rows(session, sql, _base(p))}


# --- Operations ------------------------------------------------------------------------------

def _in(values):
    return '(' + ', '.join(f"'{v}'" for v in values) + ')'


def report_daily_channel(session, p):
    return {'rows': _rows(session, f"""
        SELECT t.booked_date AS booked_date, {CHANNEL_SQL} AS channel,
          COUNT(DISTINCT t.booking_id) AS total_bookings,
          COUNT(DISTINCT t.booking_id) FILTER (WHERE b.status IN {_in(CONFIRMED)}) AS confirmed_bookings,
          COUNT(DISTINCT t.booking_id) FILTER (WHERE b.status IN {_in(PAY_AT_CAFE_PIPELINE)}) AS pay_at_cafe_pipeline,
          COUNT(DISTINCT t.booking_id) FILTER (WHERE b.status IN {_in(FAILED)}) AS failed_or_rejected,
          SUM(COALESCE(t.amount, 0)) AS total_amount,
          SUM(COALESCE(t.original_amount, 0)) AS total_original_amount,
          SUM(COALESCE(t.discounted_amount, 0)) AS total_discount_amount,
          ROUND(SUM(COALESCE(t.amount, 0))::numeric * 0.02, 2) AS platform_fee_estimate
        FROM transactions t
        LEFT JOIN bookings b ON b.id = t.booking_id
        LEFT JOIN users u ON u.id = t.user_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY t.booked_date, {CHANNEL_SQL}
        ORDER BY t.booked_date DESC, channel""", _base(p))}


def report_revenue_split(session, p):
    return {'rows': _rows(session, f"""
        SELECT {CHANNEL_SQL} AS channel,
          SUM(COALESCE(t.amount, 0)) AS revenue_net,
          SUM(COALESCE(t.original_amount, 0)) AS revenue_gross,
          SUM(COALESCE(t.discounted_amount, 0)) AS total_discount,
          COUNT(DISTINCT t.booking_id) AS bookings,
          COUNT(*) AS txns
        FROM transactions t LEFT JOIN users u ON u.id = t.user_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY 1 ORDER BY revenue_net DESC""", _base(p))}


def report_status_by_channel(session, p):
    return {'rows': _rows(session, f"""
        SELECT {CHANNEL_SQL} AS channel, COALESCE(b.status, 'unknown') AS status,
          COUNT(*) AS rows, COUNT(DISTINCT b.id) AS bookings
        FROM bookings b
        LEFT JOIN users u ON u.id = b.user_id
        WHERE EXISTS (
          SELECT 1 FROM transactions t
          WHERE t.booking_id = b.id AND {DEMO_T} AND t.booked_date BETWEEN :start AND :end
        ) AND {CHANNEL_FILTER}
        GROUP BY 1, 2 ORDER BY channel, bookings DESC""", _base(p))}


def report_payment_mix(session, p):
    return {'rows': _rows(session, f"""
        SELECT {CHANNEL_SQL} AS channel,
          COALESCE(LOWER(t.mode_of_payment), 'unknown') AS payment_mode,
          COALESCE(t.booking_type, 'unknown') AS booking_type,
          COUNT(*) AS txns,
          COUNT(DISTINCT t.booking_id) AS bookings,
          SUM(COALESCE(t.amount, 0)) AS amount
        FROM transactions t LEFT JOIN users u ON u.id = t.user_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY 1, 2, 3 ORDER BY amount DESC NULLS LAST""", _base(p))}


def report_pay_at_cafe(session, p):
    statuses = PAY_AT_CAFE_PIPELINE + ('cancelled', 'rejected')
    return {'rows': _rows(session, f"""
        SELECT {CHANNEL_SQL} AS channel, b.status,
          COUNT(DISTINCT b.id) AS rows,
          SUM(COALESCE(t.amount, 0)) AS amount
        FROM bookings b
        JOIN transactions t ON t.booking_id = b.id
        LEFT JOIN users u ON u.id = b.user_id
        WHERE b.status IN {_in(statuses)}
          AND {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY 1, 2 ORDER BY channel, rows DESC""", _base(p))}


def report_signup_conversion(session, p):
    return {'rows': _rows(session, f"""
        WITH new_users AS (
          SELECT u.id AS user_id, {CHANNEL_SQL} AS channel, u.created_at::date AS signup_date
          FROM users u
          WHERE u.created_at >= :start AND u.created_at < CAST(:end AS date) + 1 AND {CHANNEL_FILTER}
        ), first_booking AS (
          SELECT t.user_id, MIN(t.booked_date) AS first_booked_date
          FROM transactions t
          JOIN new_users nu ON nu.user_id = t.user_id
          WHERE {DEMO_T} AND t.booking_type IN {_in(FIRST_BOOKING_TYPES)}
          GROUP BY t.user_id
        )
        SELECT nu.signup_date, nu.channel,
          COUNT(*) AS new_users,
          COUNT(fb.first_booked_date) AS users_with_booking,
          ROUND(100.0 * COUNT(fb.first_booked_date) / NULLIF(COUNT(*), 0), 2) AS conversion_rate_pct,
          ROUND(AVG(fb.first_booked_date - nu.signup_date) FILTER (WHERE fb.first_booked_date IS NOT NULL), 1)
            AS avg_days_to_first_booking
        FROM new_users nu LEFT JOIN first_booking fb ON fb.user_id = nu.user_id
        GROUP BY nu.signup_date, nu.channel
        ORDER BY nu.signup_date DESC, nu.channel""", _base(p))}


def report_signups_daily(session, p):
    """Datewise signups split by the platform of each user's latest FCM token (Retool page)."""
    return {'rows': _rows(session, """
        WITH new_users AS (
          SELECT u.id, u.created_at::date AS created_date
          FROM users u
          WHERE u.created_at >= :start AND u.created_at < CAST(:end AS date) + 1
        ), latest AS (
          SELECT DISTINCT ON (f.user_id) f.user_id, f.platform
          FROM fcm_tokens f
          JOIN new_users nu ON nu.id = f.user_id
          WHERE f.platform IN ('ios', 'android')
          ORDER BY f.user_id, f.created_at DESC NULLS LAST
        )
        SELECT nu.created_date,
          COUNT(*) FILTER (WHERE l.platform = 'ios') AS ios,
          COUNT(*) FILTER (WHERE l.platform = 'android') AS android,
          COUNT(*) FILTER (WHERE l.platform IS NULL) AS no_device,
          COUNT(*) AS total
        FROM new_users nu
        LEFT JOIN latest l ON l.user_id = nu.id
        GROUP BY 1 ORDER BY 1 DESC""", _base(p))}


# Row-level reports, 25 per page.

def report_vendor_daily(session, p):
    sql = f"""
        SELECT t.booked_date, v.id AS vendor_id, v.cafe_name, {CHANNEL_SQL} AS channel,
          COUNT(DISTINCT t.booking_id) AS bookings,
          SUM(COALESCE(t.amount, 0)) AS revenue
        FROM transactions t
        JOIN vendors v ON v.id = t.vendor_id
        LEFT JOIN users u ON u.id = t.user_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY t.booked_date, v.id, v.cafe_name, {CHANNEL_SQL}
        ORDER BY t.booked_date DESC, revenue DESC NULLS LAST, v.id"""
    return _paged(session, sql, None, p)


def report_vendor_adoption(session, p):
    """First date each cafe saw a dashboard booking vs an app booking (all time)."""
    sql = f"""
        WITH firsts AS (
          SELECT v.id AS vendor_id, v.cafe_name,
            MIN(t.booked_date) FILTER (WHERE u.platform = 'dashboard') AS first_dashboard_date,
            MIN(t.booked_date) FILTER (WHERE u.platform = 'app') AS first_app_date
          FROM transactions t
          JOIN vendors v ON v.id = t.vendor_id
          LEFT JOIN users u ON u.id = t.user_id
          WHERE {DEMO_T}
          GROUP BY v.id, v.cafe_name
        )
        SELECT vendor_id, cafe_name, first_dashboard_date, first_app_date,
          CASE
            WHEN first_dashboard_date IS NOT NULL AND (first_app_date IS NULL OR first_dashboard_date < first_app_date) THEN 'dashboard_first'
            WHEN first_app_date IS NOT NULL AND (first_dashboard_date IS NULL OR first_app_date < first_dashboard_date) THEN 'app_first'
            WHEN first_app_date IS NOT NULL THEN 'same_day'
            ELSE 'none'
          END AS adoption_channel
        FROM firsts
        ORDER BY LEAST(first_dashboard_date, first_app_date) DESC NULLS LAST, vendor_id"""
    return _paged(session, sql, None, p)


def report_settlement(session, p):
    sql = f"""
        SELECT v.id AS vendor_id, v.cafe_name, {CHANNEL_SQL} AS channel,
          COALESCE(t.settlement_status, 'unknown') AS settlement_status,
          COUNT(*) AS txns,
          SUM(COALESCE(t.amount, 0)) AS revenue
        FROM transactions t
        JOIN vendors v ON v.id = t.vendor_id
        LEFT JOIN users u ON u.id = t.user_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        GROUP BY v.id, v.cafe_name, {CHANNEL_SQL}, t.settlement_status
        ORDER BY revenue DESC NULLS LAST, v.cafe_name, channel, settlement_status"""
    return _paged(session, sql, None, p)


def report_extras(session, p):
    sql = f"""
        WITH base AS (
          SELECT DISTINCT b.id AS booking_id, {CHANNEL_SQL} AS channel, v.id AS vendor_id, v.cafe_name
          FROM transactions t
          JOIN bookings b ON b.id = t.booking_id
          JOIN vendors v ON v.id = t.vendor_id
          LEFT JOIN users u ON u.id = b.user_id
          WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        ), extras AS (
          SELECT bes.booking_id, SUM(COALESCE(bes.total_price, 0)) AS extras_revenue, SUM(COALESCE(bes.quantity, 0)) AS extras_qty
          FROM booking_extra_services bes
          JOIN base ON base.booking_id = bes.booking_id
          GROUP BY bes.booking_id
        )
        SELECT base.vendor_id, base.cafe_name, base.channel,
          COUNT(*) AS bookings,
          COUNT(e.booking_id) AS bookings_with_extras,
          ROUND(100.0 * COUNT(e.booking_id) / NULLIF(COUNT(*), 0), 2) AS attach_rate_pct,
          COALESCE(SUM(e.extras_revenue), 0) AS extras_revenue,
          COALESCE(SUM(e.extras_qty), 0) AS extras_qty
        FROM base LEFT JOIN extras e ON e.booking_id = base.booking_id
        GROUP BY base.vendor_id, base.cafe_name, base.channel
        ORDER BY extras_revenue DESC, bookings DESC, base.vendor_id"""
    return _paged(session, sql, None, p)


def report_transactions(session, p):
    """Recent transactions ledger (Retool 'recent bookings' + 'channel rules sanity')."""
    sql = f"""
        SELECT t.id AS transaction_id, t.booking_id, b.status, t.booked_date, t.booking_time,
          t.amount, LOWER(t.mode_of_payment) AS mode_of_payment, t.booking_type,
          CASE
            WHEN LOWER(t.mode_of_payment) IN ('gateway', 'payment_gateway', 'wallet') THEN 'hash_app'
            WHEN LOWER(t.mode_of_payment) IN ('cash', 'online', 'pay_at_cafe') THEN 'cafe'
            ELSE 'unknown'
          END AS payment_origin,
          t.user_id, t.user_name, {CHANNEL_SQL} AS channel,
          t.vendor_id, v.cafe_name, t.settlement_status
        FROM transactions t
        LEFT JOIN bookings b ON b.id = t.booking_id
        LEFT JOIN users u ON u.id = t.user_id
        LEFT JOIN vendors v ON v.id = t.vendor_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}
        ORDER BY t.booked_date DESC, t.booking_time DESC NULLS LAST, t.id DESC"""
    count_sql = f"""
        SELECT COUNT(*) FROM transactions t LEFT JOIN users u ON u.id = t.user_id
        WHERE {DEMO_T} AND t.booked_date BETWEEN :start AND :end AND {CHANNEL_FILTER}"""
    return _paged(session, sql, count_sql if p['page'] == 1 else None, p)


REPORTS = {
    'overview': report_overview,
    'monthly': report_monthly,
    'top-cafes': report_top_cafes,
    'top-cities': report_top_cities,
    'retention': report_retention,
    'cohorts': report_cohorts,
    'daily-channel': report_daily_channel,
    'revenue-split': report_revenue_split,
    'status-by-channel': report_status_by_channel,
    'payment-mix': report_payment_mix,
    'pay-at-cafe': report_pay_at_cafe,
    'signup-conversion': report_signup_conversion,
    'signups-daily': report_signups_daily,
    'vendor-daily': report_vendor_daily,
    'vendor-adoption': report_vendor_adoption,
    'settlement': report_settlement,
    'extras': report_extras,
    'transactions': report_transactions,
}


def run_report(name, params, session=None):
    """Run one report read-only with a statement timeout. Raises KeyError for unknown names."""
    fn = REPORTS[name]
    session = session or db.session
    session.rollback()  # start a fresh transaction so it can be marked read-only
    session.execute(text('SET TRANSACTION READ ONLY'))
    session.execute(text(f'SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}'))
    try:
        result = fn(session, params)
    finally:
        session.rollback()
    result['range'] = {'start': params['start'].isoformat(), 'end': params['end'].isoformat()}
    result['channel'] = params['channel']
    return result
