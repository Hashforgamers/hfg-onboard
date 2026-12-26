"""Super admin > cafe > Plan: the next subscription charge, moving its date, and sales discounts.

hfg-dashboard-service owns subscriptions and the Razorpay autopay, so these routes forward
to its /api/admin/subscriptions/* API with the shared SUPER_ADMIN_API_KEY. Changes need
money.write (see admin_auth.permission_for) and are written to the audit log by
require_super_admin.
"""
import os

import requests
from flask import Blueprint, jsonify, request

from controllers.delay_strikes_controller import _actor, _dashboard_url
from controllers.super_admin_controller import require_super_admin
from services.circuit import circuit

subscription_schedule_bp = Blueprint('subscription_schedule', __name__)

READ_TIMEOUT = 20
CHANGE_TIMEOUT = 60  # several Razorpay calls


def _fail(status, message):
    return jsonify(success=False, message=message), status


def forward(method, path, payload=None, timeout=READ_TIMEOUT):
    key = (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()
    try:
        with circuit(_dashboard_url()):
            response = requests.request(method, f'{_dashboard_url()}/api/admin/subscriptions{path}', json=payload,
                                        headers={'Content-Type': 'application/json', 'x-admin-key': key},
                                        timeout=timeout, allow_redirects=False)
    except requests.RequestException:
        return _fail(503, 'Cannot reach the dashboard service. Refresh to see what is saved, then retry.')
    if response.status_code in (401, 403, 503):
        return _fail(503, 'The dashboard service rejected admin authentication. Set the same SUPER_ADMIN_API_KEY on both services.')
    if response.status_code in (404, 405):
        return _fail(502, 'This needs the latest dashboard service deploy.')
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or response.status_code >= 500 or 300 <= response.status_code < 400:
        return _fail(502, 'The dashboard service returned an invalid response. Check its logs.')
    if response.status_code >= 400:
        message = body.get('message')
        return _fail(response.status_code, message if isinstance(message, str) else 'Request was rejected.')
    return jsonify(body), response.status_code


@subscription_schedule_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/schedule', methods=['GET'])
@require_super_admin
def read_schedule(vendor_id):
    return forward('GET', f'/cafes/{vendor_id}/schedule')


@subscription_schedule_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/schedule', methods=['POST'])
@require_super_admin
def change_schedule(vendor_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail(400, 'Supply a JSON object')
    return forward('POST', f'/cafes/{vendor_id}/schedule', {'date': data.get('date'), 'actor': _actor()}, CHANGE_TIMEOUT)


@subscription_schedule_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/schedule/withdraw', methods=['POST'])
@require_super_admin
def withdraw_schedule(vendor_id):
    return forward('POST', f'/cafes/{vendor_id}/schedule/withdraw', {'actor': _actor()}, CHANGE_TIMEOUT)


DISCOUNT_FIELDS = ('kind', 'percent', 'price', 'package_code', 'billing_cycle', 'payments', 'reason')


@subscription_schedule_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/discount', methods=['POST'])
@require_super_admin
def give_discount(vendor_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail(400, 'Supply a JSON object')
    payload = dict({field: data.get(field) for field in DISCOUNT_FIELDS}, actor=_actor())
    return forward('POST', f'/cafes/{vendor_id}/discount', payload, CHANGE_TIMEOUT)


@subscription_schedule_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/discount/approval', methods=['POST'])
@require_super_admin
def ask_discount_approval(vendor_id):
    return forward('POST', f'/cafes/{vendor_id}/discount/approval', {'actor': _actor()}, CHANGE_TIMEOUT)


@subscription_schedule_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/discount/remove', methods=['POST'])
@require_super_admin
def remove_discount(vendor_id):
    return forward('POST', f'/cafes/{vendor_id}/discount/remove', {'actor': _actor()}, CHANGE_TIMEOUT)
