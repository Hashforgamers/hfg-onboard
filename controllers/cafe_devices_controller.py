"""Super admin > cafe > Devices: see a cafe's linked kiosk PCs and PS TVs and unlink them.

hfg-dashboard-service owns device links (it also tells the TV, checks for running
sessions and refreshes the cafe's dashboard), so these routes forward to its
/api/admin/devices/* API with the shared SUPER_ADMIN_API_KEY, like the delay strike
rules. Unlinking needs cafes.write (see admin_auth.permission_for) and is written to the
audit log by require_super_admin.
"""
import os

import requests
from flask import Blueprint, jsonify, request

from controllers.delay_strikes_controller import _actor, _dashboard_url
from controllers.super_admin_controller import require_super_admin
from services.circuit import circuit

cafe_devices_bp = Blueprint('cafe_devices', __name__)

READ_TIMEOUT = 20
UNLINK_TIMEOUT = 60  # every device of a big cafe, one commit each


def _fail(status, message):
    return jsonify(success=False, message=message), status


def forward(method, path, payload=None, timeout=READ_TIMEOUT):
    key = (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()
    try:
        with circuit(_dashboard_url()):
            response = requests.request(method, f'{_dashboard_url()}/api/admin/devices{path}', json=payload,
                                        headers={'Content-Type': 'application/json', 'x-admin-key': key},
                                        timeout=timeout, allow_redirects=False)
    except requests.RequestException:
        return _fail(503, 'Cannot reach the dashboard service. Refresh the list to see what is still linked, then retry.')
    if response.status_code in (401, 403, 503):
        return _fail(503, 'The dashboard service rejected admin authentication. Set the same SUPER_ADMIN_API_KEY on both services.')
    if response.status_code in (404, 405):
        return _fail(502, 'Device unlinking needs the latest dashboard service deploy.')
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


@cafe_devices_bp.route('/admin/vendors/<int:vendor_id>/devices', methods=['GET'])
@require_super_admin
def list_devices(vendor_id):
    return forward('GET', f'/cafes/{vendor_id}')


@cafe_devices_bp.route('/admin/vendors/<int:vendor_id>/devices/unlink', methods=['POST'])
@require_super_admin
def unlink_devices(vendor_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail(400, 'Supply a JSON object')
    payload = {key: data[key] for key in ('console_ids', 'all') if key in data}
    return forward('POST', f'/cafes/{vendor_id}/unlink', dict(payload, actor=_actor()), UNLINK_TIMEOUT)
