"""Onboarding leads: public autosave from the self-onboarding form, admin follow-up views."""
import json

from flask import Blueprint, current_app, jsonify, request

from controllers.super_admin_controller import require_super_admin
from db.extensions import db, redis_client
from services import onboarding_leads as leads

onboarding_leads_bp = Blueprint('onboarding_leads', __name__)

RATE_LIMIT_PER_WINDOW = 120
RATE_LIMIT_WINDOW_SECONDS = 600


def _rate_limited(ip):
    """Fixed-window limit per client IP. Fails open: autosave must never be blocked by Redis."""
    key = f'onboarding_leads:rl:{ip or "unknown"}'
    try:
        count = redis_client.incr(key)
        if count == 1:
            redis_client.expire(key, RATE_LIMIT_WINDOW_SECONDS)
        return count > RATE_LIMIT_PER_WINDOW
    except Exception:
        return False


@onboarding_leads_bp.route('/onboarding/leads/upsert', methods=['POST'])
def upsert_onboarding_lead():
    # Accepts text/plain too, so the form can use navigator.sendBeacon without a CORS preflight.
    if (request.content_length or 0) > leads.MAX_BODY_BYTES:
        return jsonify(success=False, message='Payload too large'), 413
    raw = request.get_data(cache=False, as_text=False)
    if len(raw) > leads.MAX_BODY_BYTES:
        return jsonify(success=False, message='Payload too large'), 413
    if _rate_limited(request.remote_addr):
        response = jsonify(success=False, message='Too many requests')
        response.headers['Retry-After'] = str(RATE_LIMIT_WINDOW_SECONDS)
        return response, 429
    try:
        data = json.loads(raw.decode('utf-8') or '{}')
    except (UnicodeDecodeError, ValueError):
        return jsonify(success=False, message='Invalid JSON'), 400

    values, error = leads.validate_upsert(data, request.headers.get('User-Agent', ''))
    if error:
        return jsonify(success=False, message=error), 400
    try:
        status = leads.upsert_lead(values)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error('onboarding_lead_upsert_failed exception_type=%s', type(exc).__name__)
        return jsonify(success=False, message='Could not save progress'), 500
    # No lead data is echoed back to the public caller.
    return jsonify(success=True, status=status), 200


@onboarding_leads_bp.route('/admin/onboarding-leads', methods=['GET'])
@require_super_admin
def list_onboarding_leads():
    filters, error = leads.parse_list_filters(request.args)
    if error:
        return jsonify(success=False, message=error), 400
    return jsonify(success=True, **leads.list_leads(filters)), 200


@onboarding_leads_bp.route('/admin/onboarding-leads/<int:lead_id>', methods=['GET'])
@require_super_admin
def get_onboarding_lead(lead_id):
    lead = leads.get_lead(lead_id)
    if not lead:
        return jsonify(success=False, message='Lead not found'), 404
    return jsonify(success=True, lead=lead), 200


@onboarding_leads_bp.route('/admin/onboarding-leads/<int:lead_id>', methods=['PATCH'])
@require_super_admin
def update_onboarding_lead(lead_id):
    lead, error = leads.update_lead(lead_id, request.get_json(silent=True))
    if error == 'not_found':
        return jsonify(success=False, message='Lead not found'), 404
    if error:
        return jsonify(success=False, message=error), 400
    return jsonify(success=True, lead=lead), 200
