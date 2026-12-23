"""Super admin > Cafes > Win-back: bring back cafes that left the Hash app.

Writes need the cafes.write permission (admin_auth.permission_for); reads and email
previews are open to every signed-in team member.
"""
import threading

from flask import Blueprint, current_app, jsonify, request

from controllers.super_admin_controller import current_admin, require_super_admin
from db.extensions import db
from services import cafe_winback as winback
from services import lead_pipeline as pipeline

cafe_winback_bp = Blueprint('cafe_winback', __name__)
# The console asks for the list and the numbers at the same time: the second request waits for
# the first one's sync, so both show cafes that have just moved.
_sync_lock = threading.Lock()


def _actor():
    return pipeline.actor_from(current_admin(), request.headers.get('x-admin-user'))


def _guard():
    if not winback.winback_ready():
        return jsonify(success=False, code='migration_required', message=winback.NOT_READY_MESSAGE), 503
    return None


def _run(fn):
    blocked = _guard()
    if blocked:
        return blocked
    try:
        return fn()
    except pipeline.PipelineError as exc:
        db.session.rollback()
        return jsonify(success=False, message=str(exc)), exc.status


def _sync_quietly():
    try:
        with _sync_lock:
            winback.sync_reactivations()
            winback.sync_paid()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning('winback_sync_failed exception_type=%s', type(exc).__name__)


def _filters():
    filters, error = winback.parse_filters(request.args, _actor()['email'])
    if error:
        raise pipeline.PipelineError(error)
    return filters


@cafe_winback_bp.route('/admin/winback', methods=['GET'])
@require_super_admin
def list_winback():
    def go():
        filters = _filters()
        _sync_quietly()
        return jsonify(success=True, **winback.list_cafes(filters)), 200
    return _run(go)


@cafe_winback_bp.route('/admin/winback/stats', methods=['GET'])
@require_super_admin
def winback_stats():
    def go():
        filters = _filters()
        _sync_quietly()
        return jsonify(success=True, **winback.stats(filters)), 200
    return _run(go)


@cafe_winback_bp.route('/admin/winback/email-templates', methods=['GET'])
@require_super_admin
def winback_email_templates():
    return jsonify(success=True, templates=winback.list_email_templates(), churn_reasons=list(winback.CHURN_REASONS)), 200


@cafe_winback_bp.route('/admin/winback/bulk', methods=['POST'])
@require_super_admin
def winback_bulk():
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, updated=winback.bulk_update(data, _actor())), 200))


@cafe_winback_bp.route('/admin/winback/<int:vendor_id>', methods=['GET'])
@require_super_admin
def get_winback(vendor_id):
    def go():
        cafe = winback.get_cafe(vendor_id)
        if not cafe:
            return jsonify(success=False, message='This cafe is live in the app and not in win-back'), 404
        return jsonify(success=True, cafe=cafe), 200
    return _run(go)


@cafe_winback_bp.route('/admin/winback/<int:vendor_id>', methods=['PATCH'])
@require_super_admin
def update_winback(vendor_id):
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, cafe=winback.update_cafe(vendor_id, data, _actor())), 200))


@cafe_winback_bp.route('/admin/winback/<int:vendor_id>/activities', methods=['POST'])
@require_super_admin
def add_winback_activity(vendor_id):
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, cafe=winback.add_activity(vendor_id, data, _actor())), 201))


@cafe_winback_bp.route('/admin/winback/<int:vendor_id>/email/preview', methods=['POST'])
@require_super_admin
def preview_winback_email(vendor_id):
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, **winback.preview_email(vendor_id, data, _actor())), 200))


@cafe_winback_bp.route('/admin/winback/<int:vendor_id>/email', methods=['POST'])
@require_super_admin
def send_winback_email(vendor_id):
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, cafe=winback.send_email(vendor_id, data, _actor())), 200))


@cafe_winback_bp.route('/admin/winback/<int:vendor_id>/offer', methods=['POST'])
@require_super_admin
def send_winback_offer(vendor_id):
    data = request.get_json(silent=True)
    return _run(lambda: (jsonify(success=True, cafe=winback.send_offer(vendor_id, data, _actor())), 200))


@cafe_winback_bp.route('/admin/winback/<int:vendor_id>/documents', methods=['POST'])
@require_super_admin
def recheck_winback_documents(vendor_id):
    data = request.get_json(silent=True)

    def go():
        cafe = winback.recheck_documents(vendor_id, data, _actor())
        return jsonify(success=True, cafe=cafe, email_failed=bool(cafe.pop('email_failed', False))), 200
    return _run(go)
