"""Clear one cafe's bookings and transactions from the super admin console.

Made for cafes that practised on the dashboard before going live: everything they
booked, billed and collected while practising goes, and the cafe's setup (consoles,
games, prices, opening hours, staff, gamers, passes) stays.

What is deleted, for one cafe:
  * its bookings (by game or slot) and its transactions (by vendor, or by booking)
  * every row elsewhere that points at one of those bookings or transactions, found
    from the live schema: columns named booking_id / transaction_id, and foreign keys
    (followed down, so rows that point at a deleted row go too)
  * its rows in vendor_<id>_dashboard and vendor_<id>_promo_detail
  * its desk sessions, QR/kiosk sessions, slot claims, food orders, pay-at-cafe
    notices and closed cash shifts
  * with ``include_wallets``: its gamer wallet ledger and balances, and the history of
    monthly credit and time wallets (those accounts stay, with their balance set to 0)

What is never touched: Hash payouts and fee invoices, the cafe's activity audit, the
admin audit log, Hash wallet and coin history. Pass purchases and passes stay unless
the database ties them to a deleted transaction with a NOT NULL foreign key: then they go
too (a purchase receipt can't outlive its transaction). A kept row that points at a
deleted row otherwise loses that link (set to NULL) when the column allows it.

Safety: one database transaction, a per-cafe advisory lock, counts that must match the
preview the admin confirmed, the cafe's name typed to confirm, and a copy of every
deleted or changed row in admin_data_reset_rows before it changes. The wallet ledger is
append-only (a trigger rejects deletes); the reset turns that trigger off for its own
transaction only and turns it back on before committing.
"""
import json
import re
from pathlib import Path
from typing import Optional

from sqlalchemy import text

SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "20261220_cafe_data_reset.sql"
LOCK_NAMESPACE = 7262  # pg_advisory_xact_lock(LOCK_NAMESPACE, vendor_id)

# Rows a cafe creates while it runs, removed by vendor_id: (table, group, extra condition).
SESSION_TABLES = (
    ("cafe_play_sessions", "sessions", ""),
    ("cafe_continuations", "sessions", ""),
    ("cafe_slot_reservations", "sessions", ""),
    ("cafe_food_orders", "sessions", ""),
    ("kiosk_runtime_sessions", "sessions", ""),
    ("kiosk_runtime_mutations", "sessions", ""),
    ("pay_at_cafe_notification", "sessions", ""),
    # An open shift is a staff member on duty right now; only closed shifts go.
    ("cafe_staff_shifts", "sessions", "closed_at IS NOT NULL"),
)
# Gamer money held at the cafe. Ledgers go; the account rows listed in BALANCE_RESETS
# stay (credit limits and customer details are setup) with their balance set to 0.
WALLET_TABLES = (
    ("cafe_wallet_ledger", "vendor_id = :vendor_id"),
    ("cafe_wallets", "vendor_id = :vendor_id"),
    ("monthly_credit_ledgers", "account_id IN (SELECT id FROM monthly_credit_accounts WHERE vendor_id = :vendor_id)"),
    ("time_wallet_ledgers", "account_id IN (SELECT id FROM time_wallet_accounts WHERE vendor_id = :vendor_id)"),
)
WALLET_TABLE_NAMES = frozenset(name for name, _ in WALLET_TABLES)
BALANCE_RESETS = (
    ("monthly_credit_accounts", ("outstanding_amount",)),
    ("time_wallet_accounts", ("balance_minutes", "balance_amount")),
)
# Never deleted, whatever points where.
KEEP_TABLES = frozenset({
    "admin_audit_log", "admin_data_resets", "admin_data_reset_rows",
    "cafe_activity_audit",
    "payout_transactions", "cafe_payout_items", "cafe_payout_details",
    "cafe_fee_invoices", "cafe_fee_invoice_items",
    "hash_wallet_transactions", "hash_coin_transactions", "user_hash_coins", "hash_wallets",
    "pass_purchases", "user_passes", "cafe_passes", "pass_types",
    "monthly_credit_accounts", "time_wallet_accounts",
    "users", "vendors", "slots", "available_games", "consoles", "access_booking_codes",
})
# Hash's own records. If one of these must point at a row being deleted (a NOT NULL
# foreign key), the clear stops instead of deleting it. Any other kept table in that
# position (for example pass_purchases -> transactions) loses those rows with it.
PROTECTED_TABLES = frozenset({
    "admin_audit_log", "admin_data_resets", "admin_data_reset_rows", "cafe_activity_audit",
    "payout_transactions", "cafe_payout_items", "cafe_payout_details",
    "cafe_fee_invoices", "cafe_fee_invoice_items",
    "hash_wallet_transactions", "hash_coin_transactions", "user_hash_coins", "hash_wallets",
    "users", "vendors",
})
LINK_COLUMNS = {"booking_id": "_reset_bookings", "transaction_id": "_reset_transactions"}
# Trigger functions that only exist to stop history being edited.
HISTORY_GUARDS = frozenset({"cafe_reject_history_mutation"})
LIVE_STATUSES = ("current", "extra", "checked_in")
INT_TYPES = frozenset({"integer", "bigint", "smallint"})
GROUP_LABELS = {
    "bookings": "Bookings and what hangs off them",
    "transactions": "Transactions and payment records",
    "sessions": "Desk, QR and kiosk sessions, food orders, closed cash shifts",
    "wallets": "Gamer wallet, credit and time-wallet history",
}

_tables_ready = False


class ResetError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _session(session=None):
    if session is not None:
        return session
    from db.extensions import db

    return db.session


def ensure_tables(session=None) -> None:
    global _tables_ready
    if _tables_ready:
        return
    s = _session(session)
    for statement in SQL_FILE.read_text().split(";"):
        lines = [ln for ln in statement.splitlines() if ln.strip() and not ln.strip().startswith("--")]
        if lines:
            s.execute(text("\n".join(lines)))
    s.commit()
    _tables_ready = True


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def normalise_name(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


# --- schema -----------------------------------------------------------------------------

def _columns(s) -> dict:
    rows = s.execute(text("""
        SELECT table_name, column_name, data_type, is_nullable = 'YES' AS nullable
        FROM information_schema.columns
        WHERE table_schema = current_schema()
    """)).all()
    tables: dict = {}
    for table, column, data_type, nullable in rows:
        tables.setdefault(table, {})[column] = (data_type, bool(nullable))
    return tables


def _foreign_keys(s) -> list:
    """Single-column foreign keys in this schema: (child, column, parent, parent column, nullable)."""
    rows = s.execute(text("""
        SELECT ch.relname, a.attname, pa_rel.relname, pa.attname, NOT a.attnotnull
        FROM pg_constraint c
        JOIN pg_class ch ON ch.oid = c.conrelid
        JOIN pg_class pa_rel ON pa_rel.oid = c.confrelid
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        JOIN pg_attribute pa ON pa.attrelid = c.confrelid AND pa.attnum = c.confkey[1]
        WHERE c.contype = 'f' AND array_length(c.conkey, 1) = 1
          AND ch.relnamespace = to_regnamespace(current_schema())
          AND pa_rel.relnamespace = to_regnamespace(current_schema())
        ORDER BY ch.relname, a.attname
    """)).all()
    return [tuple(r) for r in rows]


def _vendor_table(vendor_id: int, suffix: str) -> str:
    return f"vendor_{int(vendor_id)}_{suffix}"


_VENDOR_TABLE_RE = re.compile(r"^vendor_(\d+)_")


# --- plan -------------------------------------------------------------------------------

class _Plan:
    def __init__(self, vendor_id: int, include_wallets: bool):
        self.vendor_id = vendor_id
        self.include_wallets = include_wallets
        self.targets: dict = {}   # table -> {"group", "preds": {key: sql}}
        self.nullify: dict = {}   # (table, column) -> sql predicate
        self.columns: dict = {}

    def add(self, table, group, key, pred):
        entry = self.targets.setdefault(table, {"group": group, "preds": {}})
        entry["preds"][key] = pred

    def where(self, table) -> str:
        return " OR ".join(f"({p})" for p in self.targets[table]["preds"].values())

    def keeps(self, table) -> bool:
        if table in KEEP_TABLES:
            return True
        if not self.include_wallets and table in WALLET_TABLE_NAMES:
            return True
        match = _VENDOR_TABLE_RE.match(table)
        if match and int(match.group(1)) != self.vendor_id:
            return True
        return table in (_vendor_table(self.vendor_id, "slot"), _vendor_table(self.vendor_id, "console_availability"))


def _collect_ids(s, vendor_id: int) -> None:
    s.execute(text("DROP TABLE IF EXISTS _reset_bookings"))
    s.execute(text("DROP TABLE IF EXISTS _reset_transactions"))
    s.execute(text("CREATE TEMP TABLE _reset_bookings (id integer PRIMARY KEY) ON COMMIT DROP"))
    s.execute(text("CREATE TEMP TABLE _reset_transactions (id integer PRIMARY KEY) ON COMMIT DROP"))
    s.execute(text("""
        INSERT INTO _reset_bookings (id)
        SELECT b.id FROM bookings b
        WHERE b.game_id IN (SELECT id FROM available_games WHERE vendor_id = :v)
           OR b.slot_id IN (SELECT s.id FROM slots s JOIN available_games ag ON ag.id = s.gaming_type_id
                            WHERE ag.vendor_id = :v)
    """), {"v": vendor_id})
    s.execute(text("""
        INSERT INTO _reset_transactions (id)
        SELECT t.id FROM transactions t
        WHERE t.vendor_id = :v OR t.booking_id IN (SELECT id FROM _reset_bookings)
    """), {"v": vendor_id})


def _link_pred(column: str, data_type: str, temp: str) -> str:
    if data_type in INT_TYPES:
        return f"{_q(column)} IN (SELECT id FROM {temp})"
    return f"{_q(column)}::text IN (SELECT id::text FROM {temp})"


def _build_plan(s, vendor_id: int, include_wallets: bool) -> _Plan:
    plan = _Plan(vendor_id, include_wallets)
    cols = plan.columns = _columns(s)
    _collect_ids(s, vendor_id)

    plan.add("bookings", "bookings", "ids", "id IN (SELECT id FROM _reset_bookings)")
    plan.add("transactions", "transactions", "ids", "id IN (SELECT id FROM _reset_transactions)")
    dashboard = _vendor_table(vendor_id, "dashboard")
    if "book_id" in cols.get(dashboard, {}):
        plan.add(dashboard, "bookings", "book_id", _link_pred("book_id", cols[dashboard]["book_id"][0], "_reset_bookings"))

    for table, group, extra in SESSION_TABLES:
        if "vendor_id" in cols.get(table, {}) and not plan.keeps(table):
            plan.add(table, group, "vendor", "vendor_id = :vendor_id" + (f" AND {extra}" if extra else ""))
    if include_wallets:
        for table, pred in WALLET_TABLES:
            needs = "account_id" if pred.startswith("account_id") else "vendor_id"
            parent = pred.split("FROM ")[1].split(" ")[0] if needs == "account_id" else None
            if needs in cols.get(table, {}) and (parent is None or parent in cols):
                plan.add(table, "wallets", "vendor", pred)

    # Any other row that names one of these bookings or transactions.
    for table, table_cols in cols.items():
        if table in ("bookings", "transactions"):
            continue
        for column, temp in LINK_COLUMNS.items():
            if column not in table_cols:
                continue
            data_type, nullable = table_cols[column]
            pred = _link_pred(column, data_type, temp)
            if plan.keeps(table):
                if nullable and not _VENDOR_TABLE_RE.match(table) and table not in ("admin_data_reset_rows",):
                    plan.nullify[(table, column)] = pred
                continue
            plan.add(table, "bookings" if column == "booking_id" else "transactions", f"link:{column}", pred)

    # Follow foreign keys down from every row being deleted.
    fks = _foreign_keys(s)
    for _ in range(8):
        changed = False
        for child, column, parent, parent_column, nullable in fks:
            if parent not in plan.targets or child == parent:
                continue
            pred = f"{_q(column)} IN (SELECT {_q(parent_column)} FROM {_q(parent)} WHERE {plan.where(parent)})"
            key = f"fk:{parent}.{column}"
            if plan.keeps(child):
                if child in ("admin_data_reset_rows",):
                    continue
                if nullable:
                    if plan.nullify.get((child, column)) != pred:
                        plan.nullify[(child, column)] = pred
                        changed = True
                    continue
                if child in PROTECTED_TABLES:
                    raise ResetError(
                        f"{child}.{column} must point at {parent} and those rows are kept, so this cafe can't be cleared "
                        "automatically. Ask engineering to look at it.", 409)
            group = plan.targets.get(child, {}).get("group") or plan.targets[parent]["group"]
            if plan.targets.get(child, {}).get("preds", {}).get(key) != pred:
                plan.add(child, group, key, pred)
                changed = True
        if not changed:
            break
    plan.fks = fks
    return plan


def _delete_order(plan: _Plan) -> list:
    """Children before parents, so foreign keys never block a delete."""
    tables = list(plan.targets)
    before = {t: set() for t in tables}  # t must be deleted after everything in before[t]
    for child, _column, parent, _pc, _n in plan.fks:
        if child in before and parent in before and child != parent:
            before[parent].add(child)
    ordered, done = [], set()
    while len(ordered) < len(tables):
        ready = [t for t in tables if t not in done and before[t] <= done]
        if not ready:  # a cycle: take the rest as they come
            ready = [t for t in tables if t not in done]
        for t in ready:
            ordered.append(t)
            done.add(t)
    return ordered


# --- preview ----------------------------------------------------------------------------

def _vendor(s, vendor_id: int) -> dict:
    cols = s.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'vendors'
    """)).scalars().all()
    display = "display_name" if "display_name" in cols else "NULL"
    row = s.execute(text(f"SELECT id, cafe_name, {display} AS display_name FROM vendors WHERE id = :v"),
                    {"v": vendor_id}).mappings().first()
    if not row:
        raise ResetError("Cafe not found.", 404)
    names = [n for n in (row["display_name"], row["cafe_name"]) if n and str(n).strip()]
    return {"vendor_id": row["id"], "cafe_name": row["cafe_name"], "display_name": row["display_name"],
            "confirm_name": str(names[0]).strip() if names else f"Cafe {vendor_id}",
            "accepted_names": [normalise_name(n) for n in names] or [normalise_name(f"Cafe {vendor_id}")]}


def _count(s, table, where, params) -> int:
    return int(s.execute(text(f"SELECT COUNT(*) FROM {_q(table)} WHERE {where}"), params).scalar() or 0)


def _summary(s, plan: _Plan) -> dict:
    params = {"vendor_id": plan.vendor_id}
    tables, groups = [], {}
    for table in _delete_order(plan):
        n = _count(s, table, plan.where(table), params)
        if n:
            group = plan.targets[table]["group"]
            tables.append({"table": table, "group": group, "rows": n})
            groups[group] = groups.get(group, 0) + n
    unlinked = []
    for (table, column), pred in sorted(plan.nullify.items()):
        n = _count(s, table, pred, params)
        if n:
            unlinked.append({"table": table, "column": column, "rows": n})
    resets = []
    if plan.include_wallets:
        for table, columns in BALANCE_RESETS:
            present = [c for c in columns if c in plan.columns.get(table, {})]
            if present and "vendor_id" in plan.columns.get(table, {}):
                cond = " OR ".join(f"COALESCE({_q(c)}, 0) <> 0" for c in present)
                n = _count(s, table, f"vendor_id = :vendor_id AND ({cond})", params)
                if n:
                    resets.append({"table": table, "columns": present, "rows": n})
    return {"tables": tables, "groups": groups, "unlinked": unlinked, "balance_resets": resets}


def _facts(s, plan: _Plan) -> dict:
    """Headline numbers and warnings the admin should see before confirming."""
    facts = s.execute(text("""
        SELECT (SELECT COUNT(*) FROM _reset_bookings) AS bookings,
               (SELECT COUNT(*) FROM _reset_transactions) AS transactions,
               (SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE id IN (SELECT id FROM _reset_transactions)) AS amount,
               (SELECT MIN(booked_date) FROM transactions WHERE id IN (SELECT id FROM _reset_transactions)) AS first_date,
               (SELECT MAX(booked_date) FROM transactions WHERE id IN (SELECT id FROM _reset_transactions)) AS last_date
    """)).mappings().first()
    out = {"bookings": int(facts["bookings"]), "transactions": int(facts["transactions"]),
           "amount": float(facts["amount"] or 0),
           "first_date": facts["first_date"].isoformat() if facts["first_date"] else None,
           "last_date": facts["last_date"].isoformat() if facts["last_date"] else None}
    live = 0
    dashboard = _vendor_table(plan.vendor_id, "dashboard")
    if "book_status" in plan.columns.get(dashboard, {}):
        live = int(s.execute(text(f"""SELECT COUNT(*) FROM {_q(dashboard)}
            WHERE book_id IN (SELECT id FROM _reset_bookings) AND lower(COALESCE(book_status, '')) = ANY(:live)"""),
            {"live": list(LIVE_STATUSES)}).scalar() or 0)
    out["live_sessions"] = live
    out["in_payouts"] = _count(s, "cafe_payout_items", "transaction_id IN (SELECT id FROM _reset_transactions)", {}) \
        if "cafe_payout_items" in plan.columns else 0
    out["in_invoices"] = _count(s, "cafe_fee_invoice_items", "transaction_id IN (SELECT id FROM _reset_transactions)", {}) \
        if "cafe_fee_invoice_items" in plan.columns else 0
    return out


def _warnings(facts: dict, include_wallets: bool) -> list:
    out = []
    if facts["live_sessions"]:
        out.append(f"{facts['live_sessions']} session(s) are running right now. Ask the cafe to end them first, "
                   "or their PCs and kiosk screens may keep showing a session until the next refresh.")
    if facts["in_payouts"]:
        out.append(f"{facts['in_payouts']} transaction(s) are already in a Hash payout. The payout records stay as they are.")
    if facts["in_invoices"]:
        out.append(f"{facts['in_invoices']} transaction(s) are on a fee invoice. The invoice stays as it is; void it in Invoices if it was for practice.")
    if not include_wallets:
        out.append("Gamer wallet, credit and time-wallet history stays; links from it to deleted transactions are cleared.")
    return out


def preview(vendor_id: int, include_wallets: bool = True, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    try:
        vendor = _vendor(s, vendor_id)
        plan = _build_plan(s, vendor_id, include_wallets)
        facts = _facts(s, plan)
        result = {"cafe": {k: vendor[k] for k in ("vendor_id", "cafe_name", "display_name", "confirm_name")},
                  "include_wallets": include_wallets, **facts, **_summary(s, plan),
                  "group_labels": GROUP_LABELS, "warnings": _warnings(facts, include_wallets),
                  "last_reset": _last_reset(s, vendor_id)}
        return result
    finally:
        s.rollback()  # nothing to keep: drops the temp id tables


# --- run --------------------------------------------------------------------------------

def _backup(s, reset_id, table, where, params, action="deleted") -> int:
    result = s.execute(text(f"""
        INSERT INTO admin_data_reset_rows (reset_id, table_name, action, row_data)
        SELECT :rid, :tname, :act, to_jsonb(x) FROM {_q(table)} x WHERE {where}
    """), {**params, "rid": reset_id, "tname": table, "act": action})
    return int(result.rowcount or 0)


def _guard_triggers(s, tables) -> list:
    if not tables:
        return []
    rows = s.execute(text("""
        SELECT c.relname, t.tgname FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE NOT t.tgisinternal AND t.tgenabled <> 'D'
          AND c.relnamespace = to_regnamespace(current_schema())
          AND c.relname = ANY(:tables) AND p.proname = ANY(:guards)
    """), {"tables": list(tables), "guards": list(HISTORY_GUARDS)}).all()
    return [tuple(r) for r in rows]


def _consoles_to_free(s, plan: _Plan) -> list:
    ids = set()
    params = {"vendor_id": plan.vendor_id}
    dashboard = _vendor_table(plan.vendor_id, "dashboard")
    cols = plan.columns.get(dashboard, {})
    if dashboard in plan.targets and "console_id" in cols and "book_status" in cols:
        ids.update(s.execute(text(f"""SELECT DISTINCT console_id FROM {_q(dashboard)}
            WHERE ({plan.where(dashboard)}) AND lower(COALESCE(book_status, '')) = ANY(:live)"""),
            {**params, "live": list(LIVE_STATUSES)}).scalars().all())
    for table in ("cafe_play_sessions", "kiosk_runtime_sessions"):
        if table in plan.targets and "console_claim" in plan.columns.get(table, {}):
            ids.update(s.execute(text(f"""SELECT console_claim FROM {_q(table)}
                WHERE ({plan.where(table)}) AND console_claim IS NOT NULL"""), params).scalars().all())
    return sorted(int(i) for i in ids if i is not None and int(i) > 0)


def _rebuild_slot_capacity(s, vendor_id: int, columns: dict) -> int:
    """Give future slots back the units the deleted bookings held (same rule as
    VendorService.reconcile_vendor_slot_capacity_window)."""
    table = _vendor_table(vendor_id, "slot")
    if not {"available_slot", "is_available", "date", "slot_id"} <= set(columns.get(table, {})):
        return 0
    params = {"vendor_id": vendor_id}
    s.execute(text(f"""SELECT slot_id FROM {_q(table)} WHERE vendor_id = :vendor_id AND date >= CURRENT_DATE - 1
        ORDER BY date, slot_id FOR UPDATE"""), params).all()
    qr_units = "0"
    if {"units", "date", "slot_id", "released_at", "vendor_id"} <= set(columns.get("cafe_slot_reservations", {})):
        qr_units = """COALESCE((SELECT SUM(r.units) FROM cafe_slot_reservations r
            WHERE r.vendor_id = vs.vendor_id AND r.date = vs.date AND r.slot_id = vs.slot_id AND r.released_at IS NULL), 0)"""
    squad = "squad_details" in columns.get("bookings", {})
    units = ("""CASE WHEN COALESCE(b.squad_details->>'slot_units','') ~ '^[1-9][0-9]*$' THEN (b.squad_details->>'slot_units')::integer
                 WHEN COALESCE(b.squad_details->>'console_group','') = 'pc'
                      AND COALESCE(b.squad_details->>'player_count','') ~ '^[1-9][0-9]*$'
                 THEN (b.squad_details->>'player_count')::integer ELSE 1 END""" if squad else "1")
    booked_on = ("COALESCE(NULLIF(b.squad_details->>'booked_date','')::date, "
                 "(SELECT MIN(t.booked_date)::date FROM transactions t WHERE t.booking_id = b.id))" if squad else
                 "(SELECT MIN(t.booked_date)::date FROM transactions t WHERE t.booking_id = b.id)")
    booking_units = f"""COALESCE((SELECT SUM({units}) FROM bookings b
        WHERE b.slot_id = vs.slot_id
          AND lower(COALESCE(b.status, '')) IN ('pending_verified','pending_acceptance','confirmed','checked_in','current','completed','extra')
          AND {booked_on} = vs.date), 0)"""
    remaining = f"GREATEST(cap.max_capacity - {booking_units} - {qr_units}, 0)"
    result = s.execute(text(f"""UPDATE {_q(table)} vs
        SET available_slot = {remaining}, is_available = ({remaining} > 0)
        FROM (SELECT s.id AS slot_id, ag.total_slot AS max_capacity FROM slots s
              JOIN available_games ag ON ag.id = s.gaming_type_id WHERE ag.vendor_id = :vendor_id) cap
        WHERE vs.vendor_id = :vendor_id AND vs.date >= CURRENT_DATE - 1 AND vs.slot_id = cap.slot_id"""), params)
    return int(result.rowcount or 0)


def run(vendor_id: int, actor: Optional[dict], body: dict, session=None) -> dict:
    """Delete the cafe's bookings and transactions. ``body`` carries ``confirm`` (the cafe's
    name), ``include_wallets`` and the ``expected_bookings`` / ``expected_transactions``
    the admin saw in the preview."""
    s = _session(session)
    ensure_tables(s)
    from services.admin_auth import ensure_tables as ensure_admin_tables

    ensure_admin_tables(s)  # the admin audit log; both commit, so run before any change
    include_wallets = bool(body.get("include_wallets", True))
    try:
        vendor = _vendor(s, vendor_id)
        if normalise_name(body.get("confirm")) not in vendor["accepted_names"]:
            raise ResetError(f'Type the cafe name "{vendor["confirm_name"]}" exactly to confirm.', 400)
        try:
            expected = (int(body["expected_bookings"]), int(body["expected_transactions"]))
        except (KeyError, TypeError, ValueError):
            raise ResetError("Review the counts first, then confirm.", 400)

        s.execute(text("SELECT pg_advisory_xact_lock(:ns, :v)"), {"ns": LOCK_NAMESPACE, "v": vendor_id})
        plan = _build_plan(s, vendor_id, include_wallets)
        facts = _facts(s, plan)
        if (facts["bookings"], facts["transactions"]) != expected:
            raise ResetError(
                f"The cafe's data changed since you reviewed it (now {facts['bookings']} bookings and "
                f"{facts['transactions']} transactions). Review again before deleting.", 409)
        summary = _summary(s, plan)
        params = {"vendor_id": vendor_id}

        reset_id = s.execute(text("""
            INSERT INTO admin_data_resets (vendor_id, cafe_name, include_wallets, counts, actor_id, actor_email)
            VALUES (:v, :name, :w, CAST(:counts AS JSONB), :aid, :email) RETURNING id
        """), {"v": vendor_id, "name": vendor["confirm_name"], "w": include_wallets,
               "counts": json.dumps({**facts, **summary}, default=str),
               "aid": (actor or {}).get("id"), "email": (actor or {}).get("email") or "api_key"}).scalar()

        consoles = _consoles_to_free(s, plan)
        order = _delete_order(plan)
        backed_up = 0
        # Copy everything first, while every predicate still sees the rows it names.
        for (table, column), pred in sorted(plan.nullify.items()):
            backed_up += _backup(s, reset_id, table, pred, params, "nulled")
        for table in order:
            backed_up += _backup(s, reset_id, table, plan.where(table), params)
        resets = []
        if include_wallets:
            for table, columns in BALANCE_RESETS:
                present = [c for c in columns if c in plan.columns.get(table, {})]
                if present and "vendor_id" in plan.columns.get(table, {}):
                    cond = "vendor_id = :vendor_id AND (" + " OR ".join(f"COALESCE({_q(c)}, 0) <> 0" for c in present) + ")"
                    backed_up += _backup(s, reset_id, table, cond, params, "reset")
                    resets.append((table, present, cond))

        guards = _guard_triggers(s, order)
        for table, trigger in guards:
            try:
                s.execute(text(f"ALTER TABLE {_q(table)} DISABLE TRIGGER {_q(trigger)}"))
            except Exception as exc:
                raise ResetError(
                    f"The database user can't unlock the {table} history ({exc.__class__.__name__}). Nothing was deleted. "
                    "Untick the wallet option to keep wallet history, or run this as the table's owner.", 409) from exc

        nulled = {}
        for (table, column), pred in sorted(plan.nullify.items()):
            n = s.execute(text(f"UPDATE {_q(table)} SET {_q(column)} = NULL WHERE {pred}"), params).rowcount or 0
            if n:
                nulled[f"{table}.{column}"] = int(n)
        deleted = {}
        for table in order:
            n = s.execute(text(f"DELETE FROM {_q(table)} WHERE {plan.where(table)}"), params).rowcount or 0
            if n:
                deleted[table] = int(n)
        balances = {}
        for table, present, cond in resets:
            sets = ", ".join(f"{_q(c)} = 0" for c in present)
            if "updated_at" in plan.columns.get(table, {}):
                sets += ", updated_at = now()"
            n = s.execute(text(f"UPDATE {_q(table)} SET {sets} WHERE {cond}"), params).rowcount or 0
            if n:
                balances[table] = int(n)

        for table, trigger in guards:
            s.execute(text(f"ALTER TABLE {_q(table)} ENABLE TRIGGER {_q(trigger)}"))

        freed = 0
        availability = _vendor_table(vendor_id, "console_availability")
        if consoles and "is_available" in plan.columns.get(availability, {}):
            freed = s.execute(text(f"""UPDATE {_q(availability)} SET is_available = TRUE
                WHERE vendor_id = :vendor_id AND console_id = ANY(:ids) AND NOT is_available"""),
                {**params, "ids": consoles}).rowcount or 0
        slots = _rebuild_slot_capacity(s, vendor_id, plan.columns)

        result = {"reset_id": reset_id, "deleted": deleted, "unlinked": nulled, "balances_reset": balances,
                  "consoles_freed": int(freed), "slot_rows_rebuilt": slots, "rows_backed_up": backed_up,
                  "bookings": facts["bookings"], "transactions": facts["transactions"], "amount": facts["amount"]}
        s.execute(text("UPDATE admin_data_resets SET rows_backed_up = :n, counts = counts || CAST(:r AS JSONB) WHERE id = :id"),
                  {"n": backed_up, "r": json.dumps({"result": result}, default=str), "id": reset_id})
        if "cafe_activity_audit" in plan.columns:
            s.execute(text("""INSERT INTO cafe_activity_audit (vendor_id, actor_id, actor_name, action, details, created_at)
                VALUES (:v, :aid, :aname, 'hash_admin.data_reset', CAST(:d AS JSON), now() AT TIME ZONE 'UTC')"""),
                {"v": vendor_id, "aid": f"hash-admin:{(actor or {}).get('id') or 'api'}"[:80],
                 "aname": ("Hash support" + (f" ({actor['email']})" if actor and actor.get("email") else ""))[:120],
                 "d": json.dumps({"reset_id": reset_id, "bookings": facts["bookings"],
                                  "transactions": facts["transactions"], "include_wallets": include_wallets})})
        from services.admin_auth import audit

        audit(s, (actor or {}).get("id"), (actor or {}).get("email") or "api_key", "cafe.data_reset", "vendor", vendor_id,
              detail={"reset_id": reset_id, "bookings": facts["bookings"], "transactions": facts["transactions"],
                      "include_wallets": include_wallets, "rows_backed_up": backed_up}, commit=False)
        s.commit()
        return result
    except Exception:
        s.rollback()
        raise


# --- history and backups ----------------------------------------------------------------

def _last_reset(s, vendor_id: int) -> Optional[dict]:
    rows = list_resets(vendor_id, session=s, limit=1)
    return rows[0] if rows else None


def list_resets(vendor_id: int, session=None, limit: int = 20) -> list:
    s = _session(session)
    ensure_tables(s)
    rows = s.execute(text("""
        SELECT id, vendor_id, cafe_name, include_wallets, rows_backed_up, actor_email, created_at,
               counts->'bookings' AS bookings, counts->'transactions' AS transactions
        FROM admin_data_resets WHERE vendor_id = :v ORDER BY created_at DESC, id DESC LIMIT :lim
    """), {"v": vendor_id, "lim": limit}).mappings().all()
    return [{**dict(r), "created_at": r["created_at"].isoformat()} for r in rows]


def backup(vendor_id: int, reset_id: int, session=None) -> dict:
    s = _session(session)
    ensure_tables(s)
    head = s.execute(text("""SELECT id, vendor_id, cafe_name, include_wallets, counts, rows_backed_up, actor_email, created_at
        FROM admin_data_resets WHERE id = :id AND vendor_id = :v"""), {"id": reset_id, "v": vendor_id}).mappings().first()
    if not head:
        raise ResetError("Backup not found.", 404)
    tables: dict = {}
    for table, action, row in s.execute(text("""SELECT table_name, action, row_data FROM admin_data_reset_rows
            WHERE reset_id = :id ORDER BY id"""), {"id": reset_id}).all():
        tables.setdefault(table, {}).setdefault(action, []).append(row)
    return {"reset": {**dict(head), "created_at": head["created_at"].isoformat()}, "tables": tables}
