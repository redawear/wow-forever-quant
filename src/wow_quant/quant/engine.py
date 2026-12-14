"""Deterministic Quant Engine: EV candidate generation, cross-realm regime checks,
versioned recipe NAV, break tests, and open-lot management.
"""

from __future__ import annotations

import datetime
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wow_quant.config import (
    DEFAULT_CONFIG_DIR,
    load_calendar_config,
    load_markets_config,
    load_risk_config,
)
from wow_quant.ledger.db import PortfolioLedger
from wow_quant.quant.orderbook import (
    aggregate_levels,
    find_supply_walls,
    summarize_commodity_book,
    sweep_vwap,
)
from wow_quant.quant.shadow import estimate_p_fill
from wow_quant.storage.store import MarketStore


# Known NPC vendor prices for common craft vials/reagents (copper)
VENDOR_REAGENT_PRICES: dict[int, int] = {
    3371: 5,     # Empty Vial (5c)
    3372: 40,    # Leaded Vial (40c)
    8925: 500,   # Crystal Vial (5s)
    18256: 3000, # Imbued Vial (30s)
    159: 5,      # Refreshing Spring Water
    4399: 200,   # Wooden Stock
    4400: 2000,  # Heavy Stock
}

# Conservative commodity 24h deposit proxy (bps of unit price) when vendor price is unknown
DEFAULT_DEPOSIT_BPS_24H = 30  # 0.30% per 24h listing (verified commodities are typically 0.1%-0.5%)


@dataclass
class TradeCandidate:
    item_id: int
    name: str
    sector: str
    sold_per_day: float
    sale_rate: float
    min_price: int
    robust_floor: int
    anchor_price: int
    entry_vwap: int
    max_buy_price: int
    target_sell: int
    duration_h: int
    recommended_qty: int
    total_cost: int
    p_fill: float
    empirical_samples: int
    expected_hold_days: float
    expected_deposit_copper: int
    ev_unit_copper: int
    ev_total_copper: int
    net_roi: float
    ev_per_gold_day: float
    discount_vs_anchor: float
    cross_realm_regime: str
    pvp_floor: int | None
    eu_floor: int | None
    supply_wall_price: int | None
    recipe_nav_copper: int | None
    flags: list[str] = field(default_factory=list)


@dataclass
class PositionAction:
    lot_id: int
    item_id: int
    name: str
    qty: int
    unit_cost: int
    current_floor: int
    age_days: float
    relist_count: int
    action: str  # 'SELL', 'RELIST', 'FORCE_EXIT', 'HOLD'
    recommended_price: int
    duration_h: int
    reason: str


@dataclass
class EngineOutput:
    run_ts: int
    snapshot_ts: int
    snapshot_age_minutes: float
    session_slot: str
    phase: int
    calibration_mode: bool
    sell_only_mode: bool
    sell_only_reason: str
    cash_copper: int
    inventory_cost_copper: int
    net_worth_copper: int
    deployed_pct: float
    circuit_breaker_mult: float
    candidates: list[TradeCandidate]
    position_actions: list[PositionAction]
    recipe_navs: dict[int, int]
    active_events: list[dict[str, Any]]
    universe_scanned: int
    universe_passed_filters: int


def apply_copper_fingerprint(
    price_copper: int,
    fingerprint: int = 37,
    ceiling_copper: int | None = None,
    floor_copper: int = 100,
) -> int:
    """Adjust the last two copper digits to `fingerprint` (0..99) without breaching bounds."""
    fp = int(fingerprint) % 100
    base = (int(price_copper) // 100) * 100
    cand = base + fp
    if ceiling_copper is not None and cand > ceiling_copper:
        cand -= 100
    if cand < floor_copper:
        min_base = (int(floor_copper) // 100) * 100
        cand = min_base + fp
        if cand < floor_copper:
            cand += 100
    return max(1, cand)


def compute_recipe_nav_map(
    calendar_cfg: dict[str, Any],
    primary_summaries: dict[int, dict[str, Any]],
    as_of_date: str | None = None,
) -> dict[int, int]:
    """Compute craft NAV (copper) for versioned recipe overrides effective on or before `as_of_date`."""
    today = as_of_date or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    latest_by_product: dict[int, dict[str, Any]] = {}
    for rec in calendar_cfg.get("recipe_overrides", []):
        eff = str(rec.get("effective_date", "1970-01-01"))
        if eff > today:
            continue
        pid = int(rec["product_item_id"])
        prev = latest_by_product.get(pid)
        if prev is None or eff >= str(prev.get("effective_date", "")):
            latest_by_product[pid] = rec

    navs: dict[int, int] = {}
    for pid, rec in latest_by_product.items():
        yield_qty = max(1, int(rec.get("yield_qty", 1)))
        total_cost = 0
        valid = True
        for r in rec.get("reagents", []):
            rid = int(r["item_id"])
            rqty = int(r["qty"])
            ah_floor = primary_summaries.get(rid, {}).get("robust_floor", 0)
            vendor_p = VENDOR_REAGENT_PRICES.get(rid, 0)
            if vendor_p > 0 and (ah_floor == 0 or vendor_p < ah_floor):
                unit_p = vendor_p
            elif ah_floor > 0:
                unit_p = ah_floor
            else:
                valid = False
                break
            total_cost += unit_p * rqty
        if valid and total_cost > 0:
            navs[pid] = int(round(total_cost / yield_qty))
    return navs


def classify_cross_realm(
    primary_floor: int,
    anchor_price: int,
    pvp_floor: int | None,
    eu_floor: int | None,
) -> str:
    """Classify local dip vs. synchronized multi-realm drop vs. local premium."""
    refs = [p for p in (pvp_floor, eu_floor) if p and p > 0]
    if not refs or primary_floor <= 0:
        return "NO_REF"

    ref_avg = sum(refs) / len(refs)
    local_vs_ref = primary_floor / ref_avg
    primary_vs_anchor = (primary_floor / anchor_price) if anchor_price > 0 else 1.0
    ref_vs_anchor = (ref_avg / anchor_price) if anchor_price > 0 else 1.0

    if primary_vs_anchor <= 0.90 and ref_vs_anchor <= 0.90 and abs(local_vs_ref - 1.0) <= 0.12:
        return "SYNC_DROP"
    if local_vs_ref <= 0.92 and primary_vs_anchor <= 0.96:
        return "LOCAL_DIP"
    if local_vs_ref >= 1.12:
        return "LOCAL_PREMIUM"
    return "NORMAL"


def active_calendar_events(
    calendar_cfg: dict[str, Any],
    as_of_ts: int | None = None,
    window_past_days: int = 4,
    window_future_days: int = 10,
) -> list[dict[str, Any]]:
    now_dt = datetime.datetime.fromtimestamp(as_of_ts or int(time.time()), datetime.timezone.utc).date()
    out: list[dict[str, Any]] = []
    for ev in calendar_cfg.get("events", []):
        try:
            d = datetime.date.fromisoformat(str(ev["date"]))
        except (KeyError, ValueError):
            continue
        delta = (d - now_dt).days
        if -window_past_days <= delta <= window_future_days:
            item = dict(ev)
            item["days_from_now"] = delta
            out.append(item)
    return sorted(out, key=lambda x: x["days_from_now"])


def evaluate_open_positions(
    ledger: PortfolioLedger,
    items_meta: dict[int, dict[str, Any]],
    primary_summaries: dict[int, dict[str, Any]],
    risk_cfg: dict[str, Any],
    now_ts: int,
) -> list[PositionAction]:
    """Generate SELL / RELIST / FORCE_EXIT / HOLD actions for every open lot."""
    hurdles = risk_cfg.get("trade_hurdles", {})
    max_relists = int(hurdles.get("max_relist_attempts", 2))
    force_exit_days = float(hurdles.get("force_exit_days", 5))
    default_dur = int(hurdles.get("default_duration_hours", 24))
    fp = int(risk_cfg.get("copper_fingerprint", 37))

    actions: list[PositionAction] = []
    for lot in ledger.open_lots_detailed():
        iid = int(lot["item_id"])
        meta = items_meta.get(iid, {})
        name = str(meta.get("name") or f"Item #{iid}")
        qty = int(lot["qty_remaining"])
        unit_cost = int(lot["unit_cost"])
        age_days = max(0.0, (now_ts - int(lot["opened_ts"])) / 86400.0)
        relists = int(lot.get("relist_count") or 0)
        target_sell = int(lot["target_sell"]) if lot.get("target_sell") else int(round(unit_cost * 1.15))

        summary = primary_summaries.get(iid)
        cur_floor = int(summary["robust_floor"]) if summary else unit_cost

        if age_days >= force_exit_days or relists >= max_relists:
            # Force exit slightly under floor to reclaim liquidity
            exit_p = apply_copper_fingerprint(int(round(cur_floor * 0.97)), fp, ceiling_copper=cur_floor)
            actions.append(
                PositionAction(
                    lot_id=int(lot["lot_id"]),
                    item_id=iid,
                    name=name,
                    qty=qty,
                    unit_cost=unit_cost,
                    current_floor=cur_floor,
                    age_days=age_days,
                    relist_count=relists,
                    action="FORCE_EXIT",
                    recommended_price=exit_p,
                    duration_h=12,
                    reason=f"Age {age_days:.1f}d >= {force_exit_days:.0f}d or relists {relists} >= {max_relists}",
                )
            )
            continue

        if lot.get("listed_price") is None:
            # Newly bought lot not yet posted
            list_p = apply_copper_fingerprint(max(target_sell, int(round(cur_floor * 1.02))), fp)
            actions.append(
                PositionAction(
                    lot_id=int(lot["lot_id"]),
                    item_id=iid,
                    name=name,
                    qty=qty,
                    unit_cost=unit_cost,
                    current_floor=cur_floor,
                    age_days=age_days,
                    relist_count=relists,
                    action="SELL",
                    recommended_price=list_p,
                    duration_h=default_dur,
                    reason="Initial post with copper fingerprint",
                )
            )
        elif int(lot["listed_price"]) > int(round(cur_floor * 1.18)):
            # Undercut heavily; relist closer to floor if still profitable or trim
            new_p = apply_copper_fingerprint(max(int(round(unit_cost * 1.06)), cur_floor), fp)
            actions.append(
                PositionAction(
                    lot_id=int(lot["lot_id"]),
                    item_id=iid,
                    name=name,
                    qty=qty,
                    unit_cost=unit_cost,
                    current_floor=cur_floor,
                    age_days=age_days,
                    relist_count=relists,
                    action="RELIST",
                    recommended_price=new_p,
                    duration_h=default_dur,
                    reason="Listed price >18% above live floor; step down on next relist",
                )
            )
        else:
            actions.append(
                PositionAction(
                    lot_id=int(lot["lot_id"]),
                    item_id=iid,
                    name=name,
                    qty=qty,
                    unit_cost=unit_cost,
                    current_floor=cur_floor,
                    age_days=age_days,
                    relist_count=relists,
                    action="HOLD",
                    recommended_price=int(lot["listed_price"]),
                    duration_h=default_dur,
                    reason="Resting within active fill band; let 24h listing work",
                )
            )
    return actions


def run_quant_engine(
    store: MarketStore,
    ledger: PortfolioLedger,
    config_dir: Path = DEFAULT_CONFIG_DIR,
    session_slot: str = "morning",
    cash_override_copper: int | None = None,
    max_candidates: int = 30,
    now_ts: int | None = None,
) -> EngineOutput:
    """Run deterministic L2 microstructure scan & deposit-adjusted EV ranking."""
    markets_cfg = load_markets_config(config_dir)
    risk_cfg = load_risk_config(config_dir)
    calendar_cfg = load_calendar_config(config_dir)

    p = markets_cfg["primary"]
    region = str(p["region"])
    house_id = int(p["house_id"])
    ah_cut = float(p.get("ah_cut", 0.05))

    limits = risk_cfg["limits"]
    hurdles = risk_cfg["trade_hurdles"]
    breakers = risk_cfg.get("circuit_breakers", {})
    phase = int(risk_cfg.get("phase", 0))
    fp = int(risk_cfg.get("copper_fingerprint", 37))

    run_ts = int(now_ts or time.time())
    items_meta = store.get_all_items_meta()
    snap_ts, primary_summaries = store.latest_book_summaries(region, house_id)
    _, raw_books = store.latest_books_bulk(region, house_id)
    rolling = store.rolling_book_stats(region, house_id, days=7, as_of_ts=snap_ts or None)
    tape_48h = store.recent_tape_stats(region, house_id, hours=48, as_of_ts=snap_ts or None)

    # Reference houses for cross-realm checks
    pvp_summaries: dict[int, dict[str, Any]] = {}
    eu_summaries: dict[int, dict[str, Any]] = {}
    for ref in markets_cfg.get("references", []):
        ref_ts, ref_map = store.latest_book_summaries(str(ref["region"]), int(ref["house_id"]))
        if ref_ts > 0 and snap_ts > 0 and abs(snap_ts - ref_ts) <= 6 * 3600:
            if "pvp" in str(ref["name"]).lower():
                pvp_summaries = ref_map
            elif str(ref["region"]).lower() == "eu":
                eu_summaries = ref_map

    # Portfolio capital state
    if cash_override_copper is not None:
        cash_copper = int(cash_override_copper)
        inv_cost_copper = 0
        net_worth_copper = cash_copper
        trading_pnl = 0
        contributed = cash_copper
    elif ledger.is_initialized():
        cap = ledger.capital_summary()
        cash_copper = cap["cash_copper"]
        inv_cost_copper = cap["inventory_cost_copper"]
        net_worth_copper = cap["net_worth_copper"]
        trading_pnl = cap["trading_pnl_copper"]
        contributed = max(1, cap["contributed_copper"])
    else:
        cash_copper = int(risk_cfg.get("starting_cash_copper", 1_500_000))
        inv_cost_copper = 0
        net_worth_copper = cash_copper
        trading_pnl = 0
        contributed = cash_copper

    deployed_pct = (inv_cost_copper / net_worth_copper) if net_worth_copper > 0 else 0.0

    # Circuit breaker check
    drawdown_pct = max(0.0, -trading_pnl / max(1, contributed))
    cb_mult = 1.0
    sell_only_mode = False
    sell_only_reason = ""

    if drawdown_pct >= float(breakers.get("drawdown_pause_buys_pct", 0.10)):
        cb_mult = 0.0
        sell_only_mode = True
        sell_only_reason = f"Drawdown circuit breaker triggered ({drawdown_pct:.1%})"
    elif drawdown_pct >= float(breakers.get("drawdown_halve_pct", 0.05)):
        cb_mult = 0.5

    snap_age_min = ((run_ts - snap_ts) / 60.0) if snap_ts > 0 else 9999.0
    max_age_min = float(limits.get("max_snapshot_age_minutes", 90))
    if snap_ts == 0:
        sell_only_mode = True
        sell_only_reason = "No primary AH snapshots collected yet"
    elif snap_age_min > max_age_min:
        sell_only_mode = True
        sell_only_reason = f"Primary snapshot is {snap_age_min:.0f}m old (> {max_age_min:.0f}m limit)"

    max_sample_hours = max((s["sample_hours"] for s in rolling.values()), default=0)
    calibration_mode = max_sample_hours < 168  # < 7 days of L2 history

    recipe_navs = compute_recipe_nav_map(calendar_cfg, primary_summaries)
    events = active_calendar_events(calendar_cfg, as_of_ts=run_ts)
    pos_actions = evaluate_open_positions(ledger, items_meta, primary_summaries, risk_cfg, run_ts)

    # Open inventory exposure by item and sector
    open_inv = ledger.open_inventory() if cash_override_copper is None else []
    open_item_ids = {int(r["item_id"]) for r in open_inv}
    open_sector_exposure: dict[str, int] = defaultdict(int)
    for r in open_inv:
        iid = int(r["item_id"])
        sec = str(items_meta.get(iid, {}).get("sub") or items_meta.get(iid, {}).get("cls") or "Other")
        open_sector_exposure[sec] += int(r["qty"]) * int(r["avg_cost"])

    # Capital budgets
    max_deployed_copper = int(round(net_worth_copper * float(limits["max_deployed_pct"]) * cb_mult))
    min_cash_copper = int(round(net_worth_copper * float(limits["min_cash_reserve_pct"])))
    available_buy_budget = max(0, min(max_deployed_copper - inv_cost_copper, cash_copper - min_cash_copper))
    max_item_copper = int(round(net_worth_copper * float(limits["max_item_exposure_pct"]) * cb_mult))
    max_sector_copper = int(round(net_worth_copper * float(limits["max_sector_exposure_pct"]) * cb_mult))
    max_vol_share = float(limits.get("max_daily_volume_share", 0.10))

    min_spd = float(hurdles.get("min_sold_per_day", 200))
    min_unit_p = int(hurdles.get("min_unit_price_copper", 500))
    min_roi = float(hurdles.get("min_expected_net_return", 0.10))
    min_p_fill = float(hurdles.get("min_fill_probability", 0.60))
    default_dur = int(hurdles.get("default_duration_hours", 24))
    max_relists = int(hurdles.get("max_relist_attempts", 2))

    # Candidate evaluation loop
    candidates: list[TradeCandidate] = []
    universe_scanned = 0
    universe_passed = 0

    for iid, summary in primary_summaries.items():
        meta = items_meta.get(iid)
        if not meta:
            continue
        spd = float(meta["sold_per_day"])
        floor = int(summary["robust_floor"])
        if spd < min_spd or floor < min_unit_p:
            continue
        universe_scanned += 1

        # Avoid non-tradeable or gear-like expensive deposits in Phases 0-1
        if phase <= 1 and floor > 500_000:  # > 50g/unit too concentrated for 150g bankroll
            continue
        if max_item_copper <= 0 or floor > max_item_copper:
            continue

        pairs = raw_books.get(iid)
        if not pairs:
            continue
        levels = aggregate_levels(pairs)
        if not levels:
            continue

        hist = rolling.get(iid, {})
        sample_hours = int(hist.get("sample_hours", 0))
        sample_days = int(hist.get("sample_days", 0))
        umbral_mkt = int(meta.get("umbral_mkt") or 0)
        p15 = int(summary["p15_price"])
        median_p = int(summary["median_price"])

        # Anchor fair value: smoothly blend local 7d rolling median with Umbral market prior
        hist_weight = min(1.0, sample_hours / 72.0) if sample_hours > 0 else 0.0
        hist_med = int(hist.get("med_floor") or 0)
        if hist_med > 0 and umbral_mkt > 0:
            anchor_price = int(round(hist_weight * hist_med + (1.0 - hist_weight) * umbral_mkt))
        elif hist_med > 0:
            anchor_price = hist_med
        elif umbral_mkt > 0:
            anchor_price = umbral_mkt
        else:
            anchor_price = p15

        # Guard against stale Umbral spikes: cap anchor at min(1.6 * robust_floor, 1.15 * median)
        anchor_price = min(anchor_price, int(round(floor * 1.60)), int(round(max(median_p, floor) * 1.15)))
        if anchor_price <= 0:
            continue

        # Break test (falling knife protection once >= 3 days of L2 history exists)
        flags: list[str] = []
        if sample_days >= 3:
            min_7d = int(hist.get("min_floor") or 0)
            mean_qty = float(hist.get("mean_qty") or 0.0)
            tape = tape_48h.get(iid, {})
            sold_48h = int(tape.get("sold_est", 0)) + int(tape.get("partial_sold", 0))
            if min_7d > 0 and floor <= int(round(min_7d * 1.01)) and summary["total_qty"] > mean_qty * 1.8:
                continue  # Structural breakdown
            if mean_qty > 0 and summary["total_qty"] > mean_qty * 2.5 and sold_48h < spd:
                continue  # Supply flood without matching absorption

        # Cross-realm regime check
        pvp_floor = pvp_summaries.get(iid, {}).get("robust_floor")
        eu_floor = eu_summaries.get(iid, {}).get("robust_floor")
        regime = classify_cross_realm(floor, anchor_price, pvp_floor, eu_floor)
        if regime == "LOCAL_PREMIUM":
            flags.append("LOCAL_PREMIUM")
            continue  # Never buy when locally overpriced vs reference realms
        if regime == "SYNC_DROP":
            flags.append("SYNC_DROP")
        elif regime == "LOCAL_DIP":
            flags.append("LOCAL_DIP")

        # Supply walls: never target a sell price above a major wall
        walls = find_supply_walls(levels, sold_per_day=spd, min_day_share=0.25)
        wall_above = next((w[0].unit_price for w in walls if w[0].unit_price > floor), None)

        # Recipe NAV check
        nav_copper = recipe_navs.get(iid)
        if nav_copper is not None:
            if floor < nav_copper * 0.95:
                flags.append("BELOW_RECIPE_NAV")
            elif floor > nav_copper * 1.25:
                flags.append("ABOVE_RECIPE_NAV")

        # Determine executable quantity under item & daily-volume caps
        max_qty_by_cap = max_item_copper // max(1, floor)
        max_qty_by_vol = max(1, int(spd * max_vol_share))
        target_qty = min(max_qty_by_cap, max_qty_by_vol)
        if target_qty <= 0:
            continue

        # Lag-buffered sweep VWAP (skip cheapest 5% of daily sales)
        skip_units = max(1, int(round(spd * 0.05)))
        sweep = sweep_vwap(levels, target_qty, skip_cheapest_units=skip_units)
        if not sweep or sweep.filled_qty <= 0:
            continue
        # Shrink qty if total cost exceeded per-item cap due to thin book slippage
        if sweep.total_cost > max_item_copper and sweep.vwap > 0:
            shrunk_qty = max_item_copper // sweep.vwap
            if shrunk_qty <= 0:
                continue
            sweep = sweep_vwap(levels, shrunk_qty, skip_cheapest_units=skip_units)
            if not sweep or sweep.filled_qty <= 0:
                continue

        entry_vwap = sweep.vwap
        qty = sweep.filled_qty
        discount_vs_anchor = (anchor_price - entry_vwap) / anchor_price if anchor_price > 0 else 0.0

        # Evaluate candidate target sell levels & pick highest deposit-adjusted EV/gold-day
        # Ceiling: anchor * 1.05, and strictly below any major supply wall
        sell_ceiling = int(round(anchor_price * 1.05))
        if wall_above is not None:
            sell_ceiling = min(sell_ceiling, wall_above - 100)
        if sell_ceiling <= entry_vwap:
            continue

        best_choice: tuple[float, int, float, int, int, int, float, float, int] | None = None
        for offset_pct in (0.08, 0.12, 0.16, 0.22):
            raw_sell = min(sell_ceiling, int(round(entry_vwap * (1.0 + offset_pct))))
            if raw_sell <= entry_vwap:
                continue
            target_sell = apply_copper_fingerprint(
                raw_sell,
                fingerprint=fp,
                ceiling_copper=sell_ceiling,
                floor_copper=entry_vwap + 100,
            )
            if target_sell <= entry_vwap:
                continue

            # Offset relative to current live robust floor for Shadow Fill Surface lookup
            offset_bps = int(round(((target_sell - floor) / max(1, floor)) * 10000))
            fill_est = estimate_p_fill(
                store,
                region,
                house_id,
                offset_bps=offset_bps,
                duration_h=default_dur,
                slot=session_slot,
                item_sale_rate=float(meta["sale_rate"]),
            )
            p_fill = fill_est.p_fill
            if p_fill < min_p_fill:
                continue

            # Expected deposit over 1 initial listing + expected relists on non-fill
            single_deposit_unit = max(1, int(round(target_sell * (DEFAULT_DEPOSIT_BPS_24H / 10000.0))))
            exp_listings = 1.0 + (1.0 - p_fill) * min(max_relists, 1.5)
            exp_deposit_unit = int(round(single_deposit_unit * exp_listings))

            # Fallback exit if unfilled after relists: liquidate at -5% below entry VWAP after 5% AH cut
            s_exit_net = int(round(entry_vwap * 0.95 * (1.0 - ah_cut)))
            s_fill_net = int(round(target_sell * (1.0 - ah_cut)))

            ev_unit = int(round(p_fill * s_fill_net + (1.0 - p_fill) * s_exit_net - entry_vwap - exp_deposit_unit))
            net_roi = ev_unit / entry_vwap
            if net_roi < min_roi:
                continue

            exp_hold_days = max(0.5, (fill_est.expected_hours / 24.0) * p_fill + (1.0 - p_fill) * 3.0)
            ev_per_g_day = net_roi / exp_hold_days

            if best_choice is None or ev_per_g_day > best_choice[0]:
                best_choice = (
                    ev_per_g_day,
                    target_sell,
                    p_fill,
                    fill_est.empirical_total,
                    exp_deposit_unit * qty,
                    ev_unit,
                    net_roi,
                    exp_hold_days,
                    offset_bps,
                )

        if best_choice is None:
            continue

        universe_passed += 1
        (
            ev_per_g_day,
            target_sell,
            p_fill,
            emp_n,
            exp_dep_total,
            ev_unit,
            net_roi,
            exp_hold_days,
            _offset_bps,
        ) = best_choice

        sector = str(meta.get("sub") or meta.get("cls") or "Other")
        if iid in open_item_ids:
            flags.append("ALREADY_HELD")
        if calibration_mode:
            flags.append("CALIBRATION_PRIOR")

        candidates.append(
            TradeCandidate(
                item_id=iid,
                name=str(meta["name"]),
                sector=sector,
                sold_per_day=spd,
                sale_rate=float(meta["sale_rate"]),
                min_price=int(summary["min_price"]),
                robust_floor=floor,
                anchor_price=anchor_price,
                entry_vwap=entry_vwap,
                max_buy_price=sweep.max_unit_price,
                target_sell=target_sell,
                duration_h=default_dur,
                recommended_qty=qty,
                total_cost=sweep.total_cost,
                p_fill=p_fill,
                empirical_samples=emp_n,
                expected_hold_days=exp_hold_days,
                expected_deposit_copper=exp_dep_total,
                ev_unit_copper=ev_unit,
                ev_total_copper=ev_unit * qty,
                net_roi=net_roi,
                ev_per_gold_day=ev_per_g_day,
                discount_vs_anchor=discount_vs_anchor,
                cross_realm_regime=regime,
                pvp_floor=int(pvp_floor) if pvp_floor else None,
                eu_floor=int(eu_floor) if eu_floor else None,
                supply_wall_price=wall_above,
                recipe_nav_copper=nav_copper,
                flags=flags,
            )
        )

    # Rank by EV per gold-day descending
    candidates.sort(key=lambda c: (c.ev_per_gold_day, c.ev_total_copper), reverse=True)

    # Portfolio-level allocation filter (respecting sector caps & open position slots)
    selected: list[TradeCandidate] = []
    used_budget = 0
    sector_used = dict(open_sector_exposure)
    max_positions = int(limits.get("max_open_positions", 6))
    open_slots_left = max(0, max_positions - len(open_item_ids))

    for cand in candidates:
        if len(selected) >= max_candidates:
            break
        # Keep top candidates visible for overlay/inspection, but tag budget constraints cleanly
        if cand.item_id in open_item_ids:
            continue
        sec_rem = max_sector_copper - sector_used.get(cand.sector, 0)
        budget_rem = available_buy_budget - used_budget
        if sell_only_mode or len(selected) >= open_slots_left or sec_rem <= 0 or budget_rem <= 0:
            # Still include up to max_candidates for overlay research, marked WATCHLIST
            if len(selected) < max_candidates:
                cand.flags.append("WATCHLIST_CAP")
                selected.append(cand)
            continue

        allowed_cost = min(cand.total_cost, sec_rem, budget_rem)
        if allowed_cost < cand.entry_vwap:
            cand.flags.append("WATCHLIST_CAP")
            selected.append(cand)
            continue

        if allowed_cost < cand.total_cost:
            new_qty = max(1, allowed_cost // cand.entry_vwap)
            cand.recommended_qty = new_qty
            cand.total_cost = new_qty * cand.entry_vwap
            cand.ev_total_copper = cand.ev_unit_copper * new_qty

        used_budget += cand.total_cost
        sector_used[cand.sector] = sector_used.get(cand.sector, 0) + cand.total_cost
        selected.append(cand)

    return EngineOutput(
        run_ts=run_ts,
        snapshot_ts=snap_ts,
        snapshot_age_minutes=snap_age_min,
        session_slot=session_slot,
        phase=phase,
        calibration_mode=calibration_mode,
        sell_only_mode=sell_only_mode,
        sell_only_reason=sell_only_reason,
        cash_copper=cash_copper,
        inventory_cost_copper=inv_cost_copper,
        net_worth_copper=net_worth_copper,
        deployed_pct=deployed_pct,
        circuit_breaker_mult=cb_mult,
        candidates=selected,
        position_actions=pos_actions,
        recipe_navs=recipe_navs,
        active_events=events,
        universe_scanned=universe_scanned,
        universe_passed_filters=universe_passed,
    )
