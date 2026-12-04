"""Super-admin analytics endpoints (replaces the Retool "Hash for Gamers" analytics pages)."""
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy.exc import OperationalError, ProgrammingError

from controllers.super_admin_controller import require_super_admin
from services import admin_analytics as analytics

admin_analytics_bp = Blueprint('admin_analytics', __name__)


@admin_analytics_bp.route('/admin/analytics/reports', methods=['GET'])
@require_super_admin
def list_analytics_reports():
    return jsonify(success=True, reports=sorted(analytics.REPORTS), page_size=analytics.PAGE_SIZE), 200


@admin_analytics_bp.route('/admin/analytics/<report>', methods=['GET'])
@require_super_admin
def get_analytics_report(report):
    if report not in analytics.REPORTS:
        return jsonify(success=False, message='Unknown report'), 404
    try:
        params = analytics.parse_params(request.args)
    except analytics.ReportError as exc:
        return jsonify(success=False, message=str(exc)), 400
    try:
        result = analytics.run_report(report, params)
    except ProgrammingError as exc:
        # A table this report reads is missing in this database (for example fcm_tokens).
        current_app.logger.warning('admin_analytics_missing_relation report=%s error=%s', report, exc.orig)
        return jsonify(success=False, unavailable=True, message='This report needs a table that is not in this database.'), 200
    except OperationalError as exc:
        if 'statement timeout' in str(exc.orig).lower():
            return jsonify(success=False, message='Report took too long. Try a shorter date range.'), 504
        current_app.logger.error('admin_analytics_failed report=%s exception_type=%s', report, type(exc).__name__)
        return jsonify(success=False, message='Could not load report'), 500
    except Exception as exc:  # noqa: BLE001 - never leak SQL to the client
        current_app.logger.error('admin_analytics_failed report=%s exception_type=%s', report, type(exc).__name__)
        return jsonify(success=False, message='Could not load report'), 500
    response = jsonify(success=True, report=report, **result)
    response.headers['Cache-Control'] = 'no-store'
    return response, 200
