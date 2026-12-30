"""Super admin console API: sign-in, Hash team, overview, verification queue,
follow-ups, email setup and audit log.

Every route needs SUPER_ADMIN_API_KEY (the console's server holds it). Routes that act
for a person also need that person's session in X-Admin-Session.
"""
import os

from flask import Blueprint, current_app, jsonify, request

from controllers.super_admin_controller import _client_ip, current_admin, require_super_admin
from db.extensions import db
from services import admin_auth, admin_console, cafe_data_reset
from services.admin_auth import AdminAuthError
from services.cafe_data_reset import ResetError

admin_console_bp = Blueprint("admin_console", __name__)


def _fail(exc: Exception):
    db.session.rollback()
    if isinstance(exc, (AdminAuthError, ResetError)):
        return jsonify({"success": False, "message": str(exc)}), exc.status
    if isinstance(exc, (ValueError, TypeError)):
        return jsonify({"success": False, "message": "Check the values you entered and try again."}), 400
    current_app.logger.error("admin console error: %s", exc, exc_info=True)
    return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500


def _page(default_per_page=25, max_per_page=100):
    try:
        page = max(1, int(request.args.get("page", 1)))
        per_page = min(max_per_page, max(1, int(request.args.get("per_page", default_per_page))))
    except ValueError:
        raise AdminAuthError("page and per_page must be numbers")
    return page, per_page


def _member():
    user = current_admin()
    if not user:
        raise AdminAuthError("Sign in to the console to do this.", 401)
    return user


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


# --- sign-in ----------------------------------------------------------------------------

@admin_console_bp.route("/admin/auth/status", methods=["GET"])
@require_super_admin
def auth_status():
    try:
        return jsonify({"success": True, "needs_bootstrap": admin_auth.user_count() == 0}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/auth/bootstrap", methods=["POST"])
@require_super_admin
def auth_bootstrap():
    try:
        data = _body()
        user = admin_auth.bootstrap_owner(data.get("email"), data.get("name"), data.get("password"))
        session = admin_auth.login(data.get("email"), data.get("password"), _client_ip(), request.headers.get("User-Agent", ""))
        return jsonify({"success": True, "user": user, **session}), 201
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/auth/login", methods=["POST"])
@require_super_admin
def auth_login():
    try:
        data = _body()
        ua = request.headers.get("X-Admin-Client-Agent") or request.headers.get("User-Agent", "")
        return jsonify({"success": True, **admin_auth.login(data.get("email"), data.get("password"), _client_ip(), ua)}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/auth/me", methods=["GET"])
@require_super_admin
def auth_me():
    try:
        user = _member()
        return jsonify({"success": True, "user": user, "roles": [
            {"role": r, "label": admin_auth.ROLE_LABELS[r], "permissions": sorted(admin_auth.ROLE_PERMISSIONS[r])} for r in admin_auth.ROLES
        ], "areas": [{"id": a, "label": admin_auth.AREA_LABELS[a]} for a in admin_auth.AREAS]}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/auth/logout", methods=["POST"])
@require_super_admin
def auth_logout():
    token = (request.headers.get("X-Admin-Session") or "").strip()
    if token:
        try:
            admin_auth.logout(token)
        except Exception as exc:
            return _fail(exc)
    return jsonify({"success": True}), 200


@admin_console_bp.route("/admin/auth/password", methods=["POST"])
@require_super_admin
def auth_password():
    try:
        data = _body()
        admin_auth.change_password(_member(), data.get("current_password"), data.get("new_password"))
        return jsonify({"success": True, "message": "Password changed. Other devices were signed out."}), 200
    except Exception as exc:
        return _fail(exc)


# --- Hash team --------------------------------------------------------------------------

@admin_console_bp.route("/admin/team-users", methods=["GET", "POST"])
@require_super_admin
def team_users():
    try:
        actor = _member()
        if request.method == "GET":
            return jsonify({"success": True, "users": admin_auth.list_users()}), 200
        return jsonify({"success": True, "user": admin_auth.create_user(actor, _body())}), 201
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/team-users/<int:user_id>", methods=["PATCH"])
@require_super_admin
def team_user(user_id):
    try:
        return jsonify({"success": True, "user": admin_auth.update_user(_member(), user_id, _body())}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/audit", methods=["GET"])
@require_super_admin
def audit_log():
    try:
        page, per_page = _page(50)
        actor_id = request.args.get("actor_id")
        return jsonify({"success": True, **admin_auth.list_audit(
            page, per_page, request.args.get("target_type") or None, request.args.get("target_id") or None,
            int(actor_id) if actor_id else None,
        )}), 200
    except Exception as exc:
        return _fail(exc)


# --- overview and verification ----------------------------------------------------------

@admin_console_bp.route("/admin/console/summary", methods=["GET"])
@require_super_admin
def console_summary():
    try:
        return jsonify({"success": True, **admin_console.summary(), "recent_cafes": admin_console.recent_cafes()}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/verification/queue", methods=["GET"])
@require_super_admin
def verification_queue():
    try:
        page, per_page = _page(20)
        return jsonify({"success": True, **admin_console.verification_queue(
            page, per_page, (request.args.get("filter") or "needs_review").strip().lower(), (request.args.get("search") or "").strip()[:100],
        )}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/vendors/<int:vendor_id>/timeline", methods=["GET"])
@require_super_admin
def vendor_timeline(vendor_id):
    try:
        return jsonify({"success": True, "timeline": admin_console.vendor_timeline(vendor_id)}), 200
    except Exception as exc:
        return _fail(exc)


# --- clear a cafe's bookings and transactions ------------------------------------------

def _flag(value, default=True):
    if value is None:
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off")


def _can_clear_data():
    """Clearing data, and reading its backups (gamer names and amounts), needs a signed-in
    Owner or Admin: never the API key alone."""
    user = _member()
    if not admin_auth.can(user["role"], "cafes.delete"):
        raise AdminAuthError(f"Your role ({user['role_label']}) can't clear cafe data. Ask an owner or admin.", 403)
    return user


@admin_console_bp.route("/admin/vendors/<int:vendor_id>/data-reset", methods=["GET", "POST"])
@require_super_admin
def vendor_data_reset(vendor_id):
    try:
        if request.method == "GET":
            return jsonify({"success": True, "preview": cafe_data_reset.preview(
                vendor_id, _flag(request.args.get("include_wallets")))}), 200
        actor = _can_clear_data()
        result = cafe_data_reset.run(vendor_id, actor, _body())
        current_app.logger.warning("cafe %s data cleared by %s: %s", vendor_id, actor.get("email"), result.get("deleted"))
        return jsonify({"success": True, "result": result}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/vendors/<int:vendor_id>/data-resets", methods=["GET"])
@require_super_admin
def vendor_data_resets(vendor_id):
    try:
        return jsonify({"success": True, "resets": cafe_data_reset.list_resets(vendor_id)}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/vendors/<int:vendor_id>/data-resets/<int:reset_id>/backup", methods=["GET"])
@require_super_admin
def vendor_data_reset_backup(vendor_id, reset_id):
    try:
        _can_clear_data()
        return jsonify({"success": True, "backup": cafe_data_reset.backup(vendor_id, reset_id)}), 200
    except Exception as exc:
        return _fail(exc)


# --- follow-ups -------------------------------------------------------------------------

@admin_console_bp.route("/admin/followups", methods=["GET", "POST"])
@require_super_admin
def followups():
    try:
        if request.method == "POST":
            actor = current_admin()
            return jsonify({"success": True, "followup": admin_console.create_followup(actor["email"] if actor else "super_admin", _body())}), 201
        page, per_page = _page(25)
        args = request.args
        assigned = args.get("assigned_to")
        if assigned == "me":
            assigned = (current_admin() or {}).get("id")
        return jsonify({"success": True, **admin_console.list_followups(
            page, per_page, (args.get("status") or "open").lower(), (args.get("due") or "").lower(), (args.get("kind") or "").lower(),
            args.get("vendor_id") or None, assigned or None, (args.get("search") or "").strip()[:100],
        )}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/followups/<int:followup_id>", methods=["GET", "PATCH"])
@require_super_admin
def followup(followup_id):
    try:
        if request.method == "GET":
            return jsonify({"success": True, "followup": admin_console.get_followup(followup_id)}), 200
        actor = current_admin()
        return jsonify({"success": True, "followup": admin_console.update_followup(actor["email"] if actor else "super_admin", followup_id, _body())}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/followups/<int:followup_id>/remind", methods=["POST"])
@require_super_admin
def followup_remind(followup_id):
    try:
        actor = current_admin()
        result = admin_console.send_followup_reminder(actor["email"] if actor else "super_admin", followup_id, _body())
        return jsonify({"success": True, **result, "followup": admin_console.get_followup(followup_id)}), 200
    except Exception as exc:
        return _fail(exc)


# --- email ------------------------------------------------------------------------------

@admin_console_bp.route("/admin/email/settings", methods=["GET", "PUT"])
@require_super_admin
def email_settings():
    try:
        if request.method == "GET":
            return jsonify({"success": True, "settings": admin_console.email_settings()}), 200
        actor = current_admin()
        return jsonify({"success": True, "settings": admin_console.update_email_settings(actor["email"] if actor else "super_admin", _body())}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/email/templates", methods=["GET"])
@require_super_admin
def email_templates():
    try:
        return jsonify({"success": True, "templates": admin_console.list_templates()}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/email/templates/<key>", methods=["PUT"])
@require_super_admin
def email_template(key):
    try:
        actor = current_admin()
        return jsonify({"success": True, "template": admin_console.update_template(actor["email"] if actor else "super_admin", key, _body())}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/email/templates/<key>/preview", methods=["POST"])
@require_super_admin
def email_template_preview(key):
    try:
        data = _body()
        vendor_id = int(data["vendor_id"]) if data.get("vendor_id") else None
        preview = admin_console.preview_email(key, vendor_id, data.get("values") or {}, override=data)
        return jsonify({"success": True, "preview": preview}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/email/send", methods=["POST"])
@require_super_admin
def email_send():
    try:
        data = _body()
        actor = current_admin()
        result = admin_console.send_template(
            str(data.get("template") or ""),
            vendor_id=int(data["vendor_id"]) if data.get("vendor_id") else None,
            lead_id=int(data["lead_id"]) if data.get("lead_id") else None,
            extra=data.get("values") if isinstance(data.get("values"), dict) else {},
            sent_by=actor["email"] if actor else "super_admin",
        )
        return jsonify({"success": True, **result}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/email/test", methods=["POST"])
@require_super_admin
def email_test():
    try:
        actor = _member()
        return jsonify({"success": True, **admin_console.send_test_email(actor["email"], _body().get("to"))}), 200
    except Exception as exc:
        return _fail(exc)


@admin_console_bp.route("/admin/email/log", methods=["GET"])
@require_super_admin
def email_log():
    try:
        page, per_page = _page(25)
        return jsonify({"success": True, **admin_console.email_log(page, per_page, request.args.get("vendor_id") or None)}), 200
    except Exception as exc:
        return _fail(exc)


# --- cron -------------------------------------------------------------------------------

@admin_console_bp.route("/cron/admin/followup-reminders", methods=["POST"])
def followup_reminders_cron():
    configured = (os.getenv("CRON_JOB_API_KEY") or "").strip()
    if not configured:
        return jsonify({"success": False, "message": "Set CRON_JOB_API_KEY to enable follow-up reminders."}), 503
    auth = request.headers.get("Authorization", "")
    provided = request.headers.get("X-Cron-Key", "") or (auth[7:] if auth.lower().startswith("bearer ") else "")
    import hmac
    if not hmac.compare_digest(provided.strip(), configured):
        return jsonify({"success": False, "message": "Unauthorized"}), 401
    try:
        return jsonify({"success": True, **admin_console.run_auto_reminders()}), 200
    except Exception as exc:
        return _fail(exc)
