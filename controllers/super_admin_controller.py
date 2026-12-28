from datetime import date
from functools import wraps
import html
import os
from typing import Optional

import hmac

from flask import Blueprint, current_app, g, jsonify, make_response, request

from db.extensions import db
from models.bookingQueue import BookingQueue
from services import admin_auth
from services.super_admin_service import SuperAdminService

super_admin_bp = Blueprint('super_admin', __name__)


def _extract_admin_key():
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header.split(" ", 1)[1].strip()
    return request.headers.get("x-admin-key", "").strip()


def has_admin_key():
    expected = (os.getenv("SUPER_ADMIN_API_KEY") or "").strip()
    return bool(expected) and hmac.compare_digest(_extract_admin_key().encode(), expected.encode())


def _parse_bool(raw, default=False):
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_date(raw: Optional[str]):
    if not raw:
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).date()
    try:
        return date.fromisoformat(str(raw).strip())
    except ValueError:
        return None


def _promo_claim_html(ok: bool, message: str, dashboard_url: Optional[str] = None):
    title = "Subscription Enabled Successfully" if ok else "Unable to Activate Offer"
    accent = "#16a34a" if ok else "#dc2626"
    safe_message = html.escape(str(message or "").strip())
    resolved_dashboard = (dashboard_url or os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
    safe_dashboard = html.escape(resolved_dashboard)
    safe_dashboard_login = html.escape(f"{resolved_dashboard}/login")
    redirect_seconds = 4 if ok else 8
    cta_label = "Open Dashboard" if ok else "Open Dashboard Login"
    cta_url = safe_dashboard if ok else safe_dashboard_login
    button_html = ""
    helper_html = ""
    if cta_url:
        button_html = (
            f"<a href=\"{cta_url}\" style=\"display:inline-block;margin-top:16px;background:#0f172a;color:#ffffff;text-decoration:none;padding:10px 16px;border-radius:8px;font-weight:600;\">"
            f"{cta_label}"
            "</a>"
        )
    if ok:
        helper_html = (
            "<p style=\"margin:10px 0 0 0;color:#475569;font-size:13px;\">"
            "Sign in with your existing vendor credentials. This offer does not change your password or cafe PIN."
            "</p>"
        )
    else:
        helper_html = (
            "<p style=\"margin:10px 0 0 0;color:#475569;font-size:13px;\">"
            "If this link is expired/used, request a fresh promotion link from Hash support."
            "</p>"
        )
    page_html = f"""<!doctype html>
<html>
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{title}</title>
  </head>
  <body style="margin:0;padding:0;background:#f3f4f6;font-family:Arial,Helvetica,sans-serif;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:28px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;">
            <tr>
              <td style="padding:20px 24px;border-bottom:1px solid #e5e7eb;background:#0b1220;color:#ffffff;">
                <div style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#22c55e;font-weight:700;">Hash For Gamers</div>
                <h1 style="margin:10px 0 0 0;font-size:24px;line-height:1.3;">{title}</h1>
              </td>
            </tr>
            <tr>
              <td style="padding:24px;">
                <div style="border-left:4px solid {accent};padding:10px 12px;background:#f9fafb;color:#111827;line-height:1.7;">
                  {safe_message}
                </div>
                <p style="margin:12px 0 0 0;color:#475569;font-size:13px;">
                  Redirecting to dashboard in {redirect_seconds} seconds...
                </p>
                {button_html}
                {helper_html}
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
    <script>
      setTimeout(function() {{
        window.location.href = "{cta_url}";
      }}, {redirect_seconds * 1000});
    </script>
  </body>
</html>"""
    response = make_response(page_html, 200 if ok else 400)
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    return response


_READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def _api_path() -> str:
    path = request.path or "/"
    return path[4:] if path.startswith("/api/") else path


def _client_ip() -> str:
    forwarded = request.headers.get("X-Admin-Client-Ip") or request.headers.get("X-Forwarded-For") or request.remote_addr or ""
    return forwarded.split(",")[0].strip()[:64]


def current_admin():
    """The signed-in Hash team member for this request, or None for key-only callers."""
    return getattr(g, "admin_user", None)


def require_super_admin(fn):
    """Needs SUPER_ADMIN_API_KEY. When the console also sends a member's session
    (X-Admin-Session), the session must be valid and the member's role must allow the
    request; console changes are written to the audit log."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        expected = (os.getenv("SUPER_ADMIN_API_KEY") or "").strip()
        if not expected:
            current_app.logger.critical("SUPER_ADMIN_API_KEY is not configured; denying super-admin request")
            return jsonify({"success": False, "message": "Super-admin access is not configured"}), 503

        provided = _extract_admin_key()
        if not provided or not hmac.compare_digest(provided, expected):
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        g.admin_user = None
        token = (request.headers.get("X-Admin-Session") or "").strip()
        if token:
            try:
                user = admin_auth.resolve_session(token)
            except Exception:
                db.session.rollback()
                current_app.logger.exception("Admin session check failed")
                return jsonify({"success": False, "message": "Sign-in check failed. Please retry."}), 503
            if not user:
                return jsonify({"success": False, "code": "session_expired", "message": "Your session has ended. Sign in again."}), 401
            permission = admin_auth.permission_for(request.method, _api_path())
            if not admin_auth.in_areas(user, admin_auth.areas_for(request.method, _api_path())):
                return jsonify({"success": False, "code": "area_forbidden",
                                "message": "Your account doesn't cover this part of the console. Ask an owner to add it."}), 403
            if not admin_auth.member_can(user, permission):
                return jsonify({"success": False, "code": "forbidden",
                                "message": f"Your role ({user['role_label']}) can't do this. Ask an owner or admin."}), 403
            g.admin_user = user

        response = make_response(fn(*args, **kwargs))
        path = _api_path()
        if request.method.upper() not in _READ_METHODS and not path.startswith("/admin/auth/") and not path.endswith("/preview"):
            admin_auth.audit_request(g.admin_user, request.method, path, response.status_code, _client_ip())
        return response

    return wrapper


def _actor_email(default="super_admin"):
    user = current_admin()
    return user["email"] if user else default


def _followup_hook(fn, *args):
    """Follow-up bookkeeping must never break the action that triggered it."""
    try:
        from services import admin_console
        return fn(admin_console, *args)
    except Exception:
        db.session.rollback()
        current_app.logger.warning("Follow-up bookkeeping failed", exc_info=True)
        return None


@super_admin_bp.route('/admin/vendors', methods=['GET'])
@require_super_admin
def list_vendors():
    try:
        page = max(1, int(request.args.get('page', 1)))
        per_page = min(100, max(1, int(request.args.get('per_page', 20))))
    except ValueError:
        return jsonify({"success": False, "message": "Invalid page/per_page"}), 400

    status = (request.args.get('status') or '').strip().lower()
    search = (request.args.get('search') or '').strip()
    verified_only = _parse_bool(request.args.get('verified_only'), False)
    subscription_state = (request.args.get('subscription_state') or '').strip().lower()
    inactive_over_days = request.args.get('inactive_over_days')
    if inactive_over_days not in {None, ""}:
        try:
            inactive_over_days = max(0, int(inactive_over_days))
        except ValueError:
            return jsonify({"success": False, "message": "inactive_over_days must be an integer"}), 400
    else:
        inactive_over_days = None

    payload = SuperAdminService.list_vendors(
        page=page,
        per_page=per_page,
        status=status,
        search=search,
        verified_only=verified_only,
        subscription_state=subscription_state,
        inactive_over_days=inactive_over_days,
        lite=_parse_bool(request.args.get('lite'), False),
        stage=(request.args.get('stage') or '').strip().lower() or None,
        sort=(request.args.get('sort') or '').strip().lower() or None,
    )
    return jsonify({"success": True, **payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>', methods=['GET'])
@require_super_admin
def get_vendor(vendor_id):
    payload = SuperAdminService.get_vendor_detail(vendor_id)
    if not payload:
        return jsonify({"success": False, "message": "Vendor not found"}), 404
    return jsonify({"success": True, "vendor": payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/status', methods=['POST'])
@require_super_admin
def update_vendor_status(vendor_id):
    try:
        data = request.get_json(silent=True) or {}
        new_status = (data.get('status') or '').strip().lower()
        changed_by = _actor_email((data.get('changed_by') or 'super_admin').strip())

        ok, message = SuperAdminService.update_vendor_status(vendor_id, new_status, changed_by=changed_by)
        if not ok:
            return jsonify({"success": False, "message": message}), 400
        if new_status == 'active':
            _followup_hook(lambda c: c.close_document_followups(vendor_id, changed_by))

        return jsonify({"success": True, "message": message}), 200
    except Exception as exc:
        current_app.logger.error("update_vendor_status failed for vendor %s: %s", vendor_id, exc, exc_info=True)
        return jsonify({"success": False, "message": f"Failed to update status: {exc}"}), 500


@super_admin_bp.route('/admin/vendors/bulk-status', methods=['POST'])
@require_super_admin
def bulk_update_vendor_status():
    data = request.get_json(silent=True) or {}
    ok, message, count = SuperAdminService.bulk_update_status(
        data.get('vendor_ids'), (data.get('status') or '').strip().lower(), changed_by=_actor_email('super_admin'))
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message, "updated": count}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/documents/verify', methods=['POST'])
@require_super_admin
def verify_vendor_documents(vendor_id):
    data = request.get_json(silent=True) or {}
    document_ids = data.get('document_ids') or []
    target_status = (data.get('status') or 'verified').strip().lower()

    if not isinstance(document_ids, list) or not document_ids:
        return jsonify({"success": False, "message": "document_ids must be a non-empty list"}), 400

    ok, message = SuperAdminService.verify_documents(vendor_id, document_ids, target_status,
                                                     notify=data.get('notify') is not False,
                                                     reviewed_by=_actor_email())
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    if target_status == 'rejected':
        _followup_hook(lambda c: c.open_document_followup(vendor_id, _actor_email(), "Chase rejected documents", "Documents rejected in review."))

    return jsonify({"success": True, "message": message}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/documents/<int:document_id>/file', methods=['GET'])
@require_super_admin
def admin_document_file(vendor_id, document_id):
    """Stream a cafe's uploaded document for the review preview, whatever the storage link."""
    from models.document import Document
    from services.document_files import DocumentFileError, file_response
    document = Document.query.filter_by(id=document_id, vendor_id=vendor_id).first()
    if not document:
        return jsonify({"success": False, "message": "Document not found"}), 404
    try:
        return file_response(document, download=request.args.get("download") == "1")
    except DocumentFileError as err:
        return jsonify({"success": False, "message": err.message}), err.status


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/subscriptions', methods=['GET'])
@require_super_admin
def get_vendor_subscriptions(vendor_id):
    subscriptions = SuperAdminService.list_vendor_subscriptions(vendor_id)
    return jsonify({"success": True, "vendor_id": vendor_id, "subscriptions": subscriptions}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/booking-queue', methods=['GET'])
@require_super_admin
def list_vendor_booking_queue(vendor_id):
    rows = BookingQueue.query.filter_by(vendor_id=vendor_id).order_by(BookingQueue.start_time.desc(), BookingQueue.id.desc()).limit(100).all()
    return jsonify({
        "success": True,
        "vendor_id": vendor_id,
        "queue": [{
            "id": row.id,
            "booking_id": row.booking_id,
            "console_id": row.console_id,
            "game_id": row.game_id,
            "user_id": row.user_id,
            "status": row.status,
            "start_time": row.start_time.isoformat() if row.start_time else None,
            "end_time": row.end_time.isoformat() if row.end_time else None,
        } for row in rows],
    }), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/booking-queue/<int:queue_id>', methods=['PATCH'])
@require_super_admin
def update_vendor_booking_queue(vendor_id, queue_id):
    status = str((request.get_json(silent=True) or {}).get("status") or "").strip().lower()
    if status not in {"queued", "started", "completed", "cancelled"}:
        return jsonify({"success": False, "message": "Invalid queue status"}), 400
    row = BookingQueue.query.filter_by(id=queue_id, vendor_id=vendor_id).first()
    if not row:
        return jsonify({"success": False, "message": "Queue entry not found"}), 404
    row.status = status
    db.session.commit()
    return jsonify({"success": True, "queue": {"id": row.id, "status": row.status}}), 200


@super_admin_bp.route('/admin/subscriptions', methods=['GET'])
@require_super_admin
def list_subscriptions():
    try:
        page = max(1, int(request.args.get('page', 1)))
        per_page = min(100, max(1, int(request.args.get('per_page', 20))))
    except ValueError:
        return jsonify({"success": False, "message": "Invalid page/per_page"}), 400

    status = (request.args.get('status') or '').strip().lower()
    search = (request.args.get('search') or '').strip()
    payload = SuperAdminService.list_subscriptions(page=page, per_page=per_page, status=status, search=search)
    return jsonify({"success": True, **payload}), 200


@super_admin_bp.route('/admin/subscription-models', methods=['GET'])
@require_super_admin
def list_subscription_models():
    ok, payload = SuperAdminService.list_subscription_models()
    if not ok:
        return jsonify({"success": False, "message": payload["message"]}), payload["status"]
    return jsonify({"success": True, "models": payload}), 200


@super_admin_bp.route('/admin/subscription-models', methods=['PUT'])
@require_super_admin
def update_subscription_models():
    data = request.get_json(silent=True) or {}
    models = data.get("models")
    if not isinstance(models, list) or not models:
        return jsonify({"success": False, "message": "models must be a non-empty list"}), 400

    ok, payload = SuperAdminService.update_subscription_models(models)
    if not ok:
        return jsonify({"success": False, "message": payload["message"]}), payload["status"]
    return jsonify({"success": True, "models": payload}), 200


@super_admin_bp.route('/admin/subscription-models/<package_code>', methods=['DELETE'])
@require_super_admin
def delete_subscription_model(package_code):
    ok, payload = SuperAdminService.delete_subscription_model(package_code)
    if not ok:
        return jsonify({"success": False, "message": payload["message"]}), payload["status"]
    return jsonify({"success": True, **payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/change', methods=['POST'])
@require_super_admin
def change_subscription(vendor_id):
    data = request.get_json(silent=True) or {}
    package_code = (data.get("package_code") or "").strip().lower()
    immediate = _parse_bool(data.get("immediate"), True)
    unit_amount = float(data.get("unit_amount") or 0)
    period_start = (data.get("period_start") or "").strip() or None
    period_end = (data.get("period_end") or "").strip() or None
    changed_by = (data.get("changed_by") or data.get("sent_by") or "super_admin_dashboard").strip()

    if not package_code:
        return jsonify({"success": False, "message": "package_code is required"}), 400

    ok, payload = SuperAdminService.change_subscription(
        vendor_id,
        package_code,
        immediate=immediate,
        unit_amount=unit_amount,
        period_start=period_start,
        period_end=period_end,
        changed_by=changed_by,
    )
    if not ok:
        detail_message = ""
        if isinstance(payload, dict):
            detail_message = str(payload.get("message") or payload.get("error") or "")
        status_code = int(payload.get("_status_code", 400)) if isinstance(payload, dict) else 400
        return jsonify({
            "success": False,
            "message": detail_message or "Failed to change subscription",
            "details": payload,
        }), status_code

    return jsonify({"success": True, "vendor_id": vendor_id, "result": payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/subscriptions/provision-default', methods=['POST'])
@require_super_admin
def provision_default_subscription(vendor_id):
    ok, payload = SuperAdminService.provision_default_subscription(vendor_id)
    if not ok:
        detail_message = ""
        if isinstance(payload, dict):
            detail_message = str(payload.get("message") or payload.get("error") or "")
        status_code = int(payload.get("_status_code", 400)) if isinstance(payload, dict) else 400
        return jsonify({
            "success": False,
            "message": detail_message or "Failed to provision default subscription",
            "details": payload,
        }), status_code
    return jsonify({"success": True, "vendor_id": vendor_id, "result": payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/team-access', methods=['GET'])
@require_super_admin
def get_vendor_team_access(vendor_id):
    payload = SuperAdminService.get_team_access(vendor_id)
    return jsonify({"success": True, "vendor_id": vendor_id, **payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/team-access/staff', methods=['POST'])
@require_super_admin
def create_vendor_staff(vendor_id):
    data = request.get_json(silent=True) or {}
    ok, message, staff = SuperAdminService.create_team_member(
        vendor_id=vendor_id,
        name=data.get("name"),
        role=data.get("role", "staff"),
        pin=data.get("pin"),
        is_active=_parse_bool(data.get("is_active"), True),
    )
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message, "staff": staff}), 201


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/team-access/staff/<int:staff_id>', methods=['PATCH'])
@require_super_admin
def update_vendor_staff(vendor_id, staff_id):
    data = request.get_json(silent=True) or {}
    ok, message, staff = SuperAdminService.update_team_member(vendor_id, staff_id, data)
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message, "staff": staff}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/team-access/staff/<int:staff_id>', methods=['DELETE'])
@require_super_admin
def delete_vendor_staff(vendor_id, staff_id):
    ok, message = SuperAdminService.delete_team_member(vendor_id, staff_id)
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/team-access/role-permissions', methods=['PUT'])
@require_super_admin
def replace_vendor_role_permissions(vendor_id):
    data = request.get_json(silent=True) or {}
    role_permissions = data.get("role_permissions") or {}
    if not isinstance(role_permissions, dict):
        return jsonify({"success": False, "message": "role_permissions must be an object"}), 400

    ok, message = SuperAdminService.replace_role_permissions(vendor_id, role_permissions)
    if not ok:
        return jsonify({"success": False, "message": message}), 400

    payload = SuperAdminService.get_team_access(vendor_id)
    return jsonify({"success": True, "message": message, **payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/credentials/reset-pin', methods=['POST'])
@require_super_admin
def reset_vendor_pin(vendor_id):
    data = request.get_json(silent=True) or {}
    ok, message, payload = SuperAdminService.reset_vendor_pin(vendor_id, pin=data.get("pin"))
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message, "data": payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/credentials/reset-password', methods=['POST'])
@require_super_admin
def reset_vendor_password(vendor_id):
    data = request.get_json(silent=True) or {}
    ok, message, payload = SuperAdminService.reset_vendor_password(
        vendor_id,
        new_password=data.get("password"),
        notify=_parse_bool(data.get("notify"), True),
    )
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message, "data": payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/notifications/deactivation', methods=['POST'])
@require_super_admin
def send_vendor_deactivation_notification(vendor_id):
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip() or None
    sent_by = (data.get("sent_by") or "super_admin").strip()
    ok, message, payload = SuperAdminService.send_deactivation_notice(vendor_id, reason=reason, sent_by=sent_by)
    if not ok:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message, "data": payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/notifications/deactivation', methods=['GET'])
@require_super_admin
def vendor_deactivation_notification_summary(vendor_id):
    summary = SuperAdminService.get_deactivation_notice_summary(vendor_id)
    return jsonify({"success": True, "vendor_id": vendor_id, "summary": summary}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/notifications/request-info', methods=['POST'])
@require_super_admin
def send_vendor_information_request(vendor_id):
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip() or None
    sent_by = _actor_email(str(data.get("sent_by") or "super_admin_dashboard").strip())
    ok, result_message, payload = SuperAdminService.send_document_information_request(
        vendor_id,
        message=message,
        sent_by=sent_by,
    )
    if not ok:
        return jsonify({"success": False, "message": result_message}), 400
    followup_id = _followup_hook(lambda c: c.open_document_followup(vendor_id, sent_by, "Waiting on requested information", message or ""))
    if payload is not None:
        payload["followup_id"] = followup_id
    return jsonify({"success": True, "message": result_message, "data": payload}), 200


@super_admin_bp.route('/admin/newsletters/preview', methods=['POST'])
@require_super_admin
def preview_newsletter():
    data = request.get_json(silent=True) or {}
    topic = (data.get("topic") or "").strip()
    content = str(data.get("content") or "").strip()
    mode = (data.get("mode") or "all").strip().lower()
    vendor_ids = data.get("vendor_ids") if isinstance(data.get("vendor_ids"), list) else None

    ok, message, payload = SuperAdminService.preview_newsletter(
        topic=topic,
        content=content,
        mode=mode,
        vendor_ids=vendor_ids,
    )
    if not ok:
        return jsonify({"success": False, "message": message, "details": payload}), 400
    return jsonify({"success": True, "message": message, "data": payload}), 200


@super_admin_bp.route('/admin/newsletters/send', methods=['POST'])
@require_super_admin
def send_newsletter():
    data = request.get_json(silent=True) or {}
    topic = (data.get("topic") or "").strip()
    content = str(data.get("content") or "").strip()
    mode = (data.get("mode") or "all").strip().lower()
    vendor_ids = data.get("vendor_ids") if isinstance(data.get("vendor_ids"), list) else None
    sent_by = (data.get("sent_by") or "super_admin_dashboard").strip()

    ok, message, payload = SuperAdminService.send_newsletter(
        topic=topic,
        content=content,
        mode=mode,
        vendor_ids=vendor_ids,
        sent_by=sent_by,
    )
    if not ok:
        return jsonify({"success": False, "message": message, "details": payload}), 400
    return jsonify({"success": True, "message": message, "data": payload}), 200


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/notifications/promotion/early-onboard', methods=['POST'])
@require_super_admin
def send_vendor_early_onboard_promotion(vendor_id):
    data = request.get_json(silent=True) or {}
    sent_by = (data.get("sent_by") or "super_admin_dashboard").strip()
    custom_message = str(data.get("message") or "").strip() or None
    package_code = str(data.get("package_code") or "early_onboard").strip().lower()
    ok, message, payload = SuperAdminService.send_early_onboard_promotion(
        vendor_id,
        sent_by=sent_by,
        custom_message=custom_message,
        package_code=package_code,
    )
    if not ok:
        return jsonify({"success": False, "message": message, "details": payload}), 400
    return jsonify({"success": True, "message": message, "data": payload}), 200


@super_admin_bp.route('/promotions/early-onboard/claim', methods=['GET', 'POST'])
def claim_early_onboard_promotion():
    format_pref = (request.args.get("format") or "").strip().lower()
    # For one-click links opened in browser/email, always render an HTML landing page.
    # JSON can still be requested explicitly with ?format=json or POST API usage.
    wants_html = request.method == "GET" and format_pref != "json"

    try:
        token = (request.args.get("token") or "").strip()
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            token = token or str(data.get("token") or "").strip()
        ok, message, payload = SuperAdminService.claim_early_onboard_promotion(
            token=token,
            user_ip=request.headers.get("X-Forwarded-For") or request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        if wants_html:
            dashboard_url = payload.get("dashboard_url") if isinstance(payload, dict) else None
            return _promo_claim_html(ok, message, dashboard_url=dashboard_url)
        status_code = 200 if ok else 400
        return jsonify({"success": ok, "message": message, "data": payload or {}}), status_code
    except Exception as exc:
        current_app.logger.error("Early onboard claim route failed: %s", exc, exc_info=True)
        friendly_message = "We couldn’t activate this offer right now. Please contact Hash support."
        if wants_html:
            return _promo_claim_html(False, friendly_message)
        return jsonify({"success": False, "message": friendly_message}), 500


@super_admin_bp.route('/admin/settlements/daily', methods=['GET'])
@require_super_admin
def get_daily_settlement_summary():
    """Old Payment Center summary, now backed by the EOD payouts ledger (same keys)."""
    from services import cafe_payouts

    for_date = _parse_date(request.args.get("date"))
    if not for_date:
        return jsonify({"success": False, "message": "date must be YYYY-MM-DD"}), 400

    vendor_raw = request.args.get("vendor_id")
    vendor_id = int(vendor_raw) if vendor_raw and str(vendor_raw).isdigit() else None

    overview = cafe_payouts.eod_overview(for_date)
    rows = [r for r in overview["rows"] if vendor_id is None or r["vendor_id"] == vendor_id]
    items = [
        {
            "vendor_id": r["vendor_id"],
            "cafe_name": r["cafe_name"],
            "booking_count": r["bookings"],
            "transaction_count": r["transactions"],
            "app_collected": r["collected_by_hash"],
            "pending_settlement": max(r["due_now"], 0.0),
            "already_settled": r["paid_for_day"],
        }
        for r in rows
    ]
    return jsonify({
        "success": True,
        "date": for_date.isoformat(),
        "summary": {
            "vendors": len(items),
            "total_app_collected": round(sum(i["app_collected"] for i in items), 2),
            "total_pending_settlement": round(sum(i["pending_settlement"] for i in items), 2),
            "total_already_settled": round(sum(i["already_settled"] for i in items), 2),
        },
        "rows": items,
    }), 200


@super_admin_bp.route('/admin/settlements/daily/settle', methods=['POST'])
@require_super_admin
def settle_vendor_daily():
    """Retired: it flipped settlement_status without recording a payout or UTR."""
    return jsonify({
        "success": False,
        "message": "Settling moved to Payouts. Mark the payout as paid there with its UTR.",
    }), 410


@super_admin_bp.route('/admin/vendors/<int:vendor_id>', methods=['DELETE'])
@require_super_admin
def deboard_vendor_admin(vendor_id):
    """Super-admin friendly deboard route (transaction wrapped)."""
    try:
        from services.services import VendorService

        VendorService.deboard_vendor(vendor_id)
        db.session.commit()
        return jsonify({"success": True, "message": f"Vendor {vendor_id} deboarded successfully"}), 200
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error(f"Failed to deboard vendor {vendor_id}: {exc}", exc_info=True)
        return jsonify({"success": False, "message": "Failed to deboard vendor", "error": str(exc)}), 500


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/documents/<int:document_id>/request-reupload', methods=['POST'])
@require_super_admin
def request_document_reupload(vendor_id, document_id):
    """Reject a document and add it to the cafe's request list.

    With {"queue": true} (Verification) nothing is emailed yet: the reviewer sends every
    request together with POST .../documents/requests/send. Without it (older consoles)
    the list is sent straight away, still as one email.
    """
    from services import document_requests
    from services.admin_auth import AdminAuthError
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    actor = _actor_email()
    try:
        result = document_requests.queue_reupload(vendor_id, document_id, data.get('reason'), actor)
    except AdminAuthError as err:
        db.session.rollback()
        return jsonify(success=False, message=str(err)), err.status
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to save re-upload request')
        return jsonify(success=False, message='Unable to save request. Please retry.'), 503
    if data.get('queue') is True:
        return jsonify(success=True, email_sent=False, message='Added to the list for this cafe.', **result), 201
    return _send_document_requests(vendor_id, result, status=201)


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/documents/request-missing', methods=['POST'])
@require_super_admin
def request_missing_document(vendor_id):
    """Add a document the cafe never uploaded to its request list (sent with the others)."""
    from services import document_requests
    from services.admin_auth import AdminAuthError
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    try:
        result = document_requests.queue_missing(vendor_id, data.get('document_type'), data.get('reason'), _actor_email())
    except AdminAuthError as err:
        db.session.rollback()
        return jsonify(success=False, message=str(err)), err.status
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to save missing document request')
        return jsonify(success=False, message='Unable to save request. Please retry.'), 503
    return jsonify(success=True, message='Added to the list for this cafe.', **result), 201


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/documents/requests', methods=['GET'])
@require_super_admin
def list_document_requests(vendor_id):
    from services import document_requests
    try:
        return jsonify(success=True, **document_requests.pending(vendor_id)), 200
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to load document requests')
        return jsonify(success=False, message='Unable to load the document requests. Please retry.'), 503


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/documents/requests/<int:request_id>', methods=['DELETE'])
@require_super_admin
def remove_document_request(vendor_id, request_id):
    from services import document_requests
    from services.admin_auth import AdminAuthError
    try:
        return jsonify(success=True, **document_requests.remove(vendor_id, request_id, _actor_email())), 200
    except AdminAuthError as err:
        db.session.rollback()
        return jsonify(success=False, message=str(err)), err.status
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to remove document request')
        return jsonify(success=False, message='Unable to remove the request. Please retry.'), 503


@super_admin_bp.route('/admin/vendors/<int:vendor_id>/documents/requests/send', methods=['POST'])
@require_super_admin
def send_document_requests(vendor_id):
    """Email the owner one message with every open request (rejected and missing documents)."""
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    return _send_document_requests(vendor_id, {}, note=data.get('note'))


def _send_document_requests(vendor_id, saved, note=None, status=200):
    from services import document_requests
    from services.admin_auth import AdminAuthError
    try:
        result = document_requests.send(vendor_id, current_admin() or {'email': _actor_email()}, note=note)
    except AdminAuthError as err:
        db.session.rollback()
        current_app.logger.warning("Document request email failed vendor=%s: %s", vendor_id, err)
        if saved:  # the request itself is saved and shows in the cafe dashboard
            return jsonify(success=True, email_sent=False, **saved,
                           message='Request saved; email delivery failed. The request is visible in the dashboard.'), status
        return jsonify(success=False, message=str(err)), err.status
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to send document requests')
        if saved:
            return jsonify(success=True, email_sent=False, **saved,
                           message='Request saved; email delivery failed. The request is visible in the dashboard.'), status
        return jsonify(success=False, message='Unable to send the email. Please retry.'), 503
    actor = _actor_email()
    followup_id = _followup_hook(lambda c: c.open_document_followup(
        vendor_id, actor, "Chase requested documents", "Asked by email for: " + ", ".join(result["sent_labels"])))
    return jsonify(success=True, email_sent=True, followup_id=followup_id, request_id=saved.get('request_id'),
                   message=f"Emailed {result['sent_to']} about {result['sent_count']} document(s).", **result), status


@super_admin_bp.route('/admin/support-issues', methods=['GET'])
@require_super_admin
def list_support_issues():
    from db.extensions import db
    from sqlalchemy import text
    rows=db.session.execute(text("SELECT r.*, v.cafe_name FROM cafe_requests r JOIN vendors v ON v.id=r.vendor_id WHERE kind='support_issue' ORDER BY created_at DESC LIMIT 200")).mappings().all()
    return jsonify(success=True, issues=[dict(r) for r in rows])


@super_admin_bp.route('/admin/kiosk-releases', methods=['GET', 'POST'])
@require_super_admin
def kiosk_releases_admin():
    from sqlalchemy import text
    from services.kiosk_releases import validate_release, list_releases
    try:
        if request.method == 'POST':
            values = validate_release(request.get_json(silent=True) or {})
            result=db.session.execute(text('INSERT INTO kiosk_releases(version,source_url,download_url,notes) VALUES(:version,:source_url,:download_url,:notes) ON CONFLICT(version) DO UPDATE SET source_url=excluded.source_url,download_url=excluded.download_url,notes=excluded.notes WHERE kiosk_releases.active=FALSE'), values)
            if not result.rowcount:
                db.session.rollback()
                return jsonify(success=False,message='Active releases cannot be edited. Save a new version.'),409
            db.session.commit()
        return jsonify(success=True, data=list_releases())
    except ValueError as error:
        db.session.rollback()
        return jsonify(success=False,message=str(error)),400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Kiosk release storage failed')
        return jsonify(success=False,message='Unable to save or load releases. Check the release migration and version uniqueness.'),503


@super_admin_bp.route('/admin/kiosk-releases/<int:release_id>/activate', methods=['POST'])
@require_super_admin
def activate_kiosk_release(release_id):
    from sqlalchemy import text
    try:
        db.session.execute(text('LOCK TABLE kiosk_releases IN SHARE ROW EXCLUSIVE MODE'))
        release=db.session.execute(text('SELECT download_url FROM kiosk_releases WHERE id=:id'),{'id':release_id}).scalar()
        if not release:
            db.session.rollback()
            return jsonify(success=False,message='Add an installer download link before activating this version.'),400
        import requests
        from urllib.parse import urlsplit
        is_drive=urlsplit(release).netloc=='drive.google.com'
        with requests.head(release, allow_redirects=True, timeout=10) as asset:
            needs_signin=urlsplit(getattr(asset,'url',release)).netloc=='accounts.google.com'
            if asset.status_code != 200 or needs_signin or (not is_drive and 'text/html' in asset.headers.get('Content-Type','').lower()):
                db.session.rollback()
                return jsonify(success=False,message='Installer link is unavailable or requires sign-in. For Drive, set General access to Anyone with the link (Viewer).'),400
        db.session.execute(text('UPDATE kiosk_releases SET active=FALSE WHERE active=TRUE'))
        db.session.execute(text('UPDATE kiosk_releases SET active=TRUE WHERE id=:id'),{'id':release_id})
        db.session.commit()
        return jsonify(success=True)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Kiosk release activation failed')
        return jsonify(success=False,message='Could not activate release.'),503


@super_admin_bp.route('/kiosk/releases/latest', methods=['GET'])
def latest_kiosk_release():
    from sqlalchemy import text
    try:
        from services.kiosk_releases import kiosk_download_url
        row=db.session.execute(text('SELECT version,download_url,notes FROM kiosk_releases WHERE active=TRUE')).mappings().first()
        # `data` is what the dashboards read. The kiosk app's "Update kiosk app"
        # command reads version and download_url at the top level instead.
        kiosk=dict(version=row['version'],notes=row['notes'],download_url=kiosk_download_url(row['version'],row['download_url'])) if row else {}
        response=jsonify(success=bool(row),data=dict(row) if row else None,**kiosk)
        response.headers['Cache-Control']='no-store'
        return response,200 if row else 404
    except Exception:
        db.session.rollback()
        return jsonify(success=False,message='Kiosk releases are unavailable.'),503


@super_admin_bp.route('/kiosk/releases/<version>/installer', methods=['GET'])
def kiosk_release_installer(version):
    """Sends a kiosk PC on to the active release's installer file (used for Drive uploads)."""
    from sqlalchemy import text
    from flask import redirect
    from services.kiosk_releases import direct_download_url
    try:
        row=db.session.execute(text('SELECT version,download_url FROM kiosk_releases WHERE active=TRUE')).mappings().first()
    except Exception:
        db.session.rollback()
        return jsonify(success=False,message='Kiosk releases are unavailable.'),503
    target=direct_download_url(row['download_url']) if row and row['version']==version else ''
    if not target:
        return jsonify(success=False,message='This kiosk version is not the active release.'),404
    response=redirect(target,302)
    response.headers['Cache-Control']='no-store'
    return response


@super_admin_bp.route('/admin/notification-context', methods=['GET','PUT'])
@require_super_admin
def manage_notification_context():
    from sqlalchemy import text
    from services.notification_context import load_notification_context,validate_notification_context
    try:
        if request.method=='PUT':
            values=validate_notification_context(request.get_json(silent=True))
            db.session.execute(text('''INSERT INTO notification_campaign_settings(id,context,enabled,fallback_title,fallback_message)
                VALUES(1,:context,:enabled,:fallback_title,:fallback_message)
                ON CONFLICT(id) DO UPDATE SET context=excluded.context,enabled=excluded.enabled,
                fallback_title=excluded.fallback_title,fallback_message=excluded.fallback_message,updated_at=now()'''),values)
            db.session.commit()
        return jsonify(success=True,data=load_notification_context())
    except ValueError as error:
        db.session.rollback()
        return jsonify(success=False,message=str(error)),400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Notification context storage failed')
        return jsonify(success=False,message='Unable to load or save notification context. Check the campaign settings migration.'),503


@super_admin_bp.route('/admin/notification-context/preview',methods=['POST'])
@require_super_admin
def preview_notification_context():
    import requests
    try:
        base=os.getenv('USER_ONBOARD_BACKEND_URL','https://hfg-user-onboard.onrender.com').strip().rstrip('/')
        if base.endswith('/api'): base=base[:-4]
        result=requests.post(base+'/api/admin/notification-context/preview',
            headers={'X-Admin-Key':os.getenv('SUPER_ADMIN_API_KEY','')},json=request.get_json(silent=True) or {},timeout=40)
        if result.status_code in (404,405):
            return jsonify(success=False,message='AI preview endpoint is not available on the user service. Deploy the updated hfg-user-onboard service and verify USER_ONBOARD_BACKEND_URL.'),503
        if result.status_code in (401,403):
            return jsonify(success=False,message='User service rejected preview access. Configure the same SUPER_ADMIN_API_KEY on hfg-onboard and hfg-user-onboard.'),503
        try:
            payload=result.json()
        except ValueError:
            return jsonify(success=False,message='User service returned an invalid preview response. Check its deployment and logs.'),502
        return jsonify(payload),result.status_code
    except requests.Timeout:
        return jsonify(success=False,message='AI preview timed out. Try again; no notifications were sent.'),504
    except requests.RequestException:
        current_app.logger.exception('Notification preview upstream request failed')
        return jsonify(success=False,message='Could not connect to the user service for AI preview.'),503
