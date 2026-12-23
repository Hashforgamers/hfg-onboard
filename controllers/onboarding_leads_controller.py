"""Onboarding leads: public autosave from the self-onboarding form, admin follow-up views."""
import json
import threading

from flask import Blueprint, current_app, jsonify, request

from controllers.super_admin_controller import current_admin, require_super_admin
from db.extensions import db, redis_client
from services import lead_pipeline as pipeline
from services import onboarding_leads as leads

onboarding_leads_bp = Blueprint('onboarding_leads', __name__)
# The console asks for the list and the numbers at the same time: the second request waits for
# the first one's sync, so both show cafes that have just moved.
_sync_lock = threading.Lock()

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


# --- super admin: conversion pipeline --------------------------------------------------------
# Writes need the cafes.write permission (admin_auth.permission_for); reads and the email
# preview are open to every signed-in team member.

def _actor():
    return pipeline.actor_from(current_admin(), request.headers.get('x-admin-user'))


def _pipeline_guard():
    if not pipeline.pipeline_ready():
        return jsonify(success=False, code='migration_required', message=pipeline.NOT_READY_MESSAGE), 503
    return None


def _run(fn):
    try:
        return fn()
    except pipeline.PipelineError as exc:
        db.session.rollback()
        return jsonify(success=False, message=str(exc)), exc.status


def _sync_quietly():
    try:
        with _sync_lock:
            pipeline.sync_conversions()
            pipeline.sync_paid()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning('lead_conversion_sync_failed exception_type=%s', type(exc).__name__)


@onboarding_leads_bp.route('/admin/onboarding-leads', methods=['GET'])
@require_super_admin
def list_onboarding_leads():
    blocked = _pipeline_guard()
    if blocked:
        return blocked
    filters, error = pipeline.parse_filters(request.args, _actor()['email'])
    if error:
        return jsonify(success=False, message=error), 400
    _sync_quietly()
    return jsonify(success=True, **pipeline.list_leads(filters)), 200


@onboarding_leads_bp.route('/admin/onboarding-leads/stats', methods=['GET'])
@require_super_admin
def onboarding_lead_stats():
    blocked = _pipeline_guard()
    if blocked:
        return blocked
    filters, error = pipeline.parse_filters(request.args, _actor()['email'])
    if error:
        return jsonify(success=False, message=error), 400
    _sync_quietly()
    return jsonify(success=True, **pipeline.stats(filters)), 200


@onboarding_leads_bp.route('/admin/onboarding-leads/owners', methods=['GET'])
@require_super_admin
def onboarding_lead_owners():
    return jsonify(success=True, owners=pipeline.list_owners(), me=_actor()), 200


@onboarding_leads_bp.route('/admin/onboarding-leads/email-templates', methods=['GET'])
@require_super_admin
def onboarding_lead_email_templates():
    return jsonify(success=True, templates=pipeline.list_email_templates()), 200


@onboarding_leads_bp.route('/admin/onboarding-leads/<int:lead_id>', methods=['GET'])
@require_super_admin
def get_onboarding_lead(lead_id):
    blocked = _pipeline_guard()
    if blocked:
        return blocked
    lead = pipeline.get_lead(lead_id)
    if not lead:
        return jsonify(success=False, message='Lead not found'), 404
    return jsonify(success=True, lead=lead), 200


@onboarding_leads_bp.route('/admin/onboarding-leads/<int:lead_id>', methods=['PATCH'])
@require_super_admin
def update_onboarding_lead(lead_id):
    blocked = _pipeline_guard()
    if blocked:
        return blocked
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, lead=pipeline.update_lead(lead_id, data, _actor())), 200))


@onboarding_leads_bp.route('/admin/onboarding-leads/<int:lead_id>/activities', methods=['POST'])
@require_super_admin
def add_onboarding_lead_activity(lead_id):
    blocked = _pipeline_guard()
    if blocked:
        return blocked
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, lead=pipeline.add_activity(lead_id, data, _actor())), 201))


@onboarding_leads_bp.route('/admin/onboarding-leads/<int:lead_id>/email/preview', methods=['POST'])
@require_super_admin
def preview_onboarding_lead_email(lead_id):
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, **pipeline.preview_email(lead_id, data, _actor())), 200))


@onboarding_leads_bp.route('/admin/onboarding-leads/<int:lead_id>/email', methods=['POST'])
@require_super_admin
def send_onboarding_lead_email(lead_id):
    blocked = _pipeline_guard()
    if blocked:
        return blocked
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, lead=pipeline.send_email(lead_id, data, _actor())), 200))
