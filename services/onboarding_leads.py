"""Leads from the cafe self-onboarding form, including partly filled forms.

The public form autosaves through ``upsert_lead``; the super-admin console works
leads through the conversion pipeline in services/lead_pipeline.py. Sensitive values are never stored: ``clean_fields`` drops
OTPs, tokens, passwords, ID/registration/tax numbers and bank details at any
depth, so only presence flags sent by the form remain.
"""
import json
import re
import uuid

from sqlalchemy import text

from db.extensions import db

PUBLIC_STATUSES = ('in_progress', 'submitted')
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
    -- A lead that started on the old 5-step form and continues on the 3-step form
    -- has its old step mapped first (old step 3 "Amenities & documents" was removed).
    max_step_reached = GREATEST(CASE WHEN onboarding_leads.total_steps = 5 AND EXCLUDED.total_steps <> 5
            AND onboarding_leads.max_step_reached >= 3 THEN onboarding_leads.max_step_reached - 1
            ELSE onboarding_leads.max_step_reached END, EXCLUDED.max_step_reached),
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
        if result.rowcount > 0:
            from services import lead_pipeline
            if lead_pipeline.pipeline_ready(conn):
                # A cafe was created from this lead: it is converted in the sales pipeline.
                lead_pipeline.convert_linked_lead(conn, lead_session_id, vendor_id)
    return result.rowcount > 0


# Admin list/detail/update of leads lives in services/lead_pipeline.py.
