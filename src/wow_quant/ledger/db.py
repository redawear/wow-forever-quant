"""Transactional SQLite ledger for cash, inventory lots, and farming vs. trading P&L."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from wow_quant.config import DEFAULT_DATA_DIR


LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS account_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    event_type TEXT NOT NULL,    -- 'INIT', 'FARM_DEPOSIT', 'WITHDRAW', 'BUY', 'SELL', 'DEPOSIT_FEE', 'EXPIRE', 'CASH_SYNC'
    item_id INTEGER,
    qty INTEGER DEFAULT 0,
    unit_price INTEGER DEFAULT 0, -- copper
    cash_delta INTEGER NOT NULL,  -- copper (+ in, - out)
    note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS open_lots (
    lot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    opened_ts INTEGER NOT NULL,
    qty_remaining INTEGER NOT NULL,
    unit_cost INTEGER NOT NULL,   -- copper
    target_sell INTEGER,          -- copper
    listed_price INTEGER,         -- copper (with fingerprint)
    relist_count INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OPEN' -- 'OPEN', 'CLOSED'
);
"""


class PortfolioLedger:
    def __init__(self, data_dir: Path = DEFAULT_DATA_DIR) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "ledger.sqlite"
        self.con = sqlite3.connect(str(self.db_path))
        self.con.row_factory = sqlite3.Row
        self.con.executescript(LEDGER_SCHEMA)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> PortfolioLedger:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def init_cash(self, cash_copper: int, note: str = "Initial trading bankroll") -> None:
        existing = self.con.execute("SELECT COUNT(*) FROM account_events").fetchone()[0]
        if existing > 0:
            raise RuntimeError("Ledger is already initialized. Use record_farm_deposit or sync_cash instead.")
        self.con.execute(
            "INSERT INTO account_events (ts, event_type, cash_delta, note) VALUES (?, 'INIT', ?, ?)",
            (int(time.time()), int(cash_copper), note),
        )
        self.con.commit()

    def record_buy(self, item_id: int, qty: int, unit_price: int, target_sell: int | None = None, note: str = "") -> int:
        now = int(time.time())
        cost = qty * unit_price
        cur = self.con.cursor()
        cur.execute(
            """
            INSERT INTO account_events (ts, event_type, item_id, qty, unit_price, cash_delta, note)
            VALUES (?, 'BUY', ?, ?, ?, ?, ?)
            """,
            (now, item_id, qty, unit_price, -cost, note),
        )
        cur.execute(
            """
            INSERT INTO open_lots (item_id, opened_ts, qty_remaining, unit_cost, target_sell, status)
            VALUES (?, ?, ?, ?, ?, 'OPEN')
            """,
            (item_id, now, qty, unit_price, target_sell),
        )
        lot_id = int(cur.lastrowid)
        self.con.commit()
        return lot_id

    def record_sell(self, item_id: int, qty: int, gross_unit_price: int, ah_cut: float = 0.05, note: str = "") -> int:
        """Record sale using FIFO lot depletion; returns realized net copper proceeds."""
        now = int(time.time())
        net_proceeds = round(qty * gross_unit_price * (1.0 - ah_cut))
        cur = self.con.cursor()
        cur.execute(
            """
            INSERT INTO account_events (ts, event_type, item_id, qty, unit_price, cash_delta, note)
            VALUES (?, 'SELL', ?, ?, ?, ?, ?)
            """,
            (now, item_id, qty, gross_unit_price, net_proceeds, note),
        )
        remaining = qty
        lots = cur.execute(
            "SELECT lot_id, qty_remaining FROM open_lots WHERE item_id = ? AND status = 'OPEN' ORDER BY opened_ts ASC",
            (item_id,),
        ).fetchall()
        for lot in lots:
            if remaining <= 0:
                break
            take = min(remaining, int(lot["qty_remaining"]))
            left = int(lot["qty_remaining"]) - take
            status = "CLOSED" if left == 0 else "OPEN"
            cur.execute(
                "UPDATE open_lots SET qty_remaining = ?, status = ? WHERE lot_id = ?",
                (left, status, int(lot["lot_id"])),
            )
            remaining -= take
        self.con.commit()
        return net_proceeds

    def record_farm_deposit(self, cash_copper: int, note: str = "Farming / non-AH gold deposit") -> None:
        self.con.execute(
            "INSERT INTO account_events (ts, event_type, cash_delta, note) VALUES (?, 'FARM_DEPOSIT', ?, ?)",
            (int(time.time()), int(cash_copper), note),
        )
        self.con.commit()

    def record_relist(self, lot_id: int, listed_price: int, deposit_copper: int = 0) -> None:
        now = int(time.time())
        cur = self.con.cursor()
        cur.execute(
            """
            UPDATE open_lots
            SET listed_price = ?, relist_count = relist_count + 1
            WHERE lot_id = ? AND status = 'OPEN'
            """,
            (int(listed_price), int(lot_id)),
        )
        if deposit_copper > 0:
            cur.execute(
                "INSERT INTO account_events (ts, event_type, cash_delta, note) VALUES (?, 'DEPOSIT_FEE', ?, ?)",
                (now, -int(deposit_copper), f"Relist deposit for lot #{lot_id}"),
            )
        self.con.commit()

    def sync_cash(self, actual_cash_copper: int, note: str = "Manual cash reconciliation") -> int:
        delta = int(actual_cash_copper) - self.cash_balance()
        if delta != 0:
            self.con.execute(
                "INSERT INTO account_events (ts, event_type, cash_delta, note) VALUES (?, 'CASH_SYNC', ?, ?)",
                (int(time.time()), delta, note),
            )
            self.con.commit()
        return delta

    def is_initialized(self) -> bool:
        row = self.con.execute("SELECT COUNT(*) FROM account_events").fetchone()
        return int(row[0]) > 0

    def cash_balance(self) -> int:
        row = self.con.execute("SELECT COALESCE(SUM(cash_delta), 0) FROM account_events").fetchone()
        return int(row[0])

    def open_lots_detailed(self) -> list[dict[str, Any]]:
        rows = self.con.execute(
            """
            SELECT lot_id, item_id, opened_ts, qty_remaining, unit_cost,
                   target_sell, listed_price, relist_count
            FROM open_lots
            WHERE status = 'OPEN' AND qty_remaining > 0
            ORDER BY opened_ts ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def open_inventory(self) -> list[dict[str, Any]]:
        rows = self.con.execute(
            """
            SELECT item_id, SUM(qty_remaining) AS qty,
                   ROUND(SUM(qty_remaining * unit_cost) * 1.0 / SUM(qty_remaining)) AS avg_cost,
                   MIN(opened_ts) AS oldest_ts,
                   MAX(relist_count) AS max_relists
            FROM open_lots
            WHERE status = 'OPEN' AND qty_remaining > 0
            GROUP BY item_id
            ORDER BY oldest_ts ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def capital_summary(self) -> dict[str, int]:
        cash = self.cash_balance()
        inv_row = self.con.execute(
            """
            SELECT COALESCE(SUM(qty_remaining * unit_cost), 0)
            FROM open_lots
            WHERE status = 'OPEN' AND qty_remaining > 0
            """
        ).fetchone()
        inv_cost = int(inv_row[0])
        contrib_row = self.con.execute(
            """
            SELECT COALESCE(SUM(cash_delta), 0)
            FROM account_events
            WHERE event_type IN ('INIT', 'FARM_DEPOSIT', 'WITHDRAW')
            """
        ).fetchone()
        contributed = int(contrib_row[0])
        net_worth = cash + inv_cost
        trading_pnl = net_worth - contributed
        return {
            "cash_copper": cash,
            "inventory_cost_copper": inv_cost,
            "net_worth_copper": net_worth,
            "contributed_copper": contributed,
            "trading_pnl_copper": trading_pnl,
        }

