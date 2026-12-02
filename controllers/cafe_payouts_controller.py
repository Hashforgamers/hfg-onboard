"""Super admin EOD cafe payouts API.

Admin routes use the super admin key. The cron route needs CRON_JOB_API_KEY to be
set (it moves money, so it is never open). The webhook route checks the
RazorpayX signature.
"""
import os
from datetime import date, datetime

from flask import Blueprint, current_app, jsonify, request

from controllers.super_admin_controller import require_super_admin
from services import cafe_payouts
from services.cafe_payouts import PayoutError

cafe_payouts_bp = Blueprint("cafe_payouts", __name__)


def _day(raw, default_today=True):
    if not raw:
        return cafe_payouts.now_ist().date() if default_today else None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        raise PayoutError("date must be YYYY-MM-DD")


def _actor(data=None):
    raw = (data or {}).get("actor") or request.headers.get("X-Admin-Actor") or "super_admin"
    return str(raw).strip()[:120] or "super_admin"


def _fail(exc: Exception):
    if isinstance(exc, PayoutError):
        return jsonify({"success": False, "message": str(exc)}), exc.status
    current_app.logger.error("cafe payouts error: %s", exc, exc_info=True)
    return jsonify({"success": False, "message": "Something went wrong with payouts. Please try again."}), 500


@cafe_payouts_bp.route("/admin/payouts/eod", methods=["GET"])
@require_super_admin
def payouts_eod():
    try:
        include_idle = str(request.args.get("include_idle", "")).lower() in {"1", "true", "yes"}
        return jsonify({"success": True, **cafe_payouts.eod_overview(_day(request.args.get("date")), include_idle)}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/admin/payouts/eod/vendors/<int:vendor_id>", methods=["GET"])
@require_super_admin
def payouts_vendor(vendor_id):
    try:
        return jsonify({"success": True, **cafe_payouts.vendor_detail(vendor_id, _day(request.args.get("date")))}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/admin/payouts/mark-paid", methods=["POST"])
@require_super_admin
def payouts_mark_paid():
    data = request.get_json(silent=True) or {}
    try:
        try:
            vendor_id = int(data.get("vendor_id"))
        except (TypeError, ValueError):
            raise PayoutError("vendor_id is required")
        ids = data.get("transaction_ids")
        if ids is not None and (not isinstance(ids, list) or not all(str(i).isdigit() for i in ids)):
            raise PayoutError("transaction_ids must be a list of ids")
        expected = data.get("expected_amount")
        result = cafe_payouts.mark_paid(
            vendor_id=vendor_id,
            day=_day(data.get("date")),
            utr=data.get("utr"),
            transfer_mode=data.get("transfer_mode") or "BANK",
            actor=_actor(data),
            remarks=data.get("remarks"),
            transaction_ids=[int(i) for i in ids] if ids else None,
            expected_amount=float(expected) if expected not in (None, "") else None,
        )
        return jsonify({"success": True, "result": result}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/admin/payouts/<int:payout_id>/void", methods=["POST"])
@require_super_admin
def payouts_void(payout_id):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"success": True, "result": cafe_payouts.void_payout(payout_id, data.get("reason"), _actor(data))}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/admin/payouts/vendors/<int:vendor_id>/bank/verify", methods=["POST"])
@require_super_admin
def payouts_verify_bank(vendor_id):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"success": True, "result": cafe_payouts.verify_bank(vendor_id, data.get("verified", True) is not False)}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/admin/payouts/settings", methods=["GET", "PUT"])
@require_super_admin
def payouts_settings():
    try:
        if request.method == "GET":
            return jsonify({"success": True, "settings": cafe_payouts.public_settings()}), 200
        data = request.get_json(silent=True) or {}
        return jsonify({"success": True, "settings": cafe_payouts.update_settings(data, _actor(data))}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/admin/payouts/settings/test", methods=["POST"])
@require_super_admin
def payouts_settings_test():
    try:
        return jsonify({"success": True, **cafe_payouts.test_connection()}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/admin/payouts/razorpayx/run", methods=["POST"])
@require_super_admin
def payouts_run_now():
    """Pay selected cafes (or every cafe with money due) through RazorpayX right now."""
    data = request.get_json(silent=True) or {}
    try:
        ids = data.get("vendor_ids")
        if ids is not None and (not isinstance(ids, list) or not all(str(i).isdigit() for i in ids)):
            raise PayoutError("vendor_ids must be a list of ids")
        day = _day(data.get("date"))
        if day > cafe_payouts.now_ist().date():
            raise PayoutError("You can't pay out a future day.")
        summary = cafe_payouts.run_auto_payout(day, _actor(data), [int(i) for i in ids] if ids else None, trigger="admin")
        return jsonify({"success": True, "result": summary}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/cron/payouts/eod", methods=["POST"])
def payouts_cron():
    configured = (os.getenv("CRON_JOB_API_KEY") or "").strip()
    if not configured:
        return jsonify({"success": False, "message": "Set CRON_JOB_API_KEY to enable the payout cron."}), 503
    auth = request.headers.get("Authorization", "")
    provided = request.headers.get("X-Cron-Key", "") or (auth[7:] if auth.lower().startswith("bearer ") else "")
    if provided.strip() != configured:
        return jsonify({"success": False, "message": "Unauthorized"}), 401
    try:
        return jsonify({"success": True, **cafe_payouts.cron_tick()}), 200
    except Exception as exc:
        return _fail(exc)


@cafe_payouts_bp.route("/webhooks/razorpayx", methods=["POST"])
def payouts_webhook():
    try:
        result = cafe_payouts.handle_webhook(request.get_data(cache=False), request.headers.get("X-Razorpay-Signature", ""))
        return jsonify({"success": True, **result}), 200
    except Exception as exc:
        return _fail(exc)
