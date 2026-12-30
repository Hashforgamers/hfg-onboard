# app/__init__.py

import logging
import os
import time
import uuid
from flask import Flask, request, g
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import HTTPException
from .config import Config
from db.extensions import db, migrate, mail, redis_client
from controllers.controllers import vendor_bp
from controllers.super_admin_controller import has_admin_key, super_admin_bp
from controllers.email_admin_controller import email_admin_bp
from controllers.vendor_games import vendor_games_bp
from controllers.collaborator_controller import collaborator_bp
from controllers.order_controller import order_bp
from controllers.onboarding_leads_controller import onboarding_leads_bp
from controllers.admin_analytics_controller import admin_analytics_bp
from controllers.cafe_payouts_controller import cafe_payouts_bp
from controllers.admin_console_controller import admin_console_bp
from controllers.cafe_winback_controller import cafe_winback_bp
from controllers.delay_strikes_controller import delay_strikes_bp
from controllers.cafe_bookings_controller import cafe_bookings_bp
from controllers.cafe_devices_controller import cafe_devices_bp
from controllers.subscription_schedule_controller import subscription_schedule_bp
from controllers.tv_releases_controller import tv_releases_bp
from controllers.organizers_controller import organizers_bp
from controllers.live_controller import live_bp
from services.observability import install_observability
from services.vendor_route_guard import ALWAYS, install_vendor_route_guard


def _is_insecure_secret(value: str, placeholders: set[str]) -> bool:
    if not value:
        return True
    candidate = str(value).strip()
    if candidate in placeholders:
        return True
    return len(candidate) < 32


def _validate_production_config(app: Flask) -> None:
    app_env = str(app.config.get("APP_ENV", "development")).lower()
    is_production = app_env in {"prod", "production"}
    if not is_production:
        return
    insecure_secret = _is_insecure_secret(
        app.config.get("SECRET_KEY", ""),
        {"your_secret_key", "dev-secret-change-me", "changeme"},
    )
    if insecure_secret:
        raise RuntimeError(
            "In production, SECRET_KEY must be set to a strong non-default value with length >= 32."
        )


def create_app():
    app = Flask(__name__)
    
    # Load configuration
    app.config.from_object(Config)
    _validate_production_config(app)
    if app.config.get("TRUST_PROXY", True):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
    
    # CORS: allow any origin (no credentials) for dashboard/app clients
    CORS(
        app,
        resources={r"/*": {"origins": "*"}},
        methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'],
        allow_headers=['Content-Type', 'Authorization', 'X-Admin-Key', 'X-Client-Source', 'X-Admin-Session', 'X-Admin-Actor'],
        supports_credentials=False,
        expose_headers=['Content-Type', 'Authorization', 'X-Request-Id'],
        max_age=3600
    )
    
    # Initialize extensions
    db.init_app(app)
    migrate.init_app(app, db)
    mail.init_app(app)
    # Note: No Session(app) needed - we use Redis directly!
    
    # Register blueprints
    app.register_blueprint(vendor_bp, url_prefix='/api')
    app.register_blueprint(super_admin_bp, url_prefix='/api')
    app.register_blueprint(email_admin_bp, url_prefix='/api')
    app.register_blueprint(vendor_games_bp, url_prefix='/api')
    app.register_blueprint(collaborator_bp, url_prefix='/api')
    app.register_blueprint(order_bp, url_prefix='/api')
    app.register_blueprint(onboarding_leads_bp, url_prefix='/api')
    app.register_blueprint(admin_analytics_bp, url_prefix='/api')
    app.register_blueprint(cafe_payouts_bp, url_prefix='/api')
    app.register_blueprint(admin_console_bp, url_prefix='/api')
    app.register_blueprint(cafe_winback_bp, url_prefix='/api')
    app.register_blueprint(delay_strikes_bp, url_prefix='/api')
    app.register_blueprint(cafe_bookings_bp, url_prefix='/api')
    app.register_blueprint(cafe_devices_bp, url_prefix='/api')
    app.register_blueprint(subscription_schedule_bp, url_prefix='/api')
    app.register_blueprint(tv_releases_bp, url_prefix='/api')
    app.register_blueprint(organizers_bp, url_prefix='/api')
    app.register_blueprint(live_bp, url_prefix='/api')

    # Configure logging
    debug_mode = os.getenv("DEBUG_MODE", "false").lower() == "true"
    log_level = logging.DEBUG if debug_mode else logging.INFO
    logging.basicConfig(
        level=log_level, 
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    app.logger.setLevel(log_level)
    
    # Request timing middleware for performance monitoring
    @app.before_request
    def before_request():
        g.request_start = time.perf_counter()
        request.start_time = time.time()
        g.request_id = (
            request.headers.get("X-Request-Id")
            or request.headers.get("X-Correlation-Id")
            or str(uuid.uuid4())
        )
        if debug_mode:
            app.logger.debug(f"🚀 Started {request.method} {request.path}")
    
    @app.after_request
    def after_request(response):
        response.headers["X-Request-Id"] = getattr(g, "request_id", "")
        if hasattr(request, 'start_time'):
            elapsed = (time.time() - request.start_time) * 1000
            if app.config.get("API_ENABLE_TIMING_HEADERS", True):
                response.headers["X-Response-Time-Ms"] = f"{elapsed:.2f}"
            response.headers.setdefault(
                "Cache-Control",
                app.config.get("API_DEFAULT_CACHE_CONTROL", "no-store"),
            )
            
            # Log slow requests (over 500ms)
            slow_ms = int(app.config.get("API_SLOW_REQUEST_MS", 120) or 120)
            if elapsed > slow_ms:
                app.logger.warning(
                    f"⚠️  SLOW REQUEST: {request.method} {request.path} "
                    f"took {elapsed:.2f}ms - Status: {response.status_code}"
                )
            elif debug_mode:
                app.logger.info(
                    f"✅ {request.method} {request.path} "
                    f"took {elapsed:.2f}ms - Status: {response.status_code}"
                )
        
        return response
    
    # Global error handler
    @app.errorhandler(Exception)
    def handle_exception(e):
        # Keep HTTP errors (404/405/etc.) as-is instead of masking as 500.
        if isinstance(e, HTTPException):
            return {
                'success': False,
                'message': ('Documents are too large. Each document must be 8 MB or smaller.'
                            if e.code == 413 else e.description),
                'code': e.code,
                'request_id': getattr(g, 'request_id', ''),
            }, e.code
        app.logger.error(f"❌ Unhandled exception: {str(e)}", exc_info=True)
        return {
            'success': False,
            'message': 'Internal server error. Please try again.'
        }, 500

    @app.route('/', methods=['GET', 'HEAD'])
    def root():
        return {'status': 'ok', 'service': 'hfg-onboard'}, 200
    
    # Health check endpoint
    @app.route('/api/health', methods=['GET'])
    def health_check():
        """Health check endpoint for monitoring"""
        try:
            # Test database connection
            db.session.execute('SELECT 1')
            
            # Test Redis connection
            redis_client.ping()
            
            return {
                'status': 'ok',
                'database': 'connected',
                'redis': 'connected',
                'timestamp': time.time()
            }, 200
        except Exception as e:
            app.logger.error(f"❌ Health check failed: {str(e)}")
            return {
                'status': 'error',
                'message': str(e),
                'timestamp': time.time()
            }, 500

    install_vendor_route_guard(app, (
        (('POST',), r'^/api/vendor/(?P<vendor>\d+)/(add-image|extendSlotWindow)$'),
        (('DELETE',), r'^/api/vendor/(?P<vendor>\d+)/delete-image/\d+$'),
        (('GET',), r'^/api/vendor/(?P<vendor>\d+)/(documents|dashboard)$', ALWAYS),
        (('GET',), r'^/api/vendors/(?P<vendor>\d+)/orders$'),
        (('POST',), r'^/api/upload-photos/(?P<vendor>\d+)$'),
        (('POST', 'DELETE'), r'^/api/vendors/(?P<vendor>\d+)/supported-games$'),
    ), allow=has_admin_key)
    from services.staff_activity import install_staff_activity
    install_staff_activity(app)
    install_observability(app, 'hfg-onboard', db)

    return app
