"""Super admin > Bookings and Offers: find a booking at any cafe, change its time or station, discard it, and
keep track of the refunds that still have to be sent. Also a cafe's WhatsApp message credits,
offers Hash runs across cafes in the app, and vouchers Hash gives to gamers.

hfg-booking owns bookings and credits (slots, refunds, passes, live updates to the cafe), so these
routes forward to its /api/admin/* API with the shared SUPER_ADMIN_API_KEY, like
cafe devices do with the dashboard service. Changes need cafes.write, refunds and credits need money.write
(see admin_auth.permission_for), and both are written to the audit log by require_super_admin.
"""
import os

import requests
from flask import Blueprint, jsonify, request

from controllers.delay_strikes_controller import _actor
from controllers.super_admin_controller import require_super_admin
from services.circuit import circuit

cafe_bookings_bp = Blueprint('cafe_bookings', __name__)

READ_TIMEOUT = 20
WRITE_TIMEOUT = 45


def _fail(status, message):
    return jsonify(success=False, message=message), status


def _booking_url():
    return (os.getenv('BOOKING_SERVICE_URL') or 'https://hfg-booking.onrender.com').rstrip('/')


def forward(method, path, params=None, payload=None, feature='Managing bookings needs'):
    key = (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()
    read = method == 'GET'
    try:
        with circuit(_booking_url()):
            response = requests.request(method, f'{_booking_url()}/api/admin/{path}', params=params, json=payload,
                                        headers={'Content-Type': 'application/json', 'x-admin-key': key},
                                        timeout=READ_TIMEOUT if read else WRITE_TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return _fail(503, 'Cannot reach the booking service. Try again in a minute.' if read else
                     'The booking service did not answer. Refresh to see if the change was saved before you retry.')
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code in (401, 403):
        return _fail(503, 'The booking service rejected admin authentication. Set the same SUPER_ADMIN_API_KEY on both services.')
    if response.status_code in (404, 405) and not (isinstance(body, dict) and body.get('code')):
        return _fail(502, f'{feature} the latest booking service deploy.')
    if not isinstance(body, dict) or response.status_code >= 500 or 300 <= response.status_code < 400:
        return _fail(502, 'The booking service could not complete this. Refresh to see the current state.')
    if response.status_code >= 400:
        message = body.get('message')
        return jsonify(success=False, code=body.get('code'), message=message if isinstance(message, str) else 'Request was rejected.'), response.status_code
    return jsonify(body), response.status_code


def _change(method, path, fields, **options):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail(400, 'Supply a JSON object')
    return forward(method, path, payload=dict({k: data[k] for k in fields if k in data}, actor=_actor()), **options)


def _params(*names):
    return {k: request.args[k][:80] for k in names if request.args.get(k)}


@cafe_bookings_bp.route('/admin/bookings', methods=['GET'])
@require_super_admin
def search_bookings():
    return forward('GET', 'bookings', params=_params('state', 'search', 'date', 'page'))


@cafe_bookings_bp.route('/admin/booking-refunds', methods=['GET'])
@require_super_admin
def list_refunds():
    return forward('GET', 'booking-refunds', params=_params('status', 'holder', 'search', 'page'))


@cafe_bookings_bp.route('/admin/booking-refunds/<int:refund_id>/sent', methods=['POST'])
@require_super_admin
def refund_sent(refund_id):
    return _change('POST', f'booking-refunds/{refund_id}/sent', ('reference',))


@cafe_bookings_bp.route('/admin/booking-refunds/<int:refund_id>/reopen', methods=['POST'])
@require_super_admin
def refund_reopen(refund_id):
    return _change('POST', f'booking-refunds/{refund_id}/reopen', ('reason',))


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings', methods=['GET'])
@require_super_admin
def list_bookings(vendor_id):
    return forward('GET', f'cafes/{vendor_id}/bookings', params=_params('view', 'search', 'date', 'page'))


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings/<int:booking_id>/options', methods=['GET'])
@require_super_admin
def booking_options(vendor_id, booking_id):
    params = {'refresh': '1'}  # skip the slot grid's short cache
    if request.args.get('date'):
        params['date'] = request.args['date']
    return forward('GET', f'cafes/{vendor_id}/bookings/{booking_id}/options', params=params)


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings/<int:booking_id>', methods=['PATCH'])
@require_super_admin
def change_booking(vendor_id, booking_id):
    return _change('PATCH', f'cafes/{vendor_id}/bookings/{booking_id}', ('slot_id', 'date', 'console_id'))


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/bookings/discard', methods=['POST'])
@require_super_admin
def discard_bookings(vendor_id):
    return _change('POST', f'cafes/{vendor_id}/bookings/discard', ('booking_ids', 'refund', 'reason'))


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/whatsapp-credits', methods=['GET'])
@require_super_admin
def whatsapp_credits(vendor_id):
    return forward('GET', f'cafes/{vendor_id}/whatsapp-credits', feature='WhatsApp credits need')


@cafe_bookings_bp.route('/admin/vendors/<int:vendor_id>/whatsapp-credits', methods=['POST'])
@require_super_admin
def add_whatsapp_credits(vendor_id):
    return _change('POST', f'cafes/{vendor_id}/whatsapp-credits', ('credits', 'idempotency_key'), feature='WhatsApp credits need')


# ---------- offers and vouchers run by Hash ----------

@cafe_bookings_bp.route('/admin/app-offers', methods=['GET'])
@require_super_admin
def app_offers():
    return forward('GET', 'app-offers', feature='Offers need')


@cafe_bookings_bp.route('/admin/app-offers', methods=['POST'])
@require_super_admin
def create_app_offer():
    return _change('POST', 'app-offers', ('vendor_ids', 'name', 'percent_off', 'starts_at', 'ends_at'), feature='Offers need')


@cafe_bookings_bp.route('/admin/app-offers/<int:run_id>/end', methods=['POST'])
@require_super_admin
def end_app_offer(run_id):
    return _change('POST', f'app-offers/{run_id}/end', ('vendor_id',), feature='Offers need')


@cafe_bookings_bp.route('/admin/vouchers', methods=['GET'])
@require_super_admin
def list_vouchers():
    return forward('GET', 'vouchers', params=_params('state', 'search', 'page'), feature='Vouchers need')


@cafe_bookings_bp.route('/admin/vouchers/gamers', methods=['GET'])
@require_super_admin
def voucher_gamers():
    return forward('GET', 'vouchers/gamers', params=_params('search'), feature='Vouchers need')


@cafe_bookings_bp.route('/admin/vouchers', methods=['POST'])
@require_super_admin
def give_vouchers():
    return _change('POST', 'vouchers', ('user_ids', 'discount_percentage', 'reason'), feature='Vouchers need')


@cafe_bookings_bp.route('/admin/vouchers/<int:voucher_id>/cancel', methods=['POST'])
@require_super_admin
def cancel_voucher(voucher_id):
    return _change('POST', f'vouchers/{voucher_id}/cancel', (), feature='Vouchers need')
