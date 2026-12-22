"""Tools the agent can call, and the code that runs them.

Design rules:
- Reading is free: the model can run any read-only SELECT and every check.
- Writing is never direct: the model can only *propose* a change. A proposal is
  a row in `change_requests`; it touches the catalog only after a human approves
  it (see `approve_change`).
- Every tool validates its own input, even though the schemas are strict.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import checks
from .db import connect

MAX_SQL_ROWS = 200

# Tool definitions sent to the Messages API. `strict: True` makes Claude's
# arguments match the schema exactly.
TOOL_DEFINITIONS = [
    {
        "name": "run_checks",
        "description": (
            "Run the catalog health checks and return every finding, grouped by check: "
            "promo_without_stock, margin_below_floor, price_above_market, low_stock_cover, "
            "overdue_followups. Call this first."
        ),
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [],
                         "additionalProperties": False},
    },
    {
        "name": "query_sql",
        "description": (
            "Run one read-only SELECT (or WITH ... SELECT) against the SQLite catalog. "
            "Tables: products(sku, name, category, cost, price, stock, min_margin, owner), "
            "competitor_prices(sku, competitor, price, seen_on), "
            "promotions(id, sku, discount_pct, starts_on, ends_on, active), "
            "sales_daily(sku, day, units), change_requests(...), followups(...). "
            f"Returns at most {MAX_SQL_ROWS} rows."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "A single SELECT statement."}},
            "required": ["sql"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_price_change",
        "description": (
            "Propose a new regular price for a product. Nothing changes until a human approves. "
            "The new price must keep the product at or above its min_margin."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "sku": {"type": "string"},
                "new_price": {"type": "number"},
                "reason": {"type": "string", "description": "One or two sentences with the numbers behind it."},
            },
            "required": ["sku", "new_price", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_end_promotion",
        "description": "Propose ending an active promotion. Nothing changes until a human approves.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "promotion_id": {"type": "integer"},
                "reason": {"type": "string"},
            },
            "required": ["promotion_id", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_followup",
        "description": (
            "Assign a follow-up task to the product's owner (category manager) with a due date. "
            "Use it for anything a person has to do, such as restocking or checking a supplier."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string"},
                "sku": {"type": "string"},
                "task": {"type": "string"},
                "due_on": {"type": "string", "description": "ISO date, YYYY-MM-DD."},
            },
            "required": ["owner", "sku", "task", "due_on"],
            "additionalProperties": False,
        },
    },
]


class ToolError(Exception):
    """An error the model should see and can recover from."""


_SELECT_ONLY = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)


def check_read_only_sql(sql: str) -> str:
    """Accept a single SELECT/WITH statement and nothing else.

    This is a first line of defense; the connection itself is also opened in
    read-only mode, so a statement that slips through still cannot write.
    """
    stripped = sql.strip().rstrip(";").strip()
    if not stripped:
        raise ToolError("Empty query.")
    if ";" in stripped:
        raise ToolError("Only one statement is allowed.")
    if not _SELECT_ONLY.match(stripped):
        raise ToolError("Only SELECT queries are allowed.")
    return stripped


@dataclass
class ToolContext:
    db_path: Path
    today: date


def _require(value, kind, name):
    if not isinstance(value, kind) or (isinstance(value, str) and not value.strip()):
        raise ToolError(f"'{name}' is missing or has the wrong type.")
    return value


def execute(name: str, args: dict, ctx: ToolContext) -> dict:
    """Run one tool call and return a JSON-serializable result."""
    if name == "run_checks":
        with connect(ctx.db_path, read_only=True) as conn:
            return checks.run_all(conn, ctx.today)

    if name == "query_sql":
        sql = check_read_only_sql(_require(args.get("sql"), str, "sql"))
        with connect(ctx.db_path, read_only=True) as conn:
            try:
                cur = conn.execute(sql)
            except sqlite3.Error as exc:
                raise ToolError(f"SQL error: {exc}") from exc
            rows = [dict(r) for r in cur.fetchmany(MAX_SQL_ROWS + 1)]
        truncated = len(rows) > MAX_SQL_ROWS
        return {"rows": rows[:MAX_SQL_ROWS], "truncated": truncated}

    if name == "propose_price_change":
        sku = _require(args.get("sku"), str, "sku")
        new_price = args.get("new_price")
        if not isinstance(new_price, (int, float)) or new_price <= 0:
            raise ToolError("'new_price' must be a positive number.")
        reason = _require(args.get("reason"), str, "reason")
        with connect(ctx.db_path) as conn:
            product = conn.execute("SELECT cost, price, min_margin FROM products WHERE sku = ?",
                                   (sku,)).fetchone()
            if product is None:
                raise ToolError(f"Unknown sku {sku}.")
            margin = (new_price - product["cost"]) / new_price
            if margin < product["min_margin"]:
                raise ToolError(
                    f"Rejected: at {new_price:.2f} the margin would be {margin:.1%}, "
                    f"below the {product['min_margin']:.0%} floor. Minimum price is "
                    f"{product['cost'] / (1 - product['min_margin']):.2f}."
                )
            cur = conn.execute(
                "INSERT INTO change_requests (kind, sku, payload, reason) VALUES (?,?,?,?)",
                ("set_price", sku, json.dumps({"old_price": product["price"],
                                               "new_price": round(new_price, 2)}), reason),
            )
            return {"change_request_id": cur.lastrowid, "status": "pending_approval"}

    if name == "propose_end_promotion":
        promotion_id = _require(args.get("promotion_id"), int, "promotion_id")
        reason = _require(args.get("reason"), str, "reason")
        with connect(ctx.db_path) as conn:
            promo = conn.execute("SELECT sku, active FROM promotions WHERE id = ?",
                                 (promotion_id,)).fetchone()
            if promo is None or not promo["active"]:
                raise ToolError(f"No active promotion with id {promotion_id}.")
            cur = conn.execute(
                "INSERT INTO change_requests (kind, sku, payload, reason) VALUES (?,?,?,?)",
                ("end_promotion", promo["sku"], json.dumps({"promotion_id": promotion_id}), reason),
            )
            return {"change_request_id": cur.lastrowid, "status": "pending_approval"}

    if name == "create_followup":
        owner = _require(args.get("owner"), str, "owner")
        sku = _require(args.get("sku"), str, "sku")
        task = _require(args.get("task"), str, "task")
        due_on = _require(args.get("due_on"), str, "due_on")
        try:
            due = date.fromisoformat(due_on)
        except ValueError as exc:
            raise ToolError("'due_on' must be YYYY-MM-DD.") from exc
        if due < ctx.today:
            raise ToolError("'due_on' cannot be in the past.")
        with connect(ctx.db_path) as conn:
            cur = conn.execute("INSERT INTO followups (owner, sku, task, due_on) VALUES (?,?,?,?)",
                               (owner, sku, task, due.isoformat()))
            return {"followup_id": cur.lastrowid, "status": "open"}

    raise ToolError(f"Unknown tool {name}.")


# ---------------------------------------------------------------------------
# Human side: these are never exposed to the model.
# ---------------------------------------------------------------------------

def pending_changes(db_path: Path) -> list[dict]:
    with connect(db_path, read_only=True) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, kind, sku, payload, reason FROM change_requests "
            "WHERE status = 'pending' ORDER BY id")]


def decide_change(db_path: Path, change_id: int, approve: bool, by: str) -> dict:
    """Apply (or reject) one pending change. Only a human-facing command calls this."""
    with connect(db_path) as conn:
        change = conn.execute("SELECT * FROM change_requests WHERE id = ? AND status = 'pending'",
                              (change_id,)).fetchone()
        if change is None:
            raise ValueError(f"No pending change with id {change_id}.")
        payload = json.loads(change["payload"])
        if approve:
            if change["kind"] == "set_price":
                conn.execute("UPDATE products SET price = ? WHERE sku = ?",
                             (payload["new_price"], change["sku"]))
            elif change["kind"] == "end_promotion":
                conn.execute("UPDATE promotions SET active = 0 WHERE id = ?",
                             (payload["promotion_id"],))
            else:
                raise ValueError(f"Unknown change kind {change['kind']}.")
        status = "applied" if approve else "rejected"
        conn.execute("UPDATE change_requests SET status = ?, decided_at = datetime('now'), "
                     "decided_by = ? WHERE id = ?", (status, by, change_id))
        return {"id": change_id, "status": status}
