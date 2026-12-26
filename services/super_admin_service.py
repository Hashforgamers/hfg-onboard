import os
import random
import string
import html
import hashlib
import secrets
import re
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional, Dict, List

import requests
from flask import current_app
from flask_mail import Message
from services.circuit import circuit
from services.document_files import preview_kind
from services.hash_mail import render as render_email, send_template
from sqlalchemy import String, and_, bindparam, case, cast, func, inspect, literal_column, or_, text
from werkzeug.security import generate_password_hash

from db.extensions import db, mail
from services.email_template import build_hfg_email_html
from services.seo_ping import ping_vendors
from models.contactInfo import ContactInfo
from models.document import Document
from models.passwordManager import PasswordManager
from models.physicalAddress import PhysicalAddress
from models.transaction import Transaction
from models.vendor import Vendor, clean_display_name
from models.vendorPin import VendorPin
from models.vendorStatus import VendorStatus


class SuperAdminService:
    ALLOWED_STATUSES = {
        "pending_verification",
        "active",
        "inactive",
        "rejected",
        "suspended",
    }

    APP_PAYMENT_MODES = {
        "payment_gateway",
        "upi",
        "debit_card",
        "credit_card",
        "wallet",
        "online",
        "app",
        "razorpay",
        "netbanking",
    }

    PENDING_SETTLEMENT_STATES = {"", "pending", "unpaid", "due"}
    COMPLETE_SETTLEMENT_STATES = {"processed", "completed", "paid", "settled"}

    _table_cache: Dict[str, bool] = {}

    @staticmethod
    def _dashboard_service_url() -> str:
        return (os.getenv("DASHBOARD_SERVICE_URL") or "https://hfg-dashboard.onrender.com").rstrip("/")

    @staticmethod
    def _onboard_public_url() -> str:
        return (os.getenv("ONBOARD_PUBLIC_URL") or os.getenv("SELF_ONBOARD_BACKEND_URL") or "https://hfg-onboard.onrender.com").rstrip("/")

    @staticmethod
    def _token_hash(raw_token: str) -> str:
        return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _admin_proxy_headers() -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        admin_key = (os.getenv("SUPER_ADMIN_API_KEY") or "").strip()
        if admin_key:
            headers["x-admin-key"] = admin_key
        return headers

    @staticmethod
    def _ensure_deactivation_notice_table():
        if SuperAdminService._has_table("vendor_deactivation_notifications"):
            return
        try:
            db.session.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS vendor_deactivation_notifications (
                      id BIGSERIAL PRIMARY KEY,
                      vendor_id INTEGER NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
                      sent_to_email VARCHAR(255),
                      reason TEXT,
                      loss_summary TEXT,
                      sent_by VARCHAR(128) DEFAULT 'super_admin',
                      sent_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    CREATE INDEX IF NOT EXISTS idx_vendor_deactivation_notice_vendor_sent
                    ON vendor_deactivation_notifications (vendor_id, sent_at DESC)
                    """
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        SuperAdminService._table_cache["vendor_deactivation_notifications"] = True

    @staticmethod
    def _ensure_promotion_token_table():
        if SuperAdminService._has_table("vendor_promotion_tokens"):
            return
        try:
            db.session.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS vendor_promotion_tokens (
                      id BIGSERIAL PRIMARY KEY,
                      vendor_id INTEGER NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
                      promo_code VARCHAR(64) NOT NULL,
                      token_hash VARCHAR(128) NOT NULL UNIQUE,
                      recipient_email VARCHAR(255),
                      login_email VARCHAR(255),
                      sent_by VARCHAR(128) DEFAULT 'super_admin',
                      sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                      expires_at TIMESTAMPTZ NOT NULL,
                      used_at TIMESTAMPTZ NULL,
                      used_ip VARCHAR(64),
                      used_user_agent TEXT
                    )
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    CREATE INDEX IF NOT EXISTS idx_vendor_promotion_tokens_vendor_sent
                    ON vendor_promotion_tokens (vendor_id, sent_at DESC)
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    CREATE INDEX IF NOT EXISTS idx_vendor_promotion_tokens_token_hash
                    ON vendor_promotion_tokens (token_hash)
                    """
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        SuperAdminService._table_cache["vendor_promotion_tokens"] = True

    @staticmethod
    def _ensure_newsletter_log_table():
        if SuperAdminService._has_table("vendor_newsletter_logs"):
            return
        try:
            db.session.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS vendor_newsletter_logs (
                      id BIGSERIAL PRIMARY KEY,
                      campaign_id VARCHAR(64) NOT NULL,
                      vendor_id INTEGER REFERENCES vendors(id) ON DELETE SET NULL,
                      sent_to_email VARCHAR(255) NOT NULL,
                      topic VARCHAR(255) NOT NULL,
                      content TEXT NOT NULL,
                      status VARCHAR(32) NOT NULL DEFAULT 'sent',
                      error_message TEXT,
                      sent_by VARCHAR(128) DEFAULT 'super_admin',
                      sent_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    CREATE INDEX IF NOT EXISTS idx_vendor_newsletter_logs_campaign
                    ON vendor_newsletter_logs (campaign_id, sent_at DESC)
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    CREATE INDEX IF NOT EXISTS idx_vendor_newsletter_logs_vendor
                    ON vendor_newsletter_logs (vendor_id, sent_at DESC)
                    """
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        SuperAdminService._table_cache["vendor_newsletter_logs"] = True

    @staticmethod
    def _deactivation_notice_summary_map(vendor_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        if not vendor_ids:
            return {}
        SuperAdminService._ensure_deactivation_notice_table()
        if not SuperAdminService._has_table("vendor_deactivation_notifications"):
            return {}

        sql = text(
            """
            SELECT vendor_id,
                   COUNT(*) AS sent_count,
                   MAX(sent_at) AS last_sent_at
            FROM vendor_deactivation_notifications
            WHERE vendor_id IN :vendor_ids
            GROUP BY vendor_id
            """
        ).bindparams(bindparam("vendor_ids", expanding=True))
        rows = db.session.execute(sql, {"vendor_ids": vendor_ids}).mappings().all()
        out: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            out[int(row["vendor_id"])] = {
                "sent_count": int(row["sent_count"] or 0),
                "last_sent_at": row["last_sent_at"],
            }
        return out

    @staticmethod
    def _has_table(table_name: str) -> bool:
        if table_name in SuperAdminService._table_cache:
            return SuperAdminService._table_cache[table_name]
        try:
            exists = inspect(db.engine).has_table(table_name)
        except Exception:
            exists = False
        SuperAdminService._table_cache[table_name] = bool(exists)
        return bool(exists)

    @staticmethod
    def _latest_status_subquery():
        latest_ts = (
            db.session.query(
                VendorStatus.vendor_id.label("vendor_id"),
                func.max(VendorStatus.updated_at).label("updated_at"),
            )
            .group_by(VendorStatus.vendor_id)
            .subquery()
        )
        latest_status = (
            db.session.query(
                VendorStatus.vendor_id.label("vendor_id"),
                VendorStatus.status.label("status"),
                VendorStatus.updated_at.label("status_updated_at"),
            )
            .join(
                latest_ts,
                and_(
                    latest_ts.c.vendor_id == VendorStatus.vendor_id,
                    latest_ts.c.updated_at == VendorStatus.updated_at,
                ),
            )
            .subquery()
        )
        return latest_status

    @staticmethod
    def _normalize_bool(value: Any, default: bool = False) -> bool:
        if value is None:
            return default
        return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}

    @staticmethod
    def _mask_secret(value: Optional[str], keep: int = 2) -> Optional[str]:
        if not value:
            return None
        raw = str(value)
        if len(raw) <= keep:
            return "*" * len(raw)
        return ("*" * (len(raw) - keep)) + raw[-keep:]

    @staticmethod
    def _parse_iso_date(raw: Optional[str]) -> date:
        if not raw:
            return datetime.now(timezone.utc).date()
        try:
            return date.fromisoformat(str(raw).strip())
        except ValueError:
            raise ValueError("date must be in YYYY-MM-DD format")

    @staticmethod
    def _generate_password(length: int = 10) -> str:
        alphabet = string.ascii_letters + string.digits
        return "".join(random.choice(alphabet) for _ in range(length))

    @staticmethod
    def _generate_pin() -> str:
        while True:
            pin = f"{random.randint(0, 9999):04d}"
            if not VendorPin.query.filter_by(pin_code=pin).first():
                return pin

    @staticmethod
    def _resolve_vendor_emails(vendor: Vendor) -> Dict[str, Optional[str]]:
        account_email = (vendor.account.email or "").strip().lower() if vendor.account and vendor.account.email else None
        contact = ContactInfo.query.filter_by(parent_id=vendor.id, parent_type="vendor").first()
        contact_email = (contact.email or "").strip().lower() if contact and contact.email else None
        login_email = account_email or contact_email
        return {
            "recipient": login_email,
            "login_email": login_email,
            "contact_email": contact_email,
            "account_email": account_email,
        }

    @staticmethod
    def _ensure_password_force_column():
        try:
            db.session.execute(
                text(
                    """
                    ALTER TABLE password_manager
                    ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE
                    """
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

    @staticmethod
    def _subscription_snapshot_map(vendor_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        if not vendor_ids or not SuperAdminService._has_table("subscriptions"):
            return {}

        sql = text(
            """
            SELECT vendor_id,
                   status,
                   package_id,
                   package_code,
                   package_name,
                   pc_limit,
                   unit_amount,
                   external_ref,
                   current_period_start,
                   current_period_end,
                   created_at,
                   paid_through,
                   recurring_paise,
                   terms
            FROM (
                SELECT s.vendor_id,
                       s.status,
                       s.package_id,
                       p.code AS package_code,
                       COALESCE(to_jsonb(s)->'commercial_terms'->>'package_name', p.name) AS package_name,
                       COALESCE((to_jsonb(s)->'commercial_terms'->>'pc_limit')::integer, p.pc_limit) AS pc_limit,
                       s.unit_amount,
                       s.external_ref,
                       s.current_period_start,
                       s.current_period_end,
                       s.created_at,
                       to_jsonb(s)->'commercial_terms'->>'paid_through' AS paid_through,
                       to_jsonb(s)->'commercial_terms'->>'recurring_paise' AS recurring_paise,
                       to_jsonb(s)->'commercial_terms' AS terms,
                       ROW_NUMBER() OVER (
                         PARTITION BY s.vendor_id
                         ORDER BY s.created_at DESC, s.id DESC
                       ) AS rn
                FROM subscriptions s
                LEFT JOIN packages p ON p.id = s.package_id
                WHERE s.vendor_id IN :vendor_ids
            ) latest
            WHERE rn = 1
            """
        ).bindparams(bindparam("vendor_ids", expanding=True))

        now_utc = datetime.now(timezone.utc)
        rows = db.session.execute(sql, {"vendor_ids": vendor_ids}).mappings().all()
        autopay = SuperAdminService._live_autopay_map([int(row["vendor_id"]) for row in rows])
        discounts = SuperAdminService._sales_discount_map([int(row["vendor_id"]) for row in rows])
        result: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            start_dt = SuperAdminService._as_utc_datetime(row["current_period_start"])
            end_dt = SuperAdminService._as_utc_datetime(row["current_period_end"])
            status = str(row["status"] or "").lower()
            source = SuperAdminService._subscription_source(row["external_ref"])
            is_active = SuperAdminService._subscription_is_effective(
                status,
                row["current_period_start"],
                row["current_period_end"],
                now_utc,
            )
            inactive_for_days = None
            if not is_active and end_dt is not None:
                inactive_for_days = max((now_utc.date() - end_dt.date()).days, 0)
            result[int(row["vendor_id"])] = {
                "status": status or "none",
                "is_active": bool(is_active),
                "set_by": source,
                "set_by_super_admin": source == "super_admin",
                "inactive_for_days": inactive_for_days,
                "inactive_over_90_days": bool((inactive_for_days or 0) >= 90),
                "package": {
                    "id": row["package_id"],
                    "code": row["package_code"],
                    "name": row["package_name"],
                    "pc_limit": row["pc_limit"],
                },
                "amount_paid": float(row["unit_amount"] or 0),
                "period_start": start_dt or row["current_period_start"],
                "period_end": end_dt or row["current_period_end"],
                "created_at": row["created_at"],
                "next_charge": SuperAdminService._next_charge(row, autopay.get(int(row["vendor_id"])), now_utc, discounts.get(int(row["vendor_id"]))),
            }
        return result

    @staticmethod
    def _vendor_pin_map(vendor_ids: List[int]) -> Dict[int, str]:
        if not vendor_ids:
            return {}
        rows = VendorPin.query.filter(VendorPin.vendor_id.in_(vendor_ids)).all()
        return {int(row.vendor_id): str(row.pin_code) for row in rows if row.pin_code}

    @staticmethod
    def _password_snapshot_map(vendor_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        if not vendor_ids:
            return {}
        rows = (
            PasswordManager.query
            .filter(
                PasswordManager.parent_type == "vendor",
                PasswordManager.parent_id.in_(vendor_ids),
            )
            .all()
        )
        mapped: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            vid = int(row.parent_id)
            raw = row.password or ""
            is_hashed = raw.startswith(("pbkdf2:", "scrypt:", "$argon2"))
            mapped[vid] = {
                "has_password": bool(raw),
                "is_hashed": bool(is_hashed),
                "masked_preview": None if is_hashed else SuperAdminService._mask_secret(raw, keep=2),
                "credential_userid": str(row.userid) if row.userid is not None else None,
            }
        return mapped

    @staticmethod
    def _team_snapshot_map(vendor_ids: List[int]) -> Dict[int, Dict[str, int]]:
        if not vendor_ids or not SuperAdminService._has_table("vendor_staff"):
            return {}

        sql = text(
            """
            SELECT vendor_id,
                   COUNT(*) AS total_count,
                   SUM(CASE WHEN is_active THEN 1 ELSE 0 END) AS active_count
            FROM vendor_staff
            WHERE vendor_id IN :vendor_ids
            GROUP BY vendor_id
            """
        ).bindparams(bindparam("vendor_ids", expanding=True))

        rows = db.session.execute(sql, {"vendor_ids": vendor_ids}).mappings().all()
        mapped: Dict[int, Dict[str, int]] = {}
        for row in rows:
            mapped[int(row["vendor_id"])] = {
                "total": int(row["total_count"] or 0),
                "active": int(row["active_count"] or 0),
            }
        return mapped

    @staticmethod
    def _hidden_reason(status, timing_id, sub, live):
        """Why an active cafe is not shown in the Hash app, in plain words."""
        if live or str(status or "").lower() != "active":
            return None
        if not timing_id:
            return "No opening hours"
        if not sub or str(sub.get("status") or "none") == "none":
            return "No plan"
        if not sub.get("is_active"):
            days = sub.get("inactive_for_days")
            return f"Plan ended {days} days ago" if days else "Plan not active"
        return "Plan not active"

    @staticmethod
    def list_vendors(
        page=1,
        per_page=20,
        status=None,
        search=None,
        verified_only=False,
        subscription_state=None,
        inactive_over_days: Optional[int] = None,
        lite: bool = False,
        stage: Optional[str] = None,
        sort: Optional[str] = None,
    ):
        """Cafes for the console, one page at a time.

        ``lite`` skips the per-cafe calls to the dashboard service (two HTTP requests per
        cafe) and the credential lookups, and reads plans from the subscriptions table.
        The console list uses it; the cafe drawer loads full detail on demand.
        """
        latest_status = SuperAdminService._latest_status_subquery()

        from services.cafe_listing import has_subscriptions, live_sql

        # Newest upload of each document type only, so cafes read "x / 4".
        total_docs_subq = literal_column(
            "(SELECT COUNT(DISTINCT lower(d.document_type)) FROM documents d WHERE d.vendor_id = vendors.id)"
        )
        verified_docs_subq = literal_column(
            "(SELECT COUNT(*) FROM (SELECT DISTINCT ON (lower(d.document_type)) d.status FROM documents d "
            "WHERE d.vendor_id = vendors.id ORDER BY lower(d.document_type), d.uploaded_at DESC NULLS LAST, d.id DESC) latest_docs "
            "WHERE lower(latest_docs.status) = 'verified')"
        )
        status_sql = ("(SELECT vs.status FROM vendor_statuses vs WHERE vs.vendor_id = vendors.id "
                      "ORDER BY vs.updated_at DESC NULLS LAST, vs.id DESC LIMIT 1)")
        live_expr = literal_column(live_sql("vendors", status_sql, has_subscriptions(db.session)))

        query = (
            db.session.query(
                Vendor.id.label("vendor_id"),
                Vendor.cafe_name,
                Vendor.display_name,
                Vendor.owner_name,
                Vendor.account_id,
                Vendor.created_at,
                Vendor.updated_at,
                latest_status.c.status,
                latest_status.c.status_updated_at,
                ContactInfo.email,
                ContactInfo.phone,
                PhysicalAddress.addressLine1,
                PhysicalAddress.addressLine2,
                PhysicalAddress.state,
                PhysicalAddress.pincode,
                PhysicalAddress.country,
                PhysicalAddress.latitude,
                PhysicalAddress.longitude,
                total_docs_subq.label("total_documents"),
                verified_docs_subq.label("verified_documents"),
                live_expr.label("live_in_app"),
                Vendor.timing_id,
            )
            .outerjoin(latest_status, latest_status.c.vendor_id == Vendor.id)
            .outerjoin(
                ContactInfo,
                and_(ContactInfo.parent_id == Vendor.id, ContactInfo.parent_type == "vendor"),
            )
            .outerjoin(
                PhysicalAddress,
                and_(
                    PhysicalAddress.parent_id == Vendor.id,
                    PhysicalAddress.parent_type == "vendor",
                    PhysicalAddress.is_active.is_(True),
                ),
            )
        )

        if status:
            query = query.filter(func.lower(func.coalesce(latest_status.c.status, "")) == status.lower())
        from services.demo_mode import demo_vendor_ids
        if demo_vendor_ids():  # public demo cafes stay out of the admin console
            query = query.filter(Vendor.id.notin_(sorted(demo_vendor_ids())))

        stage_key = (stage or "").strip().lower()
        if stage_key == "live":
            query = query.filter(live_expr)
        elif stage_key == "hidden":
            query = query.filter(func.lower(func.coalesce(latest_status.c.status, "")) == "active", ~live_expr)
        stage_statuses = {
            "onboarding": ("pending_verification", "pending", "submitted", ""),
            "onboarded": ("active",),
            "paused": ("suspended", "inactive"),
            "rejected": ("rejected",),
        }.get((stage or "").strip().lower())
        if stage_statuses:
            query = query.filter(func.lower(func.coalesce(latest_status.c.status, "")).in_(stage_statuses))
        if (stage or "").strip().lower() == "documents":
            query = query.filter(verified_docs_subq < total_docs_subq)

        if verified_only:
            query = query.filter(verified_docs_subq == total_docs_subq, total_docs_subq > 0)

        if search:
            pattern = f"%{search.strip()}%"
            query = query.filter(
                or_(
                    Vendor.cafe_name.ilike(pattern),
                    Vendor.display_name.ilike(pattern),
                    Vendor.owner_name.ilike(pattern),
                    ContactInfo.email.ilike(pattern),
                    ContactInfo.phone.ilike(pattern),
                    PhysicalAddress.addressLine2.ilike(pattern),
                    PhysicalAddress.state.ilike(pattern),
                    cast(Vendor.id, String) == search.strip(),
                )
            )

        total = query.count()
        ordering = {
            "name": (func.lower(func.coalesce(func.nullif(func.trim(Vendor.display_name), ""), Vendor.cafe_name)).asc(), Vendor.id.asc()),
            "oldest": (Vendor.created_at.asc(), Vendor.id.asc()),
            "updated": (latest_status.c.status_updated_at.desc().nullslast(), Vendor.id.desc()),
        }.get((sort or "").strip().lower(), (Vendor.created_at.desc(), Vendor.id.desc()))
        rows = (
            query.order_by(*ordering)
            .offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )

        vendor_ids = [int(row.vendor_id) for row in rows]
        subscription_map = SuperAdminService._subscription_snapshot_map(vendor_ids)
        if lite:
            pin_map, password_map, notice_map = {}, {}, {}
        else:
            subscription_map.update(SuperAdminService._dashboard_subscription_snapshot_map(vendor_ids))
            pin_map = SuperAdminService._vendor_pin_map(vendor_ids)
            password_map = SuperAdminService._password_snapshot_map(vendor_ids)
            notice_map = SuperAdminService._deactivation_notice_summary_map(vendor_ids)
        team_map = SuperAdminService._team_snapshot_map(vendor_ids)

        vendors = []
        for row in rows:
            sub = subscription_map.get(int(row.vendor_id))
            if subscription_state:
                requested = str(subscription_state).strip().lower()
                is_active = bool((sub or {}).get("is_active", False))
                if requested == "active" and not is_active:
                    continue
                if requested == "inactive" and is_active:
                    continue
            if inactive_over_days is not None:
                days_inactive = int((sub or {}).get("inactive_for_days") or 0)
                if days_inactive < int(inactive_over_days):
                    continue

            total_docs = int(row.total_documents or 0)
            verified_docs = int(row.verified_documents or 0)
            raw_status = str(row.status or "pending_verification")

            vendors.append(
                {
                    "vendor_id": row.vendor_id,
                    "cafe_name": row.cafe_name,
                    "display_name": clean_display_name(row.display_name),
                    "owner_name": row.owner_name,
                    "account_id": row.account_id,
                    # Keep operational status (manual activate/deactivate) independent
                    # from subscription state so super-admin actions reflect immediately.
                    "status": raw_status,
                    "raw_status": raw_status,
                    "live_in_app": bool(row.live_in_app),
                    "hidden_reason": SuperAdminService._hidden_reason(raw_status, row.timing_id, sub, bool(row.live_in_app)),
                    "status_updated_at": row.status_updated_at,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                    "email": row.email,
                    "phone": row.phone,
                    "address": {
                        "addressLine1": row.addressLine1,
                        "addressLine2": row.addressLine2,
                        "state": row.state,
                        "pincode": row.pincode,
                        "country": row.country,
                        "latitude": row.latitude,
                        "longitude": row.longitude,
                    },
                    "documents": {
                        "total": total_docs,
                        "verified": verified_docs,
                        "pending": max(total_docs - verified_docs, 0),
                        "is_fully_verified": total_docs > 0 and verified_docs == total_docs,
                    },
                    "subscription": sub
                    or {
                        "status": "none",
                        "is_active": False,
                        "inactive_for_days": None,
                        "inactive_over_90_days": False,
                        "package": None,
                        "amount_paid": 0,
                        "period_start": None,
                        "period_end": None,
                        "created_at": None,
                    },
                    "credentials": {
                        "pin": pin_map.get(int(row.vendor_id)),
                        "password": password_map.get(int(row.vendor_id), {
                            "has_password": False,
                            "is_hashed": False,
                            "masked_preview": None,
                            "credential_userid": None,
                        }),
                    },
                    "team_access": team_map.get(int(row.vendor_id), {"total": 0, "active": 0}),
                    "deactivation_notifications": notice_map.get(int(row.vendor_id), {"sent_count": 0, "last_sent_at": None}),
                }
            )

        return {
            "vendors": vendors,
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "total_pages": (total + per_page - 1) // per_page if per_page else 1,
            },
        }

    @staticmethod
    def list_vendor_subscriptions(vendor_id: int):
        dashboard_rows = SuperAdminService._dashboard_vendor_subscriptions(vendor_id)
        if dashboard_rows is not None:
            return dashboard_rows

        if not SuperAdminService._has_table("subscriptions"):
            return []

        sql = text(
            """
            SELECT s.id,
                   s.vendor_id,
                   s.status,
                   s.package_id,
                   p.code AS package_code,
                   COALESCE(to_jsonb(s)->'commercial_terms'->>'package_name', p.name) AS package_name,
                   COALESCE((to_jsonb(s)->'commercial_terms'->>'pc_limit')::integer, p.pc_limit) AS pc_limit,
                   s.current_period_start,
                   s.current_period_end,
                   s.unit_amount,
                   s.currency,
                   s.external_ref,
                   s.created_at,
                   s.updated_at
            FROM subscriptions s
            LEFT JOIN packages p ON p.id = s.package_id
            WHERE s.vendor_id = :vendor_id
            ORDER BY s.created_at DESC, s.id DESC
            """
        )
        rows = db.session.execute(sql, {"vendor_id": vendor_id}).mappings().all()
        data = []
        now_utc = datetime.now(timezone.utc)
        for row in rows:
            status = str(row["status"] or "")
            source = SuperAdminService._subscription_source(row["external_ref"])
            data.append(
                {
                    "id": row["id"],
                    "vendor_id": row["vendor_id"],
                    "status": status,
                    "is_active": SuperAdminService._subscription_is_effective(
                        status,
                        row["current_period_start"],
                        row["current_period_end"],
                        now_utc,
                    ),
                    "set_by": source,
                    "set_by_super_admin": source == "super_admin",
                    "package": {
                        "id": row["package_id"],
                        "code": row["package_code"],
                        "name": row["package_name"],
                        "pc_limit": row["pc_limit"],
                    },
                    "period_start": SuperAdminService._as_utc_datetime(row["current_period_start"]) or row["current_period_start"],
                    "period_end": SuperAdminService._as_utc_datetime(row["current_period_end"]) or row["current_period_end"],
                    "amount_paid": float(row["unit_amount"] or 0),
                    "currency": row["currency"],
                    "external_ref": row["external_ref"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            )
        return data

    @staticmethod
    def _as_utc_datetime(value):
        if value is None:
            return None
        if getattr(value, "tzinfo", None) is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _parse_admin_period_datetime(value, *, end_of_day=False):
        if value in (None, ""):
            return None
        raw = str(value).strip()
        if not raw:
            return None
        try:
            if len(raw) == 10:
                parsed = datetime.combine(datetime.fromisoformat(raw).date(), time.max if end_of_day else time.min)
            else:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _expects_active_subscription(immediate: bool, period_start: Optional[str], period_end: Optional[str]) -> bool:
        if not immediate:
            return False
        now_utc = datetime.now(timezone.utc)
        start_dt = SuperAdminService._parse_admin_period_datetime(period_start)
        end_dt = SuperAdminService._parse_admin_period_datetime(period_end, end_of_day=True)
        return (start_dt is None or start_dt <= now_utc) and (end_dt is None or end_dt > now_utc)

    @staticmethod
    def _subscription_source(external_ref: Optional[str]) -> str:
        ref = str(external_ref or "").strip().lower()
        if ref in {"super_admin_dashboard", "super_admin"} or ref.startswith("super_admin"):
            return "super_admin"
        if ref.startswith("pay_") or ref.startswith("order_") or ref.startswith("rzp_"):
            return "payment"
        return "system" if not ref else "external"

    @staticmethod
    def _subscription_is_effective(status: str, period_start, period_end, now_utc) -> bool:
        start_dt = SuperAdminService._as_utc_datetime(period_start)
        end_dt = SuperAdminService._as_utc_datetime(period_end)
        normalized_status = str(status or "").lower()
        return (
            normalized_status in {"active", "trialing", "past_due"}
            and (start_dt is None or start_dt <= now_utc)
            and (end_dt is None or end_dt > now_utc)
        )

    @staticmethod
    def _dashboard_subscription_status(vendor_id: int):
        url = f"{SuperAdminService._dashboard_service_url()}/api/vendors/{vendor_id}/subscription/status"
        try:
            with circuit(url):
                response = requests.get(url, headers=SuperAdminService._admin_proxy_headers(), timeout=8)
        except requests.RequestException as exc:
            current_app.logger.warning("Dashboard subscription status unavailable for vendor %s: %s", vendor_id, exc)
            return None
        if response.status_code >= 400:
            current_app.logger.warning(
                "Dashboard subscription status returned %s for vendor %s: %s",
                response.status_code,
                vendor_id,
                response.text[:300],
            )
            return None
        try:
            payload = response.json()
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _dashboard_vendor_subscriptions(vendor_id: int):
        status_payload = SuperAdminService._dashboard_subscription_status(vendor_id)
        url = f"{SuperAdminService._dashboard_service_url()}/api/vendors/{vendor_id}/subscription/history"
        try:
            with circuit(url):
                response = requests.get(url, headers=SuperAdminService._admin_proxy_headers(), timeout=8)
        except requests.RequestException as exc:
            current_app.logger.warning("Dashboard subscription history unavailable for vendor %s: %s", vendor_id, exc)
            return None
        if response.status_code >= 400:
            current_app.logger.warning(
                "Dashboard subscription history returned %s for vendor %s: %s",
                response.status_code,
                vendor_id,
                response.text[:300],
            )
            return None
        try:
            payload = response.json()
        except Exception:
            return None
        rows = payload.get("subscriptions") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return None

        active_sub = status_payload.get("active_subscription") if isinstance(status_payload, dict) else None
        active_id = active_sub.get("id") if isinstance(active_sub, dict) else None
        now_utc = datetime.now(timezone.utc)
        data = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            external_ref = row.get("external_ref") or row.get("payment_ref")
            source = SuperAdminService._subscription_source(external_ref)
            period_start = SuperAdminService._parse_admin_period_datetime(row.get("period_start"))
            period_end = SuperAdminService._parse_admin_period_datetime(row.get("period_end"), end_of_day=True)
            status = str(row.get("status") or "")
            is_active = (
                bool(active_id is not None and str(row.get("id")) == str(active_id))
                or SuperAdminService._subscription_is_effective(status, period_start, period_end, now_utc)
            )
            package = row.get("package") if isinstance(row.get("package"), dict) else {}
            data.append(
                {
                    "id": row.get("id"),
                    "vendor_id": vendor_id,
                    "status": status,
                    "is_active": bool(is_active),
                    "set_by": source,
                    "set_by_super_admin": source == "super_admin",
                    "package": {
                        "id": package.get("id"),
                        "code": package.get("code"),
                        "name": package.get("name"),
                        "pc_limit": package.get("pc_limit"),
                    },
                    "period_start": period_start or row.get("period_start"),
                    "period_end": period_end or row.get("period_end"),
                    "amount_paid": float(row.get("amount_paid") or 0),
                    "currency": row.get("currency") or "INR",
                    "external_ref": external_ref,
                    "created_at": row.get("created_at"),
                    "updated_at": row.get("updated_at"),
                    "source": "dashboard_service",
                }
            )
        return data

    @staticmethod
    def _dashboard_subscription_snapshot_map(vendor_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        mapped: Dict[int, Dict[str, Any]] = {}
        for vendor_id in vendor_ids:
            rows = SuperAdminService._dashboard_vendor_subscriptions(int(vendor_id))
            if rows is None:
                continue
            selected = next((row for row in rows if row.get("is_active")), rows[0] if rows else None)
            if not selected:
                mapped[int(vendor_id)] = {
                    "status": "none",
                    "is_active": False,
                    "set_by": "system",
                    "set_by_super_admin": False,
                    "inactive_for_days": None,
                    "inactive_over_90_days": False,
                    "package": None,
                    "amount_paid": 0,
                    "period_start": None,
                    "period_end": None,
                    "created_at": None,
                    "source": "dashboard_service",
                }
                continue
            end_dt = selected.get("period_end")
            if isinstance(end_dt, str):
                end_dt = SuperAdminService._parse_admin_period_datetime(end_dt, end_of_day=True)
            inactive_for_days = None
            if not selected.get("is_active") and end_dt is not None:
                inactive_for_days = max((datetime.now(timezone.utc).date() - end_dt.date()).days, 0)
            mapped[int(vendor_id)] = {
                "status": selected.get("status") or "none",
                "is_active": bool(selected.get("is_active")),
                "set_by": selected.get("set_by") or "system",
                "set_by_super_admin": bool(selected.get("set_by_super_admin")),
                "inactive_for_days": inactive_for_days,
                "inactive_over_90_days": bool((inactive_for_days or 0) >= 90),
                "package": selected.get("package"),
                "amount_paid": float(selected.get("amount_paid") or 0),
                "period_start": selected.get("period_start"),
                "period_end": selected.get("period_end"),
                "created_at": selected.get("created_at"),
                "source": "dashboard_service",
            }
        return mapped

    @staticmethod
    def _live_autopay_map(vendor_ids: List[int]) -> Dict[int, Any]:
        """The Razorpay autopay that will debit each cafe next (table owned by hfg-dashboard-service)."""
        if not vendor_ids or not SuperAdminService._has_table("subscription_mandates"):
            return {}
        sql = text(
            """
            SELECT DISTINCT ON (vendor_id) vendor_id, COALESCE(charge_at, start_at) AS charge_at, amount_paise
            FROM subscription_mandates
            WHERE vendor_id IN :vendor_ids AND status IN ('authenticated', 'active', 'pending')
            ORDER BY vendor_id, created_at DESC
            """
        ).bindparams(bindparam("vendor_ids", expanding=True))
        return {int(row["vendor_id"]): row for row in db.session.execute(sql, {"vendor_ids": vendor_ids}).mappings()}

    @staticmethod
    def _sales_discount_map(vendor_ids: List[int]) -> Dict[int, Any]:
        """The discount each cafe has now (table owned by hfg-dashboard-service)."""
        if not vendor_ids or not SuperAdminService._has_table("subscription_discounts"):
            return {}
        sql = text(
            """
            SELECT vendor_id, kind, percent, price_paise, package_code, billing_cycle
            FROM subscription_discounts
            WHERE vendor_id IN :vendor_ids AND active AND (payments IS NULL OR used_payments < payments)
            """
        ).bindparams(bindparam("vendor_ids", expanding=True))
        return {int(row["vendor_id"]): row for row in db.session.execute(sql, {"vendor_ids": vendor_ids}).mappings()}

    @staticmethod
    def _discounted_paise(amount: int, terms: Dict[str, Any], discount) -> int:
        """Same price as subscription_discount.with_row in hfg-dashboard-service."""
        if (discount["package_code"] or terms.get("package_code")) != terms.get("package_code"):
            return amount
        if (discount["billing_cycle"] or terms.get("billing_cycle")) != terms.get("billing_cycle"):
            return amount
        if discount["kind"] == "percent":
            price = int((Decimal(amount) * (100 - Decimal(discount["percent"])) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        else:
            months = {"monthly": 1, "quarterly": 3, "yearly": 12}.get(terms.get("billing_cycle"), 1)
            extra = Decimal(str(terms.get("extra_pc_monthly") or 0)) * 100 * int(terms.get("extra_pcs") or 0) * months
            price = int(discount["price_paise"]) + int(extra)
        return min(amount, max(100, price))

    @staticmethod
    def _next_charge(row, autopay, now_utc, discount=None) -> Optional[Dict[str, Any]]:
        """When the cafe pays next. period_end is not it: with autopay on it includes a retry grace."""
        if not SuperAdminService._subscription_is_effective(
            str(row["status"] or ""), row["current_period_start"], row["current_period_end"], now_utc
        ):
            return None
        paid_through = row["paid_through"] or SuperAdminService._as_utc_datetime(row["current_period_end"])
        if autopay:
            return {"mode": "autopay", "date": autopay["charge_at"] or paid_through, "amount_paise": int(autopay["amount_paise"])}
        amount = int(row["recurring_paise"]) if row["recurring_paise"] else int(round(float(row["unit_amount"] or 0) * 100))
        if discount and amount and row["terms"]:
            amount = SuperAdminService._discounted_paise(amount, row["terms"], discount)
        return {"mode": "manual" if amount else "free", "date": paid_through, "amount_paise": amount}

    @staticmethod
    def list_subscriptions(page=1, per_page=20, status=None, search=None):
        if not SuperAdminService._has_table("subscriptions"):
            return {
                "subscriptions": [],
                "pagination": {
                    "page": page,
                    "per_page": per_page,
                    "total": 0,
                    "total_pages": 0,
                },
            }

        base_sql = (
            " FROM subscriptions s"
            " LEFT JOIN packages p ON p.id = s.package_id"
            " LEFT JOIN vendors v ON v.id = s.vendor_id"
            " WHERE 1=1"
        )
        params: dict[str, Any] = {}

        if status:
            base_sql += " AND lower(cast(s.status as text)) = :status"
            params["status"] = str(status).strip().lower()

        if search:
            base_sql += (
                " AND ("
                "v.cafe_name ILIKE :search OR v.display_name ILIKE :search OR v.owner_name ILIKE :search OR "
                "cast(v.id as text) ILIKE :search OR p.name ILIKE :search"
                ")"
            )
            params["search"] = f"%{search.strip()}%"

        count_sql = text("SELECT COUNT(*)" + base_sql)
        total = int(db.session.execute(count_sql, params).scalar() or 0)

        list_sql = text(
            """
            SELECT s.id,
                   s.vendor_id,
                   v.cafe_name,
                   v.display_name,
                   v.owner_name,
                   s.status,
                   p.code AS package_code,
                   COALESCE(to_jsonb(s)->'commercial_terms'->>'package_name', p.name) AS package_name,
                   COALESCE((to_jsonb(s)->'commercial_terms'->>'pc_limit')::integer, p.pc_limit) AS pc_limit,
                   s.current_period_start,
                   s.current_period_end,
                   s.unit_amount,
                   s.currency,
                   s.external_ref,
                   s.created_at,
                   to_jsonb(s)->'commercial_terms'->>'paid_through' AS paid_through,
                   to_jsonb(s)->'commercial_terms'->>'recurring_paise' AS recurring_paise,
                   to_jsonb(s)->'commercial_terms' AS terms
            """
            + base_sql
            + " ORDER BY s.created_at DESC, s.id DESC LIMIT :limit OFFSET :offset"
        )
        params.update({"limit": per_page, "offset": (page - 1) * per_page})

        rows = db.session.execute(list_sql, params).mappings().all()
        autopay = SuperAdminService._live_autopay_map([int(row["vendor_id"]) for row in rows])
        discounts = SuperAdminService._sales_discount_map([int(row["vendor_id"]) for row in rows])
        items = []
        now_utc = datetime.now(timezone.utc)
        for row in rows:
            row_status = str(row["status"] or "")
            source = SuperAdminService._subscription_source(row["external_ref"])
            items.append(
                {
                    "id": row["id"],
                    "vendor_id": row["vendor_id"],
                    "cafe_name": row["cafe_name"],
                    "display_name": clean_display_name(row["display_name"]),
                    "owner_name": row["owner_name"],
                    "status": row_status,
                    "is_active": SuperAdminService._subscription_is_effective(
                        row_status,
                        row["current_period_start"],
                        row["current_period_end"],
                        now_utc,
                    ),
                    "set_by": source,
                    "set_by_super_admin": source == "super_admin",
                    "package": {
                        "code": row["package_code"],
                        "name": row["package_name"],
                        "pc_limit": row["pc_limit"],
                    },
                    "period_start": SuperAdminService._as_utc_datetime(row["current_period_start"]) or row["current_period_start"],
                    "period_end": SuperAdminService._as_utc_datetime(row["current_period_end"]) or row["current_period_end"],
                    "amount_paid": float(row["unit_amount"] or 0),
                    "currency": row["currency"],
                    "external_ref": row["external_ref"],
                    "created_at": row["created_at"],
                    "next_charge": SuperAdminService._next_charge(row, autopay.get(int(row["vendor_id"])), now_utc, discounts.get(int(row["vendor_id"]))),
                }
            )

        return {
            "subscriptions": items,
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "total_pages": (total + per_page - 1) // per_page if per_page else 1,
            },
        }

    @staticmethod
    def get_team_access(vendor_id: int):
        if not SuperAdminService._has_table("vendor_staff"):
            return {"staff": [], "role_permissions": {}, "available": False}

        staff_sql = text(
            """
            SELECT id, vendor_id, name, role, pin_code, is_active, created_at, updated_at
            FROM vendor_staff
            WHERE vendor_id = :vendor_id
            ORDER BY created_at ASC, id ASC
            """
        )
        staff_rows = db.session.execute(staff_sql, {"vendor_id": vendor_id}).mappings().all()
        staff = [
            {
                "id": r["id"],
                "vendor_id": r["vendor_id"],
                "name": r["name"],
                "role": r["role"],
                "pin_code": r["pin_code"],
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in staff_rows
        ]

        role_permissions: dict[str, list[str]] = {}
        if SuperAdminService._has_table("vendor_role_permissions"):
            perm_sql = text(
                """
                SELECT role, permission
                FROM vendor_role_permissions
                WHERE vendor_id = :vendor_id
                ORDER BY role ASC, permission ASC
                """
            )
            perm_rows = db.session.execute(perm_sql, {"vendor_id": vendor_id}).mappings().all()
            for row in perm_rows:
                role = str(row["role"])
                role_permissions.setdefault(role, []).append(str(row["permission"]))

        return {
            "available": True,
            "staff": staff,
            "role_permissions": role_permissions,
        }

    @staticmethod
    def create_team_member(vendor_id: int, name: str, role: str, pin: Optional[str] = None, is_active: bool = True):
        if not SuperAdminService._has_table("vendor_staff"):
            return False, "Team access table not available", None

        role = (role or "staff").strip().lower()
        if role not in {"owner", "manager", "staff"}:
            return False, "role must be one of owner/manager/staff", None

        clean_name = (name or "").strip()
        if not clean_name:
            return False, "name is required", None

        if pin is None or str(pin).strip() == "":
            pin = f"{random.randint(0, 9999):04d}"
        pin = str(pin).strip()
        if not pin.isdigit() or len(pin) != 4:
            return False, "pin must be exactly 4 digits", None

        insert_sql = text(
            """
            INSERT INTO vendor_staff (vendor_id, name, role, pin_code, pin_hash, is_active, created_at, updated_at)
            VALUES (:vendor_id, :name, :role, :pin_code, :pin_hash, :is_active, now(), now())
            RETURNING id, vendor_id, name, role, pin_code, is_active, created_at, updated_at
            """
        )

        try:
            row = db.session.execute(
                insert_sql,
                {
                    "vendor_id": vendor_id,
                    "name": clean_name,
                    "role": role,
                    "pin_code": pin,
                    "pin_hash": generate_password_hash(pin),
                    "is_active": bool(is_active),
                },
            ).mappings().first()
            db.session.commit()
            payload = {
                "id": row["id"],
                "vendor_id": row["vendor_id"],
                "name": row["name"],
                "role": row["role"],
                "pin_code": row["pin_code"],
                "is_active": bool(row["is_active"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            return True, "Staff created", payload
        except Exception as exc:
            db.session.rollback()
            return False, str(exc), None

    @staticmethod
    def update_team_member(vendor_id: int, staff_id: int, payload: dict[str, Any]):
        if not SuperAdminService._has_table("vendor_staff"):
            return False, "Team access table not available", None

        allowed_fields = {"name", "role", "is_active", "pin"}
        updates = {k: v for k, v in (payload or {}).items() if k in allowed_fields}
        if not updates:
            return False, "No valid fields to update", None

        set_parts = []
        params: dict[str, Any] = {"vendor_id": vendor_id, "staff_id": staff_id}

        if "name" in updates:
            name = str(updates["name"] or "").strip()
            if not name:
                return False, "name cannot be empty", None
            set_parts.append("name = :name")
            params["name"] = name

        if "role" in updates:
            role = str(updates["role"] or "").strip().lower()
            if role not in {"owner", "manager", "staff"}:
                return False, "role must be one of owner/manager/staff", None
            set_parts.append("role = :role")
            params["role"] = role

        if "is_active" in updates:
            set_parts.append("is_active = :is_active")
            params["is_active"] = bool(updates["is_active"])

        if "pin" in updates:
            pin = str(updates["pin"] or "").strip()
            if not pin.isdigit() or len(pin) != 4:
                return False, "pin must be exactly 4 digits", None
            set_parts.append("pin_code = :pin_code")
            set_parts.append("pin_hash = :pin_hash")
            params["pin_code"] = pin
            params["pin_hash"] = generate_password_hash(pin)

        update_sql = text(
            f"""
            UPDATE vendor_staff
            SET {', '.join(set_parts)}, updated_at = now()
            WHERE id = :staff_id AND vendor_id = :vendor_id
            RETURNING id, vendor_id, name, role, pin_code, is_active, created_at, updated_at
            """
        )

        try:
            row = db.session.execute(update_sql, params).mappings().first()
            if not row:
                db.session.rollback()
                return False, "Staff member not found", None
            db.session.commit()
            payload = {
                "id": row["id"],
                "vendor_id": row["vendor_id"],
                "name": row["name"],
                "role": row["role"],
                "pin_code": row["pin_code"],
                "is_active": bool(row["is_active"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            return True, "Staff updated", payload
        except Exception as exc:
            db.session.rollback()
            return False, str(exc), None

    @staticmethod
    def delete_team_member(vendor_id: int, staff_id: int):
        if not SuperAdminService._has_table("vendor_staff"):
            return False, "Team access table not available"

        delete_sql = text(
            "DELETE FROM vendor_staff WHERE id = :staff_id AND vendor_id = :vendor_id"
        )
        result = db.session.execute(delete_sql, {"staff_id": staff_id, "vendor_id": vendor_id})
        if int(result.rowcount or 0) <= 0:
            db.session.rollback()
            return False, "Staff member not found"

        db.session.commit()
        return True, "Staff deleted"

    @staticmethod
    def replace_role_permissions(vendor_id: int, role_permissions: Dict[str, List[str]]):
        if not SuperAdminService._has_table("vendor_role_permissions"):
            return False, "Role permissions table not available"

        try:
            db.session.execute(
                text("DELETE FROM vendor_role_permissions WHERE vendor_id = :vendor_id"),
                {"vendor_id": vendor_id},
            )

            for role, permissions in (role_permissions or {}).items():
                clean_role = str(role or "").strip().lower()
                if clean_role not in {"owner", "manager", "staff"}:
                    continue
                for permission in permissions or []:
                    perm = str(permission or "").strip()
                    if not perm:
                        continue
                    db.session.execute(
                        text(
                            """
                            INSERT INTO vendor_role_permissions (vendor_id, role, permission)
                            VALUES (:vendor_id, :role, :permission)
                            """
                        ),
                        {
                            "vendor_id": vendor_id,
                            "role": clean_role,
                            "permission": perm,
                        },
                    )

            db.session.commit()
            return True, "Role permissions updated"
        except Exception as exc:
            db.session.rollback()
            return False, str(exc)

    @staticmethod
    def _document_reviews(vendor_id):
        """{document_id: {reviewed_by, reviewed_at}} once sql/20261205_cafe_winback.sql has run."""
        try:
            rows = db.session.execute(text(
                "SELECT id, reviewed_by, reviewed_at FROM documents WHERE vendor_id = :v"), {"v": vendor_id}).mappings().all()
        except Exception:
            db.session.rollback()
            return {}
        return {r["id"]: {"reviewed_by": r["reviewed_by"], "reviewed_at": r["reviewed_at"]} for r in rows}

    @staticmethod
    def get_vendor_detail(vendor_id):
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return None

        latest_status = (
            VendorStatus.query.filter_by(vendor_id=vendor_id)
            .order_by(VendorStatus.updated_at.desc(), VendorStatus.id.desc())
            .first()
        )
        contact = ContactInfo.query.filter_by(parent_id=vendor_id, parent_type="vendor").first()
        address = (
            PhysicalAddress.query.filter_by(parent_id=vendor_id, parent_type="vendor", is_active=True)
            .order_by(PhysicalAddress.id.desc())
            .first()
        )
        docs = Document.query.filter_by(vendor_id=vendor_id).order_by(Document.uploaded_at.desc(), Document.id.desc()).all()
        reviews = SuperAdminService._document_reviews(vendor_id)

        pin = VendorPin.query.filter_by(vendor_id=vendor_id).first()
        password_row = PasswordManager.query.filter_by(parent_type="vendor", parent_id=vendor_id).first()
        password_val = (password_row.password or "") if password_row else ""
        is_hashed = password_val.startswith(("pbkdf2:", "scrypt:", "$argon2"))

        team_access = SuperAdminService.get_team_access(vendor_id)
        subscriptions = SuperAdminService.list_vendor_subscriptions(vendor_id)

        return {
            "vendor_id": vendor.id,
            "cafe_name": vendor.cafe_name,
            "display_name": clean_display_name(vendor.display_name),
            "owner_name": vendor.owner_name,
            "description": vendor.description,
            "account_id": vendor.account_id,
            "account_email": vendor.account.email if vendor.account else None,
            "contact": {
                "email": contact.email if contact else None,
                "phone": contact.phone if contact else None,
            },
            "address": {
                "addressLine1": address.addressLine1 if address else None,
                "addressLine2": address.addressLine2 if address else None,
                "state": address.state if address else None,
                "pincode": address.pincode if address else None,
                "country": address.country if address else None,
                "latitude": address.latitude if address else None,
                "longitude": address.longitude if address else None,
            },
            "status": latest_status.status if latest_status else "pending_verification",
            "status_updated_at": latest_status.updated_at if latest_status else None,
            "documents": [
                {
                    "id": doc.id,
                    "document_type": doc.document_type,
                    "document_url": doc.document_url,
                    "status": doc.status,
                    "uploaded_at": doc.uploaded_at,
                    "preview_kind": preview_kind(doc),
                    **reviews.get(doc.id, {}),
                }
                for doc in docs
            ],
            "credentials": {
                "vendor_pin": pin.pin_code if pin else None,
                "password": {
                    "has_password": bool(password_val),
                    "is_hashed": bool(is_hashed),
                    "masked_preview": None if is_hashed else SuperAdminService._mask_secret(password_val, keep=2),
                    "credential_userid": str(password_row.userid) if password_row else None,
                },
            },
            "team_access": team_access,
            "subscriptions": subscriptions,
            "created_at": vendor.created_at,
            "updated_at": vendor.updated_at,
        }

    @staticmethod
    def update_vendor_status(vendor_id, new_status, changed_by="super_admin"):
        try:
            vendor = Vendor.query.get(vendor_id)
            if not vendor:
                return False, "Vendor not found"

            if new_status not in SuperAdminService.ALLOWED_STATUSES:
                return False, f"Invalid status. Allowed: {', '.join(sorted(SuperAdminService.ALLOWED_STATUSES))}"

            if new_status == "active":
                # Only the newest upload of each document type counts; an old replaced
                # file must not block activation.
                latest = {}
                for doc in Document.query.filter_by(vendor_id=vendor_id).order_by(Document.uploaded_at.desc(), Document.id.desc()).all():
                    latest.setdefault((doc.document_type or "").lower(), doc)
                if not latest or any((doc.status or "").lower() != "verified" for doc in latest.values()):
                    return False, "Activation requires every uploaded document to be verified."

            status_row = VendorStatus(vendor_id=vendor_id, status=new_status, updated_at=datetime.utcnow())
            db.session.add(status_row)
            db.session.commit()
            ping_vendors([vendor_id])

            return True, f"Vendor status updated to '{new_status}' by {changed_by}"
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error("Failed to update vendor status for %s: %s", vendor_id, exc, exc_info=True)
            return False, "Unable to update cafe status. Please retry."

    @staticmethod
    def bulk_update_status(vendor_ids, new_status, changed_by="super_admin"):
        """Pause or reject many cafes at once (activation stays one cafe at a time)."""
        if new_status not in {"suspended", "inactive"}:
            return False, "Bulk changes can only suspend or deactivate cafes.", 0
        if (not isinstance(vendor_ids, list) or not vendor_ids or len(vendor_ids) > 500
                or any(type(v) is not int or v <= 0 for v in vendor_ids)):
            return False, "vendor_ids must be a list of 1 to 500 cafe IDs", 0
        ids = sorted(set(vendor_ids))
        found = {row.id for row in Vendor.query.filter(Vendor.id.in_(ids)).all()}
        if found != set(ids):
            return False, "Some cafe IDs do not exist", 0
        try:
            now = datetime.utcnow()
            for vid in ids:
                db.session.add(VendorStatus(vendor_id=vid, status=new_status, updated_at=now))
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Bulk status change failed")
            return False, "Unable to update cafes. Please retry.", 0
        ping_vendors(ids)
        return True, f"{len(ids)} cafes set to {new_status} by {changed_by}", len(ids)

    @staticmethod
    def verify_documents(vendor_id, document_ids, target_status="verified", notify=True, reviewed_by=None):
        if target_status not in {"verified", "unverified", "rejected"}:
            return False, "status must be one of verified/unverified/rejected"

        if not isinstance(document_ids, list) or not document_ids or any(type(v) is not int or v <= 0 for v in document_ids):
            return False, "document_ids must contain positive integer IDs"
        docs = (
            Document.query.filter(Document.vendor_id == vendor_id, Document.id.in_(document_ids)).all()
        )
        if len(docs) != len(set(document_ids)):
            return False, "Every document must belong to this cafe"

        for doc in docs:
            doc.status = target_status

        # Document review does not grant cafe access; activation is explicit.
        latest = VendorStatus.query.filter_by(vendor_id=vendor_id).order_by(VendorStatus.updated_at.desc(), VendorStatus.id.desc()).first()
        next_status = latest.status if latest else "pending_verification"
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Document review failed for cafe %s", vendor_id)
            return False, "Unable to save document review. Please retry."
        # Who approved or rejected each file, so "4/4 verified" can be traced to a person.
        from services.cafe_winback import record_document_review
        record_document_review(db.session, vendor_id, [doc.id for doc in docs],
                               None if target_status == "unverified" else (reviewed_by or "super_admin"))

        try:
            vendor = Vendor.query.get(vendor_id) if notify else None
            if vendor:
                emails = SuperAdminService._resolve_vendor_emails(vendor)
                recipient = emails.get("recipient")
                if recipient:
                    send_template("vendor.document_review", [recipient], {
                        "owner_name": vendor.owner_name or vendor.cafe_name or "there",
                        "cafe_name": vendor.public_name or "your cafe",
                        "review_status": target_status.title(),
                        "review_status_lower": target_status.lower(),
                        "is_rejected": target_status == "rejected",
                        "documents": [(doc.document_type or "").replace("_", " ").title() for doc in docs],
                        "account_status": str(next_status or "").replace("_", " ").capitalize(),
                        "dashboard_url": (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com"),
                    }, raise_errors=True)
        except Exception as mail_exc:
            current_app.logger.warning(
                "verify_documents email notify failed vendor_id=%s status=%s err=%s",
                vendor_id,
                target_status,
                mail_exc,
            )

        return True, f"Updated {len(docs)} documents to '{target_status}'. Vendor status -> {next_status}."

    @staticmethod
    def get_settlement_summary(settlement_date: date, vendor_id: Optional[int] = None):
        mode_norm = func.lower(func.coalesce(Transaction.mode_of_payment, ""))
        settlement_norm = func.lower(func.coalesce(Transaction.settlement_status, ""))
        day_col = func.coalesce(Transaction.booking_date, Transaction.booked_date)

        app_amount_case = case(
            (mode_norm.in_(tuple(SuperAdminService.APP_PAYMENT_MODES)), Transaction.amount),
            else_=0.0,
        )
        due_amount_case = case(
            (
                and_(
                    mode_norm.in_(tuple(SuperAdminService.APP_PAYMENT_MODES)),
                    settlement_norm.in_(tuple(SuperAdminService.PENDING_SETTLEMENT_STATES)),
                ),
                Transaction.amount,
            ),
            else_=0.0,
        )
        settled_amount_case = case(
            (
                and_(
                    mode_norm.in_(tuple(SuperAdminService.APP_PAYMENT_MODES)),
                    settlement_norm.in_(tuple(SuperAdminService.COMPLETE_SETTLEMENT_STATES)),
                ),
                Transaction.amount,
            ),
            else_=0.0,
        )

        query = (
            db.session.query(
                Transaction.vendor_id.label("vendor_id"),
                Vendor.cafe_name.label("cafe_name"),
                func.count(func.distinct(Transaction.booking_id)).label("booking_count"),
                func.count(Transaction.id).label("transaction_count"),
                func.sum(app_amount_case).label("app_collected"),
                func.sum(due_amount_case).label("pending_settlement"),
                func.sum(settled_amount_case).label("settled_amount"),
            )
            .outerjoin(Vendor, Vendor.id == Transaction.vendor_id)
            .filter(Transaction.vendor_id.isnot(None), day_col == settlement_date)
            .group_by(Transaction.vendor_id, Vendor.cafe_name)
            .order_by(Vendor.cafe_name.asc())
        )

        if vendor_id is not None:
            query = query.filter(Transaction.vendor_id == int(vendor_id))

        rows = query.all()
        items = []
        total_due = 0.0
        total_collected = 0.0
        total_settled = 0.0
        for row in rows:
            app_collected = float(row.app_collected or 0)
            pending_settlement = float(row.pending_settlement or 0)
            settled_amount = float(row.settled_amount or 0)
            total_collected += app_collected
            total_due += pending_settlement
            total_settled += settled_amount
            items.append(
                {
                    "vendor_id": int(row.vendor_id),
                    "cafe_name": row.cafe_name,
                    "booking_count": int(row.booking_count or 0),
                    "transaction_count": int(row.transaction_count or 0),
                    "app_collected": round(app_collected, 2),
                    "pending_settlement": round(pending_settlement, 2),
                    "already_settled": round(settled_amount, 2),
                }
            )

        return {
            "date": settlement_date.isoformat(),
            "summary": {
                "vendors": len(items),
                "total_app_collected": round(total_collected, 2),
                "total_pending_settlement": round(total_due, 2),
                "total_already_settled": round(total_settled, 2),
            },
            "rows": items,
        }

    @staticmethod
    def settle_vendor_day(vendor_id: int, settlement_date: date, actor: str = "super_admin"):
        mode_norm = func.lower(func.coalesce(Transaction.mode_of_payment, ""))
        settlement_norm = func.lower(func.coalesce(Transaction.settlement_status, ""))
        day_col = func.coalesce(Transaction.booking_date, Transaction.booked_date)

        tx_rows = (
            Transaction.query.filter(
                Transaction.vendor_id == int(vendor_id),
                day_col == settlement_date,
                mode_norm.in_(tuple(SuperAdminService.APP_PAYMENT_MODES)),
                settlement_norm.in_(tuple(SuperAdminService.PENDING_SETTLEMENT_STATES)),
            )
            .order_by(Transaction.id.asc())
            .all()
        )

        if not tx_rows:
            return {
                "vendor_id": int(vendor_id),
                "date": settlement_date.isoformat(),
                "updated_count": 0,
                "settled_amount": 0.0,
                "message": "No pending app-paid transactions found for settlement.",
            }

        settled_amount = 0.0
        for tx in tx_rows:
            settled_amount += float(tx.amount or 0)
            tx.settlement_status = "processed"
            tx.updated_at = datetime.utcnow()

        db.session.commit()
        return {
            "vendor_id": int(vendor_id),
            "date": settlement_date.isoformat(),
            "updated_count": len(tx_rows),
            "settled_amount": round(settled_amount, 2),
            "updated_by": actor,
        }

    @staticmethod
    def reset_vendor_pin(vendor_id: int, pin: Optional[str] = None):
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return False, "Vendor not found", None

        if pin is None or str(pin).strip() == "":
            pin = SuperAdminService._generate_pin()
        pin = str(pin).strip()
        if not pin.isdigit() or len(pin) != 4:
            return False, "pin must be exactly 4 digits", None

        conflict = VendorPin.query.filter(VendorPin.pin_code == pin, VendorPin.vendor_id != vendor_id).first()
        if conflict:
            return False, "pin already in use", None

        vendor_pin = VendorPin.query.filter_by(vendor_id=vendor_id).first()
        if not vendor_pin:
            vendor_pin = VendorPin(vendor_id=vendor_id, pin_code=pin)
            db.session.add(vendor_pin)
        else:
            vendor_pin.pin_code = pin

        db.session.commit()
        return True, "PIN updated", {"vendor_id": vendor_id, "pin_code": pin}

    @staticmethod
    def reset_vendor_password(vendor_id: int, new_password: Optional[str] = None, notify: bool = True):
        SuperAdminService._ensure_password_force_column()
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return False, "Vendor not found", None

        password = (new_password or "").strip() or SuperAdminService._generate_password()
        if len(password) < 6:
            return False, "password must be at least 6 characters", None

        vendor_ids_scope = [vendor_id]
        if vendor.account_id:
            vendor_ids_scope = [
                int(v.id)
                for v in Vendor.query.filter(Vendor.account_id == vendor.account_id).with_entities(Vendor.id).all()
            ] or [vendor_id]

        existing_rows = (
            PasswordManager.query
            .filter(
                PasswordManager.parent_type == "vendor",
                PasswordManager.parent_id.in_(vendor_ids_scope),
            )
            .all()
        )

        if not existing_rows:
            existing_rows = []
            for scoped_vendor_id in vendor_ids_scope:
                existing_rows.append(
                    PasswordManager(
                        userid=str(scoped_vendor_id),
                        password=password,
                        parent_id=scoped_vendor_id,
                        parent_type="vendor",
                        must_change_password=True,
                    )
                )
            db.session.add_all(existing_rows)
        else:
            for row in existing_rows:
                row.password = password
                row.must_change_password = True

        db.session.commit()

        notified_to = None
        if notify:
            try:
                recipient = None
                if vendor.account and vendor.account.email:
                    recipient = vendor.account.email.strip().lower()
                if not recipient:
                    contact = ContactInfo.query.filter_by(parent_id=vendor_id, parent_type="vendor").first()
                    recipient = (contact.email or "").strip().lower() if contact and contact.email else None

                if recipient:
                    send_template("vendor.password_reset_by_admin", [recipient], {
                        "owner_name": vendor.owner_name or "there",
                        "cafe_name": vendor.public_name or f"Cafe #{vendor_id}",
                        "login_email": recipient,
                        "temporary_password": password,
                        "dashboard_url": (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com"),
                    }, raise_errors=True)
                    notified_to = recipient
            except Exception as exc:
                current_app.logger.warning("Password reset email failed for vendor %s: %s", vendor_id, exc)

        return True, "Password reset", {
            "vendor_id": vendor_id,
            "account_scope_vendor_ids": vendor_ids_scope,
            "temporary_password": password,
            "notified_to": notified_to,
        }

    @staticmethod
    def _subscription_catalog_request(method, suffix="", payload=None):
        headers = SuperAdminService._admin_proxy_headers()
        if not headers.get("x-admin-key"):
            return False, {"message": "Subscription service is not configured: set SUPER_ADMIN_API_KEY on the onboarding and dashboard services to the same value.", "status": 503}
        url = f"{SuperAdminService._dashboard_service_url()}/api/packages/admin/catalog{suffix}"
        try:
            response = requests.request(method, url, json=payload, headers=headers, timeout=20, allow_redirects=False)
        except requests.RequestException:
            return False, {"message": "Cannot reach the subscription service. Check DASHBOARD_SERVICE_URL and service health, then retry.", "status": 503}
        if response.status_code in (401, 403):
            return False, {"message": "Subscription service rejected admin authentication. Configure matching SUPER_ADMIN_API_KEY values on the onboarding and dashboard services.", "status": 503}
        if response.status_code == 404:
            return False, {"message": "Subscription catalog endpoint was not found. Check DASHBOARD_SERVICE_URL and deploy the dashboard subscription backend.", "status": 502}
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or response.status_code >= 500 or 300 <= response.status_code < 400:
            return False, {"message": "Subscription service returned an invalid response. Check dashboard service logs and database migrations.", "status": 502}
        if response.status_code >= 400 or body.get("success") is False:
            message = body.get("message") or body.get("error")
            return False, {"message": message if isinstance(message, str) else "Subscription request was rejected.", "status": response.status_code if response.status_code >= 400 else 502}
        if method != "DELETE" and not isinstance(body.get("models"), list):
            return False, {"message": "Subscription service returned an invalid catalog.", "status": 502}
        return True, body if method == "DELETE" else body["models"]

    @staticmethod
    def list_subscription_models():
        return SuperAdminService._subscription_catalog_request("GET")

    @staticmethod
    def update_subscription_models(models: List[Dict[str, Any]]):
        return SuperAdminService._subscription_catalog_request("PUT", payload={"models": models})

    @staticmethod
    def delete_subscription_model(package_code: str):
        from urllib.parse import quote
        code = quote((package_code or "").strip().lower(), safe="")
        return SuperAdminService._subscription_catalog_request("DELETE", f"/{code}")

    @staticmethod
    def send_early_onboard_promotion(
        vendor_id: int,
        sent_by: str = "super_admin",
        custom_message: Optional[str] = None,
        package_code: str = "early_onboard",
    ):
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return False, "Vendor not found", None

        emails = SuperAdminService._resolve_vendor_emails(vendor)
        recipient = emails.get("recipient")
        if not recipient:
            return False, "No vendor email available for promotion", None

        login_email = str(emails.get("login_email") or recipient)
        custom_message = (custom_message or "").strip() or None
        package_code = (package_code or "early_onboard").strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,64}", package_code):
            return False, "Invalid promotion plan", None
        offer_name = package_code.replace("_", " ").title()

        dashboard_url = (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
        support_email = (os.getenv("MAIL_REPLY_TO") or os.getenv("MAIL_DEFAULT_SENDER") or "support@hashforgamers.co.in").strip()
        sender_email = (os.getenv("MAIL_DEFAULT_SENDER") or "support@hashforgamers.co.in").strip()
        onboard_base = SuperAdminService._onboard_public_url()
        token = secrets.token_urlsafe(32)
        token_hash = SuperAdminService._token_hash(token)
        try:
            ttl_hours = int(str(os.getenv("EARLY_ONBOARD_TOKEN_EXPIRY_HOURS") or "168").strip())
        except Exception:
            ttl_hours = 168
        ttl_hours = max(1, min(ttl_hours, 24 * 90))
        expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)
        claim_url = f"{onboard_base}/api/promotions/early-onboard/claim?token={token}"

        send_template("vendor.promotion_offer", [recipient], {
            "owner_name": vendor.owner_name or "there",
            "cafe_name": vendor.public_name or f"Cafe #{vendor.id}",
            "offer_name": offer_name,
            "claim_url": claim_url,
            "expires_at": expires_at.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC"),
            "login_email": login_email,
            "dashboard_url": dashboard_url,
            "custom_message": custom_message or "",
        }, raise_errors=True)
        subject = render_email("vendor.promotion_offer", {"offer_name": offer_name, "cafe_name": vendor.public_name}).subject

        SuperAdminService._ensure_promotion_token_table()
        if SuperAdminService._has_table("vendor_promotion_tokens"):
            db.session.execute(
                text(
                    """
                    INSERT INTO vendor_promotion_tokens
                    (vendor_id, promo_code, token_hash, recipient_email, login_email, sent_by, sent_at, expires_at)
                    VALUES
                    (:vendor_id, :promo_code, :token_hash, :recipient_email, :login_email, :sent_by, now(), :expires_at)
                    """
                ),
                {
                    "vendor_id": int(vendor_id),
                    "promo_code": f"package:{package_code}",
                    "token_hash": token_hash,
                    "recipient_email": recipient,
                    "login_email": login_email,
                    "sent_by": sent_by,
                    "expires_at": expires_at,
                },
            )
            db.session.commit()

        return True, f"{offer_name} promotion mail sent", {
            "vendor_id": int(vendor_id),
            "sent_to": recipient,
            "mail_subject": subject,
            "claim_url": claim_url,
            "expires_at": expires_at,
            "dashboard_url": dashboard_url,
            "login_email": login_email,
            "credentials_changed": False,
            "package_code": package_code,
        }

    @staticmethod
    def claim_early_onboard_promotion(token: str, user_ip: Optional[str] = None, user_agent: Optional[str] = None):
        try:
            raw_token = (token or "").strip()
            if not raw_token:
                return False, "Missing promotion token", {"code": "missing_token"}

            SuperAdminService._ensure_promotion_token_table()
            if not SuperAdminService._has_table("vendor_promotion_tokens"):
                return False, "Promotion table not available", {"code": "infra_unavailable"}

            now_utc = datetime.utcnow()
            token_hash = SuperAdminService._token_hash(raw_token)
            reserve_row = db.session.execute(
                text(
                    """
                    UPDATE vendor_promotion_tokens
                       SET used_at = :used_at,
                           used_ip = :used_ip,
                           used_user_agent = :used_user_agent
                     WHERE token_hash = :token_hash
                       AND used_at IS NULL
                       AND expires_at >= :used_at
                     RETURNING id, vendor_id, promo_code, recipient_email, login_email, expires_at
                    """
                ),
                {
                    "used_at": now_utc,
                    "used_ip": (user_ip or "")[:64] or None,
                    "used_user_agent": (user_agent or "")[:500] or None,
                    "token_hash": token_hash,
                },
            ).mappings().first()

            if not reserve_row:
                row = db.session.execute(
                    text(
                        """
                        SELECT vendor_id, used_at, expires_at
                        FROM vendor_promotion_tokens
                        WHERE token_hash = :token_hash
                        LIMIT 1
                        """
                    ),
                    {"token_hash": token_hash},
                ).mappings().first()
                if not row:
                    return False, "Invalid or unknown promotion link", {"code": "invalid_token"}
                used_at = row.get("used_at")
                expires_at = row.get("expires_at")
                if used_at is not None:
                    return False, "This link was already used.", {"code": "already_used", "vendor_id": int(row.get("vendor_id") or 0)}
                if expires_at and SuperAdminService._to_utc_naive(expires_at) < now_utc:
                    return False, "This promotion link expired. Ask support for a fresh link.", {"code": "expired", "vendor_id": int(row.get("vendor_id") or 0)}
                return False, "Unable to claim this promotion right now. Please retry.", {"code": "unavailable"}

            vendor_id = int(reserve_row["vendor_id"])
            promo_code = str(reserve_row.get("promo_code") or "").strip().lower()
            # Win-back comeback offers (services/cafe_winback.py): a plan at an offer price
            # for a fixed number of days, starting today.
            from services import cafe_winback
            winback_offer = cafe_winback.parse_winback_promo_code(promo_code)
            plan_terms = {"unit_amount": 0.0}
            if winback_offer:
                package_code, offer_price, offer_days = winback_offer
                start = datetime.now(timezone.utc).date()
                plan_terms = {"unit_amount": float(offer_price), "period_start": start.isoformat(),
                              "period_end": (start + timedelta(days=offer_days)).isoformat()}
            else:
                package_code = "early_onboard" if promo_code == "early_onboard_1m_free" else promo_code.removeprefix("package:")
            if not re.fullmatch(r"[a-z0-9_]{2,64}", package_code):
                return False, "Promotion plan is invalid", {"code": "invalid_promotion_plan"}
            ok_change, payload = SuperAdminService.change_subscription(
                vendor_id=vendor_id,
                package_code=package_code,
                immediate=True,
                **plan_terms,
            )

            # Retry once when dashboard service returns conflict/500 races.
            if not ok_change:
                conflict_text = ""
                if isinstance(payload, dict):
                    conflict_text = str(payload.get("details") or payload.get("message") or payload.get("error") or "").lower()
                if "duplicate key value" in conflict_text or "conflict" in conflict_text or "retry once" in conflict_text:
                    ok_change, payload = SuperAdminService.change_subscription(
                        vendor_id=vendor_id,
                        package_code=package_code,
                        immediate=True,
                        **plan_terms,
                    )

            if not ok_change and SuperAdminService._vendor_has_active_package(vendor_id, package_code):
                ok_change = True

            if not ok_change:
                db.session.execute(
                    text(
                        """
                        UPDATE vendor_promotion_tokens
                        SET used_at = NULL,
                            used_ip = NULL,
                            used_user_agent = NULL
                        WHERE id = :id
                        """
                    ),
                    {"id": int(reserve_row["id"])},
                )
                db.session.commit()
                detail_message = ""
                if isinstance(payload, dict):
                    detail_message = str(payload.get("message") or payload.get("error") or "")
                return False, detail_message or "Failed to activate Early Onboard plan", {
                    "code": "subscription_change_failed",
                    "vendor_id": vendor_id,
                    "details": payload,
                }

            db.session.commit()
            if winback_offer:
                cafe_winback.mark_offer_claimed(vendor_id, package_code)
            dashboard_url = (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
            return True, f"Subscription enabled successfully. {package_code.replace('_', ' ').title()} is now active.", {
                "code": "claimed",
                "vendor_id": vendor_id,
                "dashboard_url": dashboard_url,
                "package_code": package_code,
                "used_at": now_utc.isoformat(),
            }
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error("Failed to claim early onboard promotion: %s", exc, exc_info=True)
            return False, "Unable to activate this offer right now. Please contact support.", {
                "code": "claim_failed",
                "details": str(exc),
            }

    @staticmethod
    def _to_utc_naive(value):
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                return value.astimezone(timezone.utc).replace(tzinfo=None)
            return value
        return datetime.utcnow()

    @staticmethod
    def _vendor_has_active_package(vendor_id: int, package_code: str) -> bool:
        target = (package_code or "").strip().lower()
        if not target:
            return False

        url = f"{SuperAdminService._dashboard_service_url()}/api/vendors/{vendor_id}/subscription"
        try:
            with circuit(url):
                response = requests.get(url, headers=SuperAdminService._admin_proxy_headers(), timeout=10)
            if response.status_code >= 400:
                return False
            payload = response.json() if response.content else {}
            package = payload.get("package") if isinstance(payload, dict) else None
            code = str((package or {}).get("code") or "").strip().lower()
            has_active = bool(payload.get("has_active")) if isinstance(payload, dict) else False
            return has_active and code == target
        except Exception:
            return False

    @staticmethod
    def _validate_newsletter_payload(topic: str, content: str):
        cleaned_topic = " ".join(str(topic or "").split()).strip()
        cleaned_content = SuperAdminService._normalize_newsletter_content(content)
        if len(cleaned_topic) < 3:
            return None, None, "Topic must be at least 3 characters."
        if len(cleaned_topic) > 140:
            return None, None, "Topic is too long. Keep it within 140 characters."
        if len(cleaned_content) < 10:
            return None, None, "Content must be at least 10 characters."
        if len(cleaned_content) > 10000:
            return None, None, "Content is too long. Keep it within 10000 characters."
        return cleaned_topic, cleaned_content, None

    @staticmethod
    def _normalize_newsletter_content(content: str) -> str:
        raw = str(content or "").strip()
        if not raw:
            return ""

        has_html_tags = "<" in raw and ">" in raw
        if has_html_tags:
            text_content = html.unescape(raw)
            text_content = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text_content)
            text_content = re.sub(r"(?is)<\s*br\s*/?>", "\n", text_content)
            text_content = re.sub(r"(?is)</\s*p\s*>", "\n\n", text_content)
            text_content = re.sub(r"(?is)<\s*li\b[^>]*>", "• ", text_content)
            text_content = re.sub(r"(?is)</\s*li\s*>", "\n", text_content)
            text_content = re.sub(r"(?is)<[^>]+>", " ", text_content)
            raw = text_content

        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n[ \t]+", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()

    @staticmethod
    def _resolve_newsletter_targets(mode: str = "all", vendor_ids: Optional[List[int]] = None):
        normalized_mode = (mode or "all").strip().lower()
        if normalized_mode not in {"all", "selected"}:
            return False, "mode must be 'all' or 'selected'", None

        query = Vendor.query.order_by(Vendor.id.asc())
        normalized_vendor_ids: List[int] = []
        if normalized_mode == "selected":
            if not vendor_ids:
                return False, "vendor_ids are required for selected mode", None
            try:
                normalized_vendor_ids = sorted({int(v) for v in vendor_ids if int(v) > 0})
            except Exception:
                return False, "vendor_ids must contain valid integers", None
            if not normalized_vendor_ids:
                return False, "vendor_ids are required for selected mode", None
            query = query.filter(Vendor.id.in_(normalized_vendor_ids))

        vendors = query.all()
        if not vendors:
            return False, "No vendors found for the selected audience.", None

        targets: List[Dict[str, Any]] = []
        missing_email_vendor_ids: List[int] = []
        seen_emails: set[str] = set()
        duplicate_recipients = 0

        for vendor in vendors:
            resolved = SuperAdminService._resolve_vendor_emails(vendor)
            recipient = (resolved.get("recipient") or "").strip().lower()
            if not recipient:
                missing_email_vendor_ids.append(int(vendor.id))
                continue
            if recipient in seen_emails:
                duplicate_recipients += 1
                continue
            seen_emails.add(recipient)
            targets.append(
                {
                    "vendor_id": int(vendor.id),
                    "cafe_name": str(vendor.public_name or f"Cafe #{vendor.id}"),
                    "owner_name": str(vendor.owner_name or "Partner"),
                    "recipient": recipient,
                }
            )

        if not targets:
            return False, "No vendor recipients found with valid emails.", {
                "missing_email_vendor_ids": missing_email_vendor_ids,
                "duplicate_recipients": duplicate_recipients,
            }

        return True, "Audience resolved", {
            "mode": normalized_mode,
            "vendor_count_scanned": len(vendors),
            "recipient_count": len(targets),
            "targets": targets,
            "missing_email_vendor_ids": missing_email_vendor_ids,
            "duplicate_recipients": duplicate_recipients,
            "selected_vendor_ids": normalized_vendor_ids if normalized_mode == "selected" else [],
        }

    @staticmethod
    def preview_newsletter(topic: str, content: str, mode: str = "all", vendor_ids: Optional[List[int]] = None):
        cleaned_topic, cleaned_content, validation_error = SuperAdminService._validate_newsletter_payload(topic, content)
        if validation_error:
            return False, validation_error, None

        ok_targets, target_message, target_payload = SuperAdminService._resolve_newsletter_targets(
            mode=mode,
            vendor_ids=vendor_ids,
        )
        if not ok_targets:
            return False, target_message, target_payload

        sample_target = (target_payload.get("targets") or [{}])[0]
        owner_name = str(sample_target.get("owner_name") or "Partner")
        cafe_name = str(sample_target.get("cafe_name") or "Your Cafe")
        recipient = str(sample_target.get("recipient") or "")
        dashboard_url = (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
        rendered = render_email("vendor.newsletter", {
            "owner_name": owner_name, "cafe_name": cafe_name, "topic": cleaned_topic,
            "content": cleaned_content, "dashboard_url": dashboard_url,
        }, recipient=recipient)
        subject, html_preview, text_preview = rendered.subject, rendered.html, rendered.text

        return True, "Preview generated", {
            "subject": subject,
            "preview_html": html_preview,
            "preview_text": text_preview,
            "audience_mode": target_payload.get("mode"),
            "recipient_count": int(target_payload.get("recipient_count") or 0),
            "missing_email_vendor_ids": target_payload.get("missing_email_vendor_ids") or [],
            "duplicate_recipients": int(target_payload.get("duplicate_recipients") or 0),
        }

    @staticmethod
    def send_newsletter(
        topic: str,
        content: str,
        mode: str = "all",
        vendor_ids: Optional[List[int]] = None,
        sent_by: str = "super_admin_dashboard",
    ):
        cleaned_topic, cleaned_content, validation_error = SuperAdminService._validate_newsletter_payload(topic, content)
        if validation_error:
            return False, validation_error, None

        ok_targets, target_message, target_payload = SuperAdminService._resolve_newsletter_targets(
            mode=mode,
            vendor_ids=vendor_ids,
        )
        if not ok_targets:
            return False, target_message, target_payload

        targets = target_payload.get("targets") or []
        sender_email = (os.getenv("MAIL_DEFAULT_SENDER") or "support@hashforgamers.co.in").strip()
        support_email = (os.getenv("MAIL_REPLY_TO") or sender_email).strip()
        dashboard_url = (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
        subject = cleaned_topic
        campaign_id = f"nl_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(4)}"

        sent_count = 0
        failed_count = 0
        failed_recipients: List[Dict[str, str]] = []
        log_rows: List[Dict[str, Any]] = []

        for target in targets:
            recipient = str(target.get("recipient") or "").strip().lower()
            if not recipient:
                continue
            vendor_id = int(target.get("vendor_id") or 0)
            owner_name = str(target.get("owner_name") or "Partner")
            cafe_name = str(target.get("cafe_name") or f"Cafe #{vendor_id}")

            newsletter_context = {
                "owner_name": owner_name, "cafe_name": cafe_name, "topic": cleaned_topic,
                "content": cleaned_content, "dashboard_url": dashboard_url,
            }

            row_payload: Dict[str, Any] = {
                "campaign_id": campaign_id,
                "vendor_id": vendor_id,
                "sent_to_email": recipient,
                "topic": cleaned_topic,
                "content": cleaned_content,
                "status": "sent",
                "error_message": None,
                "sent_by": sent_by,
            }
            try:
                send_template("vendor.newsletter", [recipient], newsletter_context, raise_errors=True)
                sent_count += 1
            except Exception as exc:
                failed_count += 1
                error_text = str(exc)
                failed_recipients.append({"email": recipient, "error": error_text[:220]})
                row_payload["status"] = "failed"
                row_payload["error_message"] = error_text[:1500]
                current_app.logger.error(
                    "Newsletter send failed campaign=%s vendor_id=%s email=%s error=%s",
                    campaign_id,
                    vendor_id,
                    recipient,
                    error_text,
                )
            log_rows.append(row_payload)

        SuperAdminService._ensure_newsletter_log_table()
        if SuperAdminService._has_table("vendor_newsletter_logs") and log_rows:
            try:
                db.session.execute(
                    text(
                        """
                        INSERT INTO vendor_newsletter_logs
                        (campaign_id, vendor_id, sent_to_email, topic, content, status, error_message, sent_by, sent_at)
                        VALUES
                        (:campaign_id, :vendor_id, :sent_to_email, :topic, :content, :status, :error_message, :sent_by, now())
                        """
                    ),
                    log_rows,
                )
                db.session.commit()
            except Exception:
                db.session.rollback()

        if sent_count == 0:
            return False, "No newsletters were sent. Please verify email setup.", {
                "campaign_id": campaign_id,
                "attempted": len(targets),
                "sent": sent_count,
                "failed": failed_count,
                "failed_recipients": failed_recipients,
            }

        response_payload = {
            "campaign_id": campaign_id,
            "attempted": len(targets),
            "sent": sent_count,
            "failed": failed_count,
            "subject": subject,
            "audience_mode": target_payload.get("mode"),
            "recipient_count": int(target_payload.get("recipient_count") or len(targets)),
            "missing_email_vendor_ids": target_payload.get("missing_email_vendor_ids") or [],
            "duplicate_recipients": int(target_payload.get("duplicate_recipients") or 0),
            "failed_recipients": failed_recipients,
        }

        if failed_count > 0:
            return True, f"Newsletter sent to {sent_count} recipients. {failed_count} failed.", response_payload
        return True, f"Newsletter sent successfully to {sent_count} recipients.", response_payload

    @staticmethod
    def send_document_information_request(vendor_id: int, message: Optional[str] = None, sent_by: str = "super_admin"):
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return False, "Vendor not found", None

        recipient = SuperAdminService._resolve_vendor_emails(vendor).get("recipient")
        if not recipient:
            return False, "No vendor email available for notification", None

        requested_message = (message or "Please review your uploaded documents and provide the requested clarification.").strip()
        try:
            send_template("vendor.info_request", [recipient], {
                "owner_name": vendor.owner_name or "there",
                "cafe_name": vendor.public_name or "your cafe",
                "request_message": requested_message,
                "dashboard_url": (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com"),
            }, raise_errors=True)
            subject = render_email("vendor.info_request", {"cafe_name": vendor.public_name or "your cafe"}).subject
        except Exception as exc:
            current_app.logger.warning("Document information request email failed vendor_id=%s err=%s", vendor_id, exc)
            return False, "Unable to send the information request email", None

        return True, "Information request email sent", {"sent_to": recipient, "sent_by": sent_by, "subject": subject}

    @staticmethod
    def send_deactivation_notice(vendor_id: int, reason: Optional[str] = None, sent_by: str = "super_admin"):
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return False, "Vendor not found", None

        recipient = SuperAdminService._resolve_vendor_emails(vendor).get("recipient")
        if not recipient:
            return False, "No vendor email available for notification", None

        losses = [
            "Your cafe will be hidden from Hash consumer app listing.",
            "New app-origin bookings will stop while inactive.",
            "Active subscription benefits and campaign traffic will pause.",
            "Realtime discoverability and wallet users cannot find your cafe."
        ]
        reason_text = (reason or "").strip()
        support_email = (os.getenv("MAIL_REPLY_TO") or os.getenv("MAIL_DEFAULT_SENDER") or "support@hashforgamers.co.in").strip()
        dashboard_url = (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
        subscription_url = f"{dashboard_url}/subscription"
        send_template("vendor.deactivation_notice", [recipient], {
            "owner_name": vendor.owner_name or "there",
            "cafe_name": vendor.public_name or f"Cafe #{vendor.id}",
            "reason": reason_text,
            "losses": losses,
            "subscription_url": subscription_url,
        }, raise_errors=True)

        SuperAdminService._ensure_deactivation_notice_table()
        if SuperAdminService._has_table("vendor_deactivation_notifications"):
            db.session.execute(
                text(
                    """
                    INSERT INTO vendor_deactivation_notifications
                    (vendor_id, sent_to_email, reason, loss_summary, sent_by, sent_at)
                    VALUES (:vendor_id, :sent_to_email, :reason, :loss_summary, :sent_by, now())
                    """
                ),
                {
                    "vendor_id": int(vendor_id),
                    "sent_to_email": recipient,
                    "reason": reason_text or None,
                    "loss_summary": " | ".join(losses),
                    "sent_by": sent_by,
                },
            )
            db.session.commit()

        summary = SuperAdminService._deactivation_notice_summary_map([int(vendor_id)]).get(int(vendor_id), {"sent_count": 1, "last_sent_at": datetime.utcnow()})
        return True, "Deactivation notice sent", {
            "vendor_id": int(vendor_id),
            "sent_to": recipient,
            "mail_subject": render_email("vendor.deactivation_notice", {"cafe_name": vendor.public_name or f"Cafe #{vendor.id}"}).subject,
            "html_enabled": True,
            **summary,
        }

    @staticmethod
    def get_deactivation_notice_summary(vendor_id: int) -> Dict[str, Any]:
        summary = SuperAdminService._deactivation_notice_summary_map([int(vendor_id)]).get(int(vendor_id))
        return summary or {"sent_count": 0, "last_sent_at": None}

    @staticmethod
    def change_subscription(
        vendor_id: int,
        package_code: str,
        immediate: bool = True,
        unit_amount: float = 0.0,
        period_start: Optional[str] = None,
        period_end: Optional[str] = None,
        changed_by: str = "super_admin_dashboard",
    ):
        code = (package_code or "").strip().lower()
        if code == "pro":
            code = "grow"
        immediate_flag = immediate
        if isinstance(immediate, str):
            immediate_flag = immediate.strip().lower() not in {"0", "false", "no", "off"}
        payload = {
            "package_code": code,
            "immediate": bool(immediate_flag),
            "unit_amount": float(unit_amount or 0),
        }
        if period_start:
            payload["period_start"] = period_start
        if period_end:
            payload["period_end"] = period_end
        if changed_by:
            payload["changed_by"] = str(changed_by).strip()[:64]
            payload["external_ref"] = str(changed_by).strip()[:64]
        url = f"{SuperAdminService._dashboard_service_url()}/api/vendors/{vendor_id}/subscription/change"
        try:
            response = requests.post(url, json=payload, headers=SuperAdminService._admin_proxy_headers(), timeout=12)
        except requests.RequestException as exc:
            current_app.logger.error("Subscription change request failed for vendor %s: %s", vendor_id, exc, exc_info=True)
            return False, {"error": f"Dashboard subscription service unreachable: {exc}", "_status_code": 502}
        if response.status_code >= 400:
            try:
                msg = response.json()
            except Exception:
                msg = {"error": response.text}
            if isinstance(msg, dict):
                msg["_status_code"] = response.status_code
            return False, msg
        try:
            body = response.json()
        except Exception:
            body = {"ok": True}

        status_url = f"{SuperAdminService._dashboard_service_url()}/api/vendors/{vendor_id}/subscription/status"
        try:
            status_response = requests.get(status_url, headers=SuperAdminService._admin_proxy_headers(), timeout=12)
        except requests.RequestException as exc:
            current_app.logger.error("Subscription status verification failed for vendor %s: %s", vendor_id, exc, exc_info=True)
            if SuperAdminService._expects_active_subscription(bool(immediate_flag), period_start, period_end):
                return False, {
                    "error": "Subscription was changed, but dashboard status could not be verified.",
                    "details": str(exc),
                    "subscription_change": body,
                    "_status_code": 502,
                }
            body["dashboard_status_error"] = str(exc)
            return True, body

        try:
            dashboard_status = status_response.json()
        except Exception:
            dashboard_status = {"error": status_response.text}
        body["dashboard_status"] = dashboard_status

        expected_active = SuperAdminService._expects_active_subscription(bool(immediate_flag), period_start, period_end)
        dashboard_is_active = bool(dashboard_status.get("is_active")) if isinstance(dashboard_status, dict) else False
        if status_response.status_code >= 400 or (expected_active and not dashboard_is_active):
            return False, {
                "error": "Subscription was changed, but hash-dashboard still reports it inactive.",
                "message": "Check that the selected From/To period includes today and that hfg-onboard points to the same dashboard service used by hash-dashboard.",
                "subscription_change": body,
                "dashboard_status": dashboard_status,
                "_status_code": 409 if expected_active else status_response.status_code,
            }
        return True, body

    @staticmethod
    def provision_default_subscription(vendor_id: int):
        url = f"{SuperAdminService._dashboard_service_url()}/api/vendors/{vendor_id}/subscription/provision-default"
        try:
            response = requests.post(url, json={}, headers=SuperAdminService._admin_proxy_headers(), timeout=12)
        except requests.RequestException as exc:
            current_app.logger.error("Provision-default request failed for vendor %s: %s", vendor_id, exc, exc_info=True)
            return False, {"error": f"Dashboard subscription service unreachable: {exc}", "_status_code": 502}
        if response.status_code >= 400:
            try:
                msg = response.json()
            except Exception:
                msg = {"error": response.text}
            if isinstance(msg, dict):
                msg["_status_code"] = response.status_code
            return False, msg
        return True, response.json()
