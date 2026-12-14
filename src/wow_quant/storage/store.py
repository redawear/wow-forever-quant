"""DuckDB + Zstd Parquet storage engine with 29-day rolling raw Blizzard retention."""

from __future__ import annotations

import csv
import datetime
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import duckdb

from wow_quant.collectors.blizzard import SnapshotPayload
from wow_quant.config import DEFAULT_DATA_DIR
from wow_quant.quant.orderbook import compute_id_diff_tape, summarize_commodity_book


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS snapshots (
    region VARCHAR NOT NULL,
    house_id INTEGER NOT NULL,
    kind VARCHAR NOT NULL,
    last_modified_ts BIGINT NOT NULL,
    last_modified_http VARCHAR,
    fetched_ts BIGINT NOT NULL,
    row_count INTEGER NOT NULL,
    parquet_path VARCHAR NOT NULL,
    PRIMARY KEY (region, house_id, kind, last_modified_ts)
);

CREATE TABLE IF NOT EXISTS items_meta (
    item_id INTEGER PRIMARY KEY,
    name VARCHAR NOT NULL,
    quality INTEGER,
    cls VARCHAR,
    sub VARCHAR,
    ilvl INTEGER,
    sold_per_day DOUBLE,
    sale_rate DOUBLE,
    avg_sale BIGINT,
    umbral_mkt BIGINT,
    updated_ts BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS book_hourly (
    region VARCHAR NOT NULL,
    house_id INTEGER NOT NULL,
    snapshot_ts BIGINT NOT NULL,
    item_id INTEGER NOT NULL,
    min_price BIGINT NOT NULL,
    robust_floor BIGINT NOT NULL,
    p15_price BIGINT NOT NULL,
    median_price BIGINT NOT NULL,
    vwap_10 BIGINT,
    vwap_50 BIGINT,
    vwap_100 BIGINT,
    depth_5pct INTEGER NOT NULL,
    total_qty INTEGER NOT NULL,
    auction_count INTEGER NOT NULL,
    level_count INTEGER NOT NULL,
    PRIMARY KEY (region, house_id, snapshot_ts, item_id)
);

CREATE TABLE IF NOT EXISTS tape_hourly (
    region VARCHAR NOT NULL,
    house_id INTEGER NOT NULL,
    prev_ts BIGINT NOT NULL,
    curr_ts BIGINT NOT NULL,
    gap_seconds INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    partial_sold_units INTEGER NOT NULL,
    sold_units_est INTEGER NOT NULL,
    expired_units_est INTEGER NOT NULL,
    cancelled_units_est INTEGER NOT NULL,
    new_units INTEGER NOT NULL,
    undercut_units INTEGER NOT NULL,
    PRIMARY KEY (region, house_id, curr_ts, item_id)
);

CREATE TABLE IF NOT EXISTS shadow_orders (
    order_id VARCHAR PRIMARY KEY,
    region VARCHAR NOT NULL,
    house_id INTEGER NOT NULL,
    placed_ts BIGINT NOT NULL,
    expires_ts BIGINT NOT NULL,
    slot VARCHAR NOT NULL,
    item_id INTEGER NOT NULL,
    ref_floor BIGINT NOT NULL,
    list_price BIGINT NOT NULL,
    offset_bps INTEGER NOT NULL,
    duration_h INTEGER NOT NULL,
    qty_virtual INTEGER NOT NULL,
    queue_ahead_at_place INTEGER NOT NULL,
    status VARCHAR NOT NULL,
    filled_ts BIGINT,
    hours_to_fill DOUBLE,
    min_floor_seen BIGINT,
    cum_sold_at_or_above INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS news_log (
    url VARCHAR PRIMARY KEY,
    title VARCHAR NOT NULL,
    fetched_ts BIGINT NOT NULL,
    matched_keywords VARCHAR NOT NULL,
    classified_json VARCHAR
);

CREATE TABLE IF NOT EXISTS overlay_audit (
    run_ts BIGINT NOT NULL,
    session_slot VARCHAR NOT NULL,
    item_id INTEGER NOT NULL,
    quant_ev_copper BIGINT NOT NULL,
    quant_qty INTEGER NOT NULL,
    llm_mode VARCHAR NOT NULL,
    llm_action VARCHAR NOT NULL,
    llm_multiplier DOUBLE NOT NULL,
    llm_reason_code VARCHAR NOT NULL,
    llm_rationale VARCHAR,
    final_qty INTEGER NOT NULL,
    entry_price BIGINT NOT NULL,
    target_sell BIGINT NOT NULL,
    PRIMARY KEY (run_ts, session_slot, item_id)
);
"""


def _write_temp_csv(header: list[str], rows: list[tuple[Any, ...]]) -> Path:
    tf = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="", encoding="utf-8")
    try:
        writer = csv.writer(tf)
        writer.writerow(header)
        writer.writerows(rows)
    finally:
        tf.close()
    return Path(tf.name)


class MarketStore:
    def __init__(self, data_dir: Path = DEFAULT_DATA_DIR) -> None:
        self.data_dir = data_dir
        self.raw_dir = data_dir / "raw"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "market.duckdb"
        self.con = duckdb.connect(str(self.db_path))
        self.con.execute(SCHEMA_SQL)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> MarketStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def latest_last_modified(self, region: str, house_id: int, kind: str) -> tuple[int, str] | None:
        row = self.con.execute(
            """
            SELECT last_modified_ts, last_modified_http
            FROM snapshots
            WHERE region = ? AND house_id = ? AND kind = ?
            ORDER BY last_modified_ts DESC
            LIMIT 1
            """,
            [region, house_id, kind],
        ).fetchone()
        if not row:
            return None
        return int(row[0]), str(row[1] or "")

    def latest_meta_age_seconds(self) -> int | None:
        row = self.con.execute("SELECT MAX(updated_ts) FROM items_meta").fetchone()
        if not row or row[0] is None:
            return None
        return int(time.time()) - int(row[0])

    def upsert_items_meta(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                r["item_id"],
                r["name"],
                r["quality"],
                r["cls"],
                r["sub"],
                r["ilvl"],
                r["sold_per_day"],
                r["sale_rate"],
                r["avg_sale"],
                r["umbral_mkt"],
                r["updated_ts"],
            )
            for r in rows
        ]
        tmp = _write_temp_csv(
            [
                "item_id", "name", "quality", "cls", "sub", "ilvl",
                "sold_per_day", "sale_rate", "avg_sale", "umbral_mkt", "updated_ts",
            ],
            tuples,
        )
        try:
            self.con.execute(
                f"""
                INSERT OR REPLACE INTO items_meta
                SELECT
                    CAST(item_id AS INTEGER),
                    CAST(name AS VARCHAR),
                    CAST(quality AS INTEGER),
                    CAST(cls AS VARCHAR),
                    CAST(sub AS VARCHAR),
                    CAST(ilvl AS INTEGER),
                    CAST(sold_per_day AS DOUBLE),
                    CAST(sale_rate AS DOUBLE),
                    CAST(avg_sale AS BIGINT),
                    CAST(umbral_mkt AS BIGINT),
                    CAST(updated_ts AS BIGINT)
                FROM read_csv('{tmp.as_posix()}', header=true, all_varchar=true)
                """
            )
        finally:
            tmp.unlink(missing_ok=True)
        return len(tuples)

    def _sold_per_day_map(self) -> dict[int, float]:
        rows = self.con.execute("SELECT item_id, COALESCE(sold_per_day, 0.0) FROM items_meta").fetchall()
        return {int(r[0]): float(r[1]) for r in rows}

    def save_snapshot(self, snap: SnapshotPayload) -> tuple[bool, int, int]:
        """Persist raw snapshot to Zstd Parquet and update DuckDB summary/tape tables."""
        if snap.not_modified:
            return False, 0, 0

        existing = self.con.execute(
            """
            SELECT 1 FROM snapshots
            WHERE region = ? AND house_id = ? AND kind = ? AND last_modified_ts = ?
            """,
            [snap.target.region, snap.target.house_id, snap.kind, snap.last_modified_ts],
        ).fetchone()
        if existing:
            return False, 0, 0

        dt_str = datetime.datetime.fromtimestamp(
            snap.last_modified_ts, datetime.timezone.utc
        ).strftime("%Y-%m-%d")
        part_dir = (
            self.raw_dir
            / snap.target.region
            / f"house_{snap.target.house_id}"
            / snap.kind
            / f"dt={dt_str}"
        )
        part_dir.mkdir(parents=True, exist_ok=True)
        parquet_path = part_dir / f"snap_{snap.last_modified_ts}.parquet"

        if snap.kind == "commodities":
            flat = [
                (
                    int(a["id"]),
                    int(a["item"]["id"]),
                    int(a["unit_price"]),
                    int(a["quantity"]),
                    str(a.get("time_left", "")),
                )
                for a in snap.auctions
                if "unit_price" in a
            ]
            tmp = _write_temp_csv(["auction_id", "item_id", "unit_price", "quantity", "time_left"], flat)
            try:
                self.con.execute(
                    f"""
                    COPY (
                        SELECT
                            CAST(auction_id AS BIGINT) AS auction_id,
                            CAST(item_id AS INTEGER) AS item_id,
                            CAST(unit_price AS BIGINT) AS unit_price,
                            CAST(quantity AS INTEGER) AS quantity,
                            CAST(time_left AS VARCHAR) AS time_left
                        FROM read_csv('{tmp.as_posix()}', header=true, all_varchar=true)
                    ) TO '{parquet_path.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
                    """
                )
            finally:
                tmp.unlink(missing_ok=True)
        else:
            flat = [
                (
                    int(a["id"]),
                    int(a["item"]["id"]),
                    int(a.get("buyout") or 0),
                    int(a.get("bid") or 0),
                    int(a.get("quantity") or 1),
                    str(a.get("time_left", "")),
                    ",".join(str(b) for b in a["item"].get("bonus_lists", [])),
                )
                for a in snap.auctions
            ]
            tmp = _write_temp_csv(
                ["auction_id", "item_id", "buyout", "bid", "quantity", "time_left", "bonus_lists"],
                flat,
            )
            try:
                self.con.execute(
                    f"""
                    COPY (
                        SELECT
                            CAST(auction_id AS BIGINT) AS auction_id,
                            CAST(item_id AS INTEGER) AS item_id,
                            CAST(buyout AS BIGINT) AS buyout,
                            CAST(bid AS BIGINT) AS bid,
                            CAST(quantity AS INTEGER) AS quantity,
                            CAST(time_left AS VARCHAR) AS time_left,
                            COALESCE(CAST(bonus_lists AS VARCHAR), '') AS bonus_lists
                        FROM read_csv('{tmp.as_posix()}', header=true, all_varchar=true)
                    ) TO '{parquet_path.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
                    """
                )
            finally:
                tmp.unlink(missing_ok=True)

        prev_row = self.con.execute(
            """
            SELECT last_modified_ts, parquet_path
            FROM snapshots
            WHERE region = ? AND house_id = ? AND kind = ? AND last_modified_ts < ?
            ORDER BY last_modified_ts DESC
            LIMIT 1
            """,
            [snap.target.region, snap.target.house_id, snap.kind, snap.last_modified_ts],
        ).fetchone()

        self.con.execute(
            """
            INSERT INTO snapshots (
                region, house_id, kind, last_modified_ts, last_modified_http,
                fetched_ts, row_count, parquet_path
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                snap.target.region,
                snap.target.house_id,
                snap.kind,
                snap.last_modified_ts,
                snap.last_modified_http,
                snap.fetched_ts,
                len(flat),
                str(parquet_path.relative_to(self.data_dir)),
            ],
        )

        book_written = 0
        tape_written = 0
        if snap.kind == "commodities" and flat:
            book_written = self._write_book_summary(snap, flat)
            if prev_row:
                prev_ts, prev_rel = int(prev_row[0]), str(prev_row[1])
                prev_path = self.data_dir / prev_rel
                if prev_path.exists():
                    tape_written = self._write_tape_diff(snap, prev_ts, prev_path, flat)

        return True, book_written, tape_written

    def _write_book_summary(
        self,
        snap: SnapshotPayload,
        flat: list[tuple[int, int, int, int, str]],
    ) -> int:
        spd_map = self._sold_per_day_map()
        grouped: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for _aid, iid, price, qty, _tl in flat:
            grouped[iid].append((price, qty))

        out: list[tuple[Any, ...]] = []
        for iid, pairs in grouped.items():
            summary = summarize_commodity_book(iid, pairs, sold_per_day=spd_map.get(iid, 0.0))
            if not summary:
                continue
            out.append(
                (
                    snap.target.region,
                    snap.target.house_id,
                    snap.last_modified_ts,
                    summary.item_id,
                    summary.min_price,
                    summary.robust_floor,
                    summary.p15_price,
                    summary.median_price,
                    "" if summary.vwap_10 is None else summary.vwap_10,
                    "" if summary.vwap_50 is None else summary.vwap_50,
                    "" if summary.vwap_100 is None else summary.vwap_100,
                    summary.depth_5pct,
                    summary.total_qty,
                    summary.auction_count,
                    summary.level_count,
                )
            )
        if out:
            tmp = _write_temp_csv(
                [
                    "region", "house_id", "snapshot_ts", "item_id",
                    "min_price", "robust_floor", "p15_price", "median_price",
                    "vwap_10", "vwap_50", "vwap_100", "depth_5pct",
                    "total_qty", "auction_count", "level_count",
                ],
                out,
            )
            try:
                self.con.execute(
                    f"""
                    INSERT OR REPLACE INTO book_hourly
                    SELECT
                        CAST(region AS VARCHAR),
                        CAST(house_id AS INTEGER),
                        CAST(snapshot_ts AS BIGINT),
                        CAST(item_id AS INTEGER),
                        CAST(min_price AS BIGINT),
                        CAST(robust_floor AS BIGINT),
                        CAST(p15_price AS BIGINT),
                        CAST(median_price AS BIGINT),
                        NULLIF(vwap_10, '')::BIGINT,
                        NULLIF(vwap_50, '')::BIGINT,
                        NULLIF(vwap_100, '')::BIGINT,
                        CAST(depth_5pct AS INTEGER),
                        CAST(total_qty AS INTEGER),
                        CAST(auction_count AS INTEGER),
                        CAST(level_count AS INTEGER)
                    FROM read_csv('{tmp.as_posix()}', header=true, all_varchar=true)
                    """
                )
            finally:
                tmp.unlink(missing_ok=True)
        return len(out)

    def _write_tape_diff(
        self,
        snap: SnapshotPayload,
        prev_ts: int,
        prev_path: Path,
        curr_flat: list[tuple[int, int, int, int, str]],
    ) -> int:
        gap = snap.last_modified_ts - prev_ts
        if gap <= 0 or gap > 6 * 3600:
            # Skip multi-hour outage gaps from hourly tape statistics
            return 0

        prev_floors = dict(
            self.con.execute(
                """
                SELECT item_id, robust_floor
                FROM book_hourly
                WHERE region = ? AND house_id = ? AND snapshot_ts = ?
                """,
                [snap.target.region, snap.target.house_id, prev_ts],
            ).fetchall()
        )

        prev_by_item: dict[int, dict[int, tuple[int, int, str]]] = defaultdict(dict)
        for aid, iid, price, qty, tl in self.con.execute(
            f"SELECT auction_id, item_id, unit_price, quantity, time_left FROM read_parquet('{prev_path.as_posix()}')"
        ).fetchall():
            prev_by_item[int(iid)][int(aid)] = (int(price), int(qty), str(tl))

        curr_by_item: dict[int, dict[int, tuple[int, int, str]]] = defaultdict(dict)
        for aid, iid, price, qty, tl in curr_flat:
            curr_by_item[iid][aid] = (price, qty, tl)

        all_items = set(prev_by_item) | set(curr_by_item)
        rows: list[tuple[Any, ...]] = []
        for iid in all_items:
            p_aucs = prev_by_item.get(iid, {})
            c_aucs = curr_by_item.get(iid, {})
            partial, sold, expired, cancelled, new_u, under_u = compute_id_diff_tape(
                p_aucs, c_aucs, prev_floor=int(prev_floors.get(iid, 0))
            )
            if partial or sold or expired or cancelled or new_u:
                rows.append(
                    (
                        snap.target.region,
                        snap.target.house_id,
                        prev_ts,
                        snap.last_modified_ts,
                        gap,
                        iid,
                        partial,
                        sold,
                        expired,
                        cancelled,
                        new_u,
                        under_u,
                    )
                )
        if rows:
            tmp = _write_temp_csv(
                [
                    "region", "house_id", "prev_ts", "curr_ts", "gap_seconds", "item_id",
                    "partial_sold_units", "sold_units_est", "expired_units_est",
                    "cancelled_units_est", "new_units", "undercut_units",
                ],
                rows,
            )
            try:
                self.con.execute(
                    f"""
                    INSERT OR REPLACE INTO tape_hourly
                    SELECT
                        CAST(region AS VARCHAR),
                        CAST(house_id AS INTEGER),
                        CAST(prev_ts AS BIGINT),
                        CAST(curr_ts AS BIGINT),
                        CAST(gap_seconds AS INTEGER),
                        CAST(item_id AS INTEGER),
                        CAST(partial_sold_units AS INTEGER),
                        CAST(sold_units_est AS INTEGER),
                        CAST(expired_units_est AS INTEGER),
                        CAST(cancelled_units_est AS INTEGER),
                        CAST(new_units AS INTEGER),
                        CAST(undercut_units AS INTEGER)
                    FROM read_csv('{tmp.as_posix()}', header=true, all_varchar=true)
                    """
                )
            finally:
                tmp.unlink(missing_ok=True)
        return len(rows)

    def enforce_raw_retention(self, max_days: int = 29) -> int:
        """Delete raw Blizzard Parquet files older than `max_days` while keeping derived features."""
        cutoff_ts = int(time.time()) - max_days * 86400
        old_rows = self.con.execute(
            "SELECT parquet_path FROM snapshots WHERE last_modified_ts < ?", [cutoff_ts]
        ).fetchall()
        removed = 0
        for (rel_path,) in old_rows:
            p = self.data_dir / rel_path
            if p.exists():
                p.unlink()
                removed += 1
        return removed

    def latest_commodity_book(self, region: str, house_id: int, item_id: int) -> tuple[int, list[tuple[int, int]]]:
        row = self.con.execute(
            """
            SELECT last_modified_ts, parquet_path
            FROM snapshots
            WHERE region = ? AND house_id = ? AND kind = 'commodities'
            ORDER BY last_modified_ts DESC
            LIMIT 1
            """,
            [region, house_id],
        ).fetchone()
        if not row:
            return 0, []
        ts, rel_path = int(row[0]), str(row[1])
        p = self.data_dir / rel_path
        if not p.exists():
            return ts, []
        pairs = self.con.execute(
            f"SELECT unit_price, quantity FROM read_parquet('{p.as_posix()}') WHERE item_id = ?",
            [item_id],
        ).fetchall()
        return ts, [(int(r[0]), int(r[1])) for r in pairs]

    def resolve_item(self, query: str) -> dict[str, Any] | None:
        if query.isdigit():
            row = self.con.execute(
                "SELECT item_id, name, sold_per_day, sale_rate, umbral_mkt FROM items_meta WHERE item_id = ?",
                [int(query)],
            ).fetchone()
            if row:
                return {
                    "item_id": int(row[0]),
                    "name": row[1],
                    "sold_per_day": float(row[2] or 0.0),
                    "sale_rate": float(row[3] or 0.0),
                    "umbral_mkt": int(row[4] or 0),
                }
            return {"item_id": int(query), "name": f"Item #{query}", "sold_per_day": 0.0, "sale_rate": 0.0, "umbral_mkt": 0}

        q = query.strip().lower()
        row = self.con.execute(
            """
            SELECT item_id, name, sold_per_day, sale_rate, umbral_mkt
            FROM items_meta
            WHERE LOWER(name) = ?
            LIMIT 1
            """,
            [q],
        ).fetchone()
        if not row:
            row = self.con.execute(
                """
                SELECT item_id, name, sold_per_day, sale_rate, umbral_mkt
                FROM items_meta
                WHERE LOWER(name) LIKE ?
                ORDER BY COALESCE(sold_per_day, 0) DESC
                LIMIT 1
                """,
                [f"%{q}%"],
            ).fetchone()
        if not row:
            return None
        return {
            "item_id": int(row[0]),
            "name": row[1],
            "sold_per_day": float(row[2] or 0.0),
            "sale_rate": float(row[3] or 0.0),
            "umbral_mkt": int(row[4] or 0),
        }

    def get_all_items_meta(self) -> dict[int, dict[str, Any]]:
        rows = self.con.execute(
            """
            SELECT item_id, name, quality, cls, sub, ilvl,
                   COALESCE(sold_per_day, 0.0), COALESCE(sale_rate, 0.0),
                   COALESCE(avg_sale, 0), COALESCE(umbral_mkt, 0)
            FROM items_meta
            """
        ).fetchall()
        return {
            int(r[0]): {
                "item_id": int(r[0]),
                "name": str(r[1]),
                "quality": int(r[2] or 0),
                "cls": str(r[3] or ""),
                "sub": str(r[4] or ""),
                "ilvl": int(r[5] or 0),
                "sold_per_day": float(r[6]),
                "sale_rate": float(r[7]),
                "avg_sale": int(r[8]),
                "umbral_mkt": int(r[9]),
            }
            for r in rows
        }

    def latest_books_bulk(
        self,
        region: str,
        house_id: int,
        item_ids: set[int] | None = None,
    ) -> tuple[int, dict[int, list[tuple[int, int]]]]:
        """Load the latest raw commodity L2 book across all (or filtered) items."""
        row = self.con.execute(
            """
            SELECT last_modified_ts, parquet_path
            FROM snapshots
            WHERE region = ? AND house_id = ? AND kind = 'commodities'
            ORDER BY last_modified_ts DESC
            LIMIT 1
            """,
            [region, house_id],
        ).fetchone()
        if not row:
            return 0, {}
        ts, rel_path = int(row[0]), str(row[1])
        p = self.data_dir / rel_path
        if not p.exists():
            return ts, {}

        rows = self.con.execute(
            f"SELECT item_id, unit_price, quantity FROM read_parquet('{p.as_posix()}')"
        ).fetchall()
        grouped: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for iid, price, qty in rows:
            iid_int = int(iid)
            if item_ids is not None and iid_int not in item_ids:
                continue
            grouped[iid_int].append((int(price), int(qty)))
        return ts, dict(grouped)

    def latest_book_summaries(self, region: str, house_id: int) -> tuple[int, dict[int, dict[str, Any]]]:
        row = self.con.execute(
            """
            SELECT MAX(snapshot_ts)
            FROM book_hourly
            WHERE region = ? AND house_id = ?
            """,
            [region, house_id],
        ).fetchone()
        if not row or row[0] is None:
            return 0, {}
        ts = int(row[0])
        rows = self.con.execute(
            """
            SELECT item_id, min_price, robust_floor, p15_price, median_price,
                   vwap_10, vwap_50, vwap_100, depth_5pct, total_qty, auction_count, level_count
            FROM book_hourly
            WHERE region = ? AND house_id = ? AND snapshot_ts = ?
            """,
            [region, house_id, ts],
        ).fetchall()
        return ts, {
            int(r[0]): {
                "item_id": int(r[0]),
                "min_price": int(r[1]),
                "robust_floor": int(r[2]),
                "p15_price": int(r[3]),
                "median_price": int(r[4]),
                "vwap_10": int(r[5]) if r[5] is not None else None,
                "vwap_50": int(r[6]) if r[6] is not None else None,
                "vwap_100": int(r[7]) if r[7] is not None else None,
                "depth_5pct": int(r[8]),
                "total_qty": int(r[9]),
                "auction_count": int(r[10]),
                "level_count": int(r[11]),
            }
            for r in rows
        }

    def rolling_book_stats(
        self,
        region: str,
        house_id: int,
        days: int = 7,
        as_of_ts: int | None = None,
    ) -> dict[int, dict[str, Any]]:
        """Compute rolling historical book stats for fair-value anchors and break tests."""
        if as_of_ts is None:
            r = self.con.execute(
                "SELECT MAX(snapshot_ts) FROM book_hourly WHERE region = ? AND house_id = ?",
                [region, house_id],
            ).fetchone()
            if not r or r[0] is None:
                return {}
            as_of_ts = int(r[0])

        cutoff = as_of_ts - days * 86400
        rows = self.con.execute(
            """
            SELECT
                item_id,
                COUNT(*) AS sample_hours,
                CAST(MEDIAN(robust_floor) AS BIGINT) AS med_floor,
                CAST(MIN(robust_floor) AS BIGINT) AS min_floor,
                CAST(MAX(robust_floor) AS BIGINT) AS max_floor,
                AVG(total_qty) AS mean_qty,
                STDDEV_POP(robust_floor) AS std_floor,
                COUNT(DISTINCT CAST(snapshot_ts / 86400 AS BIGINT)) AS sample_days
            FROM book_hourly
            WHERE region = ? AND house_id = ? AND snapshot_ts >= ? AND snapshot_ts <= ?
            GROUP BY item_id
            """,
            [region, house_id, cutoff, as_of_ts],
        ).fetchall()
        return {
            int(r[0]): {
                "sample_hours": int(r[1]),
                "med_floor": int(r[2]),
                "min_floor": int(r[3]),
                "max_floor": int(r[4]),
                "mean_qty": float(r[5] or 0.0),
                "std_floor": float(r[6] or 0.0),
                "sample_days": int(r[7]),
            }
            for r in rows
        }

    def recent_tape_stats(
        self,
        region: str,
        house_id: int,
        hours: int = 48,
        as_of_ts: int | None = None,
    ) -> dict[int, dict[str, Any]]:
        if as_of_ts is None:
            r = self.con.execute(
                "SELECT MAX(curr_ts) FROM tape_hourly WHERE region = ? AND house_id = ?",
                [region, house_id],
            ).fetchone()
            if not r or r[0] is None:
                return {}
            as_of_ts = int(r[0])
        cutoff = as_of_ts - hours * 3600
        rows = self.con.execute(
            """
            SELECT
                item_id,
                COUNT(*) AS tape_hours,
                SUM(partial_sold_units) AS partial_sold,
                SUM(sold_units_est) AS sold_est,
                SUM(new_units) AS new_units,
                SUM(undercut_units) AS undercut_units
            FROM tape_hourly
            WHERE region = ? AND house_id = ? AND curr_ts >= ? AND curr_ts <= ?
            GROUP BY item_id
            """,
            [region, house_id, cutoff, as_of_ts],
        ).fetchall()
        return {
            int(r[0]): {
                "tape_hours": int(r[1]),
                "partial_sold": int(r[2] or 0),
                "sold_est": int(r[3] or 0),
                "new_units": int(r[4] or 0),
                "undercut_units": int(r[5] or 0),
            }
            for r in rows
        }

    def upsert_news(self, items: list[Any]) -> int:
        if not items:
            return 0
        inserted = 0
        for it in items:
            exists = self.con.execute("SELECT 1 FROM news_log WHERE url = ?", [it.url]).fetchone()
            if exists:
                continue
            self.con.execute(
                """
                INSERT INTO news_log (url, title, fetched_ts, matched_keywords, classified_json)
                VALUES (?, ?, ?, ?, NULL)
                """,
                [it.url, it.title, int(it.fetched_ts), ",".join(it.matched_keywords)],
            )
            inserted += 1
        return inserted

    def recent_news(self, days: int = 10) -> list[dict[str, Any]]:
        cutoff = int(time.time()) - days * 86400
        rows = self.con.execute(
            """
            SELECT url, title, fetched_ts, matched_keywords, classified_json
            FROM news_log
            WHERE fetched_ts >= ?
            ORDER BY fetched_ts DESC
            """,
            [cutoff],
        ).fetchall()
        return [
            {
                "url": str(r[0]),
                "title": str(r[1]),
                "fetched_ts": int(r[2]),
                "matched_keywords": [k for k in str(r[3] or "").split(",") if k],
                "classified_json": r[4],
            }
            for r in rows
        ]

    def log_overlay_audit(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        for r in rows:
            self.con.execute(
                """
                INSERT OR REPLACE INTO overlay_audit (
                    run_ts, session_slot, item_id, quant_ev_copper, quant_qty,
                    llm_mode, llm_action, llm_multiplier, llm_reason_code,
                    llm_rationale, final_qty, entry_price, target_sell
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    int(r["run_ts"]),
                    str(r["session_slot"]),
                    int(r["item_id"]),
                    int(r["quant_ev_copper"]),
                    int(r["quant_qty"]),
                    str(r["llm_mode"]),
                    str(r["llm_action"]),
                    float(r["llm_multiplier"]),
                    str(r["llm_reason_code"]),
                    str(r.get("llm_rationale") or ""),
                    int(r["final_qty"]),
                    int(r["entry_price"]),
                    int(r["target_sell"]),
                ],
            )
        return len(rows)

