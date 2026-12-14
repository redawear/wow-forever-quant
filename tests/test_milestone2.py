"""Unit tests for Milestone 2: Shadow Fill Surface, Quant Engine, LLM Overlay, Brief, and Ledger."""

from __future__ import annotations

import datetime
from pathlib import Path

from wow_quant.brief.renderer import build_auctionator_import_string
from wow_quant.ledger.db import PortfolioLedger
from wow_quant.llm.overlay import (
    CandidateDecision,
    run_analyst_overlay,
    validate_overlay_payload,
)
from wow_quant.quant.engine import (
    EngineOutput,
    TradeCandidate,
    apply_copper_fingerprint,
    classify_cross_realm,
    compute_recipe_nav_map,
    evaluate_open_positions,
)
from wow_quant.quant.shadow import (
    classify_session_slot,
    estimate_p_fill,
    place_shadow_orders,
    settle_shadow_orders,
)
from wow_quant.storage.store import MarketStore


def test_copper_fingerprint_bounds() -> None:
    assert apply_copper_fingerprint(14580, 37) == 14537
    assert apply_copper_fingerprint(14580, 37, ceiling_copper=14520) == 14437
    assert apply_copper_fingerprint(520, 37, floor_copper=550) == 637


def test_recipe_nav_major_mana_override() -> None:
    cal = {
        "recipe_overrides": [
            {
                "effective_date": "2026-12-11",
                "product_item_id": 13444,
                "yield_qty": 1,
                "reagents": [
                    {"item_id": 13463, "qty": 2},  # Dreamfoil
                    {"item_id": 13467, "qty": 1},  # Icecap
                    {"item_id": 8925, "qty": 1},   # Crystal Vial (500c vendor)
                ],
            }
        ]
    }
    summaries = {
        13463: {"robust_floor": 7500},  # 75s
        13467: {"robust_floor": 9000},  # 90s
        8925: {"robust_floor": 800},    # AH 8s > vendor 5s -> uses vendor 5s
    }
    navs = compute_recipe_nav_map(cal, summaries, as_of_date="2026-12-14")
    assert navs[13444] == 2 * 7500 + 9000 + 500


def test_cross_realm_regime_classification() -> None:
    assert classify_cross_realm(8000, 10000, pvp_floor=9800, eu_floor=10100) == "LOCAL_DIP"
    assert classify_cross_realm(8000, 10000, pvp_floor=8100, eu_floor=7900) == "SYNC_DROP"
    assert classify_cross_realm(12000, 10000, pvp_floor=10000, eu_floor=10100) == "LOCAL_PREMIUM"
    assert classify_cross_realm(9900, 10000, pvp_floor=10000, eu_floor=9800) == "NORMAL"


def test_shadow_placement_and_settlement(tmp_path: Path) -> None:
    ts0 = int(datetime.datetime(2026, 12, 14, 15, 30, tzinfo=datetime.timezone.utc).timestamp())
    ts1 = ts0 + 3600
    ts_exp = ts0 + 25 * 3600

    assert classify_session_slot(ts0) == "morning"
    assert classify_session_slot(
        int(datetime.datetime(2026, 12, 14, 7, 10, tzinfo=datetime.timezone.utc).timestamp())
    ) == "late_night"

    with MarketStore(tmp_path) as store:
        store.upsert_items_meta([
            {
                "item_id": 13463,
                "name": "Dreamfoil",
                "quality": 1,
                "cls": "Trade Goods",
                "sub": "Herb",
                "ilvl": 50,
                "sold_per_day": 500.0,
                "sale_rate": 0.45,
                "avg_sale": 8000,
                "umbral_mkt": 8000,
                "updated_ts": ts0,
            }
        ])
        store.con.execute(
            """
            INSERT INTO book_hourly VALUES
            ('us', 111, ?, 13463, 7500, 7500, 7600, 8000, 7500, 7500, 7600, 100, 500, 20, 5)
            """,
            [ts0],
        )
        placed = place_shadow_orders(store, "us", 111, ts0)
        assert placed == 14  # 7 offsets * 2 durations

        # Next hour: floor jumps to 8000 (+6.67%) -> offsets -2%, 0%, +3%, +6% should fill!
        store.con.execute(
            """
            INSERT INTO book_hourly VALUES
            ('us', 111, ?, 13463, 8000, 8000, 8100, 8500, 8000, 8000, 8100, 100, 400, 18, 5)
            """,
            [ts1],
        )
        filled, expired = settle_shadow_orders(store, "us", 111, ts1)
        assert filled == 8  # 4 offsets (-200, 0, 300, 600) * 2 durations
        assert expired == 0

        # 25h later at low floor -> remaining 24h orders expire (3 offsets: 1000, 1500, 2500)
        store.con.execute(
            """
            INSERT INTO book_hourly VALUES
            ('us', 111, ?, 13463, 7400, 7400, 7500, 7900, 7400, 7400, 7500, 100, 600, 25, 5)
            """,
            [ts_exp],
        )
        filled2, expired2 = settle_shadow_orders(store, "us", 111, ts_exp)
        assert filled2 == 0
        assert expired2 == 3

        est = estimate_p_fill(store, "us", 111, offset_bps=300, duration_h=24, slot="morning", item_sale_rate=0.45)
        assert est.empirical_fills == 1
        assert est.empirical_total == 1
        assert est.p_fill > est.prior_p_fill


def test_overlay_schema_guardrails_and_local_rules() -> None:
    raw_untrusted = {
        "decisions": [
            {"item_id": 100, "action": "reduce", "multiplier": 1.75, "reason_code": "HACK", "rationale": "upsize!"},
            {"item_id": 999999, "action": "ok", "multiplier": 1.0, "reason_code": "INVENTED", "rationale": "new buy"},
            {"item_id": 200, "action": "veto", "multiplier": 0.5, "reason_code": "SUPPLY", "rationale": "crate"},
        ]
    }
    decs, _news, warns = validate_overlay_payload(
        raw_untrusted,
        allowed_item_ids={100, 200},
        allowed_multipliers=(0.0, 0.25, 0.5, 0.75, 1.0),
    )
    assert 999999 not in decs
    assert decs[100].multiplier == 1.0  # Snapped down from 1.75 to max allowed 1.0
    assert decs[200].multiplier == 0.0  # Veto forces 0.0
    assert any("Blocked invented item_id 999999" in w for w in warns)

    run_ts = int(datetime.datetime(2026, 12, 15, 15, 0, tzinfo=datetime.timezone.utc).timestamp())
    cands = [
        TradeCandidate(
            item_id=248820, name="Death Lotus", sector="Herb", sold_per_day=300, sale_rate=0.4,
            min_price=50000, robust_floor=50000, anchor_price=65000, entry_vwap=51000, max_buy_price=52000,
            target_sell=60037, duration_h=24, recommended_qty=2, total_cost=102000, p_fill=0.7,
            empirical_samples=0, expected_hold_days=1.2, expected_deposit_copper=400, ev_unit_copper=5000,
            ev_total_copper=10000, net_roi=0.10, ev_per_gold_day=0.08, discount_vs_anchor=0.2,
            cross_realm_regime="NORMAL", pvp_floor=50000, eu_floor=50000, supply_wall_price=None,
            recipe_nav_copper=None, flags=[],
        ),
        TradeCandidate(
            item_id=6889, name="Small Egg", sector="Meat", sold_per_day=800, sale_rate=0.5,
            min_price=1000, robust_floor=1000, anchor_price=1500, entry_vwap=1050, max_buy_price=1100,
            target_sell=1337, duration_h=24, recommended_qty=20, total_cost=21000, p_fill=0.7,
            empirical_samples=0, expected_hold_days=1.0, expected_deposit_copper=100, ev_unit_copper=150,
            ev_total_copper=3000, net_roi=0.14, ev_per_gold_day=0.14, discount_vs_anchor=0.3,
            cross_realm_regime="LOCAL_DIP", pvp_floor=1200, eu_floor=1200, supply_wall_price=None,
            recipe_nav_copper=None, flags=[],
        ),
        TradeCandidate(
            item_id=13463, name="Dreamfoil", sector="Herb", sold_per_day=1200, sale_rate=0.5,
            min_price=7000, robust_floor=7000, anchor_price=8500, entry_vwap=7200, max_buy_price=7400,
            target_sell=8337, duration_h=24, recommended_qty=10, total_cost=72000, p_fill=0.75,
            empirical_samples=0, expected_hold_days=1.0, expected_deposit_copper=250, ev_unit_copper=700,
            ev_total_copper=7000, net_roi=0.10, ev_per_gold_day=0.10, discount_vs_anchor=0.15,
            cross_realm_regime="SYNC_DROP", pvp_floor=7000, eu_floor=7000, supply_wall_price=None,
            recipe_nav_copper=None, flags=[],
        ),
    ]
    eng = EngineOutput(
        run_ts=run_ts, snapshot_ts=run_ts - 600, snapshot_age_minutes=10.0, session_slot="morning",
        phase=0, calibration_mode=True, sell_only_mode=False, sell_only_reason="",
        cash_copper=1_500_000, inventory_cost_copper=0, net_worth_copper=1_500_000, deployed_pct=0.0,
        circuit_breaker_mult=1.0, candidates=cands, position_actions=[], recipe_navs={}, active_events=[],
        universe_scanned=100, universe_passed_filters=3,
    )
    res = run_analyst_overlay(eng, recent_news=[], risk_cfg={"llm_overlay": {"enabled": True}})
    assert res.decisions[248820].action == "veto"
    assert res.decisions[6889].action == "veto"
    assert res.decisions[13463].action == "reduce"
    assert res.decisions[13463].multiplier == 0.5

    imp = build_auctionator_import_string(
        "WQ Test",
        [(cands[2], res.decisions[13463], 5), (cands[0], res.decisions[248820], 0)],
    )
    assert imp == 'WQ Test^"Dreamfoil";;;;;;0;7400'


def test_ledger_fifo_and_position_actions(tmp_path: Path) -> None:
    with PortfolioLedger(tmp_path) as ledger:
        ledger.init_cash(1_500_000)  # 150g
        ledger.record_farm_deposit(200_000)  # +20g farming (should NOT count as trading profit)
        lot_id = ledger.record_buy(13463, 10, 7000, target_sell=8537)
        cap = ledger.capital_summary()
        assert cap["cash_copper"] == 1_630_000
        assert cap["inventory_cost_copper"] == 70_000
        assert cap["trading_pnl_copper"] == 0

        # Evaluate open position immediately -> SELL
        actions = evaluate_open_positions(
            ledger,
            items_meta={13463: {"name": "Dreamfoil"}},
            primary_summaries={13463: {"robust_floor": 7500}},
            risk_cfg={"trade_hurdles": {"force_exit_days": 5, "max_relist_attempts": 2}, "copper_fingerprint": 37},
            now_ts=int(datetime.datetime.now(datetime.timezone.utc).timestamp()),
        )
        assert len(actions) == 1
        assert actions[0].lot_id == lot_id
        assert actions[0].action == "SELL"
        assert actions[0].recommended_price % 100 == 37

        # Sell half at 9000g -> net 95% = 42,750c on 35,000c cost -> +7,750c trading PnL
        net = ledger.record_sell(13463, 5, 9000, ah_cut=0.05)
        assert net == 42_750
        cap2 = ledger.capital_summary()
        assert cap2["trading_pnl_copper"] == 7_750
