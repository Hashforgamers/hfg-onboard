"""Leads from the cafe self-onboarding form, including partly filled forms.

The public form autosaves through ``upsert_lead``; the super-admin console lists
and updates leads. Sensitive values are never stored: ``clean_fields`` drops
OTPs, tokens, passwords, ID/registration/tax numbers and bank details at any
depth, so only presence flags sent by the form remain.
"""
import json
import re
import uuid
from datetime import date

from sqlalchemy import text

from db.extensions import db

PUBLIC_STATUSES = ('in_progress', 'submitted')
STATUSES = ('in_progress', 'submitted', 'converted', 'contacted', 'not_interested')
MAX_BODY_BYTES = 32 * 1024
MAX_FIELDS_BYTES = 16 * 1024
MAX_STEP_INDEX = 20

# Substrings of keys that must never be stored (case-insensitive, "_" and "-" ignored).
_SENSITIVE_KEY_PARTS = (
    'otp', 'password', 'passwd', 'secret', 'token', 'cvv',
    'accountnumber', 'accountno', 'bankaccount', 'ifsc', 'iban',
    'proofnumber', 'registrationnumber', 'taxid', 'gstin', 'gstnumber',
    'aadhaar', 'aadhar', 'passport',
)
_SENSITIVE_KEYS = {'pin', 'cafepin', 'vendorpin', 'pan', 'panno', 'pannumber', 'pancard',
                   'file', 'files', 'document', 'documents'}
# Presence flags the form sends instead of sensitive values (e.g. has_tax_id).
_ALLOWED_FLAG_PREFIXES = ('has_', 'documents_attached')

_TOP_LEVEL_LIMITS = {
    'contact_name': 120,
    'email': 254,
    'phone': 20,
    'cafe_name': 160,
    'city': 80,
    'last_step_name': 60,
    'utm_source': 120,
    'utm_medium': 120,
    'utm_campaign': 160,
    'referrer': 500,
}

_STATUS_RANK_SQL = """(CASE {col} WHEN 'in_progress' THEN 0 WHEN 'contacted' THEN 1
    WHEN 'not_interested' THEN 1 WHEN 'submitted' THEN 2 WHEN 'converted' THEN 3 ELSE 0 END)"""


def _normalized_key(key):
    return re.sub(r'[^a-z0-9]', '', str(key).lower())


def _is_sensitive_key(key):
    raw = str(key).lower()
    if raw.startswith(_ALLOWED_FLAG_PREFIXES):
        return False
    normalized = _normalized_key(key)
    return normalized in _SENSITIVE_KEYS or any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def clean_fields(value, depth=0):
    """Return a JSON-safe copy without sensitive keys; strings capped at 1000 chars."""
    if depth > 4:
        return None
    if isinstance(value, dict):
        cleaned = {}
        for key, item in list(value.items())[:100]:
            if not isinstance(key, str) or len(key) > 60 or _is_sensitive_key(key):
                continue
            if key.lower().startswith(_ALLOWED_FLAG_PREFIXES) and isinstance(item, dict):
                # Presence flags: keep booleans only, whatever the (document) key names.
                cleaned[key] = {k: v for k, v in list(item.items())[:20]
                                if isinstance(k, str) and len(k) <= 60 and isinstance(v, bool)}
                continue
            item = clean_fields(item, depth + 1)
            if item is not None:
                cleaned[key] = item
        return cleaned
    if isinstance(value, list):
        return [item for item in (clean_fields(v, depth + 1) for v in value[:50]) if item is not None]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if abs(value) < 1e12 else None
    if isinstance(value, str):
        return value.strip()[:1000]
    return None


def _clip(value, limit):
    if value is None:
        return None
    value = str(value).strip()
    return value[:limit] or None


def _step(value):
    try:
        return max(0, min(MAX_STEP_INDEX, int(value)))
    except (TypeError, ValueError):
        return 0


def validate_upsert(data, user_agent=''):
    """Validate a public autosave body. Returns (values, error)."""
    if not isinstance(data, dict):
        return None, 'Body must be a JSON object'
    try:
        lead_session_id = str(uuid.UUID(str(data.get('lead_session_id') or '')))
    except ValueError:
        return None, 'lead_session_id must be a UUID'

    values = {key: _clip(data.get(key), limit) for key, limit in _TOP_LEVEL_LIMITS.items()}
    if values['email']:
        values['email'] = values['email'].lower()
    if values['phone']:
        values['phone'] = re.sub(r'[^0-9+]', '', values['phone'])[:20] or None
    if not (values['contact_name'] or values['email'] or values['phone']):
        return None, 'At least one contact field (name, email or phone) is required'

    status = str(data.get('status') or 'in_progress').strip().lower()
    if status not in PUBLIC_STATUSES:
        return None, 'Invalid status'

    fields = clean_fields(data.get('fields') or {})
    if not isinstance(fields, dict):
        return None, 'fields must be an object'
    encoded_fields = json.dumps(fields, separators=(',', ':'))
    if len(encoded_fields.encode('utf-8')) > MAX_FIELDS_BYTES:
        return None, 'fields is too large'

    vendor_id = data.get('vendor_id')
    try:
        vendor_id = int(vendor_id) if vendor_id not in (None, '') else None
    except (TypeError, ValueError):
        vendor_id = None
    if vendor_id is not None and vendor_id <= 0:
        vendor_id = None

    last_step_index = _step(data.get('last_step_index'))
    try:
        total_steps = max(1, min(MAX_STEP_INDEX, int(data.get('total_steps') or 5)))
    except (TypeError, ValueError):
        total_steps = 5
    values.update(
        lead_session_id=lead_session_id,
        status=status,
        fields=encoded_fields,
        vendor_id=vendor_id,
        last_step_index=last_step_index,
        max_step_reached=max(last_step_index, _step(data.get('max_step_reached'))),
        total_steps=total_steps,
        user_agent=_clip(user_agent, 400),
    )
    return values, None


_LOCKED = "onboarding_leads.status IN ('submitted', 'converted')"

# Parameters used more than once are CAST so psycopg 3 (one server-side parameter per
# name) deduces a single type; production uses psycopg 3.
UPSERT_SQL = f"""
INSERT INTO onboarding_leads (
    lead_session_id, contact_name, email, phone, cafe_name, city, fields,
    last_step_index, last_step_name, max_step_reached, total_steps, status,
    utm_source, utm_medium, utm_campaign, referrer, user_agent, vendor_id, submitted_at
) VALUES (
    CAST(:lead_session_id AS uuid), :contact_name, :email, :phone, :cafe_name, :city, CAST(:fields AS jsonb),
    :last_step_index, :last_step_name, :max_step_reached, :total_steps, CAST(:status AS varchar),
    :utm_source, :utm_medium, :utm_campaign, :referrer, :user_agent,
    (SELECT id FROM vendors WHERE id = CAST(:vendor_id AS integer)),
    CASE WHEN CAST(:status AS varchar) = 'submitted' THEN now() END
)
ON CONFLICT (lead_session_id) DO UPDATE SET
    contact_name = CASE WHEN {_LOCKED} THEN onboarding_leads.contact_name
        ELSE COALESCE(EXCLUDED.contact_name, onboarding_leads.contact_name) END,
    email = CASE WHEN {_LOCKED} THEN onboarding_leads.email
        ELSE COALESCE(EXCLUDED.email, onboarding_leads.email) END,
    phone = CASE WHEN {_LOCKED} THEN onboarding_leads.phone
        ELSE COALESCE(EXCLUDED.phone, onboarding_leads.phone) END,
    cafe_name = CASE WHEN {_LOCKED} THEN onboarding_leads.cafe_name
        ELSE COALESCE(EXCLUDED.cafe_name, onboarding_leads.cafe_name) END,
    city = CASE WHEN {_LOCKED} THEN onboarding_leads.city
        ELSE COALESCE(EXCLUDED.city, onboarding_leads.city) END,
    fields = CASE WHEN {_LOCKED} THEN onboarding_leads.fields
        ELSE onboarding_leads.fields || EXCLUDED.fields END,
    last_step_index = CASE WHEN {_LOCKED} THEN onboarding_leads.last_step_index
        ELSE EXCLUDED.last_step_index END,
    last_step_name = CASE WHEN {_LOCKED} THEN onboarding_leads.last_step_name
        ELSE COALESCE(EXCLUDED.last_step_name, onboarding_leads.last_step_name) END,
    max_step_reached = GREATEST(onboarding_leads.max_step_reached, EXCLUDED.max_step_reached),
    total_steps = EXCLUDED.total_steps,
    -- Public saves only move a lead forward (never downgrade status).
    status = CASE WHEN {_STATUS_RANK_SQL.format(col='EXCLUDED.status')} > {_STATUS_RANK_SQL.format(col='onboarding_leads.status')}
        THEN EXCLUDED.status ELSE onboarding_leads.status END,
    submitted_at = COALESCE(onboarding_leads.submitted_at, EXCLUDED.submitted_at),
    vendor_id = COALESCE(onboarding_leads.vendor_id, EXCLUDED.vendor_id),
    -- First touch attribution is kept.
    utm_source = COALESCE(onboarding_leads.utm_source, EXCLUDED.utm_source),
    utm_medium = COALESCE(onboarding_leads.utm_medium, EXCLUDED.utm_medium),
    utm_campaign = COALESCE(onboarding_leads.utm_campaign, EXCLUDED.utm_campaign),
    referrer = COALESCE(onboarding_leads.referrer, EXCLUDED.referrer),
    user_agent = COALESCE(onboarding_leads.user_agent, EXCLUDED.user_agent),
    updated_at = now()
RETURNING status
"""

def upsert_lead(values, session=None):
    session = session or db.session
    status = session.execute(text(UPSERT_SQL), values).scalar_one()
    return status


def link_submitted_lead(lead_session_id, vendor_id, engine=None):
    """Best-effort server-side link of a lead to the vendor created by /api/onboard."""
    try:
        lead_session_id = str(uuid.UUID(str(lead_session_id or '')))
    except ValueError:
        return False
    engine = engine or db.engine
    with engine.begin() as conn:
        result = conn.execute(text(f"""
            UPDATE onboarding_leads SET
                vendor_id = COALESCE(vendor_id, CAST(:vendor_id AS integer)),
                status = CASE WHEN {_STATUS_RANK_SQL.format(col='status')} < 2 THEN 'submitted' ELSE status END,
                submitted_at = COALESCE(submitted_at, now()),
                updated_at = now()
            WHERE lead_session_id = CAST(:lead AS uuid)
        """), {'vendor_id': int(vendor_id), 'lead': lead_session_id})
    return result.rowcount > 0


_LIST_COLUMNS = """id, lead_session_id::text AS lead_session_id, contact_name, email, phone, cafe_name, city,
    last_step_index, last_step_name, max_step_reached, total_steps, status,
    utm_source, utm_medium, utm_campaign, referrer, vendor_id, contacted_at, submitted_at,
    created_at, updated_at"""


def _iso(value):
    return value.isoformat() if hasattr(value, 'isoformat') else value


def _row(mapping):
    return {key: _iso(value) for key, value in dict(mapping).items()}


def parse_list_filters(args):
    """Validate list query params. Returns (filters, error)."""
    filters = {}
    status = (args.get('status') or '').strip().lower()
    if status:
        if status not in STATUSES:
            return None, 'Invalid status'
        filters['status'] = status
    step = (args.get('step') or '').strip()
    if step:
        try:
            filters['step'] = _step(step)
        except ValueError:
            return None, 'step must be an integer'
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
    try:
        filters['page'] = max(1, int(args.get('page', 1)))
        filters['per_page'] = min(100, max(1, int(args.get('per_page', 50))))
    except ValueError:
        return None, 'Invalid page/per_page'
    return filters, None


def _where(filters, include_status_step=True):
    clauses, params = [], {}
    if include_status_step and 'status' in filters:
        clauses.append('status = :status')
        params['status'] = filters['status']
    if include_status_step and 'step' in filters:
        clauses.append('max_step_reached = :step')
        params['step'] = filters['step']
    if 'date_from' in filters:
        clauses.append("created_at >= CAST(:date_from AS date)")
        params['date_from'] = filters['date_from'].isoformat()
    if 'date_to' in filters:
        clauses.append("created_at < CAST(:date_to AS date) + 1")
        params['date_to'] = filters['date_to'].isoformat()
    if 'search' in filters:
        escaped = re.sub(r'([\\%_])', r'\\\1', filters['search'])
        clauses.append("""(contact_name ILIKE :search OR email ILIKE :search OR phone ILIKE :search
            OR cafe_name ILIKE :search OR city ILIKE :search)""")
        params['search'] = f'%{escaped}%'
    return (' WHERE ' + ' AND '.join(clauses)) if clauses else '', params


def list_leads(filters, session=None):
    session = session or db.session
    where, params = _where(filters)
    params.update(limit=filters['per_page'], offset=(filters['page'] - 1) * filters['per_page'])
    rows = session.execute(text(
        f'SELECT {_LIST_COLUMNS} FROM onboarding_leads{where} '
        'ORDER BY updated_at DESC, id DESC LIMIT :limit OFFSET :offset'
    ), params).mappings().all()
    total = session.execute(text(f'SELECT count(*) FROM onboarding_leads{where}'), params).scalar_one()

    # Funnel summary honours date/search filters but not status/step, so it shows the whole funnel.
    summary_where, summary_params = _where(filters, include_status_step=False)
    by_step = session.execute(text(
        f'SELECT max_step_reached AS step, count(*) AS count FROM onboarding_leads{summary_where} '
        'GROUP BY max_step_reached ORDER BY max_step_reached'
    ), summary_params).mappings().all()
    by_status = session.execute(text(
        f'SELECT status, count(*) AS count FROM onboarding_leads{summary_where} GROUP BY status'
    ), summary_params).mappings().all()
    return {
        'leads': [_row(row) for row in rows],
        'total': int(total),
        'page': filters['page'],
        'per_page': filters['per_page'],
        'summary': {
            'by_max_step': [{'step': int(r['step']), 'count': int(r['count'])} for r in by_step],
            'by_status': {r['status']: int(r['count']) for r in by_status},
            'total': sum(int(r['count']) for r in by_status),
        },
    }


def get_lead(lead_id, session=None):
    session = session or db.session
    row = session.execute(text(
        f'SELECT {_LIST_COLUMNS}, fields, notes, user_agent FROM onboarding_leads WHERE id = :id'
    ), {'id': lead_id}).mappings().first()
    return _row(row) if row else None


def update_lead(lead_id, data, session=None):
    """Admin update of status and/or notes. Returns (lead, error)."""
    session = session or db.session
    if not isinstance(data, dict):
        return None, 'Body must be a JSON object'
    sets, params = [], {'id': lead_id}
    if 'status' in data:
        status = str(data.get('status') or '').strip().lower()
        if status not in STATUSES:
            return None, 'Invalid status'
        # Explicit casts: psycopg 3 binds a repeated name as one typed parameter.
        sets.append('status = CAST(:status AS varchar)')
        sets.append("contacted_at = CASE WHEN CAST(:status AS varchar) = 'contacted' THEN now() ELSE contacted_at END")
        sets.append("submitted_at = CASE WHEN CAST(:status AS varchar) IN ('submitted', 'converted') "
                    "THEN COALESCE(submitted_at, now()) ELSE submitted_at END")
        params['status'] = status
    if 'notes' in data:
        notes = str(data.get('notes') or '')
        if len(notes) > 5000:
            return None, 'Notes can be up to 5000 characters'
        sets.append('notes = :notes')
        params['notes'] = notes
    if not sets:
        return None, 'Nothing to update'
    # updated_at tracks the owner's form activity, so admin edits leave it alone.
    updated = session.execute(text(
        f"UPDATE onboarding_leads SET {', '.join(sets)} WHERE id = :id RETURNING id"
    ), params).scalar()
    if not updated:
        session.rollback()
        return None, 'not_found'
    session.commit()
    return get_lead(lead_id, session), None
