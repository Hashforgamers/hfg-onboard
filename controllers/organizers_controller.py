"""Super admin > Tournament hosts: onboard, verify and manage esports organizers, and
every tournament on Hash, run by a host or by a cafe.

hfg-dashboard-service owns organizers and their tournaments, so these routes forward to its /api/admin/organizers API
with the shared SUPER_ADMIN_API_KEY, like the delay strike rules. require_super_admin checks the member's role (money
changes need money.write, settings need settings.write, the rest cafes.write) and writes the audit log; the member's name is passed on as ``actor``.
"""
import os
import re

import requests
from flask import Blueprint, jsonify, request

from controllers.delay_strikes_controller import _actor, _dashboard_url
from controllers.super_admin_controller import require_super_admin
from services.circuit import circuit

organizers_bp = Blueprint('organizers', __name__)

TIMEOUT = 25
_UUID = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
# The only calls that may be forwarded.
ROUTES = [(re.compile(pattern + r'\Z'), methods) for pattern, methods in (
    (r'', {'GET', 'POST'}),
    (r'tournaments|money|disputes', {'GET'}),
    (rf'tournaments/{_UUID}', {'GET'}),
    (rf'tournaments/{_UUID}/(?:cancel|visibility)', {'POST'}),
    (r'settings', {'GET', 'PATCH'}),
    (rf'(?:disputes|refunds)/{_UUID}', {'POST'}),
    (r'\d{1,18}', {'GET', 'PATCH', 'DELETE'}),
    (r'\d{1,18}/decision', {'POST'}),
    (r'\d{1,18}/team', {'POST'}),
    (r'\d{1,18}/team/\d{1,18}', {'PATCH', 'DELETE'}),
    (rf'\d{{1,18}}/documents/{_UUID}(?:/open)?', {'POST'}),
    (r'\d{1,18}/payment-details', {'PUT'}),
    (rf'\d{{1,18}}/tournaments/{_UUID}/(?:cancel|visibility)', {'POST'}),
)]


def _fail(status, message):
    return jsonify(success=False, message=message), status


@organizers_bp.route('/admin/organizers', defaults={'path': ''}, methods=['GET', 'POST'])
@organizers_bp.route('/admin/organizers/<path:path>', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
@require_super_admin
def organizers(path):
    if not any(pattern.match(path) and request.method in methods for pattern, methods in ROUTES):
        return _fail(404, 'Not found')
    key = (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()
    if not key:
        return _fail(503, 'Tournament hosts are not configured: set SUPER_ADMIN_API_KEY on the onboarding and dashboard '
                          'services to the same value.')
    payload = None
    if request.method in {'POST', 'PUT', 'PATCH'}:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _fail(400, 'Supply a JSON object')
        payload = {**payload, 'actor': _actor()}
    params = {k: request.args[k][:80] for k in ('status', 'q', 'page', 'run_by', 'prize') if request.args.get(k)}
    try:
        with circuit(_dashboard_url()):
            response = requests.request(
                request.method, f"{_dashboard_url()}/api/admin/organizers{'/' + path if path else ''}", json=payload,
                params=params or None, headers={'x-admin-key': key}, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return _fail(503, 'Cannot reach the dashboard service. Check DASHBOARD_SERVICE_URL and service health, then retry.')
    if response.status_code in (401, 403):
        return _fail(503, 'The dashboard service rejected admin authentication. Configure matching SUPER_ADMIN_API_KEY '
                          'values on both services.')
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or response.status_code >= 500 or 300 <= response.status_code < 400 or (
            response.status_code == 404 and path in ('', 'tournaments')):
        return _fail(502, 'Tournament hosts need the latest dashboard service deploy and its SQL migration '
                          '(sql/20261228_host_platform.sql).')
    if response.status_code >= 400:
        message = body.get('message')
        return jsonify(success=False, message=message if isinstance(message, str) else 'Request was rejected.',
                       field=body.get('field'), code=body.get('code')), response.status_code
    return jsonify(body), response.status_code
