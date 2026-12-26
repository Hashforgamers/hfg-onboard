"""Super admin > Session delay strikes.

A cafe whose gamer overstays can push the next booked gamer back a few minutes;
each push is a strike. hfg-dashboard-service enforces the rules (it owns the
session engine), so these routes forward to its /api/admin/delay-strikes/* API
with the shared SUPER_ADMIN_API_KEY, the same way the subscription catalog is
managed. require_super_admin checks the member's role (policy edits need
settings.write, forgiving a strike needs cafes.write; see admin_auth.permission_for)
and writes the audit log; the member's name is passed on as ``actor``.
"""
import os

import requests
from flask import Blueprint, jsonify, request

from controllers.super_admin_controller import current_admin, require_super_admin
from services.circuit import circuit

delay_strikes_bp = Blueprint('delay_strikes', __name__)

TIMEOUT = 20


def _dashboard_url():
    return (os.getenv('DASHBOARD_SERVICE_URL') or 'https://hfg-dashboard.onrender.com').rstrip('/')


def _actor():
    user = current_admin()
    if user:
        return (user.get('name') or user.get('email') or 'Hash admin')[:120]
    return (request.headers.get('x-admin-user') or 'Hash admin')[:120]


def forward(method, path, payload=None, params=None):
    """(status, body) from hfg-dashboard, with readable errors that never echo upstream internals."""
    key = (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()
    if not key:
        return 503, {'success': False, 'message': 'Delay strikes are not configured: set SUPER_ADMIN_API_KEY on the onboarding and dashboard services to the same value.'}
    try:
        with circuit(_dashboard_url()):
            response = requests.request(method, f'{_dashboard_url()}/api/admin/delay-strikes{path}', json=payload,
                                        params=params, headers={'Content-Type': 'application/json', 'x-admin-key': key},
                                        timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return 503, {'success': False, 'message': 'Cannot reach the dashboard service. Check DASHBOARD_SERVICE_URL and service health, then retry.'}
    if response.status_code in (401, 403):
        return 503, {'success': False, 'message': 'The dashboard service rejected admin authentication. Configure matching SUPER_ADMIN_API_KEY values on both services.'}
    if response.status_code == 503:
        return 503, {'success': False, 'message': 'The dashboard service is not ready for delay strikes: set SUPER_ADMIN_API_KEY there and apply sql/20261207_session_end_staff_decision.sql.'}
    if response.status_code == 404 and path in ('/policy', '/cafes'):
        return 502, {'success': False, 'message': 'Delay strikes need the latest dashboard service deploy and its SQL migration (sql/20261207_session_end_staff_decision.sql).'}
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or response.status_code >= 500 or 300 <= response.status_code < 400:
        return 502, {'success': False, 'message': 'The dashboard service returned an invalid response. Check its logs and database migration.'}
    if response.status_code >= 400:
        message = body.get('message') or body.get('error')
        return response.status_code, {'success': False, 'message': message if isinstance(message, str) else 'Request was rejected.'}
    return response.status_code, body


def _reply(result):
    status, body = result
    return jsonify(body), status


def _payload():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    data = dict(data)
    data['actor'] = _actor()
    return data


def _bad_body():
    return jsonify(success=False, message='Supply a JSON object'), 400


@delay_strikes_bp.route('/admin/delay-strikes/policy', methods=['GET'])
@require_super_admin
def read_policy():
    return _reply(forward('GET', '/policy'))


@delay_strikes_bp.route('/admin/delay-strikes/policy', methods=['PUT'])
@require_super_admin
def update_policy():
    data = _payload()
    return _reply(forward('PUT', '/policy', data)) if data is not None else _bad_body()


@delay_strikes_bp.route('/admin/delay-strikes/cafes', methods=['GET'])
@require_super_admin
def list_cafes():
    query = (request.args.get('q') or '').strip()[:80]
    return _reply(forward('GET', '/cafes', params={'q': query} if query else None))


@delay_strikes_bp.route('/admin/delay-strikes/cafes/<int:vendor_id>', methods=['GET'])
@require_super_admin
def cafe_detail(vendor_id):
    return _reply(forward('GET', f'/cafes/{vendor_id}'))


@delay_strikes_bp.route('/admin/delay-strikes/cafes/<int:vendor_id>/policy', methods=['PUT'])
@require_super_admin
def update_cafe_policy(vendor_id):
    data = _payload()
    return _reply(forward('PUT', f'/cafes/{vendor_id}/policy', data)) if data is not None else _bad_body()


@delay_strikes_bp.route('/admin/delay-strikes/cafes/<int:vendor_id>/policy', methods=['DELETE'])
@require_super_admin
def delete_cafe_policy(vendor_id):
    return _reply(forward('DELETE', f'/cafes/{vendor_id}/policy'))


@delay_strikes_bp.route('/admin/delay-strikes/strikes/<strike_id>/forgive', methods=['POST'])
@require_super_admin
def forgive_strike(strike_id):
    if not all(c.isalnum() or c == '-' for c in strike_id) or len(strike_id) > 36:
        return jsonify(success=False, message='Strike not found'), 404
    data = _payload()
    return _reply(forward('POST', f'/strikes/{strike_id}/forgive', data)) if data is not None else _bad_body()
