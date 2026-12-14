"""Shadow Fill Surface simulator for once-a-day AH fill-probability calibration."""

from __future__ import annotations

import datetime
import math
from dataclasses import dataclass
from typing import Any

from wow_quant.storage.store import MarketStore, _write_temp_csv


SHADOW_OFFSETS_BPS: tuple[int, ...] = (-200, 0, 300, 600, 1000, 1500, 2500)
SHADOW_DURATIONS_H: tuple[int, ...] = (24, 48)


@dataclass(frozen=True)
class FillEstimate:
    p_fill: float
    empirical_fills: int
    empirical_total: int
    prior_p_fill: float
    expected_hours: float


def _parse_hhmm_minutes(hhmm: str) -> int:
    parts = hhmm.strip().split(":")
    return int(parts[0]) * 60 + int(parts[1])


def classify_session_slot(
    ts: int,
    morning_utc: str = "15:30",
    late_night_utc: str = "07:00",
    window_minutes: int = 75,
) -> str:
    """Classify a UTC unix timestamp into 'morning', 'late_night', or 'hourly'."""
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    cur_min = dt.hour * 60 + dt.minute

    def _circular_dist(a: int, b: int) -> int:
        d = abs(a - b)
        return min(d, 1440 - d)

    if _circular_dist(cur_min, _parse_hhmm_minutes(morning_utc)) <= window_minutes:
        return "morning"
    if _circular_dist(cur_min, _parse_hhmm_minutes(late_night_utc)) <= window_minutes:
        return "late_night"
    return "hourly"


def prior_fill_probability(
    offset_bps: int,
    duration_h: int = 24,
    item_sale_rate: float = 0.30,
) -> float:
    """Conservative analytic prior for P_fill before empirical shadow data accumulates."""
    # Base 24h fill rate at 0% offset scales gently with TSM sale_rate
    sr = max(0.05, min(0.90, item_sale_rate if item_sale_rate > 0 else 0.25))
    base_24h = 0.55 + 0.35 * sr  # ~0.64 to ~0.86 at floor
    if duration_h >= 48:
        base = 1.0 - (1.0 - base_24h) ** 1.45
    else:
        base = base_24h

    # Price offset decay: negative offsets fill faster; positive offsets decay exponentially
    offset_pct = offset_bps / 10000.0
    if offset_pct <= 0:
        adj = base + min(0.10, abs(offset_pct) * 2.5)
    else:
        # ~3.2 decay constant: +6% -> *0.83, +10% -> *0.73, +15% -> *0.62, +25% -> *0.45
        adj = base * math.exp(-3.2 * offset_pct)
    return max(0.05, min(0.96, adj))


def place_shadow_orders(
    store: MarketStore,
    region: str,
    house_id: int,
    snapshot_ts: int,
    morning_utc: str = "15:30",
    late_night_utc: str = "07:00",
    min_sold_per_day: float = 100.0,
    max_items: int = 160,
) -> int:
    """Place virtual 24h/48h shadow orders at the given snapshot timestamp."""
    existing = store.con.execute(
        """
        SELECT COUNT(*) FROM shadow_orders
        WHERE region = ? AND house_id = ? AND placed_ts = ?
        """,
        [region, house_id, snapshot_ts],
    ).fetchone()[0]
    if int(existing) > 0:
        return 0

    rows = store.con.execute(
        """
        SELECT b.item_id, b.robust_floor, b.min_price, b.depth_5pct,
               COALESCE(m.sold_per_day, 0.0) AS spd
        FROM book_hourly b
        JOIN items_meta m ON b.item_id = m.item_id
        WHERE b.region = ? AND b.house_id = ? AND b.snapshot_ts = ?
          AND b.robust_floor >= 500
          AND COALESCE(m.sold_per_day, 0.0) >= ?
        ORDER BY m.sold_per_day DESC
        LIMIT ?
        """,
        [region, house_id, snapshot_ts, min_sold_per_day, max_items],
    ).fetchall()
    if not rows:
        return 0

    slot = classify_session_slot(snapshot_ts, morning_utc=morning_utc, late_night_utc=late_night_utc)
    to_insert: list[tuple[Any, ...]] = []
    for iid, robust_floor, _min_p, depth_5pct, spd in rows:
        iid_int = int(iid)
        floor_int = int(robust_floor)
        qty_v = max(5, min(40, int(round(float(spd) * 0.02))))
        for offset_bps in SHADOW_OFFSETS_BPS:
            list_price = max(1, int(round(floor_int * (1.0 + offset_bps / 10000.0))))
            # Approximate queue ahead: 0 for undercuts, proportional to near-floor depth above floor
            if offset_bps < 0:
                queue_ahead = 0
            elif offset_bps == 0:
                queue_ahead = max(0, int(depth_5pct) // 4)
            else:
                queue_ahead = max(0, int(depth_5pct))
            for dur_h in SHADOW_DURATIONS_H:
                oid = f"{region}:{house_id}:{snapshot_ts}:{iid_int}:{offset_bps}:{dur_h}"
                to_insert.append(
                    (
                        oid,
                        region,
                        house_id,
                        snapshot_ts,
                        snapshot_ts + dur_h * 3600,
                        slot,
                        iid_int,
                        floor_int,
                        list_price,
                        offset_bps,
                        dur_h,
                        qty_v,
                        queue_ahead,
                        "OPEN",
                        "",
                        "",
                        floor_int,
                        0,
                    )
                )

    tmp = _write_temp_csv(
        [
            "order_id", "region", "house_id", "placed_ts", "expires_ts", "slot",
            "item_id", "ref_floor", "list_price", "offset_bps", "duration_h",
            "qty_virtual", "queue_ahead_at_place", "status", "filled_ts",
            "hours_to_fill", "min_floor_seen", "cum_sold_at_or_above",
        ],
        to_insert,
    )
    try:
        store.con.execute(
            f"""
            INSERT OR IGNORE INTO shadow_orders
            SELECT
                CAST(order_id AS VARCHAR),
                CAST(region AS VARCHAR),
                CAST(house_id AS INTEGER),
                CAST(placed_ts AS BIGINT),
                CAST(expires_ts AS BIGINT),
                CAST(slot AS VARCHAR),
                CAST(item_id AS INTEGER),
                CAST(ref_floor AS BIGINT),
                CAST(list_price AS BIGINT),
                CAST(offset_bps AS INTEGER),
                CAST(duration_h AS INTEGER),
                CAST(qty_virtual AS INTEGER),
                CAST(queue_ahead_at_place AS INTEGER),
                CAST(status AS VARCHAR),
                NULLIF(filled_ts, '')::BIGINT,
                NULLIF(hours_to_fill, '')::DOUBLE,
                CAST(min_floor_seen AS BIGINT),
                CAST(cum_sold_at_or_above AS INTEGER)
            FROM read_csv('{tmp.as_posix()}', header=true, all_varchar=true)
            """
        )
    finally:
        tmp.unlink(missing_ok=True)
    return len(to_insert)


def settle_shadow_orders(
    store: MarketStore,
    region: str,
    house_id: int,
    curr_ts: int,
) -> tuple[int, int]:
    """Advance and settle OPEN shadow orders against the snapshot at `curr_ts`.

    Returns:
        (filled_count, expired_count)
    """
    open_rows = store.con.execute(
        """
        SELECT o.order_id, o.placed_ts, o.expires_ts, o.item_id, o.list_price,
               o.qty_virtual, o.queue_ahead_at_place, o.min_floor_seen,
               o.cum_sold_at_or_above,
               b.min_price, b.robust_floor,
               COALESCE(t.sold_units_est, 0) + COALESCE(t.partial_sold_units, 0) AS tape_sold
        FROM shadow_orders o
        LEFT JOIN book_hourly b
          ON b.region = o.region AND b.house_id = o.house_id
         AND b.snapshot_ts = ? AND b.item_id = o.item_id
        LEFT JOIN tape_hourly t
          ON t.region = o.region AND t.house_id = o.house_id
         AND t.curr_ts = ? AND t.item_id = o.item_id
        WHERE o.region = ? AND o.house_id = ?
          AND o.status = 'OPEN'
          AND o.placed_ts < ?
        """,
        [curr_ts, curr_ts, region, house_id, curr_ts],
    ).fetchall()

    if not open_rows:
        return 0, 0

    filled = 0
    expired = 0
    updates: list[tuple[Any, ...]] = []

    for (
        oid,
        placed_ts,
        expires_ts,
        _iid,
        list_price,
        qty_v,
        queue_ahead,
        min_floor_seen,
        cum_sold,
        curr_min_p,
        curr_floor,
        tape_sold,
    ) in open_rows:
        placed_ts = int(placed_ts)
        expires_ts = int(expires_ts)
        list_price = int(list_price)
        qty_v = int(qty_v)
        queue_ahead = int(queue_ahead)
        cum_sold = int(cum_sold or 0)
        tape_sold = int(tape_sold or 0)

        new_min_seen = int(min_floor_seen) if min_floor_seen is not None else list_price
        if curr_floor is not None:
            new_min_seen = min(new_min_seen, int(curr_floor))

        is_filled = False
        if curr_floor is not None and int(curr_floor) > list_price:
            # Market robust floor moved strictly above our resting ask -> definite LIFO fill
            is_filled = True
        elif curr_min_p is not None and int(curr_min_p) >= list_price:
            # Active trades clearing at or above our ask level
            cum_sold += tape_sold
            if cum_sold >= max(qty_v, queue_ahead + qty_v):
                is_filled = True

        if is_filled:
            hours = max(0.5, (curr_ts - placed_ts) / 3600.0)
            updates.append(("FILLED", curr_ts, hours, new_min_seen, cum_sold, oid))
            filled += 1
        elif curr_ts >= expires_ts:
            updates.append(("EXPIRED", None, None, new_min_seen, cum_sold, oid))
            expired += 1
        else:
            updates.append(("OPEN", None, None, new_min_seen, cum_sold, oid))

    if updates:
        tmp = _write_temp_csv(
            ["status", "filled_ts", "hours_to_fill", "min_floor_seen", "cum_sold", "order_id"],
            [
                (
                    u[0],
                    "" if u[1] is None else u[1],
                    "" if u[2] is None else f"{u[2]:.4f}",
                    u[3],
                    u[4],
                    u[5],
                )
                for u in updates
            ],
        )
        try:
            store.con.execute(
                f"""
                UPDATE shadow_orders AS s
                SET status = u.status,
                    filled_ts = NULLIF(u.filled_ts, '')::BIGINT,
                    hours_to_fill = NULLIF(u.hours_to_fill, '')::DOUBLE,
                    min_floor_seen = CAST(u.min_floor_seen AS BIGINT),
                    cum_sold_at_or_above = CAST(u.cum_sold AS INTEGER)
                FROM read_csv('{tmp.as_posix()}', header=true, all_varchar=true) AS u
                WHERE s.order_id = u.order_id
                """
            )
        finally:
            tmp.unlink(missing_ok=True)

    return filled, expired


def sync_shadow_surface(
    store: MarketStore,
    region: str,
    house_id: int,
    morning_utc: str = "15:30",
    late_night_utc: str = "07:00",
) -> dict[str, int]:
    """Replay/catch up shadow placement & settlement across all unprocessed snapshots."""
    snap_rows = store.con.execute(
        """
        SELECT DISTINCT snapshot_ts
        FROM book_hourly
        WHERE region = ? AND house_id = ?
        ORDER BY snapshot_ts ASC
        """,
        [region, house_id],
    ).fetchall()

    placed_total = 0
    filled_total = 0
    expired_total = 0

    for (ts,) in snap_rows:
        ts_int = int(ts)
        f, e = settle_shadow_orders(store, region, house_id, ts_int)
        p = place_shadow_orders(
            store,
            region,
            house_id,
            ts_int,
            morning_utc=morning_utc,
            late_night_utc=late_night_utc,
        )
        placed_total += p
        filled_total += f
        expired_total += e

    return {"placed": placed_total, "filled": filled_total, "expired": expired_total}


def _nearest_offset_bps(offset_bps: int) -> int:
    return min(SHADOW_OFFSETS_BPS, key=lambda b: abs(b - offset_bps))


def _latest_snapshot_ts(store: MarketStore, region: str, house_id: int) -> int:
    row = store.con.execute(
        "SELECT MAX(snapshot_ts) FROM book_hourly WHERE region = ? AND house_id = ?",
        [region, house_id],
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def estimate_p_fill(
    store: MarketStore,
    region: str,
    house_id: int,
    offset_bps: int,
    duration_h: int = 24,
    slot: str | None = None,
    item_sale_rate: float = 0.30,
    prior_weight: float = 20.0,
) -> FillEstimate:
    """Beta-Binomial shrunk empirical fill probability from MATURED shadow cohorts.

    Only orders whose full duration has elapsed (`expires_ts <= latest_snapshot_ts`)
    are included in the denominator so early fills cannot create 100% survivorship bias.
    """
    prior_p = prior_fill_probability(offset_bps, duration_h=duration_h, item_sale_rate=item_sale_rate)
    bucket_bps = _nearest_offset_bps(offset_bps)
    dur_bucket = 48 if duration_h >= 36 else 24
    latest_ts = _latest_snapshot_ts(store, region, house_id)
    if latest_ts <= 0:
        return FillEstimate(
            p_fill=prior_p,
            empirical_fills=0,
            empirical_total=0,
            prior_p_fill=prior_p,
            expected_hours=14.0 if dur_bucket == 24 else 24.0,
        )

    params: list[Any] = [region, house_id, bucket_bps, dur_bucket, latest_ts]
    slot_sql = ""
    if slot in ("morning", "late_night"):
        slot_sql = "AND slot = ?"
        params.append(slot)

    row = store.con.execute(
        f"""
        SELECT
            SUM(CASE WHEN status = 'FILLED' THEN 1 ELSE 0 END) AS n_filled,
            COUNT(*) AS n_total,
            AVG(CASE WHEN status = 'FILLED' THEN hours_to_fill END) AS avg_hours
        FROM shadow_orders
        WHERE region = ? AND house_id = ?
          AND offset_bps = ? AND duration_h = ?
          AND expires_ts <= ?
          AND status IN ('FILLED', 'EXPIRED')
          {slot_sql}
        """,
        params,
    ).fetchone()

    n_filled = int(row[0] or 0) if row else 0
    n_total = int(row[1] or 0) if row else 0
    avg_hours = float(row[2]) if row and row[2] is not None else (14.0 if dur_bucket == 24 else 24.0)

    # Fall back to all slots if slot-specific matured sample is still tiny
    if slot in ("morning", "late_night") and n_total < 15:
        row_all = store.con.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'FILLED' THEN 1 ELSE 0 END) AS n_filled,
                COUNT(*) AS n_total,
                AVG(CASE WHEN status = 'FILLED' THEN hours_to_fill END) AS avg_hours
            FROM shadow_orders
            WHERE region = ? AND house_id = ?
              AND offset_bps = ? AND duration_h = ?
              AND expires_ts <= ?
              AND status IN ('FILLED', 'EXPIRED')
            """,
            [region, house_id, bucket_bps, dur_bucket, latest_ts],
        ).fetchone()
        if row_all and int(row_all[1] or 0) > n_total:
            n_filled = int(row_all[0] or 0)
            n_total = int(row_all[1] or 0)
            if row_all[2] is not None:
                avg_hours = float(row_all[2])

    shrunk = (n_filled + prior_weight * prior_p) / (n_total + prior_weight)
    return FillEstimate(
        p_fill=max(0.05, min(0.98, shrunk)),
        empirical_fills=n_filled,
        empirical_total=n_total,
        prior_p_fill=prior_p,
        expected_hours=avg_hours,
    )


def shadow_status_report(store: MarketStore, region: str, house_id: int) -> dict[str, Any]:
    """Summarize Shadow Fill Surface calibration progress on matured cohorts."""
    latest_ts = _latest_snapshot_ts(store, region, house_id)
    totals = store.con.execute(
        """
        SELECT
            COUNT(*) AS total_orders,
            SUM(CASE WHEN status = 'OPEN' THEN 1 ELSE 0 END) AS open_orders,
            SUM(CASE WHEN status = 'FILLED' THEN 1 ELSE 0 END) AS filled_orders,
            SUM(CASE WHEN status = 'EXPIRED' THEN 1 ELSE 0 END) AS expired_orders,
            COUNT(DISTINCT placed_ts) AS snapshot_hours,
            SUM(CASE WHEN expires_ts <= ? AND status IN ('FILLED', 'EXPIRED') THEN 1 ELSE 0 END) AS matured_orders
        FROM shadow_orders
        WHERE region = ? AND house_id = ?
        """,
        [latest_ts, region, house_id],
    ).fetchone()

    by_offset = store.con.execute(
        """
        SELECT
            offset_bps,
            duration_h,
            SUM(CASE WHEN expires_ts <= ? AND status = 'FILLED' THEN 1 ELSE 0 END) AS n_filled,
            SUM(CASE WHEN expires_ts <= ? AND status IN ('FILLED', 'EXPIRED') THEN 1 ELSE 0 END) AS n_settled,
            AVG(CASE WHEN expires_ts <= ? AND status = 'FILLED' THEN hours_to_fill END) AS avg_h
        FROM shadow_orders
        WHERE region = ? AND house_id = ?
        GROUP BY offset_bps, duration_h
        ORDER BY duration_h, offset_bps
        """,
        [latest_ts, latest_ts, latest_ts, region, house_id],
    ).fetchall()

    by_slot = store.con.execute(
        """
        SELECT
            slot,
            COUNT(*) AS n_total,
            SUM(CASE WHEN expires_ts <= ? AND status = 'FILLED' THEN 1 ELSE 0 END) AS n_filled,
            SUM(CASE WHEN expires_ts <= ? AND status IN ('FILLED', 'EXPIRED') THEN 1 ELSE 0 END) AS n_settled,
            AVG(CASE WHEN expires_ts <= ? AND status = 'FILLED' THEN hours_to_fill END) AS avg_h
        FROM shadow_orders
        WHERE region = ? AND house_id = ? AND duration_h = 24 AND offset_bps IN (300, 600, 1000)
        GROUP BY slot
        ORDER BY slot
        """,
        [latest_ts, latest_ts, latest_ts, region, house_id],
    ).fetchall()

    return {
        "total_orders": int(totals[0] or 0),
        "open_orders": int(totals[1] or 0),
        "filled_orders": int(totals[2] or 0),
        "expired_orders": int(totals[3] or 0),
        "snapshot_hours": int(totals[4] or 0),
        "matured_orders": int(totals[5] or 0),
        "by_offset": [
            {
                "offset_bps": int(r[0]),
                "duration_h": int(r[1]),
                "filled": int(r[2] or 0),
                "settled": int(r[3] or 0),
                "fill_rate": (int(r[2]) / int(r[3])) if int(r[3] or 0) > 0 else None,
                "avg_hours": float(r[4]) if r[4] is not None else None,
            }
            for r in by_offset
        ],
        "by_slot": [
            {
                "slot": str(r[0]),
                "total": int(r[1] or 0),
                "filled": int(r[2] or 0),
                "settled": int(r[3] or 0),
                "fill_rate": (int(r[2]) / int(r[3])) if int(r[3] or 0) > 0 else None,
                "avg_hours": float(r[4]) if r[4] is not None else None,
            }
            for r in by_slot
        ],
    }
