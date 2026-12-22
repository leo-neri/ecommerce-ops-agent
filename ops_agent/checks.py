"""Deterministic catalog checks, written as plain SQL.

The agent does not have to invent how to find problems: it calls these checks,
then decides what to do about each finding. Keeping detection in SQL makes the
results reproducible and easy to test.
"""

from __future__ import annotations

import sqlite3
from datetime import date

PRICE_ABOVE_MARKET_TOLERANCE = 0.15   # 15 % above the cheapest competitor
LOW_COVER_DAYS = 3                    # stock that lasts fewer days than this


def _rows(conn: sqlite3.Connection, sql: str, params: dict) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def promo_without_stock(conn: sqlite3.Connection, today: date) -> list[dict]:
    """Active promotions on products that have nothing to sell."""
    return _rows(conn, """
        SELECT p.sku, p.name, p.owner, pr.id AS promotion_id, pr.discount_pct, p.stock
        FROM promotions pr JOIN products p USING (sku)
        WHERE pr.active = 1 AND :today BETWEEN pr.starts_on AND pr.ends_on
          AND p.stock = 0
        ORDER BY p.sku
    """, {"today": today.isoformat()})


def margin_below_floor(conn: sqlite3.Connection, today: date) -> list[dict]:
    """Products whose price after the active discount falls under the minimum margin."""
    return _rows(conn, """
        SELECT p.sku, p.name, p.owner, p.cost, p.price, pr.id AS promotion_id,
               pr.discount_pct,
               ROUND(p.price * (1 - pr.discount_pct), 2) AS effective_price,
               ROUND((p.price * (1 - pr.discount_pct) - p.cost)
                     / (p.price * (1 - pr.discount_pct)), 4) AS effective_margin,
               p.min_margin
        FROM promotions pr JOIN products p USING (sku)
        WHERE pr.active = 1 AND :today BETWEEN pr.starts_on AND pr.ends_on
          AND (p.price * (1 - pr.discount_pct) - p.cost)
              / (p.price * (1 - pr.discount_pct)) < p.min_margin
        ORDER BY effective_margin
    """, {"today": today.isoformat()})


def price_above_market(conn: sqlite3.Connection, today: date) -> list[dict]:
    """Products priced well above the cheapest competitor seen in the last 7 days."""
    return _rows(conn, """
        WITH market AS (
            SELECT sku, MIN(price) AS lowest_competitor_price
            FROM competitor_prices
            WHERE seen_on >= date(:today, '-7 days')
            GROUP BY sku
        )
        SELECT p.sku, p.name, p.owner, p.cost, p.price, m.lowest_competitor_price,
               ROUND(p.price / m.lowest_competitor_price - 1, 4) AS gap_pct,
               p.min_margin
        FROM products p JOIN market m USING (sku)
        WHERE p.price > m.lowest_competitor_price * (1 + :tol)
        ORDER BY gap_pct DESC
    """, {"today": today.isoformat(), "tol": PRICE_ABOVE_MARKET_TOLERANCE})


def low_stock_cover(conn: sqlite3.Connection, today: date) -> list[dict]:
    """Products that will run out in fewer than LOW_COVER_DAYS at the recent sales pace."""
    return _rows(conn, """
        WITH pace AS (
            SELECT sku, AVG(units) AS avg_units
            FROM sales_daily
            WHERE day >= date(:today, '-14 days')
            GROUP BY sku
        )
        SELECT p.sku, p.name, p.owner, p.stock, ROUND(pace.avg_units, 1) AS avg_daily_units,
               ROUND(p.stock / pace.avg_units, 1) AS days_of_cover
        FROM products p JOIN pace USING (sku)
        WHERE p.stock > 0 AND pace.avg_units > 0
          AND p.stock / pace.avg_units < :days
        ORDER BY days_of_cover
    """, {"today": today.isoformat(), "days": LOW_COVER_DAYS})


def overdue_followups(conn: sqlite3.Connection, today: date) -> list[dict]:
    """Open follow-ups past their due date."""
    return _rows(conn, """
        SELECT id, owner, sku, task, due_on,
               CAST(julianday(:today) - julianday(due_on) AS INTEGER) AS days_late
        FROM followups
        WHERE status = 'open' AND due_on < :today
        ORDER BY due_on
    """, {"today": today.isoformat()})


CHECKS = {
    "promo_without_stock": promo_without_stock,
    "margin_below_floor": margin_below_floor,
    "price_above_market": price_above_market,
    "low_stock_cover": low_stock_cover,
    "overdue_followups": overdue_followups,
}


def run_all(conn: sqlite3.Connection, today: date) -> dict[str, list[dict]]:
    return {name: fn(conn, today) for name, fn in CHECKS.items()}
