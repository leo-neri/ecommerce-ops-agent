"""SQLite schema and a reproducible synthetic catalog.

The data is fake on purpose: it imitates a small online grocery catalog with
the kinds of problems an operations team runs into every day.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    sku            TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    category       TEXT NOT NULL,
    cost           REAL NOT NULL,
    price          REAL NOT NULL,
    stock          INTEGER NOT NULL,
    min_margin     REAL NOT NULL,          -- e.g. 0.15 = 15 %
    owner          TEXT NOT NULL            -- category manager
);

CREATE TABLE IF NOT EXISTS competitor_prices (
    sku         TEXT NOT NULL REFERENCES products(sku),
    competitor  TEXT NOT NULL,
    price       REAL NOT NULL,
    seen_on     TEXT NOT NULL,
    PRIMARY KEY (sku, competitor, seen_on)
);

CREATE TABLE IF NOT EXISTS promotions (
    id            INTEGER PRIMARY KEY,
    sku           TEXT NOT NULL REFERENCES products(sku),
    discount_pct  REAL NOT NULL,           -- 0.20 = 20 % off
    starts_on     TEXT NOT NULL,
    ends_on       TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS sales_daily (
    sku    TEXT NOT NULL REFERENCES products(sku),
    day    TEXT NOT NULL,
    units  INTEGER NOT NULL,
    PRIMARY KEY (sku, day)
);

-- Written only by the agent's tools. Nothing here changes the catalog until a
-- human approves it.
CREATE TABLE IF NOT EXISTS change_requests (
    id           INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL,            -- set_price | end_promotion
    sku          TEXT NOT NULL,
    payload      TEXT NOT NULL,            -- JSON
    reason       TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending | applied | rejected
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at   TEXT,
    decided_by   TEXT
);

CREATE TABLE IF NOT EXISTS followups (
    id          INTEGER PRIMARY KEY,
    owner       TEXT NOT NULL,
    sku         TEXT,
    task        TEXT NOT NULL,
    due_on      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',      -- open | done
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

CATEGORIES = {
    "Bebidas": ("ana", ["Agua mineral 1,5L", "Refrigerante cola 2L", "Suco de laranja 1L",
                        "Cha gelado limao 1,5L", "Energetico 473ml", "Cerveja lata 350ml"]),
    "Mercearia": ("bruno", ["Arroz tipo 1 5kg", "Feijao carioca 1kg", "Cafe torrado 500g",
                            "Azeite extravirgem 500ml", "Macarrao espaguete 500g",
                            "Acucar refinado 1kg"]),
    "Higiene": ("carla", ["Creme dental 90g", "Sabonete 85g", "Shampoo 350ml",
                          "Desodorante aerosol 150ml", "Papel higienico 12un"]),
    "Limpeza": ("diego", ["Detergente 500ml", "Sabao em po 1,6kg", "Amaciante 2L",
                          "Agua sanitaria 2L", "Esponja 3un"]),
}
COMPETITORS = ["mercado_a", "mercado_b", "mercado_c"]


def connect(path: str | Path, read_only: bool = False) -> sqlite3.Connection:
    path = Path(path)
    if read_only:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only = ON")
    else:
        conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def seed(path: str | Path, today: date | None = None, rng_seed: int = 42) -> None:
    """Create a fresh database with a fake catalog and a few planted problems."""
    today = today or date.today()
    rng = random.Random(rng_seed)
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = connect(path)
    conn.executescript(SCHEMA)

    skus = []
    n = 0
    for category, (owner, names) in CATEGORIES.items():
        for name in names:
            n += 1
            sku = f"SKU-{n:03d}"
            cost = round(rng.uniform(2, 40), 2)
            price = round(cost * rng.uniform(1.25, 1.6), 2)
            stock = rng.randint(20, 300)
            conn.execute(
                "INSERT INTO products VALUES (?,?,?,?,?,?,?,?)",
                (sku, name, category, cost, price, stock, 0.15, owner),
            )
            skus.append((sku, cost, price))

    # Sales history (last 28 days) and competitor prices (last 7 days).
    for sku, _cost, price in skus:
        base = rng.randint(2, 25)
        for d in range(28):
            day = (today - timedelta(days=d + 1)).isoformat()
            conn.execute("INSERT INTO sales_daily VALUES (?,?,?)",
                         (sku, day, max(0, base + rng.randint(-3, 3))))
        for comp in COMPETITORS:
            for d in (1, 4, 7):
                seen = (today - timedelta(days=d)).isoformat()
                conn.execute("INSERT INTO competitor_prices VALUES (?,?,?,?)",
                             (sku, comp, round(price * rng.uniform(0.95, 1.1), 2), seen))

    # A couple of normal promotions.
    def promo(sku: str, pct: float) -> None:
        conn.execute(
            "INSERT INTO promotions (sku, discount_pct, starts_on, ends_on) VALUES (?,?,?,?)",
            (sku, pct, (today - timedelta(days=3)).isoformat(),
             (today + timedelta(days=4)).isoformat()),
        )

    promo("SKU-002", 0.10)
    promo("SKU-009", 0.05)

    # Planted problems, one of each kind the checks look for.
    conn.execute("UPDATE products SET stock = 0 WHERE sku = 'SKU-004'")       # promo on empty shelf
    promo("SKU-004", 0.15)
    promo("SKU-010", 0.35)                                                    # margin below floor
    conn.execute("UPDATE products SET price = ROUND(price * 1.35, 2) WHERE sku = 'SKU-015'")  # above market
    conn.execute("UPDATE products SET stock = 6 WHERE sku = 'SKU-007'")       # stock runs out soon

    # One follow-up that is already late.
    conn.execute(
        "INSERT INTO followups (owner, sku, task, due_on) VALUES (?,?,?,?)",
        ("bruno", "SKU-010", "Confirm new supplier cost for olive oil",
         (today - timedelta(days=2)).isoformat()),
    )
    conn.commit()
    conn.close()
