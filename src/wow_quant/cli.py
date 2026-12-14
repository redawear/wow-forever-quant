"""CLI entry point for wow-forever-quant (`wq`)."""

from __future__ import annotations

import argparse
import datetime
from pathlib import Path

from rich.console import Console
from rich.table import Table

from wow_quant import __version__
from wow_quant.brief.renderer import (
    print_brief_console,
    render_brief_markdown,
    save_brief_markdown,
)
from wow_quant.collectors.blizzard import BlizzardClient
from wow_quant.collectors.news import fetch_blizzard_news
from wow_quant.collectors.umbral import fetch_items_metadata
from wow_quant.config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_DATA_DIR,
    get_house_targets,
    load_blizzard_credentials,
    load_markets_config,
    load_risk_config,
)
from wow_quant.ledger.db import PortfolioLedger
from wow_quant.llm.overlay import apply_overlay_to_candidates, run_analyst_overlay
from wow_quant.quant.engine import run_quant_engine
from wow_quant.quant.orderbook import (
    aggregate_levels,
    find_supply_walls,
    format_copper,
    summarize_commodity_book,
    sweep_vwap,
)
from wow_quant.quant.shadow import shadow_status_report, sync_shadow_surface
from wow_quant.storage.store import MarketStore


console = Console()


def _gold_to_copper(gold_value: float) -> int:
    return int(round(float(gold_value) * 10000))


def cmd_sync_meta(data_dir: Path, config_dir: Path) -> None:
    cfg = load_markets_config(config_dir)
    p = cfg["primary"]
    console.print("[cyan]Fetching item names & TSM priors from Umbral Market...[/cyan]")
    rows = fetch_items_metadata(
        region=p["region"],
        ruleset_slug=p["ruleset_slug"],
        faction=p["faction"],
    )
    with MarketStore(data_dir) as store:
        n = store.upsert_items_meta(rows)
    console.print(f"[green]Synced {n:,} items[/green] (Data by Umbral Market: https://umbralmarket.com/forever)")


def cmd_collect(
    data_dir: Path,
    config_dir: Path,
    primary_only: bool = False,
    with_news: bool = False,
    skip_shadow: bool = False,
) -> None:
    cfg = load_markets_config(config_dir)
    retention_days = int(cfg.get("retention", {}).get("raw_blizzard_days", 29))
    sessions = cfg.get("sessions", {})
    morning_utc = str(sessions.get("morning_utc", "15:30"))
    late_night_utc = str(sessions.get("late_night_utc", "07:00"))
    targets = get_house_targets(config_dir)
    if primary_only:
        targets = targets[:1]

    creds = load_blizzard_credentials()
    primary_updated = False
    with MarketStore(data_dir) as store:
        meta_age = store.latest_meta_age_seconds()
        if meta_age is None or meta_age > 12 * 3600:
            p = cfg["primary"]
            console.print("[cyan]Refreshing Umbral item metadata (>12h stale)...[/cyan]")
            rows = fetch_items_metadata(
                region=p["region"],
                ruleset_slug=p["ruleset_slug"],
                faction=p["faction"],
            )
            n = store.upsert_items_meta(rows)
            console.print(f"[green]Synced {n:,} items[/green] (Data by Umbral Market)")

        with BlizzardClient(creds) as client:
            for target in targets:
                kinds = ["commodities", "items"] if target.include_items else ["commodities"]
                for kind in kinds:
                    prev = store.latest_last_modified(target.region, target.house_id, kind)
                    ims = prev[1] if prev and prev[1] else None
                    snap = client.fetch_house(target, kind=kind, if_modified_since=ims)
                    if snap.not_modified:
                        console.print(
                            f"[dim]{target.name} ({target.region.upper()} {target.house_id} {kind}): 304 Not Modified[/dim]"
                        )
                        continue
                    stored, n_book, n_tape = store.save_snapshot(snap)
                    lm_iso = datetime.datetime.fromtimestamp(
                        snap.last_modified_ts, datetime.timezone.utc
                    ).strftime("%Y-%m-%d %H:%M:%S UTC")
                    if stored:
                        if target.name == "primary" and kind == "commodities":
                            primary_updated = True
                        console.print(
                            f"[green]{target.name} ({target.region.upper()} {target.house_id} {kind}):[/green] "
                            f"{len(snap.auctions):,} auctions | {lm_iso} | book={n_book:,} | tape={n_tape:,}"
                        )
                    else:
                        console.print(
                            f"[dim]{target.name} ({target.region.upper()} {target.house_id} {kind}): duplicate ({lm_iso})[/dim]"
                        )

        if not skip_shadow and primary_updated:
            p = cfg["primary"]
            stats = sync_shadow_surface(
                store,
                region=str(p["region"]),
                house_id=int(p["house_id"]),
                morning_utc=morning_utc,
                late_night_utc=late_night_utc,
            )
            console.print(
                f"[cyan]Shadow Fill Surface updated:[/cyan] "
                f"placed={stats['placed']:,} | filled={stats['filled']:,} | expired={stats['expired']:,}"
            )

        if with_news:
            try:
                news_items = fetch_blizzard_news()
                added = store.upsert_news(news_items)
                console.print(f"[cyan]Blizzard news check:[/cyan] {len(news_items)} matched ({added} new)")
            except Exception as exc:
                console.print(f"[yellow]News fetch skipped ({exc})[/yellow]")

        pruned = store.enforce_raw_retention(retention_days)
        if pruned:
            console.print(f"[yellow]Retention cleanup: removed {pruned} raw files older than {retention_days}d[/yellow]")


def cmd_news(data_dir: Path) -> None:
    console.print("[cyan]Checking Blizzard WoW: Forever news & hotfix feed...[/cyan]")
    items = fetch_blizzard_news()
    with MarketStore(data_dir) as store:
        added = store.upsert_news(items)
        recent = store.recent_news(days=30)

    table = Table(title=f"WoW: Forever News Log ({added} newly stored)")
    table.add_column("Fetched (UTC)")
    table.add_column("Title")
    table.add_column("Keywords")
    for r in recent[:15]:
        dt = datetime.datetime.fromtimestamp(r["fetched_ts"], datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")
        table.add_row(dt, r["title"][:75], ", ".join(r["matched_keywords"]))
    console.print(table)


def cmd_shadow(data_dir: Path, config_dir: Path, action: str) -> None:
    cfg = load_markets_config(config_dir)
    p = cfg["primary"]
    sessions = cfg.get("sessions", {})
    with MarketStore(data_dir) as store:
        if action == "sync":
            stats = sync_shadow_surface(
                store,
                region=str(p["region"]),
                house_id=int(p["house_id"]),
                morning_utc=str(sessions.get("morning_utc", "15:30")),
                late_night_utc=str(sessions.get("late_night_utc", "07:00")),
            )
            console.print(
                f"[green]Shadow sync complete:[/green] placed={stats['placed']:,} | "
                f"filled={stats['filled']:,} | expired={stats['expired']:,}"
            )
        rep = shadow_status_report(store, str(p["region"]), int(p["house_id"]))

    console.print(
        f"\n[bold]Shadow Fill Surface — {p['region'].upper()} AH {p['house_id']}[/bold]\n"
        f"Snapshot hours: {rep['snapshot_hours']} / 240 (10d gate) | "
        f"Total: {rep['total_orders']:,} | Open: {rep['open_orders']:,} | "
        f"Filled: {rep['filled_orders']:,} | Expired: {rep['expired_orders']:,}"
    )

    if rep["by_slot"]:
        st = Table(title="Morning vs. Late Night Slot Comparison (24h, +3%..+10% offsets)")
        st.add_column("Slot")
        st.add_column("Total", justify="right")
        st.add_column("Settled", justify="right")
        st.add_column("Filled", justify="right")
        st.add_column("Fill Rate", justify="right")
        st.add_column("Avg Fill Time", justify="right")
        for s in rep["by_slot"]:
            fr = f"{s['fill_rate']:.1%}" if s["fill_rate"] is not None else "calibrating"
            ah = f"{s['avg_hours']:.1f}h" if s["avg_hours"] is not None else "—"
            st.add_row(s["slot"], f"{s['total']:,}", f"{s['settled']:,}", f"{s['filled']:,}", fr, ah)
        console.print(st)

    if rep["by_offset"]:
        ot = Table(title="Fill Surface by Offset & Duration")
        ot.add_column("Dur", justify="right")
        ot.add_column("Offset", justify="right")
        ot.add_column("Settled", justify="right")
        ot.add_column("Filled", justify="right")
        ot.add_column("Empirical P_fill", justify="right")
        ot.add_column("Avg Hours", justify="right")
        for row in rep["by_offset"]:
            fr = f"{row['fill_rate']:.1%}" if row["fill_rate"] is not None else "—"
            ah = f"{row['avg_hours']:.1f}h" if row["avg_hours"] is not None else "—"
            ot.add_row(
                f"{row['duration_h']}h",
                f"{row['offset_bps'] / 100:+.1f}%",
                f"{row['settled']:,}",
                f"{row['filled']:,}",
                fr,
                ah,
            )
        console.print(ot)


def cmd_brief(
    data_dir: Path,
    config_dir: Path,
    slot: str = "morning",
    cash_gold: float | None = None,
    no_llm: bool = False,
    save_md: bool = True,
) -> None:
    markets_cfg = load_markets_config(config_dir)
    risk_cfg = load_risk_config(config_dir)
    p = markets_cfg["primary"]
    cash_override = _gold_to_copper(cash_gold) if cash_gold is not None else None

    with MarketStore(data_dir) as store, PortfolioLedger(data_dir) as ledger:
        engine_out = run_quant_engine(
            store=store,
            ledger=ledger,
            config_dir=config_dir,
            session_slot=slot,
            cash_override_copper=cash_override,
        )
        recent_news = store.recent_news(days=10)
        overlay = run_analyst_overlay(
            engine_out=engine_out,
            recent_news=recent_news,
            risk_cfg=risk_cfg,
            disable_overlay=no_llm,
        )

        # Log parallel Quant-Only vs Quant+Overlay audit rows
        applied = apply_overlay_to_candidates(engine_out.candidates, overlay)
        audit_rows = [
            {
                "run_ts": engine_out.run_ts,
                "session_slot": slot,
                "item_id": c.item_id,
                "quant_ev_copper": c.ev_total_copper,
                "quant_qty": 0 if "WATCHLIST_CAP" in c.flags else c.recommended_qty,
                "llm_mode": overlay.mode,
                "llm_action": d.action,
                "llm_multiplier": d.multiplier,
                "llm_reason_code": d.reason_code,
                "llm_rationale": d.rationale,
                "final_qty": final_q,
                "entry_price": c.entry_vwap,
                "target_sell": c.target_sell,
            }
            for (c, d, final_q) in applied
        ]
        store.log_overlay_audit(audit_rows)
        shadow_rep = shadow_status_report(store, str(p["region"]), int(p["house_id"]))

    print_brief_console(console, engine_out, overlay, shadow_report=shadow_rep)
    if save_md:
        md = render_brief_markdown(engine_out, overlay, shadow_report=shadow_rep)
        out_path = save_brief_markdown(data_dir, engine_out, md)
        console.print(f"\n[green]Saved Markdown brief:[/green] {out_path}")


def cmd_ledger(data_dir: Path, args: argparse.Namespace) -> None:
    with PortfolioLedger(data_dir) as ledger, MarketStore(data_dir) as store:
        if args.ledger_cmd == "init":
            ledger.init_cash(_gold_to_copper(args.gold), note=args.note)
            console.print(f"[green]Ledger initialized with {format_copper(_gold_to_copper(args.gold))}[/green]")
        elif args.ledger_cmd == "farm":
            amt = _gold_to_copper(args.gold)
            ledger.record_farm_deposit(amt, note=args.note)
            console.print(f"[green]Recorded farm deposit: +{format_copper(amt)}[/green]")
        elif args.ledger_cmd == "sync":
            delta = ledger.sync_cash(_gold_to_copper(args.gold), note=args.note)
            console.print(f"[green]Cash synced[/green] (adjustment: {format_copper(delta)})")
        elif args.ledger_cmd == "buy":
            item = store.resolve_item(args.item)
            if not item:
                console.print(f"[red]Unknown item:[/red] {args.item}")
                return
            up = _gold_to_copper(args.unit_gold)
            tp = _gold_to_copper(args.target_gold) if args.target_gold is not None else None
            lot_id = ledger.record_buy(item["item_id"], int(args.qty), up, target_sell=tp, note=args.note)
            console.print(
                f"[green]Recorded BUY lot #{lot_id}:[/green] {args.qty}x {item['name']} @ {format_copper(up)} "
                f"({format_copper(int(args.qty) * up)} total)"
            )
        elif args.ledger_cmd == "sell":
            item = store.resolve_item(args.item)
            if not item:
                console.print(f"[red]Unknown item:[/red] {args.item}")
                return
            up = _gold_to_copper(args.unit_gold)
            net = ledger.record_sell(item["item_id"], int(args.qty), up, note=args.note)
            console.print(
                f"[green]Recorded SELL:[/green] {args.qty}x {item['name']} @ {format_copper(up)} gross "
                f"→ [bold]{format_copper(net)}[/bold] net after 5% AH cut"
            )
        elif args.ledger_cmd == "status":
            if not ledger.is_initialized():
                console.print("[yellow]Ledger not initialized yet. Run `wq ledger init 150` to set starting cash.[/yellow]")
                return
            cap = ledger.capital_summary()
            console.print(
                f"[bold]Portfolio Ledger[/bold]\n"
                f"Cash: [green]{format_copper(cap['cash_copper'])}[/green] | "
                f"Inventory (cost): {format_copper(cap['inventory_cost_copper'])} | "
                f"Net Worth: [bold]{format_copper(cap['net_worth_copper'])}[/bold] | "
                f"Trading P&L: {format_copper(cap['trading_pnl_copper'])}"
            )
            lots = ledger.open_lots_detailed()
            if lots:
                meta_map = store.get_all_items_meta()
                t = Table(title="Open FIFO Inventory Lots")
                t.add_column("Lot", justify="right")
                t.add_column("Item")
                t.add_column("Qty", justify="right")
                t.add_column("Unit Cost", justify="right")
                t.add_column("Target Sell", justify="right")
                t.add_column("Relists", justify="right")
                for l in lots:
                    name = meta_map.get(int(l["item_id"]), {}).get("name", f"Item #{l['item_id']}")
                    t.add_row(
                        f"#{l['lot_id']}",
                        name,
                        str(l["qty_remaining"]),
                        format_copper(int(l["unit_cost"])),
                        format_copper(int(l["target_sell"])) if l.get("target_sell") else "—",
                        str(l.get("relist_count", 0)),
                    )
                console.print(t)


def cmd_status(data_dir: Path) -> None:
    with MarketStore(data_dir) as store:
        snaps = store.con.execute(
            """
            SELECT region, house_id, kind, COUNT(*) AS n_snaps,
                   MIN(last_modified_ts) AS first_ts, MAX(last_modified_ts) AS last_ts,
                   MAX(row_count) AS last_rows
            FROM snapshots
            GROUP BY region, house_id, kind
            ORDER BY region, house_id, kind
            """
        ).fetchall()
        meta_cnt = store.con.execute("SELECT COUNT(*) FROM items_meta").fetchone()[0]
        book_cnt = store.con.execute("SELECT COUNT(*) FROM book_hourly").fetchone()[0]
        tape_cnt = store.con.execute("SELECT COUNT(*) FROM tape_hourly").fetchone()[0]
        shadow_cnt = store.con.execute("SELECT COUNT(*) FROM shadow_orders").fetchone()[0]
        news_cnt = store.con.execute("SELECT COUNT(*) FROM news_log").fetchone()[0]

    table = Table(title="wow-forever-quant — Store Status")
    table.add_column("Region")
    table.add_column("House", justify="right")
    table.add_column("Kind")
    table.add_column("Snapshots", justify="right")
    table.add_column("Latest Snapshot (UTC)")
    table.add_column("Rows", justify="right")

    for region, hid, kind, n_snaps, _first_ts, last_ts, last_rows in snaps:
        dt = datetime.datetime.fromtimestamp(last_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")
        table.add_row(region.upper(), str(hid), kind, str(n_snaps), dt, f"{last_rows:,}")

    console.print(table)
    console.print(
        f"Items metadata: {meta_cnt:,} | Hourly book rows: {book_cnt:,} | "
        f"Tape diffs: {tape_cnt:,} | Shadow orders: {shadow_cnt:,} | News items: {news_cnt:,}"
    )


def cmd_book(data_dir: Path, config_dir: Path, query: str, depth: int = 12) -> None:
    cfg = load_markets_config(config_dir)
    p = cfg["primary"]
    with MarketStore(data_dir) as store:
        item = store.resolve_item(query)
        if not item:
            console.print(f"[red]Item not found:[/red] {query}")
            return
        ts, pairs = store.latest_commodity_book(p["region"], int(p["house_id"]), item["item_id"])

    if not pairs:
        console.print(f"[yellow]No commodity auctions found for {item['name']} ({item['item_id']}).[/yellow]")
        return

    levels = aggregate_levels(pairs)
    summary = summarize_commodity_book(item["item_id"], pairs, sold_per_day=item["sold_per_day"])
    walls = find_supply_walls(levels, sold_per_day=item["sold_per_day"])
    ts_str = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    console.print(
        f"\n[bold]{item['name']}[/bold] (ID {item['item_id']}) — "
        f"{p['region'].upper()} AH {p['house_id']} @ {ts_str}"
    )
    if summary:
        console.print(
            f"Floor: [green]{format_copper(summary.min_price)}[/green] | "
            f"Robust Floor: [cyan]{format_copper(summary.robust_floor)}[/cyan] | "
            f"P15 Mkt: {format_copper(summary.p15_price)} | "
            f"Median: {format_copper(summary.median_price)} | "
            f"Qty: {summary.total_qty:,} ({summary.auction_count} aucs) | "
            f"TSM Sold/d: {item['sold_per_day']:.0f} (SR {item['sale_rate']:.0%})"
        )

    table = Table(title=f"Top {min(depth, len(levels))} Price Levels (L2 Book)")
    table.add_column("Unit Price", justify="right")
    table.add_column("Qty", justify="right")
    table.add_column("Auctions", justify="right")
    table.add_column("Cum Qty", justify="right")
    table.add_column("Cum Cost", justify="right")
    table.add_column("Wall?", justify="center")

    wall_prices = {w[0].unit_price: w[1] for w in walls}
    cum_q = 0
    cum_c = 0
    for lvl in levels[:depth]:
        cum_q += lvl.quantity
        cum_c += lvl.quantity * lvl.unit_price
        w_tag = f"[yellow]{wall_prices[lvl.unit_price]:.2f}d[/yellow]" if lvl.unit_price in wall_prices else ""
        table.add_row(
            format_copper(lvl.unit_price),
            f"{lvl.quantity:,}",
            str(lvl.auction_count),
            f"{cum_q:,}",
            format_copper(cum_c),
            w_tag,
        )
    console.print(table)

    skip = max(1, int(round(item["sold_per_day"] * 0.05))) if item["sold_per_day"] > 0 else 0
    sweeps = []
    for q in (20, 50, 100, 250):
        r = sweep_vwap(levels, q, skip_cheapest_units=skip)
        if r and r.filled_qty == q:
            sweeps.append(f"{q}u → {format_copper(r.vwap)}/u ({format_copper(r.total_cost)} total)")
    if sweeps:
        console.print(f"[dim]Lag-buffered sweep VWAP (skipping cheapest {skip}u):[/dim] " + " | ".join(sweeps))


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="wq",
        description="WoW: Forever once-a-day quant + LLM AH analytics CLI",
    )
    parser.add_argument("--version", action="version", version=f"wq {__version__}")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)

    sub = parser.add_subparsers(dest="command", required=True)

    p_col = sub.add_parser("collect", help="Collect latest Blizzard L2 snapshots & update shadow orders")
    p_col.add_argument("--primary-only", action="store_true", help="Only fetch primary US AH 111")
    p_col.add_argument("--with-news", action="store_true", help="Also poll Blizzard WoW news/hotfixes")
    p_col.add_argument("--skip-shadow", action="store_true", help="Skip shadow fill surface update")

    sub.add_parser("sync-meta", help="Refresh item names & TSM velocity priors from Umbral Market")
    sub.add_parser("status", help="Show database and snapshot collection status")
    sub.add_parser("news", help="Fetch and display WoW: Forever Blizzard news/hotfix alerts")

    p_book = sub.add_parser("book", help="Inspect live Level-2 commodity order book for an item")
    p_book.add_argument("query", help="Item name or numeric item ID")
    p_book.add_argument("--depth", type=int, default=12)

    p_sh = sub.add_parser("shadow", help="Inspect or sync the Shadow Fill Surface simulator")
    p_sh.add_argument("action", choices=["status", "sync"], default="status", nargs="?")

    p_br = sub.add_parser("brief", help="Generate Once-a-Day Trade Brief + AuctionatorForever import string")
    p_br.add_argument("--slot", choices=["morning", "late_night"], default="morning")
    p_br.add_argument("--cash", type=float, default=None, help="Dry-run cash override in gold (e.g. 150)")
    p_br.add_argument("--no-llm", action="store_true", help="Disable analyst overlay (pure quant)")
    p_br.add_argument("--no-save", action="store_true", help="Do not write Markdown brief to data/briefs/")

    p_led = sub.add_parser("ledger", help="Manage manual FIFO cash & inventory ledger")
    led_sub = p_led.add_subparsers(dest="ledger_cmd", required=True)

    p_li = led_sub.add_parser("init", help="Initialize starting bankroll in gold")
    p_li.add_argument("gold", type=float)
    p_li.add_argument("--note", default="Initial trading bankroll")

    p_lf = led_sub.add_parser("farm", help="Record farming / non-AH gold deposit")
    p_lf.add_argument("gold", type=float)
    p_lf.add_argument("--note", default="Farming deposit")

    p_lsy = led_sub.add_parser("sync", help="Reconcile cash balance with in-game gold")
    p_lsy.add_argument("gold", type=float)
    p_lsy.add_argument("--note", default="Manual cash sync")

    p_lb = led_sub.add_parser("buy", help="Record a manual AH buy")
    p_lb.add_argument("item", help="Item name or ID")
    p_lb.add_argument("qty", type=int)
    p_lb.add_argument("unit_gold", type=float, help="Unit purchase price in gold (e.g. 1.25)")
    p_lb.add_argument("--target", dest="target_gold", type=float, default=None, help="Target sell price in gold")
    p_lb.add_argument("--note", default="")

    p_lse = led_sub.add_parser("sell", help="Record a manual AH sale (gross price; 5% cut auto-applied)")
    p_lse.add_argument("item", help="Item name or ID")
    p_lse.add_argument("qty", type=int)
    p_lse.add_argument("unit_gold", type=float, help="Gross unit sell price in gold")
    p_lse.add_argument("--note", default="")

    led_sub.add_parser("status", help="Show cash, open lots, and trading P&L")

    args = parser.parse_args()
    if args.command == "collect":
        cmd_collect(
            args.data_dir,
            args.config_dir,
            primary_only=args.primary_only,
            with_news=args.with_news,
            skip_shadow=args.skip_shadow,
        )
    elif args.command == "sync-meta":
        cmd_sync_meta(args.data_dir, args.config_dir)
    elif args.command == "status":
        cmd_status(args.data_dir)
    elif args.command == "news":
        cmd_news(args.data_dir)
    elif args.command == "book":
        cmd_book(args.data_dir, args.config_dir, args.query, depth=args.depth)
    elif args.command == "shadow":
        cmd_shadow(args.data_dir, args.config_dir, args.action)
    elif args.command == "brief":
        cmd_brief(
            args.data_dir,
            args.config_dir,
            slot=args.slot,
            cash_gold=args.cash,
            no_llm=args.no_llm,
            save_md=not args.no_save,
        )
    elif args.command == "ledger":
        cmd_ledger(args.data_dir, args)


if __name__ == "__main__":
    main()
