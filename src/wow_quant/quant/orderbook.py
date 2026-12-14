"""Deterministic Level-2 order-book microstructure calculations (integer copper)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class PriceLevel:
    unit_price: int  # copper
    quantity: int
    auction_count: int


@dataclass(frozen=True)
class SweepResult:
    requested_qty: int
    filled_qty: int
    total_cost: int
    vwap: int
    max_unit_price: int


@dataclass(frozen=True)
class BookSummary:
    item_id: int
    min_price: int
    robust_floor: int
    p15_price: int
    median_price: int
    vwap_10: int | None
    vwap_50: int | None
    vwap_100: int | None
    depth_5pct: int
    total_qty: int
    auction_count: int
    level_count: int


@dataclass(frozen=True)
class TapeDiff:
    item_id: int
    prev_qty: int
    curr_qty: int
    partial_sold_units: int
    sold_units_est: int
    expired_units_est: int
    cancelled_units_est: int
    new_units: int
    undercut_units: int


def aggregate_levels(rows: Iterable[tuple[int, int]]) -> list[PriceLevel]:
    """Aggregate (unit_price, quantity) pairs into sorted ascending price levels."""
    qty_by_price: dict[int, int] = defaultdict(int)
    cnt_by_price: dict[int, int] = defaultdict(int)
    for price, qty in rows:
        if price <= 0 or qty <= 0:
            continue
        qty_by_price[price] += qty
        cnt_by_price[price] += 1
    return [
        PriceLevel(unit_price=p, quantity=qty_by_price[p], auction_count=cnt_by_price[p])
        for p in sorted(qty_by_price)
    ]


def sweep_vwap(
    levels: list[PriceLevel],
    target_qty: int,
    skip_cheapest_units: int = 0,
) -> SweepResult | None:
    """Compute exact cost & VWAP to sweep `target_qty` units, optionally skipping bait units."""
    if target_qty <= 0 or not levels:
        return None

    skipped = 0
    remaining = target_qty
    total_cost = 0
    max_price = 0

    for lvl in levels:
        avail = lvl.quantity
        if skipped < skip_cheapest_units:
            to_skip = min(avail, skip_cheapest_units - skipped)
            avail -= to_skip
            skipped += to_skip
        if avail <= 0:
            continue

        take = min(avail, remaining)
        total_cost += take * lvl.unit_price
        max_price = lvl.unit_price
        remaining -= take
        if remaining == 0:
            break

    filled = target_qty - remaining
    if filled == 0:
        return None
    return SweepResult(
        requested_qty=target_qty,
        filled_qty=filled,
        total_cost=total_cost,
        vwap=round(total_cost / filled),
        max_unit_price=max_price,
    )


def weighted_quantile(levels: list[PriceLevel], q: float) -> int:
    """Unit-weighted price quantile (0.0 .. 1.0)."""
    total = sum(lvl.quantity for lvl in levels)
    if total == 0:
        return 0
    threshold = max(1, int(total * q))
    cum = 0
    for lvl in levels:
        cum += lvl.quantity
        if cum >= threshold:
            return lvl.unit_price
    return levels[-1].unit_price


def cheapest_pct_vwap(levels: list[PriceLevel], pct: float = 0.15) -> int:
    """Quantity-weighted average price of the cheapest `pct` of listed units."""
    total = sum(lvl.quantity for lvl in levels)
    if total == 0:
        return 0
    target = max(1, int(round(total * pct)))
    res = sweep_vwap(levels, target)
    return res.vwap if res else levels[0].unit_price


def summarize_commodity_book(
    item_id: int,
    rows: Iterable[tuple[int, int]],
    sold_per_day: float = 0.0,
) -> BookSummary | None:
    """Compute Level-2 book summary for one commodity item."""
    levels = aggregate_levels(rows)
    if not levels:
        return None

    total_qty = sum(lvl.quantity for lvl in levels)
    auction_count = sum(lvl.auction_count for lvl in levels)
    min_price = levels[0].unit_price

    # Robust floor: price where cumulative units reach 10% of daily sales (or 5% of book if unknown)
    floor_units = max(1, int(round(sold_per_day * 0.10))) if sold_per_day > 0 else max(1, int(total_qty * 0.05))
    cum = 0
    robust_floor = min_price
    for lvl in levels:
        cum += lvl.quantity
        if cum >= floor_units:
            robust_floor = lvl.unit_price
            break

    p15 = cheapest_pct_vwap(levels, 0.15)
    median = weighted_quantile(levels, 0.50)

    depth_cap = int(min_price * 1.05)
    depth_5pct = sum(lvl.quantity for lvl in levels if lvl.unit_price <= depth_cap)

    s10 = sweep_vwap(levels, 10)
    s50 = sweep_vwap(levels, 50)
    s100 = sweep_vwap(levels, 100)

    return BookSummary(
        item_id=item_id,
        min_price=min_price,
        robust_floor=robust_floor,
        p15_price=p15,
        median_price=median,
        vwap_10=s10.vwap if s10 and s10.filled_qty == 10 else None,
        vwap_50=s50.vwap if s50 and s50.filled_qty == 50 else None,
        vwap_100=s100.vwap if s100 and s100.filled_qty == 100 else None,
        depth_5pct=depth_5pct,
        total_qty=total_qty,
        auction_count=auction_count,
        level_count=len(levels),
    )


def find_supply_walls(
    levels: list[PriceLevel],
    sold_per_day: float,
    min_day_share: float = 0.25,
) -> list[tuple[PriceLevel, float]]:
    """Return price levels whose single-level quantity is >= `min_day_share` of daily sales."""
    if sold_per_day <= 0:
        return []
    walls: list[tuple[PriceLevel, float]] = []
    for lvl in levels:
        share = lvl.quantity / sold_per_day
        if share >= min_day_share:
            walls.append((lvl, share))
    return walls


def compute_id_diff_tape(
    prev_auctions: dict[int, tuple[int, int, str]],
    curr_auctions: dict[int, tuple[int, int, str]],
    prev_floor: int,
    sale_tolerance: float = 0.15,
) -> tuple[int, int, int, int, int, int]:
    """Diff two snapshots of one commodity item: {auction_id: (unit_price, qty, time_left)}.

    Returns:
        (partial_sold, sold_est, expired_est, cancelled_est, new_units, undercut_units)
    """
    partial_sold = 0
    sold_est = 0
    expired_est = 0
    cancelled_est = 0
    new_units = 0
    undercut_units = 0

    sale_ceiling = int(prev_floor * (1.0 + sale_tolerance)) if prev_floor > 0 else 0

    # Track newly added (qty -> min price) to help spot obvious cancel-and-repost
    added_by_qty: dict[int, list[int]] = defaultdict(list)
    for aid, (p, q, _tl) in curr_auctions.items():
        if aid not in prev_auctions:
            new_units += q
            added_by_qty[q].append(p)
            if prev_floor > 0 and p < prev_floor:
                undercut_units += q

    for aid, (p, q, tl) in prev_auctions.items():
        if aid in curr_auctions:
            _cp, cq, _ctl = curr_auctions[aid]
            if cq < q:
                # Partial commodity depletion is direct evidence of buyer fills
                partial_sold += q - cq
            continue

        # Auction disappeared
        if tl == "SHORT":
            # Could have expired; only credit as sale if priced at/below floor
            if prev_floor > 0 and p <= prev_floor:
                sold_est += q
            else:
                expired_est += q
        else:
            # Check for obvious cancel-and-repost of identical qty at a lower price
            matching_new = added_by_qty.get(q)
            if matching_new and any(np < p for np in matching_new):
                cancelled_est += q
            elif sale_ceiling == 0 or p <= sale_ceiling:
                sold_est += q
            else:
                cancelled_est += q

    return partial_sold, sold_est, expired_est, cancelled_est, new_units, undercut_units


def format_copper(copper: int | None) -> str:
    if copper is None:
        return "—"
    sign = "-" if copper < 0 else ""
    v = abs(int(copper))
    g, rem = divmod(v, 10000)
    s, c = divmod(rem, 100)
    if g > 0:
        return f"{sign}{g}g {s:02d}s {c:02d}c"
    if s > 0:
        return f"{sign}{s}s {c:02d}c"
    return f"{sign}{c}c"
