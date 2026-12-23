"""Onboarding leads conversion pipeline for the super-admin console.

A lead comes from the cafe self-onboarding form (services/onboarding_leads.py). The Hash
team works it through stages (new -> contacted -> qualified -> demo_scheduled ->
onboarding -> converted -> paid, or lost), assigns an owner, sets follow-up reminders and logs
every call, WhatsApp, email and note as an activity.

A lead is converted automatically when the form submission creates a cafe
(``link_submitted_lead``) or when a cafe created after the lead uses the same email or
phone (``sync_conversions``). Converted means the cafe exists on Hash; it moves on to paid
by itself once the cafe's first real plan payment is captured (``sync_paid``).

SQL notes: production uses psycopg 3, which sends one server-side parameter per name, so
a name is never reused with different types and ambiguous parameters are CAST.
"""
import json
import os
import re
import time
from datetime import date, datetime, timezone
from urllib.parse import urlencode

from flask import current_app, has_app_context
from sqlalchemy import text

from db.extensions import db
from services import plan_payments

STAGES = ('new', 'contacted', 'qualified', 'demo_scheduled', 'onboarding', 'converted', 'paid', 'lost')
WON_STAGES = ('converted', 'paid')  # a paid cafe is still a conversion in every number
OPEN_STAGES = ('new', 'contacted', 'qualified', 'demo_scheduled', 'onboarding')
STAGE_LABELS = {
    'new': 'New', 'contacted': 'Contacted', 'qualified': 'Qualified', 'demo_scheduled': 'Demo scheduled',
    'onboarding': 'Onboarding', 'converted': 'Converted', 'paid': 'First plan paid', 'lost': 'Lost',
}
PRIORITIES = ('low', 'normal', 'high')
MANUAL_ACTIVITY_TYPES = ('note', 'call', 'whatsapp', 'email', 'reminder')
TOUCH_TYPES = ('call', 'whatsapp', 'email')
OUTCOMES = {
    'call': ('connected', 'no_answer', 'busy', 'call_back', 'wrong_number'),
    'whatsapp': ('sent', 'replied', 'no_reply'),
    'email': ('sent', 'replied', 'bounced', 'failed'),
}
SORTS = {
    'recent': 'l.updated_at DESC, l.id DESC',
    'created': 'l.created_at DESC, l.id DESC',
    'follow_up': 'l.next_follow_up_at ASC NULLS LAST, l.updated_at DESC, l.id DESC',
    'stage_age': 'COALESCE(l.stage_changed_at, l.created_at) ASC, l.id ASC',
}
DUE_FILTERS = ('overdue', 'today', 'due', 'upcoming', 'none')
# The self-onboarding form (hash-self-onboarding) has 3 steps plus the success screen.
# Leads saved by the older 5-step form (total_steps = 5, with a separate
# "Amenities & documents" step at index 3) are mapped onto these steps when read.
FORM_STEPS = ('Verify email', 'Find your cafe', 'Consoles & hours', 'Submit')
LEGACY_TOTAL_STEPS = 5


def _step_sql(col, alias='l'):
    return (f"(CASE WHEN COALESCE({alias}.total_steps, {LEGACY_TOTAL_STEPS}) = {LEGACY_TOTAL_STEPS} "
            f"AND {alias}.{col} >= 3 THEN {alias}.{col} - 1 ELSE {alias}.{col} END)")


_MAX_STEP_SQL = _step_sql('max_step_reached')
_TOTAL_STEPS_SQL = (f"(CASE WHEN COALESCE(l.total_steps, {LEGACY_TOTAL_STEPS}) = {LEGACY_TOTAL_STEPS} "
                    f"THEN {LEGACY_TOTAL_STEPS - 1} ELSE l.total_steps END)")
LEAD_TEMPLATE_PREFIX = 'lead.'
MAX_PER_PAGE = 200
TZ = 'Asia/Kolkata'

# End of today in India, as timestamptz (follow-ups are "due today" until IST midnight).
_END_OF_TODAY = f"((date_trunc('day', now() AT TIME ZONE '{TZ}') + interval '1 day') AT TIME ZONE '{TZ}')"
_WON_SQL = "l.stage IN ('converted','paid')"
_OPEN_SQL = "l.stage IN ('new','contacted','qualified','demo_scheduled','onboarding')"

_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


class PipelineError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# --- setup -------------------------------------------------------------------------------

_ready_cache = {'ok': False, 'checked': 0.0}


def pipeline_ready(session=None, force=False):
    """True once sql/20261204_lead_conversion.sql has run (cached; rechecked every 60s until then)."""
    if _ready_cache['ok'] and not force:
        return True
    if not force and time.monotonic() - _ready_cache['checked'] < 60 and _ready_cache['checked']:
        return False
    session = session or db.session
    try:
        found = session.execute(text("""
            SELECT
              EXISTS (SELECT 1 FROM information_schema.columns
                      WHERE table_name = 'onboarding_leads' AND column_name = 'stage')
              AND EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'onboarding_lead_activities')
        """)).scalar()
    except Exception:
        session.rollback()
        found = False
    _ready_cache.update(ok=bool(found), checked=time.monotonic())
    return bool(found)


PAID_NOT_READY_MESSAGE = 'The paid stage needs a database update first. Run sql/20261223_paid_stage.sql on Neon, then retry.'
NOT_READY_MESSAGE = 'The leads pipeline tables are missing. Run sql/20261204_lead_conversion.sql on Neon, then retry.'


def actor_from(user=None, fallback=''):
    """The Hash team member making a change: {'email', 'name'}."""
    if user:
        return {'email': str(user.get('email') or '')[:254], 'name': str(user.get('name') or '')[:120]}
    label = str(fallback or 'super_admin')[:254]
    return {'email': label, 'name': ''}


# --- helpers -----------------------------------------------------------------------------

def _iso(value):
    return value.isoformat() if hasattr(value, 'isoformat') else value


def _row(mapping):
    return {key: _iso(value) for key, value in dict(mapping).items()}


def _parse_dt(raw, label):
    if raw in (None, ''):
        return None
    try:
        value = datetime.fromisoformat(str(raw).strip().replace('Z', '+00:00'))
    except ValueError:
        raise PipelineError(f'{label} must be an ISO date/time')
    if value.tzinfo is None:
        # Times typed in the console are India time.
        from zoneinfo import ZoneInfo
        value = value.replace(tzinfo=ZoneInfo(TZ))
    return value.astimezone(timezone.utc)


def _clip(value, limit):
    return str(value or '').strip()[:limit]


def lead_score(row):
    """0-100 likelihood to convert from form progress, contact details and recency."""
    total = max(1, int(row.get('total_steps') or 5) - 1)
    progress = min(1.0, int(row.get('max_step_reached') or 0) / total)
    score = round(progress * 45)
    if row.get('email_verified'):
        score += 15
    if row.get('phone'):
        score += 10
    if row.get('cafe_name'):
        score += 5
    if row.get('city'):
        score += 5
    updated = row.get('updated_at')
    if isinstance(updated, str):
        try:
            updated = datetime.fromisoformat(updated)
        except ValueError:
            updated = None
    if isinstance(updated, datetime):
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - updated).total_seconds() / 86400
        score += 20 if days <= 2 else 10 if days <= 7 else 5 if days <= 30 else 0
    return max(0, min(100, score))


def _temperature(score):
    return 'hot' if score >= 70 else 'warm' if score >= 40 else 'cold'


def _decorate(row):
    lead = _row(row)
    score = lead_score(dict(row))
    lead['score'] = score
    lead['temperature'] = _temperature(score)
    lead['stage_label'] = STAGE_LABELS.get(lead.get('stage'), lead.get('stage'))
    return lead


# paid_* are read through to_jsonb so the board keeps working until sql/20261223_paid_stage.sql has run.
_COLUMNS = f"""l.id, l.lead_session_id::text AS lead_session_id, l.contact_name, l.email, l.phone, l.cafe_name, l.city,
    {_step_sql('last_step_index')} AS last_step_index, l.last_step_name,
    {_MAX_STEP_SQL} AS max_step_reached, {_TOTAL_STEPS_SQL} AS total_steps, l.status,
    l.utm_source, l.utm_medium, l.utm_campaign, l.referrer, l.vendor_id, l.contacted_at, l.submitted_at,
    l.created_at, l.updated_at, l.stage, l.lost_reason, l.owner_email, l.owner_name, l.next_follow_up_at,
    l.priority, l.converted_vendor_id, l.converted_at, l.stage_changed_at, l.last_activity_at,
    COALESCE((l.fields->>'email_verified')::boolean, false) AS email_verified,
    cv.cafe_name AS converted_cafe_name,
    (to_jsonb(l)->>'paid_at')::timestamptz AS paid_at, (to_jsonb(l)->>'paid_amount')::float AS paid_amount,
    to_jsonb(l)->>'paid_source' AS paid_source"""
_FROM = 'onboarding_leads l LEFT JOIN vendors cv ON cv.id = l.converted_vendor_id'


def _add_signals(leads, session):
    """Usage and plan hints for leads that already have a cafe. Best effort."""
    won = [lead for lead in leads if lead.get('stage') in WON_STAGES and lead.get('converted_vendor_id')]
    if not won:
        return leads
    try:
        found = plan_payments.signals(session, [lead['converted_vendor_id'] for lead in won])
    except Exception as exc:
        session.rollback()
        if has_app_context():
            current_app.logger.warning('lead_signals_failed exception_type=%s', type(exc).__name__)
        return leads
    for lead in won:
        lead['usage'] = found.get(lead['converted_vendor_id'])
    return leads


# --- list --------------------------------------------------------------------------------

def parse_filters(args, actor_email=''):
    """Validate list query params. Returns (filters, error)."""
    filters = {}
    stage = (args.get('stage') or '').strip().lower()
    if stage:
        if stage != 'open' and stage not in STAGES:
            return None, 'Invalid stage'
        filters['stage'] = stage
    step = (args.get('step') or '').strip()
    if step:
        try:
            filters['step'] = max(0, min(20, int(step)))
        except ValueError:
            return None, 'step must be an integer'
    owner = (args.get('owner') or '').strip().lower()[:254]
    if owner:
        if owner == 'me':
            if not actor_email or not _EMAIL_RE.match(actor_email):
                return None, 'Sign in to filter by your own leads'
            owner = actor_email.lower()
        filters['owner'] = owner
    due = (args.get('due') or '').strip().lower()
    if due:
        if due not in DUE_FILTERS:
            return None, 'Invalid due filter'
        filters['due'] = due
    priority = (args.get('priority') or '').strip().lower()
    if priority:
        if priority not in PRIORITIES:
            return None, 'Invalid priority'
        filters['priority'] = priority
    source = (args.get('source') or '').strip()[:120]
    if source:
        filters['source'] = source
    for key in ('date_from', 'date_to'):
        raw = (args.get(key) or '').strip()
        if raw:
            try:
                filters[key] = date.fromisoformat(raw)
            except ValueError:
                return None, f'{key} must be YYYY-MM-DD'
    search = (args.get('search') or '').strip()[:100]
    if search:
        filters['search'] = search
    sort = (args.get('sort') or 'recent').strip().lower()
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
        else:
            clauses.append('l.stage = :stage')
            params['stage'] = filters['stage']
    if 'step' in filters:
        clauses.append(f'{_MAX_STEP_SQL} = :step')
        params['step'] = filters['step']
    if 'owner' in filters:
        if filters['owner'] == 'unassigned':
            clauses.append("COALESCE(l.owner_email, '') = ''")
        else:
            clauses.append('lower(l.owner_email) = :owner')
            params['owner'] = filters['owner']
    if 'due' in filters and 'due' not in skip:
        due = filters['due']
        if due == 'none':
            clauses.append(f'l.next_follow_up_at IS NULL AND {_OPEN_SQL}')
        else:
            clauses.append(f'{_OPEN_SQL} AND l.next_follow_up_at IS NOT NULL')
            clauses.append({
                'overdue': 'l.next_follow_up_at < now()',
                'today': f'l.next_follow_up_at >= now() AND l.next_follow_up_at < {_END_OF_TODAY}',
                'due': f'l.next_follow_up_at < {_END_OF_TODAY}',
                'upcoming': f'l.next_follow_up_at >= {_END_OF_TODAY}',
            }[due])
    if 'priority' in filters:
        clauses.append('l.priority = :priority')
        params['priority'] = filters['priority']
    if 'source' in filters:
        if filters['source'] == '(direct)':
            clauses.append("COALESCE(l.utm_source, '') = ''")
        else:
            clauses.append('l.utm_source = :source')
            params['source'] = filters['source']
    if 'date_from' in filters:
        clauses.append('l.created_at >= CAST(:date_from AS date)')
        params['date_from'] = filters['date_from'].isoformat()
    if 'date_to' in filters:
        clauses.append('l.created_at < CAST(:date_to AS date) + 1')
        params['date_to'] = filters['date_to'].isoformat()
    if 'search' in filters:
        raw = filters['search']
        escaped = re.sub(r'([\\%_])', r'\\\1', raw)
        parts = ["l.contact_name ILIKE :search", "l.email ILIKE :search", "l.phone ILIKE :search",
                 "l.cafe_name ILIKE :search", "l.city ILIKE :search"]
        params['search'] = f'%{escaped}%'
        digits = re.sub(r'\D', '', raw)
        if len(digits) >= 4:
            parts.append("regexp_replace(COALESCE(l.phone, ''), '\\D', '', 'g') LIKE :search_digits")
            params['search_digits'] = f'%{digits}%'
        clauses.append('(' + ' OR '.join(parts) + ')')
    return (' WHERE ' + ' AND '.join(clauses)) if clauses else '', params


def list_leads(filters, session=None):
    session = session or db.session
    where, params = _where(filters)
    page_params = dict(params, limit=filters['per_page'], offset=(filters['page'] - 1) * filters['per_page'])
    rows = session.execute(text(
        f"SELECT {_COLUMNS} FROM {_FROM}{where} ORDER BY {SORTS[filters['sort']]} LIMIT :limit OFFSET :offset"
    ), page_params).mappings().all()
    total = int(session.execute(text(f'SELECT count(*) FROM onboarding_leads l{where}'), params).scalar_one())

    # Stage tabs and due chips show counts for the other filters, so switching them is predictable.
    stage_where, stage_params = _where(filters, skip=('stage',))
    by_stage = {r['stage']: int(r['count']) for r in session.execute(text(
        f'SELECT l.stage, count(*) AS count FROM onboarding_leads l{stage_where} GROUP BY l.stage'
    ), stage_params).mappings().all()}
    due_where, due_params = _where(filters, skip=('due',))
    joiner = ' AND ' if due_where else ' WHERE '
    due = session.execute(text(f"""
        SELECT count(*) FILTER (WHERE l.next_follow_up_at < now()) AS overdue,
               count(*) FILTER (WHERE l.next_follow_up_at >= now() AND l.next_follow_up_at < {_END_OF_TODAY}) AS today,
               count(*) FILTER (WHERE l.next_follow_up_at >= {_END_OF_TODAY}) AS upcoming
        FROM onboarding_leads l{due_where}{joiner}{_OPEN_SQL}
    """), due_params).mappings().one()
    return {
        'leads': _add_signals([_decorate(row) for row in rows], session),
        'total': total,
        'page': filters['page'],
        'per_page': filters['per_page'],
        'pages': max(1, -(-total // filters['per_page'])),
        'stage_counts': {stage: by_stage.get(stage, 0) for stage in STAGES},
        'due_counts': {key: int(value or 0) for key, value in dict(due).items()},
    }


# --- detail ------------------------------------------------------------------------------

def _activities(lead_id, session, limit=200):
    rows = session.execute(text("""
        SELECT id, type, body, outcome, meta, created_by, created_at
        FROM onboarding_lead_activities WHERE lead_id = :lead_id
        ORDER BY created_at DESC, id DESC LIMIT :limit
    """), {'lead_id': lead_id, 'limit': limit}).mappings().all()
    return [_row(r) for r in rows]


def get_lead(lead_id, session=None):
    session = session or db.session
    row = session.execute(text(
        f'SELECT {_COLUMNS}, l.fields, l.notes, l.user_agent FROM {_FROM} WHERE l.id = :id'
    ), {'id': lead_id}).mappings().first()
    if not row:
        return None
    lead = _add_signals([_decorate(row)], session)[0]
    lead['activities'] = _activities(lead_id, session)
    lead['form_steps'] = list(FORM_STEPS)
    return lead


def _log(session, lead_id, kind, actor, body='', outcome=None, meta=None):
    session.execute(text("""
        INSERT INTO onboarding_lead_activities (lead_id, type, body, outcome, meta, created_by)
        VALUES (:lead_id, :type, :body, :outcome, CAST(:meta AS jsonb), :created_by)
    """), {'lead_id': lead_id, 'type': kind, 'body': (body or '')[:5000], 'outcome': outcome,
           'meta': json.dumps(meta or {}), 'created_by': (actor or {}).get('email') or 'system'})


def _lock(session, lead_id):
    row = session.execute(text(
        'SELECT id, stage, owner_email, next_follow_up_at, converted_vendor_id FROM onboarding_leads WHERE id = :id FOR UPDATE'
    ), {'id': lead_id}).mappings().first()
    if not row:
        raise PipelineError('Lead not found', 404)
    return row


def _vendor_exists(session, vendor_id):
    return bool(session.execute(text('SELECT 1 FROM vendors WHERE id = :vendor_id'), {'vendor_id': vendor_id}).scalar())


def _stage_sets(new_stage, sets, params, old_stage=None):
    sets.append('stage = :stage')
    sets.append('stage_changed_at = now()')
    params['stage'] = new_stage
    if new_stage in ('converted', 'paid', 'lost'):
        sets.append('next_follow_up_at = NULL')
    if new_stage == 'paid':
        sets.append("paid_source = CASE WHEN paid_at IS NULL THEN 'manual' ELSE paid_source END")
        sets.append('paid_at = COALESCE(paid_at, now())')
    elif old_stage == 'paid':
        # Undoing a manual mark forgets it, so a real payment can still move the lead later.
        # A real payment is remembered, so the automatic sync does not flip the lead back.
        sets.append("paid_at = CASE WHEN paid_source = 'online' THEN paid_at END")
        sets.append("paid_source = CASE WHEN paid_source = 'online' THEN paid_source END")
    if new_stage in WON_STAGES:
        sets.append('converted_at = COALESCE(converted_at, now())')
    # converted_at is kept when a lead is moved back out of converted, so the automatic
    # sync (which only looks at never-converted leads) does not flip it back.
    if new_stage != 'lost':
        sets.append('lost_reason = NULL')


def update_lead(lead_id, data, actor, session=None):
    """Change stage, owner, follow-up, priority or notes. Returns the lead with its timeline."""
    session = session or db.session
    if not isinstance(data, dict):
        raise PipelineError('Body must be a JSON object')
    current = _lock(session, lead_id)
    sets, params = [], {'id': lead_id}
    activities = []

    if 'stage' in data:
        stage = str(data.get('stage') or '').strip().lower()
        if stage not in STAGES:
            raise PipelineError('Invalid stage')
        lost_reason = _clip(data.get('lost_reason'), 200)
        if stage == 'lost' and not lost_reason:
            raise PipelineError('Give a reason when marking a lead lost')
        if stage == 'paid' and not plan_payments.paid_columns_ready(session, 'onboarding_leads'):
            raise PipelineError(PAID_NOT_READY_MESSAGE, 409)
        if stage in WON_STAGES and data.get('vendor_id') not in (None, ''):
            try:
                vendor_id = int(data['vendor_id'])
            except (TypeError, ValueError):
                raise PipelineError('vendor_id must be a number')
            if not _vendor_exists(session, vendor_id):
                raise PipelineError('Cafe not found')
            sets.append('converted_vendor_id = :converted_vendor_id')
            params['converted_vendor_id'] = vendor_id
        if stage != current['stage'] or (stage == 'lost' and lost_reason):
            _stage_sets(stage, sets, params, current['stage'])
            if stage == 'lost':
                sets.append('lost_reason = :lost_reason')
                params['lost_reason'] = lost_reason
            activities.append(('stage_change', lost_reason if stage == 'lost' else '', None,
                               {'from': current['stage'], 'to': stage}))

    if 'owner_email' in data or data.get('assign_to_me'):
        if data.get('assign_to_me'):
            email, name = actor.get('email') or '', actor.get('name') or ''
        else:
            email = _clip(data.get('owner_email'), 254).lower()
            name = _clip(data.get('owner_name'), 120)
        if email and not _EMAIL_RE.match(email):
            raise PipelineError('Owner must be a team member email')
        if (email or None) != ((current['owner_email'] or '').lower() or None):
            sets.append('owner_email = :owner_email')
            sets.append('owner_name = :owner_name')
            params['owner_email'] = email or None
            params['owner_name'] = (name or email) if email else None
            activities.append(('assignment', '', None, {'from': current['owner_email'], 'to': email or None,
                                                        'to_name': name or None}))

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
    # updated_at tracks the owner's own form activity, so team edits leave it alone.
    session.execute(text(f"UPDATE onboarding_leads SET {', '.join(sets)} WHERE id = :id"), params)
    for kind, body, outcome, meta in activities:
        _log(session, lead_id, kind, actor, body, outcome, meta)
    session.commit()
    return get_lead(lead_id, session)


def add_activity(lead_id, data, actor, session=None):
    """Log a call, WhatsApp, email, note or reminder. A first touch moves a new lead to contacted."""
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

    current = _lock(session, lead_id)
    _apply_activity(session, lead_id, current, kind, body, outcome, actor, follow_up,
                    meta={'channel_detail': _clip(data.get('detail'), 120)} if data.get('detail') else None)
    session.commit()
    return get_lead(lead_id, session)


def _apply_activity(session, lead_id, current, kind, body, outcome, actor, follow_up=None, meta=None):
    sets = ['last_activity_at = now()']
    params = {'id': lead_id}
    if kind in TOUCH_TYPES and outcome not in ('failed', 'wrong_number'):
        sets.append('contacted_at = now()')
    moved = kind in TOUCH_TYPES and current['stage'] == 'new' and outcome not in ('failed', 'wrong_number')
    if moved:
        sets += ['stage = :stage', 'stage_changed_at = now()']
        params['stage'] = 'contacted'
    if follow_up:
        sets.append('next_follow_up_at = :next_follow_up_at')
        params['next_follow_up_at'] = follow_up
    session.execute(text(f"UPDATE onboarding_leads SET {', '.join(sets)} WHERE id = :id"), params)
    activity_meta = dict(meta or {})
    if follow_up:
        activity_meta['follow_up_at'] = follow_up.isoformat()
    _log(session, lead_id, kind, actor, body, outcome, activity_meta)
    if moved:
        _log(session, lead_id, 'stage_change', actor, '', None, {'from': 'new', 'to': 'contacted', 'auto': True})


# --- conversions -------------------------------------------------------------------------

_sync_cache = {'at': 0.0}
_paid_sync_cache = {'at': 0.0}


def sync_conversions(session=None, force=False):
    """Mark leads converted when a cafe exists for them: linked by the form submission
    (vendor_id) or a cafe created after the lead with the same email or phone.
    Runs at most once a minute per process unless forced. Returns converted lead ids."""
    if not force and time.monotonic() - _sync_cache['at'] < 60:
        return []
    _sync_cache['at'] = time.monotonic()
    session = session or db.session
    rows = session.execute(text("""
        WITH linked AS (
            SELECT l.id AS lead_id, l.vendor_id, l.stage AS old_stage, 'form' AS how
            FROM onboarding_leads l JOIN vendors v ON v.id = l.vendor_id
            WHERE l.stage NOT IN ('converted', 'paid') AND l.converted_at IS NULL
        ), matched AS (
            SELECT DISTINCT ON (l.id) l.id AS lead_id, v.id AS vendor_id, l.stage AS old_stage,
                   CASE WHEN l.email <> '' AND lower(c.email) = l.email THEN 'email' ELSE 'phone' END AS how
            FROM onboarding_leads l
            JOIN contact_info c ON c.parent_type = 'vendor' AND (
                (COALESCE(l.email, '') <> '' AND lower(c.email) = l.email)
                OR (length(regexp_replace(COALESCE(l.phone, ''), '\\D', '', 'g')) >= 10
                    AND right(regexp_replace(COALESCE(c.phone, ''), '\\D', '', 'g'), 10)
                        = right(regexp_replace(l.phone, '\\D', '', 'g'), 10)))
            JOIN vendors v ON v.id = c.parent_id
            WHERE l.stage NOT IN ('converted', 'paid') AND l.converted_at IS NULL AND l.vendor_id IS NULL
              AND v.created_at >= (l.created_at AT TIME ZONE 'UTC') - interval '1 day'
            ORDER BY l.id, v.created_at
        ), todo AS (
            SELECT * FROM linked
            UNION ALL
            SELECT * FROM matched WHERE lead_id NOT IN (SELECT lead_id FROM linked)
        )
        UPDATE onboarding_leads l SET
            stage = 'converted',
            converted_vendor_id = COALESCE(l.converted_vendor_id, t.vendor_id),
            converted_at = COALESCE(l.converted_at, now()),
            stage_changed_at = now(),
            next_follow_up_at = NULL,
            lost_reason = NULL
        FROM todo t
        WHERE l.id = t.lead_id
        RETURNING l.id, t.vendor_id, t.old_stage, t.how
    """)).mappings().all()
    for r in rows:
        _log(session, r['id'], 'stage_change', None, '', None,
             {'from': r['old_stage'], 'to': 'converted', 'auto': True, 'vendor_id': r['vendor_id'], 'match': r['how']})
    session.commit()
    return [r['id'] for r in rows]


def sync_paid(session=None, force=False):
    """Move leads whose cafe has made its first real plan payment to paid. Runs at
    most once a minute per process unless forced. A lead moved back out of paid by hand stays put. Returns the lead ids."""
    if not force and time.monotonic() - _paid_sync_cache['at'] < 60:
        return []
    _paid_sync_cache['at'] = time.monotonic()
    session = session or db.session
    payments = plan_payments.payments_sql(session)
    if not payments or not plan_payments.paid_columns_ready(session, 'onboarding_leads'):
        return []
    rows = session.execute(text(f"""
        WITH first_payment AS (
            SELECT DISTINCT ON (p.vendor_id) p.vendor_id, p.paid_at, p.amount
            FROM {payments} p ORDER BY p.vendor_id, p.paid_at
        ), target AS (
            SELECT l.id, l.stage AS old_stage, f.vendor_id, f.paid_at, f.amount
            FROM onboarding_leads l JOIN first_payment f ON f.vendor_id = COALESCE(l.converted_vendor_id, l.vendor_id)
            WHERE l.stage <> 'paid' AND l.paid_at IS NULL FOR UPDATE OF l
        )
        UPDATE onboarding_leads l SET
            stage = 'paid', paid_at = t.paid_at, paid_amount = t.amount, paid_source = 'online',
            converted_vendor_id = COALESCE(l.converted_vendor_id, t.vendor_id),
            converted_at = COALESCE(l.converted_at, t.paid_at),
            stage_changed_at = now(), next_follow_up_at = NULL, lost_reason = NULL
        FROM target t WHERE l.id = t.id
        RETURNING l.id, t.vendor_id, t.old_stage, t.amount
    """)).mappings().all()
    for r in rows:
        _log(session, r['id'], 'stage_change', None, '', None,
             {'from': r['old_stage'], 'to': 'paid', 'auto': True, 'vendor_id': r['vendor_id'], 'amount': float(r['amount'])})
    # A lead the team marked paid by hand gets the real amount once an online payment shows up.
    session.execute(text(f"""
        UPDATE onboarding_leads l SET paid_at = f.paid_at, paid_amount = f.amount, paid_source = 'online'
        FROM (SELECT DISTINCT ON (p.vendor_id) p.vendor_id, p.paid_at, p.amount
              FROM {payments} p ORDER BY p.vendor_id, p.paid_at) f
        WHERE f.vendor_id = COALESCE(l.converted_vendor_id, l.vendor_id) AND l.stage = 'paid' AND l.paid_source = 'manual'
    """))
    session.commit()
    return [r['id'] for r in rows]


def convert_linked_lead(conn, lead_session_id, vendor_id):
    """Called inside link_submitted_lead's transaction once the form created cafe ``vendor_id``."""
    row = conn.execute(text("""
        WITH target AS (
            SELECT id, stage AS old_stage FROM onboarding_leads
            WHERE lead_session_id = CAST(:lead AS uuid) AND stage NOT IN ('converted', 'paid') FOR UPDATE
        )
        UPDATE onboarding_leads l SET
            stage = 'converted',
            converted_vendor_id = COALESCE(l.converted_vendor_id, CAST(:vendor_id AS integer)),
            converted_at = COALESCE(l.converted_at, now()),
            stage_changed_at = now(),
            next_follow_up_at = NULL,
            lost_reason = NULL
        FROM target t WHERE l.id = t.id
        RETURNING l.id, t.old_stage
    """), {'lead': lead_session_id, 'vendor_id': int(vendor_id)}).mappings().first()
    if row:
        _log(conn, row['id'], 'stage_change', None, '', None,
             {'from': row['old_stage'], 'to': 'converted', 'auto': True, 'vendor_id': int(vendor_id), 'match': 'form'})
    return bool(row)


# --- stats -------------------------------------------------------------------------------

def stats(filters, session=None):
    """Pipeline KPIs and funnels. Date filters apply to when the lead was created; the
    'this week / this month / due' KPIs always use the current calendar."""
    session = session or db.session
    where, params = _where({k: v for k, v in filters.items() if k in ('date_from', 'date_to', 'owner', 'source')})
    joiner = ' AND ' if where else ' WHERE '

    kpis = dict(session.execute(text(f"""
        SELECT
          count(*) AS total,
          count(*) FILTER (WHERE {_OPEN_SQL}) AS open,
          count(*) FILTER (WHERE {_WON_SQL}) AS converted,
          count(*) FILTER (WHERE l.stage = 'paid') AS paid,
          count(*) FILTER (WHERE l.stage = 'lost') AS lost,
          count(*) FILTER (WHERE {_OPEN_SQL} AND COALESCE(l.owner_email, '') = '') AS unassigned,
          percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (l.converted_at - l.created_at)) / 86400.0)
            FILTER (WHERE {_WON_SQL} AND l.converted_at IS NOT NULL) AS median_days_to_convert
        FROM onboarding_leads l{where}
    """), params).mappings().one())
    paid_at = "(to_jsonb(l)->>'paid_at')::timestamptz"
    calendar_where, calendar_params = _where({k: v for k, v in filters.items() if k in ('owner', 'source')})
    calendar = dict(session.execute(text(f"""
        SELECT
          count(*) FILTER (WHERE l.created_at >= now() - interval '7 days') AS new_this_week,
          count(*) FILTER (WHERE l.created_at >= now() - interval '14 days' AND l.created_at < now() - interval '7 days') AS new_last_week,
          count(*) FILTER (WHERE {_OPEN_SQL} AND l.next_follow_up_at < {_END_OF_TODAY}) AS follow_ups_due,
          count(*) FILTER (WHERE {_OPEN_SQL} AND l.next_follow_up_at < now()) AS overdue,
          count(*) FILTER (WHERE {_WON_SQL}
                           AND l.converted_at >= (date_trunc('month', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}')) AS converted_this_month,
          count(*) FILTER (WHERE {_WON_SQL}
                           AND l.converted_at >= ((date_trunc('month', now() AT TIME ZONE '{TZ}') - interval '1 month') AT TIME ZONE '{TZ}')
                           AND l.converted_at < (date_trunc('month', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}')) AS converted_last_month,
          count(*) FILTER (WHERE l.stage = 'paid'
                           AND {paid_at} >= (date_trunc('month', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}')) AS paid_this_month,
          count(*) FILTER (WHERE l.stage = 'paid'
                           AND {paid_at} >= ((date_trunc('month', now() AT TIME ZONE '{TZ}') - interval '1 month') AT TIME ZONE '{TZ}')
                           AND {paid_at} < (date_trunc('month', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}')) AS paid_last_month
        FROM onboarding_leads l{calendar_where}
    """), calendar_params).mappings().one())

    total = int(kpis['total'] or 0)
    converted = int(kpis['converted'] or 0)
    median = kpis['median_days_to_convert']
    out_kpis = {key: int(value or 0) for key, value in kpis.items() if key != 'median_days_to_convert'}
    out_kpis.update({key: int(value or 0) for key, value in calendar.items()})
    out_kpis['conversion_rate'] = round(converted / total, 4) if total else 0.0
    out_kpis['paid_rate'] = round(out_kpis['paid'] / converted, 4) if converted else 0.0  # converted cafes that paid
    out_kpis['median_days_to_convert'] = round(float(median), 1) if median is not None else None

    by_stage = {r['stage']: int(r['count']) for r in session.execute(text(
        f'SELECT l.stage, count(*) AS count FROM onboarding_leads l{where} GROUP BY l.stage'), params).mappings().all()}

    step_rows = session.execute(text(f"""
        SELECT {_MAX_STEP_SQL} AS step, count(*) AS count,
               count(*) FILTER (WHERE l.status = 'in_progress' AND NOT {_WON_SQL}) AS dropped
        FROM onboarding_leads l{where} GROUP BY 1 ORDER BY 1
    """), params).mappings().all()
    steps_total = max([len(FORM_STEPS)] + [int(r['step']) + 1 for r in step_rows])
    by_step = []
    for step in range(steps_total):
        reached = sum(int(r['count']) for r in step_rows if int(r['step']) >= step)
        dropped = sum(int(r['dropped']) for r in step_rows if int(r['step']) == step)
        by_step.append({'step': step, 'label': FORM_STEPS[step] if step < len(FORM_STEPS) else f'Step {step + 1}',
                        'reached': reached, 'dropped': dropped})

    by_source = [{
        'source': r['source'], 'total': int(r['total']), 'converted': int(r['converted']), 'paid': int(r['paid']),
        'rate': round(int(r['converted']) / int(r['total']), 4) if int(r['total']) else 0.0,
    } for r in session.execute(text(f"""
        SELECT COALESCE(NULLIF(l.utm_source, ''), '(direct)') AS source, count(*) AS total,
               count(*) FILTER (WHERE {_WON_SQL}) AS converted,
               count(*) FILTER (WHERE l.stage = 'paid') AS paid
        FROM onboarding_leads l{where} GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 12
    """), params).mappings().all()]

    by_owner = [{
        'owner_email': r['owner_email'], 'owner_name': r['owner_name'],
        'open': int(r['open']), 'converted': int(r['converted']), 'paid': int(r['paid']), 'due': int(r['due']),
    } for r in session.execute(text(f"""
        SELECT l.owner_email, max(l.owner_name) AS owner_name,
               count(*) FILTER (WHERE {_OPEN_SQL}) AS open,
               count(*) FILTER (WHERE {_WON_SQL}) AS converted,
               count(*) FILTER (WHERE l.stage = 'paid') AS paid,
               count(*) FILTER (WHERE {_OPEN_SQL} AND l.next_follow_up_at < {_END_OF_TODAY}) AS due
        FROM onboarding_leads l{where}{joiner}COALESCE(l.owner_email, '') <> ''
        GROUP BY l.owner_email ORDER BY 3 DESC, 4 DESC LIMIT 20
    """), params).mappings().all()]

    trend = [{'week': _iso(r['week']), 'new': int(r['new']), 'converted': int(r['converted'])}
             for r in session.execute(text(f"""
        WITH weeks AS (
            SELECT generate_series(date_trunc('week', now() AT TIME ZONE '{TZ}') - interval '11 weeks',
                                   date_trunc('week', now() AT TIME ZONE '{TZ}'), interval '1 week') AS week
        )
        SELECT w.week::date AS week,
               (SELECT count(*) FROM onboarding_leads l{where}{joiner}
                    (l.created_at AT TIME ZONE '{TZ}') >= w.week AND (l.created_at AT TIME ZONE '{TZ}') < w.week + interval '1 week') AS new,
               (SELECT count(*) FROM onboarding_leads l{where}{joiner}{_WON_SQL} AND
                    (l.converted_at AT TIME ZONE '{TZ}') >= w.week AND (l.converted_at AT TIME ZONE '{TZ}') < w.week + interval '1 week') AS converted
        FROM weeks w ORDER BY w.week
    """), params).mappings().all()]

    return {
        'kpis': out_kpis,
        'by_stage': [{'stage': s, 'label': STAGE_LABELS[s], 'count': by_stage.get(s, 0)} for s in STAGES],
        'by_step': by_step,
        'by_source': by_source,
        'by_owner': by_owner,
        'trend': trend,
    }


# --- team ----------------------------------------------------------------------------------

def list_owners(session=None):
    """Active Hash team members a lead can be assigned to."""
    session = session or db.session
    try:
        rows = session.execute(text(
            'SELECT id, name, email, role FROM admin_users WHERE is_active ORDER BY lower(name), id'
        )).mappings().all()
    except Exception:
        session.rollback()
        return []
    return [dict(r) for r in rows]


# --- email -------------------------------------------------------------------------------

def _templates():
    from services.hash_mail_templates import DEFAULT_TEMPLATES
    return {key: tpl for key, tpl in DEFAULT_TEMPLATES.items() if key.startswith(LEAD_TEMPLATE_PREFIX)}


def list_email_templates():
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
        })
    return out


def onboarding_url(campaign='lead_follow_up'):
    base = (os.getenv('HASH_ONBOARDING_URL') or 'https://onboard.hashforgamers.com').rstrip('/')
    return f"{base}/?{urlencode({'utm_source': 'hash_team', 'utm_medium': 'email', 'utm_campaign': campaign})}"


def _first_name(name):
    name = (name or '').strip()
    return name.split()[0] if name else 'there'


def _email_context(lead, actor, extra):
    step = int(lead.get('max_step_reached') or 0)
    ctx = {
        'owner_name': _first_name(lead.get('contact_name')),
        'cafe_name': lead.get('cafe_name') or 'your cafe',
        'city': lead.get('city') or '',
        'resume_url': onboarding_url(),
        'step_name': FORM_STEPS[step] if step < len(FORM_STEPS) else '',
        'sender_name': (actor or {}).get('name') or 'The Hash For Gamers team',
        'sender_email': (actor or {}).get('email') if _EMAIL_RE.match((actor or {}).get('email') or '') else '',
        'demo_url': (os.getenv('HASH_DEMO_URL') or onboarding_url('lead_demo')).strip(),
        'demo_time': '',
        'subject': '',
        'message': '',
    }
    for key in ('message', 'demo_time', 'subject'):
        if isinstance(extra, dict) and extra.get(key) is not None:
            ctx[key] = str(extra.get(key) or '').strip()[:4000 if key == 'message' else 200]
    return ctx


def _email_lead(session, lead_id):
    row = session.execute(text(
        f'SELECT l.id, l.contact_name, l.email, l.cafe_name, l.city, {_MAX_STEP_SQL} AS max_step_reached, l.stage '
        'FROM onboarding_leads l WHERE l.id = :id'
    ), {'id': lead_id}).mappings().first()
    if not row:
        raise PipelineError('Lead not found', 404)
    return dict(row)


def _check_template(key):
    if key not in _templates():
        raise PipelineError('Pick one of the lead email templates')


def preview_email(lead_id, data, actor, session=None):
    from services import hash_mail
    session = session or db.session
    data = data if isinstance(data, dict) else {}
    key = str(data.get('template_key') or '')
    _check_template(key)
    lead = _email_lead(session, lead_id)
    rendered = hash_mail.render(key, _email_context(lead, actor, data), recipient=lead.get('email') or '')
    return {'to': lead.get('email'), 'subject': rendered.subject, 'html': rendered.html, 'text': rendered.text,
            'reply_to': _email_context(lead, actor, {})['sender_email'] or None}


def send_email(lead_id, data, actor, session=None):
    """Send a lead email template and log it on the timeline (sent or failed)."""
    from services import hash_mail
    session = session or db.session
    data = data if isinstance(data, dict) else {}
    key = str(data.get('template_key') or '')
    _check_template(key)
    lead = _email_lead(session, lead_id)
    to = (lead.get('email') or '').strip().lower()
    if not to or not _EMAIL_RE.match(to):
        raise PipelineError('This lead has no valid email address')
    ctx = _email_context(lead, actor, data)
    if key == 'lead.personal_note' and not (ctx['message'] and ctx['subject']):
        raise PipelineError('Write a subject and a message')
    subject = hash_mail.render(key, ctx, recipient=to).subject
    follow_up = _parse_dt(data.get('next_follow_up_at'), 'next_follow_up_at') if data.get('next_follow_up_at') else None
    try:
        hash_mail.send_template(key, [to], ctx, reply_to=ctx['sender_email'] or None, raise_errors=True)
    except Exception as exc:
        if has_app_context():
            current_app.logger.warning('lead_email_failed lead_id=%s template=%s exception_type=%s',
                                       lead_id, key, type(exc).__name__)
        current = _lock(session, lead_id)
        _apply_activity(session, lead_id, current, 'email', subject, 'failed', actor,
                        meta={'template_key': key})
        session.commit()
        raise PipelineError('The email could not be sent. Check Settings > System emails > Sender and try again.', 502)
    current = _lock(session, lead_id)
    _apply_activity(session, lead_id, current, 'email', subject, 'sent', actor, follow_up,
                    meta={'template_key': key})
    session.commit()
    return get_lead(lead_id, session)
