"""Hash team sign-in for the super admin console: users, roles, sessions, audit log.

The console's server (vendor-Onboard) calls these endpoints with SUPER_ADMIN_API_KEY
and forwards the signed-in member's session token as ``X-Admin-Session``. Requests
that carry a session are checked against the member's role; requests with only the
key (cron jobs, other Hash services) keep working as before.
"""
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import text
from werkzeug.security import check_password_hash, generate_password_hash

SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "20261203_admin_console.sql"

SESSION_HOURS = 12
MAX_FAILED_ATTEMPTS = 5
LOCK_MINUTES = 15
MIN_PASSWORD_LENGTH = 10

ROLES = ("owner", "admin", "operations", "finance", "viewer")
ROLE_LABELS = {
    "owner": "Owner",
    "admin": "Admin",
    "operations": "Operations",
    "finance": "Finance",
    "viewer": "Viewer",
}
# What each role may change. Every role can read.
ROLE_PERMISSIONS = {
    "owner": {"cafes.write", "cafes.delete", "money.write", "settings.write", "team.manage", "team.owners", "audit.read"},
    "admin": {"cafes.write", "cafes.delete", "money.write", "settings.write", "team.manage", "audit.read"},
    "operations": {"cafes.write"},
    "finance": {"money.write"},
    "viewer": set(),
}

# The verticals of the console. A member either has all of them (areas is NULL) or only the
# listed ones. The role says what someone may change, the areas say where.
AREAS = ("cafes", "tournaments", "marketplace", "streaming", "platform")
AREA_LABELS = {
    "cafes": "Cafes and bookings",
    "tournaments": "Tournaments",
    "marketplace": "Marketplace",
    "streaming": "Streaming",
    "platform": "Platform",
}
# These reach across every vertical, so a member limited to some areas never has them.
_WHOLE_COMPANY_PERMISSIONS = {"team.manage", "team.owners", "audit.read"}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_tables_ready = False


class AdminAuthError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _session(session=None):
    if session is not None:
        return session
    from db.extensions import db

    return db.session


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def ensure_tables(session=None) -> None:
    global _tables_ready
    if _tables_ready:
        return
    s = _session(session)
    for statement in SQL_FILE.read_text().split(";"):
        lines = [ln for ln in statement.splitlines() if ln.strip() and not ln.strip().startswith("--")]
        if lines:
            s.execute(text("\n".join(lines)))
    s.execute(text("INSERT INTO admin_email_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING"))
    # Checked first: ALTER TABLE waits for every open query on the table, even when there is nothing to add.
    if not s.execute(text("""SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                             AND table_name = 'admin_users' AND column_name = 'areas'""")).first():
        s.execute(text("ALTER TABLE admin_users ADD COLUMN IF NOT EXISTS areas TEXT[]"))
    s.commit()
    _tables_ready = True


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --- permissions ------------------------------------------------------------------------

_SETTINGS_PREFIXES = (
    "/admin/payouts/settings", "/admin/whatsapp/config",
    "/admin/email/settings", "/admin/email/templates", "/admin/notification-context",
    "/admin/kiosk-releases", "/admin/tv-releases", "/admin/newsletters/send",
    "/admin/organizers/settings",  # tournament fees and the e-sport list
    "/admin/live/settings",  # Hash Live rules
    "/admin/app-offers",  # one press changes prices at many cafes
    "/admin/mail/",  # system email templates (controllers/email_admin_controller.py)
)
# Finance runs payouts, invoices (and the invoice profile printed on them), cafe
# subscriptions and the plans cafes buy. Payout settings stay with settings.write above
# because they hold the RazorpayX keys.
_MONEY_PREFIXES = ("/admin/payouts", "/admin/invoices", "/admin/settlements", "/admin/subscription-models",
                   "/admin/booking-refunds", "/admin/vouchers")
_MONEY_RE = re.compile(r"^/admin/(vendors/\d+/(subscriptions|whatsapp-credits$)|organizers/(refunds/|\d+/payment-details$))")
_VENDOR_RE = re.compile(r"^/admin/vendors/\d+/?$")
# Clearing a cafe's bookings and transactions is as final as deboarding it.
_DATA_RESET_RE = re.compile(r"^/admin/vendors/\d+/data-reset/?$")
# Session delay strike rules (global and per-cafe) are settings; forgiving a strike is a cafe action.
_DELAY_POLICY_RE = re.compile(r"^/admin/delay-strikes/(policy|cafes/\d+/policy)$")


def permission_for(method: str, path: str) -> Optional[str]:
    """The permission a console request needs, or None when any signed-in member may make it.

    ``path`` is relative to /api, for example ``/admin/vendors/7/status``.
    """
    method = (method or "GET").upper()
    path = "/" + path.strip("/")
    if path.startswith("/admin/auth/"):
        return None
    if path.startswith("/admin/team-users"):
        return "team.manage"
    if path.startswith("/admin/audit"):
        return "audit.read"
    if method in ("GET", "HEAD", "OPTIONS"):
        return None
    if path.endswith("/preview") or path in ("/admin/whatsapp/validate",):
        return None
    if _DELAY_POLICY_RE.match(path):
        return "settings.write"
    if path.startswith(_SETTINGS_PREFIXES) or path == "/admin/email/test":
        return "settings.write"
    if path.startswith(_MONEY_PREFIXES) or _MONEY_RE.match(path):
        return "money.write"
    if method == "DELETE" and _VENDOR_RE.match(path):
        return "cafes.delete"
    if _DATA_RESET_RE.match(path):
        return "cafes.delete"
    return "cafes.write"


def can(role: str, permission: Optional[str]) -> bool:
    return permission is None or permission in ROLE_PERMISSIONS.get(role, set())


def member_can(user: dict, permission: Optional[str]) -> bool:
    """Like can(), for a signed-in member: being limited to some areas removes a few permissions."""
    return permission is None or permission in user["permissions"]


# First match wins. Everything else under /admin (cafes, bookings, payouts, plans, analytics,
# leads, follow-ups, the cafe summary) belongs to cafes.
_AREA_PREFIXES = (
    ("/admin/organizers", ("tournaments",)),
    ("/admin/live", ("streaming",)),
    ("/admin/whatsapp", ("platform",)),
    ("/admin/newsletters", ("platform",)),
    ("/admin/notification-context", ("platform",)),
    ("/admin/kiosk-releases", ("platform",)),
    ("/admin/tv-releases", ("platform",)),
    ("/admin/mail", ("platform",)),
    ("/admin/email/send", ("cafes",)),
    ("/admin/email", ("platform",)),
    ("/collaborators", ("marketplace",)),
    ("/products", ("marketplace",)),
)
# Cafe screens also read the email templates and the emails sent to a cafe.
_CAFE_EMAIL_READS = ("/admin/email/templates", "/admin/email/log", "/admin/email/settings")


def areas_for(method: str, path: str) -> Optional[tuple]:
    """The areas that open this request (any one is enough), or None when it isn't tied to one."""
    path = "/" + path.strip("/")

    def under(prefix):
        return path == prefix or path.startswith(prefix + "/")

    if under("/admin/auth") or under("/admin/team-users") or under("/admin/audit"):
        return None  # sign-in is for everyone; team and audit are permissions
    if any(under(p) for p in _CAFE_EMAIL_READS) and ((method or "GET").upper() in ("GET", "HEAD") or path.endswith("/preview")):
        return ("platform", "cafes")
    for prefix, areas in _AREA_PREFIXES:
        if under(prefix):
            return areas
    return ("cafes",)


def in_areas(user: dict, areas: Optional[tuple]) -> bool:
    mine = user.get("areas")
    return mine is None or areas is None or any(a in mine for a in areas)


def _check_areas(raw, role: str) -> Optional[list]:
    """None (every vertical) or the chosen ones in a fixed order. Owners always have everything."""
    if raw is None or role == "owner":
        return None
    if not isinstance(raw, list) or any(a not in AREAS for a in raw):
        raise AdminAuthError(f"Areas must be a list of: {', '.join(AREAS)}.")
    chosen = [a for a in AREAS if a in raw]
    if not chosen:
        raise AdminAuthError("Choose at least one area.")
    return None if len(chosen) == len(AREAS) else chosen


# --- users ------------------------------------------------------------------------------

def _public_user(row) -> dict:
    role = row["role"]
    areas = None if role == "owner" or row.get("areas") is None else [a for a in AREAS if a in row["areas"]]
    permissions = ROLE_PERMISSIONS.get(role, set())
    if areas is not None:
        permissions = permissions - _WHOLE_COMPANY_PERMISSIONS
    return {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "role": role,
        "role_label": ROLE_LABELS.get(role, role.title()),
        "is_active": bool(row["is_active"]),
        "must_change_password": bool(row["must_change_password"]),
        "last_login_at": row["last_login_at"].isoformat() if row["last_login_at"] else None,
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "permissions": sorted(permissions),
        "areas": areas,
    }


def _clean_email(raw) -> str:
    email = str(raw or "").strip().lower()
    if len(email) > 254 or not _EMAIL_RE.match(email):
        raise AdminAuthError("Enter a valid email address.")
    return email


def _clean_name(raw) -> str:
    name = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not 2 <= len(name) <= 120:
        raise AdminAuthError("Enter a name between 2 and 120 characters.")
    return name


def _check_password(raw) -> str:
    password = str(raw or "")
    if len(password) < MIN_PASSWORD_LENGTH or len(password) > 200:
        raise AdminAuthError(f"Passwords need at least {MIN_PASSWORD_LENGTH} characters.")
    if password.lower() == password or password.upper() == password or not re.search(r"\d", password):
        raise AdminAuthError("Use upper and lower case letters and at least one number.")
    return password


def _check_role(raw) -> str:
    role = str(raw or "").strip().lower()
    if role not in ROLES:
        raise AdminAuthError(f"Role must be one of: {', '.join(ROLES)}.")
    return role


def generate_temp_password() -> str:
    # Readable but strong: 4 groups, mixed case and digits.
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    body = "".join(secrets.choice(alphabet) for _ in range(14))
    return f"Hf{body[:4]}-{body[4:9]}-{body[9:]}7"


def user_count(session=None) -> int:
    s = _session(session)
    ensure_tables(s)
    return int(s.execute(text("SELECT COUNT(*) FROM admin_users")).scalar() or 0)


def bootstrap_owner(email, name, password, session=None) -> dict:
    """Create the first owner. Only works while no team member exists."""
    s = _session(session)
    ensure_tables(s)
    email, name, password = _clean_email(email), _clean_name(name), _check_password(password)
    s.execute(text("LOCK TABLE admin_users IN EXCLUSIVE MODE"))
    if int(s.execute(text("SELECT COUNT(*) FROM admin_users")).scalar() or 0):
        s.rollback()
        raise AdminAuthError("An owner already exists. Sign in instead.", 409)
    row = s.execute(text("""
        INSERT INTO admin_users (email, name, role, password_hash, created_by)
        VALUES (:e, :n, 'owner', :h, 'bootstrap') RETURNING *
    """), {"e": email, "n": name, "h": generate_password_hash(password)}).mappings().one()
    audit(s, None, email, "auth.bootstrap", "admin_user", row["id"], commit=False)
    s.commit()
    return _public_user(row)


def list_users(session=None) -> list:
    s = _session(session)
    ensure_tables(s)
    rows = s.execute(text("SELECT * FROM admin_users ORDER BY is_active DESC, role, lower(name)")).mappings().all()
    return [_public_user(r) for r in rows]


def create_user(actor: dict, data: dict, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    email, name, role = _clean_email(data.get("email")), _clean_name(data.get("name")), _check_role(data.get("role") or "viewer")
    if role == "owner" and not can(actor["role"], "team.owners"):
        raise AdminAuthError("Only an owner can add another owner.", 403)
    areas = _check_areas(data.get("areas"), role)
    supplied = data.get("password")
    password = _check_password(supplied) if supplied else generate_temp_password()
    if s.execute(text("SELECT 1 FROM admin_users WHERE lower(email) = :e"), {"e": email}).first():
        raise AdminAuthError("A team member with this email already exists.", 409)
    row = s.execute(text("""
        INSERT INTO admin_users (email, name, role, areas, password_hash, must_change_password, created_by)
        VALUES (:e, :n, :r, CAST(:ar AS TEXT[]), :h, TRUE, :by) RETURNING *
    """), {"e": email, "n": name, "r": role, "ar": areas, "h": generate_password_hash(password), "by": actor["email"]}).mappings().one()
    audit(s, actor["id"], actor["email"], "team.create", "admin_user", row["id"], {"role": role, "areas": areas or "all"}, commit=False)
    s.commit()
    result = _public_user(row)
    if not supplied:
        result["temporary_password"] = password
    return result


def _active_owner_count(s, excluding: Optional[int] = None) -> int:
    return int(s.execute(text(
        "SELECT COUNT(*) FROM admin_users WHERE role = 'owner' AND is_active AND id <> COALESCE(:x, -1)"
    ), {"x": excluding}).scalar() or 0)


def update_user(actor: dict, user_id: int, data: dict, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    row = s.execute(text("SELECT * FROM admin_users WHERE id = :i FOR UPDATE"), {"i": user_id}).mappings().first()
    if not row:
        raise AdminAuthError("Team member not found.", 404)
    is_owner_actor = can(actor["role"], "team.owners")
    if row["role"] == "owner" and not is_owner_actor:
        raise AdminAuthError("Only an owner can change an owner.", 403)
    changes, params, result_extra = [], {"i": user_id}, {}
    if "name" in data:
        changes.append("name = :n")
        params["n"] = _clean_name(data["name"])
    if "role" in data:
        role = _check_role(data["role"])
        if role == "owner" and not is_owner_actor:
            raise AdminAuthError("Only an owner can make someone an owner.", 403)
        if row["role"] == "owner" and role != "owner" and _active_owner_count(s, user_id) == 0:
            raise AdminAuthError("Keep at least one active owner.")
        if user_id == actor["id"] and role != row["role"]:
            raise AdminAuthError("You can't change your own role.")
        changes.append("role = :r")
        params["r"] = role
    if "areas" in data or data.get("role") == "owner":
        areas = _check_areas(data.get("areas"), params.get("r", row["role"]))
        if user_id == actor["id"] and areas != _public_user(row)["areas"]:
            raise AdminAuthError("You can't change your own areas.")
        changes.append("areas = CAST(:ar AS TEXT[])")
        params["ar"] = areas
    if "is_active" in data:
        active = bool(data["is_active"])
        if user_id == actor["id"] and not active:
            raise AdminAuthError("You can't deactivate yourself.")
        if not active and row["role"] == "owner" and _active_owner_count(s, user_id) == 0:
            raise AdminAuthError("Keep at least one active owner.")
        changes.append("is_active = :a")
        params["a"] = active
        if not active:
            s.execute(text("UPDATE admin_sessions SET revoked_at = now() WHERE user_id = :i AND revoked_at IS NULL"), {"i": user_id})
    if data.get("reset_password"):
        temp = generate_temp_password()
        changes += ["password_hash = :h", "must_change_password = TRUE", "failed_attempts = 0", "locked_until = NULL"]
        params["h"] = generate_password_hash(temp)
        s.execute(text("UPDATE admin_sessions SET revoked_at = now() WHERE user_id = :i AND revoked_at IS NULL"), {"i": user_id})
        result_extra["temporary_password"] = temp
    if data.get("unlock"):
        changes += ["failed_attempts = 0", "locked_until = NULL"]
    if not changes:
        raise AdminAuthError("Nothing to change.")
    updated = s.execute(text(f"UPDATE admin_users SET {', '.join(changes)}, updated_at = now() WHERE id = :i RETURNING *"), params).mappings().one()
    detail = {k: v for k, v in data.items() if k in ("role", "areas", "is_active", "reset_password", "unlock")}
    audit(s, actor["id"], actor["email"], "team.update", "admin_user", user_id, detail, commit=False)
    s.commit()
    return {**_public_user(updated), **result_extra}


# --- sessions ---------------------------------------------------------------------------

def login(email, password, ip: str = "", user_agent: str = "", session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    email = str(email or "").strip().lower()
    generic = AdminAuthError("Email or password is incorrect.", 401)
    row = s.execute(text("SELECT * FROM admin_users WHERE lower(email) = :e FOR UPDATE"), {"e": email}).mappings().first()
    if not row:
        # Spend similar time as a real check so emails can't be probed by timing.
        check_password_hash(generate_password_hash("not-a-user"), str(password or ""))
        audit(s, None, email[:254], "auth.login_failed", detail={"reason": "unknown_email"}, ip=ip)
        raise generic
    if row["locked_until"] and row["locked_until"] > now_utc():
        s.rollback()
        minutes = max(1, int((row["locked_until"] - now_utc()).total_seconds() // 60) + 1)
        raise AdminAuthError(f"Too many attempts. Try again in {minutes} minutes or ask an owner to unlock you.", 429)
    if not check_password_hash(row["password_hash"], str(password or "")):
        attempts = int(row["failed_attempts"] or 0) + 1
        locked = now_utc() + timedelta(minutes=LOCK_MINUTES) if attempts >= MAX_FAILED_ATTEMPTS else None
        s.execute(text("UPDATE admin_users SET failed_attempts = :a, locked_until = :l WHERE id = :i"),
                  {"a": 0 if locked else attempts, "l": locked, "i": row["id"]})
        audit(s, row["id"], row["email"], "auth.login_failed", "admin_user", row["id"], {"locked": bool(locked)}, ip=ip, commit=False)
        s.commit()
        raise generic
    if not row["is_active"]:
        s.rollback()
        raise AdminAuthError("This account is deactivated. Ask an owner to turn it back on.", 403)
    token = secrets.token_urlsafe(32)
    expires = now_utc() + timedelta(hours=SESSION_HOURS)
    s.execute(text("""
        INSERT INTO admin_sessions (user_id, token_hash, expires_at, ip, user_agent)
        VALUES (:u, :t, :x, :ip, :ua)
    """), {"u": row["id"], "t": token_hash(token), "x": expires, "ip": (ip or "")[:64], "ua": (user_agent or "")[:300]})
    user = s.execute(text("""
        UPDATE admin_users SET failed_attempts = 0, locked_until = NULL, last_login_at = now() WHERE id = :i RETURNING *
    """), {"i": row["id"]}).mappings().one()
    s.execute(text("DELETE FROM admin_sessions WHERE expires_at < now() - interval '7 days'"))
    audit(s, row["id"], row["email"], "auth.login", "admin_user", row["id"], ip=ip, commit=False)
    s.commit()
    return {"token": token, "expires_at": expires.isoformat(), "user": _public_user(user)}


def resolve_session(token: str, session=None) -> Optional[dict]:
    """The signed-in member for a session token, or None when it is missing, expired or revoked."""
    if not token or len(token) > 200:
        return None
    s = _session(session)
    ensure_tables(s)
    row = s.execute(text("""
        SELECT u.*, se.id AS session_id, se.last_seen_at AS session_seen, se.expires_at AS session_expires
        FROM admin_sessions se JOIN admin_users u ON u.id = se.user_id
        WHERE se.token_hash = :t AND se.revoked_at IS NULL AND se.expires_at > now() AND u.is_active
    """), {"t": token_hash(token)}).mappings().first()
    if not row:
        return None
    if row["session_seen"] < now_utc() - timedelta(minutes=5):
        s.execute(text("UPDATE admin_sessions SET last_seen_at = now() WHERE id = :i"), {"i": row["session_id"]})
        s.commit()
    user = _public_user(row)
    user["session_id"] = row["session_id"]
    user["session_expires_at"] = row["session_expires"].isoformat()
    return user


def logout(token: str, session=None) -> None:
    s = _session(session)
    ensure_tables(s)
    s.execute(text("UPDATE admin_sessions SET revoked_at = now() WHERE token_hash = :t AND revoked_at IS NULL"), {"t": token_hash(token)})
    s.commit()


def change_password(user: dict, current_password, new_password, session=None) -> None:
    s = _session(session)
    ensure_tables(s)
    row = s.execute(text("SELECT * FROM admin_users WHERE id = :i FOR UPDATE"), {"i": user["id"]}).mappings().one()
    if not check_password_hash(row["password_hash"], str(current_password or "")):
        s.rollback()
        raise AdminAuthError("Your current password is incorrect.", 400)
    new_password = _check_password(new_password)
    if check_password_hash(row["password_hash"], new_password):
        s.rollback()
        raise AdminAuthError("Choose a password you haven't used here.")
    s.execute(text("UPDATE admin_users SET password_hash = :h, must_change_password = FALSE, updated_at = now() WHERE id = :i"),
              {"h": generate_password_hash(new_password), "i": user["id"]})
    # Sign out every other device.
    s.execute(text("UPDATE admin_sessions SET revoked_at = now() WHERE user_id = :i AND id <> :sid AND revoked_at IS NULL"),
              {"i": user["id"], "sid": user.get("session_id") or -1})
    audit(s, user["id"], user["email"], "auth.password_changed", "admin_user", user["id"], commit=False)
    s.commit()


# --- audit ------------------------------------------------------------------------------

def audit(s, actor_id, actor_email, action, target_type=None, target_id=None, detail=None, status_code=None, ip=None, commit=True):
    import json

    s.execute(text("""
        INSERT INTO admin_audit_log (actor_id, actor_email, action, target_type, target_id, status_code, detail, ip)
        VALUES (:a, :e, :act, :tt, :ti, :sc, CAST(:d AS JSONB), :ip)
    """), {"a": actor_id, "e": actor_email, "act": str(action)[:160], "tt": target_type,
           "ti": None if target_id is None else str(target_id)[:64], "sc": status_code,
           "d": json.dumps(detail, default=str) if detail else None, "ip": (ip or "")[:64] or None})
    if commit:
        s.commit()


_TARGET_RES = (
    (re.compile(r"^/admin/vendors/(\d+)"), "vendor"),
    (re.compile(r"^/admin/payouts/(\d+)"), "payout"),
    (re.compile(r"^/admin/invoices/(\d+)"), "invoice"),
    (re.compile(r"^/admin/booking-refunds/(\d+)"), "booking_refund"),
    (re.compile(r"^/admin/organizers/(\d+)"), "host"),
    (re.compile(r"^/admin/organizers/tournaments/([0-9a-f-]{36})"), "tournament"),
    (re.compile(r"^/admin/followups/(\d+)"), "followup"),
    (re.compile(r"^/admin/onboarding-leads/(\d+)"), "lead"),
    (re.compile(r"^/admin/winback/(\d+)"), "vendor"),
    (re.compile(r"^/admin/subscription-models/([a-z0-9_]+)"), "plan"),
    (re.compile(r"^/collaborators/([0-9a-f-]{36})"), "partner"),
    (re.compile(r"^/products/([0-9a-f-]{36})"), "product"),
    (re.compile(r"^/admin/app-offers/(\d+)"), "offer"),
    (re.compile(r"^/admin/vouchers/(\d+)"), "voucher"),
    (re.compile(r"^/admin/live/streams/([A-Za-z0-9_-]+)"), "stream"),
    (re.compile(r"^/admin/live/hosts/([A-Za-z0-9_-]+)"), "streamer"),
    (re.compile(r"^/admin/team-users/(\d+)"), "admin_user"),
    (re.compile(r"^/admin/email/templates/([a-z0-9_]+)"), "email_template"),
    (re.compile(r"^/admin/mail/templates/([a-z0-9_.]+)"), "system_email_template"),
)


def audit_request(user: Optional[dict], method: str, path: str, status_code: int, ip: str = "", session=None) -> None:
    """Record a console change (never the request body)."""
    path = "/" + path.strip("/")
    target_type = target_id = None
    for pattern, kind in _TARGET_RES:
        match = pattern.match(path)
        if match:
            target_type, target_id = kind, match.group(1)
            break
    s = _session(session)
    try:
        audit(s, user["id"] if user else None, user["email"] if user else "api_key",
              f"{method.upper()} {path}", target_type, target_id, status_code=status_code, ip=ip)
    except Exception:
        s.rollback()


def list_audit(page: int = 1, per_page: int = 50, target_type: Optional[str] = None, target_id: Optional[str] = None,
               actor_id: Optional[int] = None, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    where, params = [], {}
    if target_type:
        where.append("target_type = :tt")
        params["tt"] = target_type
    if target_id:
        where.append("target_id = :ti")
        params["ti"] = str(target_id)
    if actor_id:
        where.append("actor_id = :ai")
        params["ai"] = actor_id
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    total = int(s.execute(text(f"SELECT COUNT(*) FROM admin_audit_log {clause}"), params).scalar() or 0)
    rows = s.execute(text(f"""
        SELECT id, actor_id, actor_email, action, target_type, target_id, status_code, detail, created_at
        FROM admin_audit_log {clause} ORDER BY created_at DESC, id DESC LIMIT :lim OFFSET :off
    """), {**params, "lim": per_page, "off": (page - 1) * per_page}).mappings().all()
    return {
        "entries": [{**dict(r), "created_at": r["created_at"].isoformat()} for r in rows],
        "pagination": {"page": page, "per_page": per_page, "total": total, "total_pages": (total + per_page - 1) // per_page},
    }
