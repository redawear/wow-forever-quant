"""CLI entry point for wow-forever-quant (`wq`)."""

from __future__ import annotations

import argparse
import datetime
from pathlib import Path

from rich.console import Console
from rich.table import Table

from wow_quant import __version__
from wow_quant.collectors.blizzard import BlizzardClient
from wow_quant.collectors.umbral import fetch_items_metadata
from wow_quant.config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_DATA_DIR,
    get_house_targets,
    load_blizzard_credentials,
    load_markets_config,
)
from wow_quant.quant.orderbook import (
    aggregate_levels,
    find_supply_walls,
    format_copper,
    summarize_commodity_book,
    sweep_vwap,
)
from wow_quant.storage.store import MarketStore


console = Console()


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


def cmd_collect(data_dir: Path, config_dir: Path, primary_only: bool = False) -> None:
    cfg = load_markets_config(config_dir)
    retention_days = int(cfg.get("retention", {}).get("raw_blizzard_days", 29))
    targets = get_house_targets(config_dir)
    if primary_only:
        targets = targets[:1]

    creds = load_blizzard_credentials()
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
                        console.print(
                            f"[green]{target.name} ({target.region.upper()} {target.house_id} {kind}):[/green] "
                            f"{len(snap.auctions):,} auctions | {lm_iso} | book={n_book:,} | tape={n_tape:,}"
                        )
                    else:
                        console.print(
                            f"[dim]{target.name} ({target.region.upper()} {target.house_id} {kind}): duplicate ({lm_iso})[/dim]"
                        )

        pruned = store.enforce_raw_retention(retention_days)
        if pruned:
            console.print(f"[yellow]Retention cleanup: removed {pruned} raw files older than {retention_days}d[/yellow]")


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
    console.print(f"Items metadata: {meta_cnt:,} | Hourly book rows: {book_cnt:,} | Tape diffs: {tape_cnt:,}")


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

    # Show executable sweep VWAPs (skipping cheapest 5% of daily sales as 1h lag buffer)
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
    p_col = sub.add_parser("collect", help="Collect latest Blizzard L2 snapshots into DuckDB/Parquet")
    p_col.add_argument("--primary-only", action="store_true", help="Only fetch primary US AH 111")

    sub.add_parser("sync-meta", help="Refresh item names & TSM velocity priors from Umbral Market")
    sub.add_parser("status", help="Show database and snapshot collection status")

    p_book = sub.add_parser("book", help="Inspect live Level-2 commodity order book for an item")
    p_book.add_argument("query", help="Item name or numeric item ID")
    p_book.add_argument("--depth", type=int, default=12)

    args = parser.parse_args()
    if args.command == "collect":
        cmd_collect(args.data_dir, args.config_dir, primary_only=args.primary_only)
    elif args.command == "sync-meta":
        cmd_sync_meta(args.data_dir, args.config_dir)
    elif args.command == "status":
        cmd_status(args.data_dir)
    elif args.command == "book":
        cmd_book(args.data_dir, args.config_dir, args.query, depth=args.depth)


if __name__ == "__main__":
    main()
