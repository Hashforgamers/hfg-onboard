"""Cafe win-back pipeline for the super-admin console (Cafes > Win-back).

A win-back candidate is a cafe that left the Hash app: its latest status is active but
it is hidden (plan ended, no plan or no opening hours), or it was suspended / set
inactive. The team works each one through stages:

    identified -> contacted -> interested -> reverifying (documents) -> offer_sent
    -> reactivated -> paid, or not_interested (a reason is required)

A cafe gets a ``cafe_winbacks`` row the first time the team touches it; until then it
shows as "identified". Every call, WhatsApp, email, offer, document request, note,
reminder and stage change is a row in ``cafe_winback_activities``.

A cafe moves to reactivated automatically once it is live in the app again
(``sync_reactivations``), for example after it claims a comeback offer and the team
activates it. Reactivated only means the plan is running: the cafe moves on to paid once it
makes a real plan payment after we started winning it back (``sync_paid``).

Comeback offers reuse the one-time promotion links (vendor_promotion_tokens and
/api/promotions/early-onboard/claim) with ``promo_code = winback:<plan>:<price>:<days>``.

SQL notes: production uses psycopg 3, which sends one server-side parameter per name, so
a name is never reused with different types and ambiguous parameters are CAST.
"""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from flask import current_app, has_app_context
from sqlalchemy import text

from db.extensions import db
from services import plan_payments
from services.lead_pipeline import OUTCOMES, PAID_NOT_READY_MESSAGE, PipelineError, _END_OF_TODAY, _clip, _iso, _parse_dt, _row, TZ
from services.demo_mode import not_demo_sql

STAGES = ('identified', 'contacted', 'interested', 'reverifying', 'offer_sent', 'reactivated', 'paid', 'not_interested')
BACK_STAGES = ('reactivated', 'paid')  # a paying cafe still counts as won back
OPEN_STAGES = ('identified', 'contacted', 'interested', 'reverifying', 'offer_sent')
WORKING_STAGES = ('contacted', 'interested', 'reverifying', 'offer_sent')
STAGE_LABELS = {
    'identified': 'Identified', 'contacted': 'Contacted', 'interested': 'Interested', 'reverifying': 'Re-verifying docs',
    'offer_sent': 'Offer sent', 'reactivated': 'Reactivated', 'paid': 'Paid again', 'not_interested': 'Not interested',
}
LEFT_REASONS = {
    'plan_ended': 'Plan ended', 'no_plan': 'Never took a plan', 'no_hours': 'No opening hours',
    'suspended': 'Suspended', 'inactive': 'Inactive', 'live': 'Live again',
}
CHURN_REASONS = (
    'Too expensive', 'Few bookings from the app', 'Product was not ready', 'Support was slow', 'Using other software',
    'Cafe closed or sold', 'Wrong or incomplete documents', 'Did not understand the value', 'No reason given',
)
PRIORITIES = ('low', 'normal', 'high')
DOC_LABELS = {
    'business_registration': 'Business registration', 'owner_identification_proof': 'Owner ID proof',
    'tax_identification_number': 'Tax ID (GST / PAN)', 'bank_acc_details': 'Bank account details',
}
MANUAL_ACTIVITY_TYPES = ('note', 'call', 'whatsapp', 'email', 'reminder')
TOUCH_TYPES = ('call', 'whatsapp', 'email')
SORTS = {
    'priority': 'b.score DESC, b.vendor_id DESC',
    'recent': 'COALESCE(b.last_activity_at, b.churned_at) DESC NULLS LAST, b.vendor_id DESC',
    'churned': 'b.churned_at DESC NULLS LAST, b.vendor_id DESC',
    'follow_up': 'b.next_follow_up_at ASC NULLS LAST, b.score DESC, b.vendor_id DESC',
    'name': 'lower(b.cafe_name) ASC, b.vendor_id ASC',
}
DUE_FILTERS = ('overdue', 'today', 'due', 'upcoming', 'none')
TEMPLATE_PREFIX = 'winback.'
ACTION_TEMPLATES = ('winback.comeback_offer', 'winback.documents_needed')  # sent by their own actions
MAX_PER_PAGE = 200
MAX_BULK = 200

_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_PLAN_RE = re.compile(r'^[a-z0-9_]{2,40}$')
_OPEN_SQL = "b.stage IN ('identified','contacted','interested','reverifying','offer_sent')"

_BACK_SQL = "b.stage IN ('reactivated','paid')"

NOT_READY_MESSAGE = 'The win-back tables are missing. Run sql/20261205_cafe_winback.sql on Neon, then retry.'


# --- setup -------------------------------------------------------------------------------

_ready_cache = {'ok': False, 'checked': 0.0}


def winback_ready(session=None, force=False):
    """True once sql/20261205_cafe_winback.sql has run (cached; rechecked every 60s until then)."""
    if _ready_cache['ok'] and not force:
        return True
    if not force and _ready_cache['checked'] and time.monotonic() - _ready_cache['checked'] < 60:
        return False
    session = session or db.session
    try:
        found = session.execute(text("""
            SELECT to_regclass('cafe_winbacks') IS NOT NULL
               AND to_regclass('cafe_winback_activities') IS NOT NULL
               AND EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_name = 'documents' AND column_name = 'reviewed_at')
        """)).scalar()
    except Exception:
        session.rollback()
        found = False
    _ready_cache.update(ok=bool(found), checked=time.monotonic())
    return bool(found)


def _has_table(session, name):
    return bool(session.execute(text('SELECT to_regclass(:name) IS NOT NULL'), {'name': name}).scalar())


# --- the candidate list ------------------------------------------------------------------

def _plan_sql(session):
    if _has_table(session, 'subscriptions'):
        packages = _has_table(session, 'packages')
        return f"""
        LEFT JOIN LATERAL (
            SELECT s.status::text AS plan_status, s.unit_amount AS plan_amount, s.current_period_start AS plan_started_at,
                   s.current_period_end AS plan_ends_at,
                   {"p.code" if packages else "NULL::text"} AS plan_code,
                   {"COALESCE(to_jsonb(s)->'commercial_terms'->>'package_name', p.name)" if packages else "to_jsonb(s)->'commercial_terms'->>'package_name'"} AS plan_name
            FROM subscriptions s {"LEFT JOIN packages p ON p.id = s.package_id" if packages else ""}
            WHERE s.vendor_id = v.id
            ORDER BY s.created_at DESC NULLS LAST, s.id DESC LIMIT 1
        ) sub ON TRUE"""
    return """
        LEFT JOIN LATERAL (SELECT NULL::text AS plan_status, NULL::numeric AS plan_amount, NULL::timestamptz AS plan_started_at,
                                  NULL::timestamptz AS plan_ends_at, NULL::text AS plan_code, NULL::text AS plan_name) sub ON TRUE"""


def _base_sql(session):
    """One row per win-back candidate (or tracked cafe), with derived columns."""
    no_subscriptions = not _has_table(session, 'subscriptions')
    plan_ok = 'TRUE' if no_subscriptions else (
        "(lower(COALESCE(sub.plan_status, '')) IN ('active','trialing','past_due')"
        " AND (sub.plan_started_at IS NULL OR sub.plan_started_at <= now())"
        " AND (sub.plan_ends_at IS NULL OR sub.plan_ends_at > now()))")
    status = "lower(COALESCE(st.status, ''))"
    live = f"({status} = 'active' AND v.timing_id IS NOT NULL AND {plan_ok})"
    return f"""(
    SELECT x.*,
      CASE WHEN x.live_in_app THEN 'live'
           WHEN x.cafe_status = 'suspended' THEN 'suspended'
           WHEN x.cafe_status = 'inactive' THEN 'inactive'
           WHEN x.timing_id IS NULL THEN 'no_hours'
           WHEN x.plan_status IS NULL THEN 'no_plan'
           ELSE 'plan_ended' END AS left_reason,
      CASE WHEN x.cafe_status IN ('suspended','inactive') THEN x.status_updated_at
           WHEN x.plan_status IS NOT NULL THEN COALESCE(x.plan_ends_at, x.status_updated_at)
           ELSE x.registered_at END AS churned_at
    FROM (
      SELECT v.id AS vendor_id, v.cafe_name, v.owner_name, v.timing_id,
        (v.created_at AT TIME ZONE 'UTC') AS registered_at,
        c.email, c.phone, a.city,
        {status} AS cafe_status, (st.updated_at AT TIME ZONE 'UTC') AS status_updated_at,
        sub.plan_status, sub.plan_amount, sub.plan_ends_at, sub.plan_code, sub.plan_name,
        {live} AS live_in_app,
        COALESCE(d.total, 0) AS docs_total, COALESCE(d.verified, 0) AS docs_verified,
        COALESCE(d.unrecorded, 0) AS docs_unrecorded, COALESCE(d.rejected, 0) AS docs_rejected,
        (w.vendor_id IS NOT NULL) AS tracked,
        COALESCE(w.stage, 'identified') AS stage, w.churn_reason, w.churn_note, w.lost_reason, w.owner_email, w.owner_name AS assignee_name,
        w.next_follow_up_at, COALESCE(w.priority, 'normal') AS priority, w.offer, w.offer_sent_at, w.offer_claimed_at,
        w.docs_requested_at, w.reactivated_at, (to_jsonb(w)->>'paid_at')::timestamptz AS paid_at,
        (to_jsonb(w)->>'paid_amount')::float AS paid_amount, to_jsonb(w)->>'paid_source' AS paid_source, w.stage_changed_at, w.last_activity_at,
        0 AS score
      FROM vendors v
      LEFT JOIN LATERAL (
        SELECT ci.email, ci.phone FROM contact_info ci
        WHERE ci.parent_type = 'vendor' AND ci.parent_id = v.id ORDER BY ci.id LIMIT 1
      ) c ON TRUE
      LEFT JOIN LATERAL (
        SELECT COALESCE(NULLIF(pa."addressLine2", ''), pa.state) AS city FROM physical_address pa
        WHERE pa.parent_type = 'vendor' AND pa.parent_id = v.id AND pa.is_active IS NOT FALSE ORDER BY pa.id DESC LIMIT 1
      ) a ON TRUE
      LEFT JOIN LATERAL (
        SELECT vs.status, vs.updated_at FROM vendor_statuses vs
        WHERE vs.vendor_id = v.id ORDER BY vs.updated_at DESC NULLS LAST, vs.id DESC LIMIT 1
      ) st ON TRUE
      {_plan_sql(session)}
      LEFT JOIN LATERAL (
        SELECT count(*) AS total,
               count(*) FILTER (WHERE lower(ld.status) = 'verified') AS verified,
               count(*) FILTER (WHERE lower(ld.status) = 'verified' AND ld.reviewed_at IS NULL) AS unrecorded,
               count(*) FILTER (WHERE lower(ld.status) = 'rejected') AS rejected
        FROM (
          SELECT DISTINCT ON (lower(doc.document_type)) doc.status, doc.reviewed_at
          FROM documents doc WHERE doc.vendor_id = v.id
          ORDER BY lower(doc.document_type), doc.uploaded_at DESC NULLS LAST, doc.id DESC
        ) ld
      ) d ON TRUE
      LEFT JOIN cafe_winbacks w ON w.vendor_id = v.id
      WHERE {not_demo_sql("v.id")} AND (w.vendor_id IS NOT NULL
         OR {status} IN ('suspended', 'inactive')
         OR ({status} = 'active' AND NOT {live}))
    ) x
  ) b"""


# Win-back cafes stay out of the document review queue until the owner is talking to us again:
# reviewing papers for a cafe nobody has reached yet is wasted work.
REVIEW_STAGES = ('interested', 'reverifying', 'offer_sent', 'reactivated', 'paid')
PARKED_STAGES = ('identified', 'contacted', 'not_interested')
# An untracked cafe only counts as lost once it has been around this long, so a freshly
# activated cafe that is still setting up keeps its normal review flow.
PARK_AFTER_DAYS = 30


def parked_vendor_ids(session=None):
    """Cafe ids whose documents should wait: lost cafes still at Identified, Contacted or
    Not interested in win-back. Empty until the win-back migration has run."""
    session = session or db.session
    if not winback_ready(session):
        return []
    rows = session.execute(text(f"""
        SELECT b.vendor_id FROM {_base_sql(session)}
        WHERE NOT b.live_in_app AND b.stage = ANY(CAST(:parked AS text[]))
          AND (b.tracked OR b.registered_at < now() - make_interval(days => CAST(:days AS integer)))
    """), {'parked': list(PARKED_STAGES), 'days': PARK_AFTER_DAYS}).scalars().all()
    return [int(v) for v in rows]


def winback_score(row, now=None):
    """0-100: how worth winning back a cafe is, from what it paid, how recently it left,
    contact details, setup and how far the team has got."""
    now = now or datetime.now(timezone.utc)
    score = 0
    amount = float(row.get('plan_amount') or 0)
    if amount > 1:
        score += 25
    elif row.get('plan_status'):
        score += 10
    churned = row.get('churned_at')
    if isinstance(churned, str):
        try:
            churned = datetime.fromisoformat(churned)
        except ValueError:
            churned = None
    if isinstance(churned, datetime):
        if churned.tzinfo is None:
            churned = churned.replace(tzinfo=timezone.utc)
        days = (now - churned).total_seconds() / 86400
        score += 25 if days <= 30 else 15 if days <= 90 else 5 if days <= 180 else 0
    if row.get('phone'):
        score += 10
    if row.get('email'):
        score += 5
    if row.get('timing_id'):
        score += 5
    if int(row.get('docs_total') or 0) >= 4 and int(row.get('docs_verified') or 0) == int(row.get('docs_total') or 0) \
            and not int(row.get('docs_unrecorded') or 0):
        score += 10
    if row.get('stage') in ('interested', 'reverifying', 'offer_sent'):
        score += 20
    elif row.get('stage') == 'not_interested':
        score = min(score, 15)
    return max(0, min(100, score))


def _decorate(row):
    cafe = _row(row)
    cafe['score'] = winback_score(dict(row))
    cafe['temperature'] = 'hot' if cafe['score'] >= 60 else 'warm' if cafe['score'] >= 35 else 'cold'
    cafe['stage_label'] = STAGE_LABELS.get(cafe.get('stage'), cafe.get('stage'))
    cafe['left_reason_label'] = LEFT_REASONS.get(cafe.get('left_reason'), cafe.get('left_reason'))
    cafe['plan_amount'] = float(cafe['plan_amount']) if cafe.get('plan_amount') is not None else None
    cafe['churned_days'] = _days_since(row.get('churned_at'))
    cafe['hidden_again'] = cafe.get('stage') in BACK_STAGES and not cafe.get('live_in_app')
    return cafe


def _add_signals(cafes, session):
    """Usage and plan hints for cafes that came back. Best effort."""
    back = [c for c in cafes if c.get('stage') in BACK_STAGES]
    if not back:
        return cafes
    try:
        found = plan_payments.signals(session, [c['vendor_id'] for c in back])
    except Exception as exc:
        session.rollback()
        if has_app_context():
            current_app.logger.warning('winback_signals_failed exception_type=%s', type(exc).__name__)
        return cafes
    for c in back:
        c['usage'] = found.get(c['vendor_id'])
    return cafes


def _days_since(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - value).days)


# --- filters -----------------------------------------------------------------------------

def parse_filters(args, actor_email=''):
    filters = {}
    stage = (args.get('stage') or '').strip().lower()
    if stage:
        if stage not in ('open', 'working') and stage not in STAGES:
            return None, 'Invalid stage'
        filters['stage'] = stage
    owner = (args.get('owner') or '').strip().lower()[:254]
    if owner:
        if owner == 'me':
            if not actor_email or not _EMAIL_RE.match(actor_email):
                return None, 'Sign in to filter by your own cafes'
            owner = actor_email.lower()
        filters['owner'] = owner
    due = (args.get('due') or '').strip().lower()
    if due:
        if due not in DUE_FILTERS:
            return None, 'Invalid due filter'
        filters['due'] = due
    left = (args.get('left') or '').strip().lower()
    if left:
        if left not in LEFT_REASONS:
            return None, 'Invalid left reason'
        filters['left'] = left
    churn = (args.get('churn_reason') or '').strip()[:60]
    if churn:
        filters['churn_reason'] = churn
    priority = (args.get('priority') or '').strip().lower()
    if priority:
        if priority not in PRIORITIES:
            return None, 'Invalid priority'
        filters['priority'] = priority
    search = (args.get('search') or '').strip()[:100]
    if search:
        filters['search'] = search
    sort = (args.get('sort') or 'priority').strip().lower()
    if sort not in SORTS:
        return None, 'Invalid sort'
    filters['sort'] = sort
    try:
        filters['page'] = max(1, int(args.get('page', 1)))
        filters['per_page'] = min(MAX_PER_PAGE, max(1, int(args.get('per_page', 50))))
    except (TypeError, ValueError):
        return None, 'Invalid page/per_page'
    return filters, None


def _where(filters, skip=()):
    clauses, params = [], {}
    if 'stage' in filters and 'stage' not in skip:
        if filters['stage'] == 'open':
            clauses.append(_OPEN_SQL)
        elif filters['stage'] == 'working':
            clauses.append("b.stage IN ('contacted','interested','reverifying','offer_sent')")
        else:
            clauses.append('b.stage = :stage')
            params['stage'] = filters['stage']
    if 'owner' in filters:
        if filters['owner'] == 'unassigned':
            clauses.append("COALESCE(b.owner_email, '') = ''")
        else:
            clauses.append('lower(b.owner_email) = :owner')
            params['owner'] = filters['owner']
    if 'due' in filters and 'due' not in skip:
        due = filters['due']
        if due == 'none':
            clauses.append(f'b.next_follow_up_at IS NULL AND {_OPEN_SQL}')
        else:
            clauses.append(f'{_OPEN_SQL} AND b.next_follow_up_at IS NOT NULL')
            clauses.append({
                'overdue': 'b.next_follow_up_at < now()',
                'today': f'b.next_follow_up_at >= now() AND b.next_follow_up_at < {_END_OF_TODAY}',
                'due': f'b.next_follow_up_at < {_END_OF_TODAY}',
                'upcoming': f'b.next_follow_up_at >= {_END_OF_TODAY}',
            }[due])
    if 'left' in filters:
        clauses.append('b.left_reason = :left_reason')
        params['left_reason'] = filters['left']
    if 'churn_reason' in filters:
        if filters['churn_reason'] == '(not set)':
            clauses.append("COALESCE(b.churn_reason, '') = ''")
        else:
            clauses.append('b.churn_reason = :churn_reason')
            params['churn_reason'] = filters['churn_reason']
    if 'priority' in filters:
        clauses.append('b.priority = :priority')
        params['priority'] = filters['priority']
    if 'search' in filters:
        raw = filters['search']
        escaped = re.sub(r'([\\%_])', r'\\\1', raw)
        parts = ['b.cafe_name ILIKE :search', 'b.owner_name ILIKE :search', 'b.email ILIKE :search',
                 'b.phone ILIKE :search', 'b.city ILIKE :search']
        params['search'] = f'%{escaped}%'
        digits = re.sub(r'\D', '', raw)
        if digits and digits == raw.strip().lstrip('#'):
            parts.append('CAST(b.vendor_id AS text) = :search_id')
            params['search_id'] = digits
        if len(digits) >= 4:
            parts.append("regexp_replace(COALESCE(b.phone, ''), '\\D', '', 'g') LIKE :search_digits")
            params['search_digits'] = f'%{digits}%'
        clauses.append('(' + ' OR '.join(parts) + ')')
    return (' WHERE ' + ' AND '.join(clauses)) if clauses else '', params


def list_cafes(filters, session=None):
    """Candidates with their pipeline state. Sorting by score happens in Python (the score
    is not stored), so the list is ranked over every matching cafe, then paged."""
    session = session or db.session
    base = _base_sql(session)
    where, params = _where(filters)
    rows = [_decorate(r) for r in session.execute(text(f'SELECT b.* FROM {base}{where}'), params).mappings().all()]
    rows.sort(key=_sort_key(filters['sort']))
    total = len(rows)
    start = (filters['page'] - 1) * filters['per_page']

    stage_where, stage_params = _where(filters, skip=('stage',))
    by_stage = {r['stage']: int(r['count']) for r in session.execute(text(
        f'SELECT b.stage, count(*) AS count FROM {base}{stage_where} GROUP BY b.stage'), stage_params).mappings().all()}
    due_where, due_params = _where(filters, skip=('due',))
    joiner = ' AND ' if due_where else ' WHERE '
    due = session.execute(text(f"""
        SELECT count(*) FILTER (WHERE b.next_follow_up_at < now()) AS overdue,
               count(*) FILTER (WHERE b.next_follow_up_at >= now() AND b.next_follow_up_at < {_END_OF_TODAY}) AS today,
               count(*) FILTER (WHERE b.next_follow_up_at >= {_END_OF_TODAY}) AS upcoming
        FROM {base}{due_where}{joiner}{_OPEN_SQL}
    """), due_params).mappings().one()
    return {
        'cafes': _add_signals(rows[start:start + filters['per_page']], session),
        'total': total,
        'page': filters['page'],
        'per_page': filters['per_page'],
        'pages': max(1, -(-total // filters['per_page'])),
        'stage_counts': {stage: by_stage.get(stage, 0) for stage in STAGES},
        'due_counts': {key: int(value or 0) for key, value in dict(due).items()},
    }


def _ts(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
    return None


def _sort_key(sort):
    big = float('inf')
    if sort == 'priority':
        rank = {'high': 0, 'normal': 1, 'low': 2}
        return lambda c: (rank.get(c.get('priority'), 1), -c['score'], -(c['vendor_id'] or 0))
    if sort == 'recent':
        return lambda c: (-(_ts(c.get('last_activity_at') or c.get('churned_at')) or 0), -(c['vendor_id'] or 0))
    if sort == 'churned':
        return lambda c: (-(_ts(c.get('churned_at')) or 0), -(c['vendor_id'] or 0))
    if sort == 'follow_up':
        return lambda c: (_ts(c.get('next_follow_up_at')) or big, -c['score'], -(c['vendor_id'] or 0))
    return lambda c: ((c.get('cafe_name') or '').lower(), c['vendor_id'] or 0)


# --- detail ------------------------------------------------------------------------------

def _activities(vendor_id, session, limit=200):
    rows = session.execute(text("""
        SELECT id, type, body, outcome, meta, created_by, created_at
        FROM cafe_winback_activities WHERE vendor_id = :vendor_id
        ORDER BY created_at DESC, id DESC LIMIT :limit
    """), {'vendor_id': vendor_id, 'limit': limit}).mappings().all()
    return [_row(r) for r in rows]


def _documents(vendor_id, session):
    rows = session.execute(text("""
        SELECT DISTINCT ON (lower(document_type)) id, document_type, status, uploaded_at, reviewed_by, reviewed_at
        FROM documents WHERE vendor_id = :vendor_id
        ORDER BY lower(document_type), uploaded_at DESC NULLS LAST, id DESC
    """), {'vendor_id': vendor_id}).mappings().all()
    return [_row(r) for r in rows]


def get_cafe(vendor_id, session=None):
    session = session or db.session
    row = session.execute(text(f'SELECT b.* FROM {_base_sql(session)} WHERE b.vendor_id = :vendor_id'),
                          {'vendor_id': vendor_id}).mappings().first()
    if not row:
        return None
    cafe = _add_signals([_decorate(row)], session)[0]
    extra = session.execute(text('SELECT notes FROM cafe_winbacks WHERE vendor_id = :vendor_id'),
                            {'vendor_id': vendor_id}).mappings().first()
    cafe['notes'] = (extra or {}).get('notes') if extra else None
    cafe['activities'] = _activities(vendor_id, session)
    cafe['documents'] = _documents(vendor_id, session)
    cafe['readiness'] = _readiness(cafe)
    return cafe


def _readiness(cafe):
    """What still stands between the cafe and being live in the app again."""
    docs_ok = cafe['docs_total'] >= 4 and cafe['docs_verified'] == cafe['docs_total']
    plan_ok = bool(cafe.get('plan_status')) and str(cafe.get('plan_status')).lower() in ('active', 'trialing', 'past_due') \
        and (not cafe.get('plan_ends_at') or (_ts(cafe['plan_ends_at']) or 0) > time.time())
    return [
        {'key': 'documents', 'label': 'Documents approved by a reviewer', 'ok': docs_ok and not cafe['docs_unrecorded'],
         'detail': (f"{cafe['docs_verified']}/{max(4, cafe['docs_total'])} approved"
                    + (f", {cafe['docs_unrecorded']} with no reviewer recorded" if cafe['docs_unrecorded'] else ''))},
        {'key': 'hours', 'label': 'Opening hours set', 'ok': bool(cafe.get('timing_id')), 'detail': ''},
        {'key': 'plan', 'label': 'Active plan', 'ok': plan_ok,
         'detail': cafe.get('plan_name') or ('No plan' if not cafe.get('plan_status') else '')},
        {'key': 'status', 'label': 'Cafe status active', 'ok': cafe.get('cafe_status') == 'active',
         'detail': (cafe.get('cafe_status') or 'pending').replace('_', ' ')},
    ]


# --- writes ------------------------------------------------------------------------------

def _log(session, vendor_id, kind, actor, body='', outcome=None, meta=None):
    session.execute(text("""
        INSERT INTO cafe_winback_activities (vendor_id, type, body, outcome, meta, created_by)
        VALUES (:vendor_id, :type, :body, :outcome, CAST(:meta AS jsonb), :created_by)
    """), {'vendor_id': vendor_id, 'type': kind, 'body': (body or '')[:5000], 'outcome': outcome,
           'meta': json.dumps(meta or {}), 'created_by': (actor or {}).get('email') or 'system'})


def _lock(session, vendor_id):
    """The cafe's win-back row (created on first touch), locked for update."""
    if not session.execute(text('SELECT 1 FROM vendors WHERE id = :vendor_id'), {'vendor_id': vendor_id}).scalar():
        raise PipelineError('Cafe not found', 404)
    session.execute(text('INSERT INTO cafe_winbacks (vendor_id) VALUES (:vendor_id) ON CONFLICT (vendor_id) DO NOTHING'),
                    {'vendor_id': vendor_id})
    return session.execute(text(
        'SELECT vendor_id, stage, owner_email, next_follow_up_at FROM cafe_winbacks WHERE vendor_id = :vendor_id FOR UPDATE'
    ), {'vendor_id': vendor_id}).mappings().one()


def _stage_sets(new_stage, sets, params, old_stage=None):
    sets += ['stage = :stage', 'stage_changed_at = now()']
    params['stage'] = new_stage
    if new_stage in ('reactivated', 'paid', 'not_interested'):
        sets.append('next_follow_up_at = NULL')
    if new_stage == 'paid':
        sets.append("paid_source = CASE WHEN paid_at IS NULL THEN 'manual' ELSE paid_source END")
        sets.append('paid_at = COALESCE(paid_at, now())')
    elif old_stage in BACK_STAGES and new_stage != 'reactivated':
        # Working the cafe again: the next payment counts, the old one does not (see sync_paid).
        sets += ['paid_at = NULL', 'paid_amount = NULL', 'paid_source = NULL']
    elif old_stage == 'paid':
        # Back to reactivated: forget a manual mark, remember a real payment.
        sets.append("paid_at = CASE WHEN paid_source = 'online' THEN paid_at END")
        sets.append("paid_source = CASE WHEN paid_source = 'online' THEN paid_source END")
    if new_stage in BACK_STAGES:
        sets.append('reactivated_at = COALESCE(reactivated_at, now())')
    if new_stage != 'not_interested':
        sets.append('lost_reason = NULL')


def update_cafe(vendor_id, data, actor, session=None):
    """Change stage, churn reason, owner, follow-up, priority or notes."""
    session = session or db.session
    if not isinstance(data, dict):
        raise PipelineError('Body must be a JSON object')
    current = _lock(session, vendor_id)
    sets, params, activities = [], {'vendor_id': vendor_id}, []

    if 'stage' in data:
        stage = str(data.get('stage') or '').strip().lower()
        if stage not in STAGES:
            raise PipelineError('Invalid stage')
        paid_ready = plan_payments.paid_columns_ready(session, 'cafe_winbacks')
        if stage == 'paid' and not paid_ready:
            raise PipelineError(PAID_NOT_READY_MESSAGE, 409)
        lost_reason = _clip(data.get('lost_reason'), 200)
        if stage == 'not_interested' and not lost_reason:
            raise PipelineError('Give a reason when marking a cafe not interested')
        if stage != current['stage'] or (stage == 'not_interested' and lost_reason):
            old = current['stage'] if paid_ready else None
            _stage_sets(stage, sets, params, old)
            if stage == 'not_interested':
                sets.append('lost_reason = :lost_reason')
                params['lost_reason'] = lost_reason
            activities.append(('stage_change', lost_reason if stage == 'not_interested' else '', None,
                               {'from': current['stage'], 'to': stage}))

    if 'churn_reason' in data or 'churn_note' in data:
        if 'churn_reason' in data:
            reason = _clip(data.get('churn_reason'), 60)
            sets.append('churn_reason = :churn_reason')
            params['churn_reason'] = reason or None
        if 'churn_note' in data:
            sets.append('churn_note = :churn_note')
            params['churn_note'] = _clip(data.get('churn_note'), 1000) or None
        activities.append(('note', _clip(data.get('churn_note'), 1000), None,
                           {'churn_reason': _clip(data.get('churn_reason'), 60) or None, 'kind': 'churn_reason'}))

    if 'owner_email' in data or data.get('assign_to_me'):
        email, name = _owner_from(data, actor)
        if (email or None) != ((current['owner_email'] or '').lower() or None):
            sets += ['owner_email = :owner_email', 'owner_name = :owner_name']
            params['owner_email'] = email or None
            params['owner_name'] = (name or email) if email else None
            activities.append(('assignment', '', None, {'from': current['owner_email'], 'to': email or None, 'to_name': name or None}))

    if 'next_follow_up_at' in data:
        at = _parse_dt(data.get('next_follow_up_at'), 'next_follow_up_at')
        sets.append('next_follow_up_at = :next_follow_up_at')
        params['next_follow_up_at'] = at
        activities.append(('reminder', _clip(data.get('follow_up_note'), 1000), 'set' if at else 'cleared',
                           {'at': at.isoformat() if at else None}))

    if 'priority' in data:
        priority = str(data.get('priority') or '').strip().lower()
        if priority not in PRIORITIES:
            raise PipelineError('Invalid priority')
        sets.append('priority = :priority')
        params['priority'] = priority

    if 'notes' in data:
        notes = str(data.get('notes') or '')
        if len(notes) > 5000:
            raise PipelineError('Notes can be up to 5000 characters')
        sets.append('notes = :notes')
        params['notes'] = notes

    if not sets:
        raise PipelineError('Nothing to update')
    session.execute(text(f"UPDATE cafe_winbacks SET {', '.join(sets)} WHERE vendor_id = :vendor_id"), params)
    for kind, body, outcome, meta in activities:
        _log(session, vendor_id, kind, actor, body, outcome, meta)
    session.commit()
    return get_cafe(vendor_id, session)


def _owner_from(data, actor):
    if data.get('assign_to_me'):
        email, name = (actor.get('email') or '').lower(), actor.get('name') or ''
    else:
        email, name = _clip(data.get('owner_email'), 254).lower(), _clip(data.get('owner_name'), 120)
    if email and not _EMAIL_RE.match(email):
        raise PipelineError('Owner must be a team member email')
    return email, name


def bulk_update(data, actor, session=None):
    """Assign an owner and/or priority to many cafes at once (adds them to the pipeline)."""
    session = session or db.session
    if not isinstance(data, dict):
        raise PipelineError('Body must be a JSON object')
    ids = data.get('vendor_ids')
    if (not isinstance(ids, list) or not ids or len(ids) > MAX_BULK
            or any(type(v) is not int or v <= 0 for v in ids)):
        raise PipelineError(f'vendor_ids must be a list of 1 to {MAX_BULK} cafe IDs')
    change = {}
    if 'owner_email' in data or data.get('assign_to_me'):
        change['owner'] = _owner_from(data, actor)
    if 'priority' in data:
        priority = str(data.get('priority') or '').strip().lower()
        if priority not in PRIORITIES:
            raise PipelineError('Invalid priority')
        change['priority'] = priority
    if not change:
        raise PipelineError('Nothing to update')
    updated = 0
    for vendor_id in sorted(set(ids)):
        current = _lock(session, vendor_id)
        sets, params = [], {'vendor_id': vendor_id}
        if 'owner' in change:
            email, name = change['owner']
            if (email or None) != ((current['owner_email'] or '').lower() or None):
                sets += ['owner_email = :owner_email', 'owner_name = :owner_name']
                params.update(owner_email=email or None, owner_name=(name or email) if email else None)
                _log(session, vendor_id, 'assignment', actor, '', None,
                     {'from': current['owner_email'], 'to': email or None, 'to_name': name or None, 'bulk': True})
        if 'priority' in change:
            sets.append('priority = :priority')
            params['priority'] = change['priority']
        if sets:
            session.execute(text(f"UPDATE cafe_winbacks SET {', '.join(sets)} WHERE vendor_id = :vendor_id"), params)
        updated += 1
    session.commit()
    return updated


def add_activity(vendor_id, data, actor, session=None):
    """Log a call, WhatsApp, email, note or reminder. A first touch moves an identified cafe to contacted."""
    session = session or db.session
    if not isinstance(data, dict):
        raise PipelineError('Body must be a JSON object')
    kind = str(data.get('type') or '').strip().lower()
    if kind not in MANUAL_ACTIVITY_TYPES:
        raise PipelineError('Invalid activity type')
    body = str(data.get('body') or '').strip()
    if len(body) > 5000:
        raise PipelineError('Activity text can be up to 5000 characters')
    outcome = str(data.get('outcome') or '').strip().lower() or None
    if outcome and outcome not in OUTCOMES.get(kind, ()):
        raise PipelineError('Invalid outcome')
    if kind == 'note' and not body:
        raise PipelineError('Write a note first')
    follow_up = _parse_dt(data.get('next_follow_up_at'), 'next_follow_up_at') if data.get('next_follow_up_at') else None
    if kind == 'reminder' and not follow_up:
        raise PipelineError('Pick a date and time for the reminder')
    current = _lock(session, vendor_id)
    _apply_activity(session, vendor_id, current, kind, body, outcome, actor, follow_up)
    session.commit()
    return get_cafe(vendor_id, session)


def _apply_activity(session, vendor_id, current, kind, body, outcome, actor, follow_up=None, meta=None, move_to=None):
    sets, params = ['last_activity_at = now()'], {'vendor_id': vendor_id}
    target = move_to
    if not target and kind in TOUCH_TYPES and current['stage'] == 'identified' and outcome not in ('failed', 'wrong_number'):
        target = 'contacted'
    if target and target != current['stage'] and current['stage'] not in BACK_STAGES:
        _stage_sets(target, sets, params)
    else:
        target = None
    if follow_up:
        sets.append('next_follow_up_at = :next_follow_up_at')
        params['next_follow_up_at'] = follow_up
    session.execute(text(f"UPDATE cafe_winbacks SET {', '.join(sets)} WHERE vendor_id = :vendor_id"), params)
    activity_meta = dict(meta or {})
    if follow_up:
        activity_meta['follow_up_at'] = follow_up.isoformat()
    _log(session, vendor_id, kind, actor, body, outcome, activity_meta)
    if target:
        _log(session, vendor_id, 'stage_change', actor, '', None,
             {'from': current['stage'], 'to': target, 'auto': True, 'after': kind})


# --- reactivation ------------------------------------------------------------------------

_sync_cache = {'at': 0.0}
_paid_sync_cache = {'at': 0.0}


def sync_reactivations(session=None, force=False):
    """Move tracked cafes that are live in the app again to reactivated. Runs at most once
    a minute per process unless forced. Returns the cafe ids it moved."""
    if not force and time.monotonic() - _sync_cache['at'] < 60:
        return []
    _sync_cache['at'] = time.monotonic()
    session = session or db.session
    rows = session.execute(text(
        f"SELECT b.vendor_id, b.stage FROM {_base_sql(session)} WHERE b.tracked AND b.live_in_app AND NOT {_BACK_SQL}"
    )).mappings().all()
    for r in rows:
        session.execute(text("""
            UPDATE cafe_winbacks SET stage = 'reactivated', reactivated_at = now(), stage_changed_at = now(),
                   next_follow_up_at = NULL, lost_reason = NULL
            WHERE vendor_id = :vendor_id
        """), {'vendor_id': r['vendor_id']})
        _log(session, r['vendor_id'], 'stage_change', None, '', None, {'from': r['stage'], 'to': 'reactivated', 'auto': True})
    session.commit()
    return [r['vendor_id'] for r in rows]


def sync_paid(session=None, force=False):
    """Move reactivated cafes that made a real plan payment to paid. Runs at
    most once a minute per process unless forced. Only payments after the team started on the cafe count (or after it
    was last moved back into the pipeline), so what it paid before leaving never does.
    Returns the cafe ids it moved."""
    if not force and time.monotonic() - _paid_sync_cache['at'] < 60:
        return []
    _paid_sync_cache['at'] = time.monotonic()
    session = session or db.session
    payments = plan_payments.payments_sql(session)
    if not payments or not plan_payments.paid_columns_ready(session, 'cafe_winbacks'):
        return []
    # DISTINCT ON picks the first payment that counts; a manual mark gets the real amount.
    rows = session.execute(text(f"""
        WITH target AS (
            SELECT DISTINCT ON (w.vendor_id) w.vendor_id, w.stage AS old_stage, w.paid_source AS old_source, p.paid_at, p.amount
            FROM cafe_winbacks w JOIN {payments} p ON p.vendor_id = w.vendor_id
            WHERE ((w.stage = 'reactivated' AND w.paid_at IS NULL) OR (w.stage = 'paid' AND w.paid_source = 'manual'))
              AND p.paid_at >= GREATEST(w.created_at, COALESCE((
                    SELECT max(a.created_at) FROM cafe_winback_activities a
                    WHERE a.vendor_id = w.vendor_id AND a.type = 'stage_change'
                      AND a.meta->>'from' IN ('reactivated', 'paid') AND a.meta->>'to' NOT IN ('reactivated', 'paid')
                  ), w.created_at))
            ORDER BY w.vendor_id, p.paid_at
        )
        UPDATE cafe_winbacks w SET stage = 'paid', paid_at = t.paid_at, paid_amount = t.amount, paid_source = 'online',
               stage_changed_at = CASE WHEN t.old_stage = 'paid' THEN w.stage_changed_at ELSE now() END,
               next_follow_up_at = NULL
        FROM target t WHERE w.vendor_id = t.vendor_id
          AND w.stage = t.old_stage AND w.paid_source IS NOT DISTINCT FROM t.old_source  -- another worker may have moved it
        RETURNING w.vendor_id, t.old_stage, t.amount
    """)).mappings().all()
    moved = [r for r in rows if r['old_stage'] != 'paid']
    for r in moved:
        _log(session, r['vendor_id'], 'stage_change', None, '', None,
             {'from': r['old_stage'], 'to': 'paid', 'auto': True, 'amount': float(r['amount'])})
    session.commit()
    return [r['vendor_id'] for r in moved]


def mark_offer_claimed(vendor_id, package_code, session=None):
    """Called after a comeback offer link was claimed. Never raises."""
    session = session or db.session
    try:
        if not winback_ready(session):
            return
        session.execute(text('INSERT INTO cafe_winbacks (vendor_id) VALUES (:vendor_id) ON CONFLICT (vendor_id) DO NOTHING'),
                        {'vendor_id': vendor_id})
        session.execute(text('UPDATE cafe_winbacks SET offer_claimed_at = now(), last_activity_at = now() WHERE vendor_id = :vendor_id'),
                        {'vendor_id': vendor_id})
        _log(session, vendor_id, 'offer', None, 'The owner claimed the comeback offer. The plan is active.', 'claimed',
             {'package_code': package_code})
        session.commit()
    except Exception as exc:
        session.rollback()
        if has_app_context():
            current_app.logger.warning('winback_claim_log_failed vendor_id=%s exception_type=%s', vendor_id, type(exc).__name__)


# --- stats -------------------------------------------------------------------------------

def stats(filters, session=None):
    session = session or db.session
    base = _base_sql(session)
    where, params = _where({k: v for k, v in filters.items() if k in ('owner',)})
    joiner = ' AND ' if where else ' WHERE '
    month = f"(date_trunc('month', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}')"
    last_month = f"((date_trunc('month', now() AT TIME ZONE '{TZ}') - interval '1 month') AT TIME ZONE '{TZ}')"
    k = dict(session.execute(text(f"""
        SELECT count(*) AS total,
          count(*) FILTER (WHERE {_OPEN_SQL}) AS open,
          count(*) FILTER (WHERE b.stage = 'identified') AS untouched,
          count(*) FILTER (WHERE b.stage IN ('contacted','interested','reverifying','offer_sent')) AS working,
          count(*) FILTER (WHERE {_BACK_SQL}) AS reactivated,
          count(*) FILTER (WHERE b.stage = 'paid') AS paid,
          count(*) FILTER (WHERE b.stage = 'paid' AND b.paid_at >= {month}) AS paid_this_month,
          count(*) FILTER (WHERE b.stage = 'not_interested') AS not_interested,
          count(*) FILTER (WHERE {_OPEN_SQL} AND COALESCE(b.owner_email, '') = '') AS unassigned,
          count(*) FILTER (WHERE {_OPEN_SQL} AND b.next_follow_up_at < {_END_OF_TODAY}) AS follow_ups_due,
          count(*) FILTER (WHERE {_OPEN_SQL} AND b.next_follow_up_at < now()) AS overdue,
          count(*) FILTER (WHERE b.offer_sent_at IS NOT NULL) AS offers_sent,
          count(*) FILTER (WHERE b.offer_claimed_at IS NOT NULL) AS offers_claimed,
          count(*) FILTER (WHERE b.reactivated_at >= {month}) AS reactivated_this_month,
          count(*) FILTER (WHERE b.reactivated_at >= {last_month} AND b.reactivated_at < {month}) AS reactivated_last_month,
          count(*) FILTER (WHERE b.docs_unrecorded > 0 AND NOT {_BACK_SQL}) AS docs_unreviewed,
          COALESCE(sum(b.plan_amount) FILTER (WHERE {_BACK_SQL} AND b.live_in_app), 0) AS recovered_amount,
          COALESCE(sum(b.plan_amount) FILTER (WHERE {_OPEN_SQL} AND b.plan_amount > 1), 0) AS lost_amount,
          percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (b.reactivated_at - b.churned_at)) / 86400.0)
            FILTER (WHERE {_BACK_SQL} AND b.reactivated_at IS NOT NULL AND b.churned_at IS NOT NULL) AS median_days_to_win
        FROM {base}{where}
    """), params).mappings().one())
    median = k.pop('median_days_to_win')
    kpis = {key: (float(value) if key.endswith('_amount') else int(value or 0)) for key, value in k.items()}
    kpis['win_back_rate'] = round(kpis['reactivated'] / kpis['total'], 4) if kpis['total'] else 0.0
    kpis['paid_rate'] = round(kpis['paid'] / kpis['reactivated'], 4) if kpis['reactivated'] else 0.0  # won-back cafes that paid
    contacted_ever = kpis['working'] + kpis['reactivated'] + kpis['not_interested']
    kpis['contact_rate'] = round(contacted_ever / kpis['total'], 4) if kpis['total'] else 0.0
    kpis['offer_claim_rate'] = round(kpis['offers_claimed'] / kpis['offers_sent'], 4) if kpis['offers_sent'] else 0.0
    kpis['median_days_to_win'] = round(float(median), 1) if median is not None else None

    by_stage = {r['stage']: int(r['count']) for r in session.execute(text(
        f'SELECT b.stage, count(*) AS count FROM {base}{where} GROUP BY b.stage'), params).mappings().all()}
    by_left = [{'reason': r['reason'], 'label': LEFT_REASONS.get(r['reason'], r['reason']), 'total': int(r['total']),
                'reactivated': int(r['reactivated'])}
               for r in session.execute(text(f"""
        SELECT b.left_reason AS reason, count(*) AS total, count(*) FILTER (WHERE {_BACK_SQL}) AS reactivated
        FROM {base}{where} GROUP BY 1 ORDER BY 2 DESC"""), params).mappings().all()]
    by_churn = [{'reason': r['reason'], 'total': int(r['total']), 'reactivated': int(r['reactivated'])}
                for r in session.execute(text(f"""
        SELECT COALESCE(NULLIF(b.churn_reason, ''), '(not set)') AS reason, count(*) AS total,
               count(*) FILTER (WHERE {_BACK_SQL}) AS reactivated
        FROM {base}{where} GROUP BY 1 ORDER BY 2 DESC LIMIT 15"""), params).mappings().all()]
    by_owner = [{'owner_email': r['owner_email'], 'owner_name': r['owner_name'], 'open': int(r['open']),
                 'reactivated': int(r['reactivated']), 'paid': int(r['paid']), 'due': int(r['due'])}
                for r in session.execute(text(f"""
        SELECT b.owner_email, max(b.assignee_name) AS owner_name,
               count(*) FILTER (WHERE {_OPEN_SQL}) AS open,
               count(*) FILTER (WHERE {_BACK_SQL}) AS reactivated,
               count(*) FILTER (WHERE b.stage = 'paid') AS paid,
               count(*) FILTER (WHERE {_OPEN_SQL} AND b.next_follow_up_at < {_END_OF_TODAY}) AS due
        FROM {base}{where}{joiner}COALESCE(b.owner_email, '') <> ''
        GROUP BY b.owner_email ORDER BY 3 DESC, 4 DESC LIMIT 20"""), params).mappings().all()]
    owner_sql = ''
    owner_params = {}
    if 'owner' in filters:
        owner_sql = (" AND COALESCE(w.owner_email, '') = ''" if filters['owner'] == 'unassigned'
                     else ' AND lower(w.owner_email) = :owner')
        if filters['owner'] != 'unassigned':
            owner_params['owner'] = filters['owner']
    trend = [{'week': _iso(r['week']), 'touched': int(r['touched']), 'reactivated': int(r['reactivated'])}
             for r in session.execute(text(f"""
        WITH weeks AS (
            SELECT generate_series(date_trunc('week', now() AT TIME ZONE '{TZ}') - interval '11 weeks',
                                   date_trunc('week', now() AT TIME ZONE '{TZ}'), interval '1 week') AS week
        ), first_touch AS (
            SELECT a.vendor_id, min(a.created_at) AS at FROM cafe_winback_activities a
            JOIN cafe_winbacks w ON w.vendor_id = a.vendor_id
            WHERE a.type IN ('call','whatsapp','email','offer'){owner_sql} GROUP BY a.vendor_id
        )
        SELECT wk.week::date AS week,
               (SELECT count(*) FROM first_touch f WHERE (f.at AT TIME ZONE '{TZ}') >= wk.week
                    AND (f.at AT TIME ZONE '{TZ}') < wk.week + interval '1 week') AS touched,
               (SELECT count(*) FROM cafe_winbacks w WHERE w.reactivated_at IS NOT NULL{owner_sql}
                    AND (w.reactivated_at AT TIME ZONE '{TZ}') >= wk.week
                    AND (w.reactivated_at AT TIME ZONE '{TZ}') < wk.week + interval '1 week') AS reactivated
        FROM weeks wk ORDER BY wk.week
    """), owner_params).mappings().all()]
    return {
        'kpis': kpis,
        'by_stage': [{'stage': s, 'label': STAGE_LABELS[s], 'count': by_stage.get(s, 0)} for s in STAGES],
        'by_left_reason': by_left,
        'by_churn_reason': by_churn,
        'by_owner': by_owner,
        'trend': trend,
        'churn_reasons': list(CHURN_REASONS),
    }


# --- email -------------------------------------------------------------------------------

def _templates():
    from services.hash_mail_templates import DEFAULT_TEMPLATES
    return {key: tpl for key, tpl in DEFAULT_TEMPLATES.items() if key.startswith(TEMPLATE_PREFIX)}


def list_email_templates():
    """The win-back templates for the free email composer (offer and documents emails are
    sent by their own actions)."""
    from services import hash_mail
    out = []
    for key, default in _templates().items():
        try:
            current = hash_mail.load_template(key) or default
        except Exception:
            current = default
        out.append({
            'key': key,
            'name': current.get('name') or default.get('name'),
            'description': default.get('description', ''),
            'subject': current.get('subject') or default.get('subject', ''),
            'customized': current.get('source') == 'custom',
            'inputs': default.get('console_inputs', []),
            'action': key in ACTION_TEMPLATES,
        })
    return out


def _dashboard_url():
    return (os.getenv('HASH_DASHBOARD_URL') or 'https://dashboard.hashforgamers.com').rstrip('/')


def _first_name(name):
    name = (name or '').strip()
    return name.split()[0] if name else 'there'


def _recipient(session, vendor_id):
    """Owner email the way the rest of super admin resolves it (contact info, then login)."""
    from models.vendor import Vendor
    from services.super_admin_service import SuperAdminService
    vendor = session.get(Vendor, vendor_id) if hasattr(session, 'get') else Vendor.query.get(vendor_id)
    if not vendor:
        raise PipelineError('Cafe not found', 404)
    emails = SuperAdminService._resolve_vendor_emails(vendor) or {}
    return vendor, (emails.get('recipient') or '').strip().lower(), (emails.get('login_email') or '')


def _context(vendor, actor, extra=None):
    actor = actor or {}
    ctx = {
        'owner_name': _first_name(vendor.owner_name),
        'cafe_name': vendor.public_name or 'your cafe',
        'dashboard_url': _dashboard_url(),
        'sender_name': actor.get('name') or 'The Hash For Gamers team',
        'sender_email': actor.get('email') if _EMAIL_RE.match(actor.get('email') or '') else '',
        'subject': '',
        'message': '',
    }
    for key in ('message', 'subject'):
        if isinstance(extra, dict) and extra.get(key) is not None:
            ctx[key] = str(extra.get(key) or '').strip()[:4000 if key == 'message' else 200]
    return ctx


def _check_template(key):
    if key not in _templates() or key in ACTION_TEMPLATES:
        raise PipelineError('Pick one of the win-back email templates')


def preview_email(vendor_id, data, actor, session=None):
    from services import hash_mail
    session = session or db.session
    data = data if isinstance(data, dict) else {}
    key = str(data.get('template_key') or '')
    if key not in _templates():
        raise PipelineError('Pick one of the win-back email templates')
    vendor, to, login = _recipient(session, vendor_id)
    ctx = _context(vendor, actor, data)
    if key == 'winback.comeback_offer':
        ctx.update(_offer_context(_parse_offer(data, require=False), 'https://hashforgamers.com/claim-preview', login))
    elif key == 'winback.documents_needed':
        ctx.update({'documents': ['Owner ID proof', 'Business registration'], 'reason': str(data.get('reason') or '').strip()[:2000]})
    rendered = hash_mail.render(key, ctx, recipient=to)
    return {'to': to or None, 'subject': rendered.subject, 'html': rendered.html, 'text': rendered.text,
            'reply_to': ctx['sender_email'] or None}


def _send(key, to, ctx, vendor_id, actor, session, follow_up=None, move_to=None, kind='email', meta=None):
    """Send and log on the timeline (sent or failed). Raises PipelineError(502) when it fails."""
    from services import hash_mail
    subject = hash_mail.render(key, ctx, recipient=to).subject
    try:
        hash_mail.send_template(key, [to], ctx, reply_to=ctx['sender_email'] or None, raise_errors=True)
    except Exception as exc:
        if has_app_context():
            current_app.logger.warning('winback_email_failed vendor_id=%s template=%s exception_type=%s',
                                       vendor_id, key, type(exc).__name__)
        current = _lock(session, vendor_id)
        _apply_activity(session, vendor_id, current, kind, subject, 'failed', actor, meta=dict(meta or {}, template_key=key))
        session.commit()
        raise PipelineError('The email could not be sent. Check Settings > System emails > Sender and try again.', 502)
    current = _lock(session, vendor_id)
    _apply_activity(session, vendor_id, current, kind, subject, 'sent', actor, follow_up,
                    meta=dict(meta or {}, template_key=key), move_to=move_to)
    return subject


def send_email(vendor_id, data, actor, session=None):
    session = session or db.session
    data = data if isinstance(data, dict) else {}
    key = str(data.get('template_key') or '')
    _check_template(key)
    vendor, to, _ = _recipient(session, vendor_id)
    if not to or not _EMAIL_RE.match(to):
        raise PipelineError('This cafe has no valid email address')
    ctx = _context(vendor, actor, data)
    if key == 'winback.personal_note' and not (ctx['message'] and ctx['subject']):
        raise PipelineError('Write a subject and a message')
    follow_up = _parse_dt(data.get('next_follow_up_at'), 'next_follow_up_at') if data.get('next_follow_up_at') else None
    _send(key, to, ctx, vendor_id, actor, session, follow_up)
    session.commit()
    return get_cafe(vendor_id, session)


# --- comeback offer ----------------------------------------------------------------------

def _parse_offer(data, require=True):
    data = data if isinstance(data, dict) else {}
    code = str(data.get('package_code') or ('grow' if not require else '')).strip().lower()
    if not _PLAN_RE.match(code):
        raise PipelineError('Pick a plan for the offer')
    try:
        price = int(round(float(data.get('price', 0 if not require else None))))
        period_days = int(data.get('period_days') or 30)
        valid_days = int(data.get('valid_days') or 7)
        list_price = data.get('list_price')
        list_price = int(round(float(list_price))) if list_price not in (None, '') else None
    except (TypeError, ValueError):
        raise PipelineError('Price, period and validity must be numbers')
    if not 0 <= price <= 100000:
        raise PipelineError('Offer price must be between ₹0 and ₹1,00,000')
    if not 7 <= period_days <= 365:
        raise PipelineError('The offer period must be 7 to 365 days')
    if not 1 <= valid_days <= 30:
        raise PipelineError('The link can stay valid for 1 to 30 days')
    if list_price is not None and not 0 <= list_price <= 1000000:
        raise PipelineError('List price looks wrong')
    plan_name = _clip(data.get('plan_name'), 60) or code.replace('_', ' ').title()
    return {'package_code': code, 'plan_name': plan_name, 'price': price, 'period_days': period_days,
            'valid_days': valid_days, 'list_price': list_price, 'note': _clip(data.get('message'), 1000)}


def _rupees(value):
    return 'Free' if not value else f'₹{value:,}'


def _offer_context(offer, claim_url, login_email, expires_at=None):
    expires_at = expires_at or (datetime.now(timezone.utc) + timedelta(days=offer['valid_days']))
    from zoneinfo import ZoneInfo
    saving = ''
    if offer.get('list_price') and offer['list_price'] > offer['price']:
        saving = f"{round(100 * (offer['list_price'] - offer['price']) / offer['list_price'])}% off"
    return {
        'plan_name': offer['plan_name'],
        'offer_price': _rupees(offer['price']),
        'offer_period': f"{offer['period_days']} days",
        'list_price': _rupees(offer['list_price']) if offer.get('list_price') else '',
        'saving': saving,
        'claim_url': claim_url,
        'expires_at': expires_at.astimezone(ZoneInfo(TZ)).strftime('%d %b %Y'),
        'login_email': login_email or '',
        'message': offer.get('note') or '',
    }


def winback_promo_code(offer):
    return f"winback:{offer['package_code']}:{offer['price']}:{offer['period_days']}"


def parse_winback_promo_code(promo_code):
    """('grow', 499, 30) from 'winback:grow:499:30', else None."""
    parts = str(promo_code or '').strip().lower().split(':')
    if len(parts) != 4 or parts[0] != 'winback' or not _PLAN_RE.match(parts[1]):
        return None
    try:
        price, days = int(parts[2]), int(parts[3])
    except ValueError:
        return None
    if not (0 <= price <= 100000 and 7 <= days <= 365):
        return None
    return parts[1], price, days


def send_offer(vendor_id, data, actor, session=None):
    """Email a one-time comeback offer link; claiming it starts the plan at the offer price."""
    from services.super_admin_service import SuperAdminService
    session = session or db.session
    offer = _parse_offer(data)
    vendor, to, login = _recipient(session, vendor_id)
    if not to or not _EMAIL_RE.match(to):
        raise PipelineError('This cafe has no valid email address')
    import secrets
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=offer['valid_days'])
    claim_url = f"{SuperAdminService._onboard_public_url()}/api/promotions/early-onboard/claim?token={token}"
    SuperAdminService._ensure_promotion_token_table()
    ctx = _context(vendor, actor, {'message': offer['note']})
    ctx.update(_offer_context(offer, claim_url, login or to, expires_at))
    follow_up = _parse_dt(data.get('next_follow_up_at'), 'next_follow_up_at') if data.get('next_follow_up_at') else None
    # The token is stored first, so a link in a delivered email always works.
    session.execute(text("""
        INSERT INTO vendor_promotion_tokens (vendor_id, promo_code, token_hash, recipient_email, login_email, sent_by, sent_at, expires_at)
        VALUES (:vendor_id, :promo_code, :token_hash, :recipient_email, :login_email, :sent_by, now(), :expires_at)
    """), {'vendor_id': vendor_id, 'promo_code': winback_promo_code(offer), 'token_hash': SuperAdminService._token_hash(token),
           'recipient_email': to, 'login_email': login or to, 'sent_by': (actor or {}).get('email') or 'super_admin',
           'expires_at': expires_at})
    summary = f"{offer['plan_name']} for {_rupees(offer['price'])} / {offer['period_days']} days, valid till {ctx['expires_at']}"
    _send('winback.comeback_offer', to, ctx, vendor_id, actor, session, follow_up, move_to='offer_sent', kind='offer',
          meta={'offer': {k: v for k, v in offer.items() if k != 'note'}, 'summary': summary})
    stored = dict(offer, expires_at=expires_at.isoformat(), sent_to=to)
    session.execute(text("""
        UPDATE cafe_winbacks SET offer = CAST(:offer AS jsonb), offer_sent_at = now(), offer_claimed_at = NULL
        WHERE vendor_id = :vendor_id
    """), {'vendor_id': vendor_id, 'offer': json.dumps(stored)})
    session.commit()
    return get_cafe(vendor_id, session)


# --- documents -----------------------------------------------------------------------------

def recheck_documents(vendor_id, data, actor, session=None):
    """Re-check a returning cafe's documents.

    mode 'reupload': ask the owner for new files. The latest file of each picked type is
    marked rejected, a re-upload request shows in their dashboard, and one email lists
    what is needed.
    mode 'review': send approved files back to the Verification queue (unverified)
    without asking the owner for anything.
    """
    session = session or db.session
    data = data if isinstance(data, dict) else {}
    mode = str(data.get('mode') or '').strip().lower()
    if mode not in ('reupload', 'review'):
        raise PipelineError("mode must be 'reupload' or 'review'")
    latest = {d['id']: d for d in _documents(vendor_id, session)}
    ids = data.get('document_ids')
    if ids in (None, []):
        ids = list(latest)
    if not isinstance(ids, list) or any(type(v) is not int for v in ids) or not set(ids) <= set(latest):
        raise PipelineError('Pick documents of this cafe (only the latest file of each type)')
    reason = str(data.get('reason') or '').strip()
    if mode == 'reupload' and not 5 <= len(reason) <= 2000:
        raise PipelineError('Tell the owner what is wrong (5 to 2000 characters)')
    if mode == 'reupload' and not ids:
        raise PipelineError('This cafe has no documents yet. Send a personal note asking for all four instead.')
    if mode == 'review':
        ids = [i for i in ids if str(latest[i]['status'] or '').lower() == 'verified']
        if not ids:
            raise PipelineError('None of these documents is approved, so there is nothing to send back to review')

    current = _lock(session, vendor_id)
    labels = [DOC_LABELS.get(str(latest[i]['document_type'] or '').lower()) or str(latest[i]['document_type'] or 'document').replace('_', ' ').title()
              for i in ids]
    actor_email = (actor or {}).get('email') or 'super_admin'
    if mode == 'review':
        session.execute(text("""
            UPDATE documents SET status = 'unverified', reviewed_by = NULL, reviewed_at = NULL
            WHERE vendor_id = :vendor_id AND id = ANY(CAST(:ids AS integer[]))
        """), {'vendor_id': vendor_id, 'ids': ids})
        _apply_activity(session, vendor_id, current, 'documents', ', '.join(labels), 'sent_to_review', actor,
                        meta={'document_ids': ids, 'mode': mode}, move_to='reverifying')
        session.execute(text('UPDATE cafe_winbacks SET docs_requested_at = now() WHERE vendor_id = :vendor_id'), {'vendor_id': vendor_id})
        session.commit()
        return get_cafe(vendor_id, session)

    session.execute(text("""
        UPDATE documents SET status = 'rejected', reviewed_by = :actor, reviewed_at = now()
        WHERE vendor_id = :vendor_id AND id = ANY(CAST(:ids AS integer[]))
    """), {'vendor_id': vendor_id, 'ids': ids, 'actor': actor_email[:254]})
    if _has_table(session, 'cafe_requests'):
        for document_id in ids:
            session.execute(text("""
                INSERT INTO cafe_requests (vendor_id, document_id, kind, message)
                VALUES (:vendor_id, :document_id, 'document_reupload', :message)
            """), {'vendor_id': vendor_id, 'document_id': document_id, 'message': reason})
    session.execute(text('UPDATE cafe_winbacks SET docs_requested_at = now() WHERE vendor_id = :vendor_id'), {'vendor_id': vendor_id})
    session.commit()  # the request stands even if the email fails

    vendor, to, _ = _recipient(session, vendor_id)
    meta = {'document_ids': ids, 'mode': mode, 'documents': labels}
    if data.get('send_email') is False or not to or not _EMAIL_RE.match(to):
        current = _lock(session, vendor_id)
        _apply_activity(session, vendor_id, current, 'documents', f"{', '.join(labels)}: {reason}", 'requested', actor,
                        meta=dict(meta, emailed=False), move_to='reverifying')
        session.commit()
        return get_cafe(vendor_id, session)
    ctx = _context(vendor, actor, {})
    ctx.update({'documents': labels, 'reason': reason})
    current = _lock(session, vendor_id)
    _apply_activity(session, vendor_id, current, 'documents', f"{', '.join(labels)}: {reason}", 'requested', actor,
                    meta=dict(meta, emailed=True), move_to='reverifying')
    session.commit()
    try:
        _send('winback.documents_needed', to, ctx, vendor_id, actor, session, meta={'documents': labels})
        session.commit()
    except PipelineError:
        cafe = get_cafe(vendor_id, session)
        cafe['email_failed'] = True  # the request is saved and visible in the cafe's dashboard
        return cafe
    return get_cafe(vendor_id, session)


# --- document review audit -----------------------------------------------------------------

_review_cols = {'ok': None}


def record_document_review(session, vendor_id, document_ids, actor_email):
    """Stamp who approved/rejected documents; actor_email None clears the stamp (back to
    review). No-op until the migration adds the columns."""
    try:
        if _review_cols['ok'] is None:
            _review_cols['ok'] = bool(session.execute(text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'documents' AND column_name = 'reviewed_by')"
            )).scalar())
        if not _review_cols['ok']:
            return False
        if not document_ids:
            return True
        session.execute(text("""
            UPDATE documents SET reviewed_by = CAST(:actor AS varchar),
                   reviewed_at = CASE WHEN CAST(:actor AS varchar) IS NULL THEN NULL ELSE now() END
            WHERE vendor_id = :vendor_id AND id = ANY(CAST(:ids AS integer[]))
        """), {'actor': actor_email[:254] if actor_email else None, 'vendor_id': vendor_id,
               'ids': [int(i) for i in document_ids]})
        session.commit()
        return True
    except Exception as exc:
        session.rollback()
        _review_cols['ok'] = None
        if has_app_context():
            current_app.logger.warning('document_review_audit_failed vendor_id=%s exception_type=%s', vendor_id, type(exc).__name__)
        return False

