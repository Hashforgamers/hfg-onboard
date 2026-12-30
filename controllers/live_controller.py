"""Super admin > Streaming: who is live in the Hash app, and the rules for going live.

hfg-user-onboard holds the app's Firebase credentials, so these routes forward to its
/api/admin/live API with the shared SUPER_ADMIN_API_KEY. require_super_admin checks the
member's role and areas (rules need settings.write, the rest cafes.write) and writes the audit
log; the member is passed on as ``actor``.
"""
import os
import re

import requests
from flask import Blueprint, jsonify, request

from controllers.delay_strikes_controller import _actor
from controllers.super_admin_controller import require_super_admin
from services.circuit import circuit

live_bp = Blueprint('live', __name__)

TIMEOUT = 25
_ID = '[A-Za-z0-9_-]{1,128}'
# The only calls that may be forwarded.
ROUTES = [(re.compile(pattern + r'\Z'), method) for pattern, method in (
    (r'', 'GET'),
    (r'stats', 'GET'),
    (r'settings', 'PATCH'),
    (rf'streams/{_ID}', 'GET'),
    (rf'streams/{_ID}/(?:end|visibility)', 'POST'),
    (rf'streams/{_ID}/messages/{_ID}/delete', 'POST'),
    (rf'scheduled/{_ID}/cancel', 'POST'),
    (rf'hosts/{_ID}/(?:block|unblock)', 'POST'),
)]


def _fail(status, message):
    return jsonify(success=False, message=message), status


def _url():
    return (os.getenv('USER_ONBOARD_BACKEND_URL') or 'https://hfg-user-onboard.onrender.com').rstrip('/')


@live_bp.route('/admin/live', defaults={'path': ''}, methods=['GET'])
@live_bp.route('/admin/live/<path:path>', methods=['GET', 'POST', 'PATCH'])
@require_super_admin
def live(path):
    if not any(pattern.match(path) and request.method == method for pattern, method in ROUTES):
        return _fail(404, 'Not found')
    payload = None
    if request.method != 'GET':
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _fail(400, 'Supply a JSON object')
        payload = {**payload, 'actor': _actor()}
    try:
        with circuit(_url()):
            response = requests.request(
                request.method, f"{_url()}/api/admin/live{'/' + path if path else ''}", json=payload,
                headers={'x-admin-key': (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()}, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return _fail(503, 'Cannot reach the Hash app service. Refresh to see the current state, then try again.')
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code in (401, 403):
        return _fail(503, 'The Hash app service rejected admin authentication. Set the same SUPER_ADMIN_API_KEY on both services.')
    if response.status_code in (404, 405) and not (isinstance(body, dict) and body.get('code') == 'live'):
        return _fail(502, 'Streaming needs the latest hfg-user-onboard deploy.')
    if not isinstance(body, dict) or response.status_code >= 500 or 300 <= response.status_code < 400:
        return _fail(502, 'Hash Live could not be reached. Try again in a minute.')
    if response.status_code >= 400:
        message = body.get('message')
        return _fail(response.status_code, message if isinstance(message, str) else 'Request was rejected.')
    return jsonify(body), response.status_code
