"""Super admin console: PS TV app releases (Platform > TV app releases).

Reading needs any signed-in console member; saving, checking, publishing and
withdrawing need settings.write (services/admin_auth.py, /admin/tv-releases).
"""
from flask import Blueprint, current_app, jsonify, request

from controllers.super_admin_controller import current_admin, require_super_admin
from db.extensions import db
from services import tv_releases as service
from services.tv_releases import ReleaseError

tv_releases_bp = Blueprint("tv_releases", __name__)


def _by():
    user = current_admin() or {}
    return str(user.get("email") or user.get("name") or "super_admin")[:160]


def _run(action, status=200):
    try:
        result = action()
        db.session.commit()
        return jsonify({"success": True, "data": result}), status
    except ReleaseError as exc:
        db.session.rollback()
        return jsonify({"success": False, "message": str(exc)}), exc.status
    except Exception:
        db.session.rollback()
        current_app.logger.exception("TV release request failed")
        return jsonify({"success": False, "message": "TV releases are unavailable. Check that sql/20261215_console_tv_releases.sql has been run."}), 503


@tv_releases_bp.route("/admin/tv-releases", methods=["GET"])
@require_super_admin
def list_tv_releases():
    return _run(service.overview)


@tv_releases_bp.route("/admin/tv-releases", methods=["POST"])
@require_super_admin
def save_tv_release():
    body = request.get_json(silent=True)
    return _run(lambda: service.save_draft(body, _by()), 201)


@tv_releases_bp.route("/admin/tv-releases/<int:release_id>/check", methods=["POST"])
@require_super_admin
def check_tv_release(release_id):
    return _run(lambda: service.recheck(release_id))


@tv_releases_bp.route("/admin/tv-releases/<int:release_id>/publish", methods=["POST"])
@require_super_admin
def publish_tv_release(release_id):
    return _run(lambda: service.publish(release_id, _by()))


@tv_releases_bp.route("/admin/tv-releases/<int:release_id>/withdraw", methods=["POST"])
@require_super_admin
def withdraw_tv_release(release_id):
    return _run(lambda: service.withdraw(release_id, _by()))
