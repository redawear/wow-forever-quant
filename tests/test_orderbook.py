"""Unit tests for deterministic Level-2 order-book microstructure math."""

from wow_quant.quant.orderbook import (
    aggregate_levels,
    compute_id_diff_tape,
    find_supply_walls,
    summarize_commodity_book,
    sweep_vwap,
)


def test_sweep_vwap_and_lag_skip():
    levels = aggregate_levels([(500, 10), (700, 30), (900, 60), (1200, 500)])
    res = sweep_vwap(levels, 100)
    assert res is not None
    assert res.filled_qty == 100
    assert res.total_cost == 10 * 500 + 30 * 700 + 60 * 900
    assert res.vwap == 800

    # Skip cheapest 10 bait units
    res_skip = sweep_vwap(levels, 30, skip_cheapest_units=10)
    assert res_skip is not None
    assert res_skip.vwap == 700
    assert res_skip.max_unit_price == 700


def test_summarize_commodity_book_and_walls():
    rows = [(1000, 5), (1200, 50), (1250, 200), (1500, 400)]
    summary = summarize_commodity_book(8170, rows, sold_per_day=500.0)
    assert summary is not None
    assert summary.min_price == 1000
    # 10% of 500 = 50 units -> cumulative reaches 55 at 1200
    assert summary.robust_floor == 1200
    assert summary.total_qty == 655
    assert summary.depth_5pct == 5

    levels = aggregate_levels(rows)
    walls = find_supply_walls(levels, sold_per_day=500.0, min_day_share=0.25)
    assert len(walls) == 2
    assert walls[0][0].unit_price == 1250
    assert walls[1][0].unit_price == 1500


def test_id_diff_tape_classification():
    prev = {
        1: (1000, 20, "LONG"),   # partial fill -> 5 left
        2: (1000, 10, "LONG"),   # disappeared at floor -> sold
        3: (1800, 15, "SHORT"),  # disappeared far above floor on SHORT -> expired
        4: (1300, 25, "LONG"),   # same qty reposted cheaper -> cancelled
    }
    curr = {
        1: (1000, 5, "LONG"),
        5: (950, 25, "LONG"),    # new undercut of qty 25
    }
    partial, sold, expired, cancelled, new_u, undercut_u = compute_id_diff_tape(
        prev, curr, prev_floor=1000
    )
    assert partial == 15
    assert sold == 10
    assert expired == 15
    assert cancelled == 25
    assert new_u == 25
    assert undercut_u == 25
