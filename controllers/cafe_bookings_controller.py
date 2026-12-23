"""Super admin > cafe > Bookings: list a cafe's bookings, change their time or station, discard them.

hfg-booking owns bookings (slots, refunds, passes, live updates to the cafe), so these
routes forward to its /api/admin/cafes/* API with the shared SUPER_ADMIN_API_KEY, like
cafe devices do with the dashboard service. Changes need cafes.write (see
admin_auth.permission_for) and are written to the audit log by require_super_admin.
"""
import os

import requests
from flask import Blueprint, jsonify, request

from controllers.delay_strikes_controller import _actor
from controllers.super_admin_controller import require_super_admin

cafe_bookings_bp = Blueprint('cafe_bookings', __name__)

READ_TIMEOUT = 20
WRITE_TIMEOUT = 45


def _fail(status, message):
    return jsonify(success=False, message=message), status


def _booking_url():
    return (os.getenv('BOOKING_SERVICE_URL') or 'https://hfg-booking.onrender.com').rstrip('/')


def forward(method, vendor_id, path='', params=None, payload=None):
    key = (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()
    read = method == 'GET'
    try:
        response = requests.request(method, f'{_booking_url()}/api/admin/cafes/{vendor_id}/bookings{path}', params=params, json=payload,
                                    headers={'Content-Type': 'application/json', 'x-admin-key': key},
                                    timeout=READ_TIMEOUT if read else WRITE_TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return _fail(503, 'Cannot reach the booking service. Try again in a minute.' if read else
                     'The booking service did not answer. Refresh the list to see if the change was saved before you retry.')
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code in (401, 403):
        return _fail(503, 'The booking service rejected admin authentication. Set the same SUPER_ADMIN_API_KEY on both services.')
    if response.status_code in (404, 405) and not (isinstance(body, dict) and body.get('code')):
        return _fail(502, 'Managing bookings needs the latest booking service deploy.')
    if not isinstance(body, dict) or response.status_code >= 500 or 300 <= response.status_code < 400:
        return _fail(502, 'The booking service could not complete this. Refresh the list to see the current bookings.')
    if response.status_code >= 400:
        message = body.get('message')
        return jsonify(success=False, code=body.get('code'), message=message if isinstance(message, str) else 'Request was rejected.'), response.status_code
    return jsonify(body), response.status_code


def _change(method, vendor_id, path, fields):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail(400, 'Supply a JSON object')
    return forward(method, vendor_id, path, payload=dict({k: data[k] for k in fields if k in data}, actor=_actor()))


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings', methods=['GET'])
@require_super_admin
def list_bookings(vendor_id):
    return forward('GET', vendor_id, params={k: request.args[k] for k in ('view', 'search', 'date', 'page') if request.args.get(k)})


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings/<int:booking_id>/options', methods=['GET'])
@require_super_admin
def booking_options(vendor_id, booking_id):
    params = {'refresh': '1'}  # skip the slot grid's short cache
    if request.args.get('date'):
        params['date'] = request.args['date']
    return forward('GET', vendor_id, f'/{booking_id}/options', params=params)


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings/<int:booking_id>', methods=['PATCH'])
@require_super_admin
def change_booking(vendor_id, booking_id):
    return _change('PATCH', vendor_id, f'/{booking_id}', ('slot_id', 'date', 'console_id'))


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings/discard', methods=['POST'])
@require_super_admin
def discard_bookings(vendor_id):
    return _change('POST', vendor_id, '/discard', ('booking_ids', 'refund', 'reason'))
