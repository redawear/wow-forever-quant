"""Daily Trade Brief renderer (Markdown + Rich console) & AuctionatorForever import string."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from wow_quant.llm.overlay import CandidateDecision, OverlayResult, apply_overlay_to_candidates
from wow_quant.quant.engine import EngineOutput, TradeCandidate
from wow_quant.quant.orderbook import format_copper


def build_auctionator_import_string(
    list_name: str,
    buys: list[tuple[TradeCandidate, CandidateDecision, int]],
) -> str:
    """Build an Auctionator / AuctionatorForever caret-separated shopping list import string.

    Format: ListName^"Exact Name";;0;max_copper^...
    """
    clean_list = list_name.replace("^", " ").strip()
    parts = [clean_list]
    for cand, _dec, qty in buys:
        if qty <= 0:
            continue
        safe_name = cand.name.replace('"', "").replace("^", "")
        # Auctionator search term: "Exact Name";category;min_level;max_level;min_crafted;max_crafted;min_price;max_price
        # Compact compatible form: "Exact Name";;;;;;0;<max_copper>
        parts.append(f'"{safe_name}";;;;;;0;{cand.max_buy_price}')
    return "^".join(parts)


def render_brief_markdown(
    engine_out: EngineOutput,
    overlay: OverlayResult,
    shadow_report: dict[str, Any] | None = None,
) -> str:
    """Render a complete once-a-day execution brief in GitHub-flavored Markdown."""
    run_dt = datetime.datetime.fromtimestamp(engine_out.run_ts, datetime.timezone.utc)
    snap_dt = (
        datetime.datetime.fromtimestamp(engine_out.snapshot_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if engine_out.snapshot_ts > 0
        else "N/A"
    )
    applied = apply_overlay_to_candidates(engine_out.candidates, overlay)
    active_buys = [(c, d, q) for (c, d, q) in applied if q > 0]
    watchlist = [(c, d, q) for (c, d, q) in applied if q == 0][:10]
    total_buy_cost = sum(c.entry_vwap * q for (c, _d, q) in active_buys)
    total_buy_ev = sum(c.ev_unit_copper * q for (c, _d, q) in active_buys)

    mode_badge = "SELL-ONLY" if engine_out.sell_only_mode else f"PHASE {engine_out.phase}"
    if engine_out.calibration_mode:
        mode_badge += " (CALIBRATION PRIOR)"

    lines: list[str] = [
        f"# WoW: Forever Daily Trade Brief — {run_dt.strftime('%Y-%m-%d')} ({engine_out.session_slot})",
        "",
        f"- **Generated:** `{run_dt.strftime('%Y-%m-%d %H:%M UTC')}` | **Snapshot:** `{snap_dt}` ({engine_out.snapshot_age_minutes:.0f}m old)",
        f"- **Mode:** `{mode_badge}` | **Overlay:** `{overlay.mode}` (`{overlay.model_name}`)",
        f"- **Bankroll:** Cash `{format_copper(engine_out.cash_copper)}` | Inventory `{format_copper(engine_out.inventory_cost_copper)}` | Net Worth `{format_copper(engine_out.net_worth_copper)}` | Deployed `{engine_out.deployed_pct:.1%}`",
        f"- **Universe:** `{engine_out.universe_scanned}` liquid items scanned → `{engine_out.universe_passed_filters}` passed EV/fill hurdles",
    ]

    if engine_out.sell_only_mode:
        lines.append(f"- **SELL-ONLY ACTIVE:** {engine_out.sell_only_reason}")
    if overlay.warnings:
        for w in overlay.warnings:
            lines.append(f"- **Overlay Warning:** {w}")

    # Calendar & News
    if engine_out.active_events or overlay.news_assessments:
        lines.extend(["", "## 1. Active Events & News Regime"])
        for ev in engine_out.active_events:
            delta = int(ev.get("days_from_now", 0))
            tag = "TODAY" if delta == 0 else (f"in +{delta}d" if delta > 0 else f"{delta}d ago")
            lines.append(f"- **[{ev['date']} | {tag}]** {ev['label']}")
        for na in overlay.news_assessments[:5]:
            lines.append(f"- **Blizzard News ({na.direction}):** [{na.title}]({na.url})")

    # Open Positions
    lines.extend(["", "## 2. Manage Open Positions (Sell / Relist / Force-Exit)"])
    if not engine_out.position_actions:
        lines.append("_No open inventory lots in ledger._")
    else:
        lines.extend([
            "| Lot | Item | Qty | Avg Cost | Live Floor | Age | Action | List Price | Dur | Reason |",
            "|---:|---|---:|---:|---:|---:|---|---:|---:|---|",
        ])
        for pa in engine_out.position_actions:
            lines.append(
                f"| #{pa.lot_id} | {pa.name} | {pa.qty} | {format_copper(pa.unit_cost)} | "
                f"{format_copper(pa.current_floor)} | {pa.age_days:.1f}d | **{pa.action}** | "
                f"`{format_copper(pa.recommended_price)}` | {pa.duration_h}h | {pa.reason} |"
            )

    # Buy Orders
    lines.extend(["", "## 3. Recommended Buys (Ranked by EV / Gold-Day)"])
    if engine_out.sell_only_mode:
        lines.append(f"_Buys paused ({engine_out.sell_only_reason})._")
    elif not active_buys:
        lines.append("_No candidates cleared all EV, fill-probability, and overlay risk hurdles today._")
    else:
        lines.extend([
            f"Planned spend: **`{format_copper(total_buy_cost)}`** | Expected net EV: **`{format_copper(total_buy_ev)}`**",
            "",
            "| Item | Qty | Max Buy | Entry VWAP | Target Sell (24h) | P_fill | Net ROI | Regime | Overlay | Spend |",
            "|---|---:|---:|---:|---:|---:|---:|---|---|---:|",
        ])
        for c, d, q in active_buys:
            ov = f"{d.action.upper()} ({d.multiplier:.2f}x)"
            lines.append(
                f"| {c.name} (`{c.item_id}`) | **{q}** | {format_copper(c.max_buy_price)} | "
                f"{format_copper(c.entry_vwap)} | `{format_copper(c.target_sell)}` | "
                f"{c.p_fill:.0%} | +{c.net_roi:.1%} | {c.cross_realm_regime} | {ov} | "
                f"{format_copper(c.entry_vwap * q)} |"
            )

        list_name = f"WQ {run_dt.strftime('%Y-%m-%d')} {engine_out.session_slot}"
        import_str = build_auctionator_import_string(list_name, active_buys)
        lines.extend([
            "",
            "### AuctionatorForever Shopping Import",
            "```text",
            import_str,
            "```",
        ])

    # Watchlist / Vetoed
    if watchlist:
        lines.extend(["", "## 4. Watchlist / Overlay-Vetoed Candidates"])
        lines.extend([
            "| Item | Floor | Anchor | Net ROI | Regime | Overlay Decision | Reason |",
            "|---|---:|---:|---:|---|---|---|",
        ])
        for c, d, _q in watchlist:
            reason = d.reason_code if d.multiplier < 1.0 else ("CAP/SELL-ONLY" if "WATCHLIST_CAP" in c.flags else d.reason_code)
            lines.append(
                f"| {c.name} (`{c.item_id}`) | {format_copper(c.robust_floor)} | "
                f"{format_copper(c.anchor_price)} | +{c.net_roi:.1%} | {c.cross_realm_regime} | "
                f"{d.action.upper()} ({d.multiplier:.2f}x) | {reason} |"
            )

    # Shadow Fill Surface Calibration Progress
    if shadow_report is not None:
        lines.extend([
            "",
            "## 5. Shadow Fill Surface Calibration (Phase 0 Progress)",
            f"- **Snapshot hours tracked:** `{shadow_report['snapshot_hours']}` / `240` (10-day target)",
            f"- **Shadow orders:** `{shadow_report['total_orders']:,}` total (`{shadow_report['open_orders']:,}` open, "
            f"`{shadow_report['filled_orders']:,}` filled, `{shadow_report['expired_orders']:,}` expired)",
        ])
        if shadow_report.get("by_slot"):
            lines.extend([
                "",
                "| Slot | Total | Settled | Filled | Fill Rate | Avg Hours |",
                "|---|---:|---:|---:|---:|---:|",
            ])
            for s in shadow_report["by_slot"]:
                fr = f"{s['fill_rate']:.1%}" if s["fill_rate"] is not None else "calibrating"
                ah = f"{s['avg_hours']:.1f}h" if s["avg_hours"] is not None else "—"
                lines.append(f"| {s['slot']} | {s['total']:,} | {s['settled']:,} | {s['filled']:,} | {fr} | {ah} |")

    lines.extend([
        "",
        "---",
        "_100% manual execution. Prices & velocity priors: [Data by Umbral Market](https://umbralmarket.com/forever) + live Blizzard L2 API._",
        "",
    ])
    return "\n".join(lines)


def save_brief_markdown(
    data_dir: Path,
    engine_out: EngineOutput,
    markdown_text: str,
) -> Path:
    briefs_dir = data_dir / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    dt = datetime.datetime.fromtimestamp(engine_out.run_ts, datetime.timezone.utc).strftime("%Y-%m-%d_%H%M")
    path = briefs_dir / f"brief_{dt}_{engine_out.session_slot}.md"
    path.write_text(markdown_text, encoding="utf-8")
    return path


def print_brief_console(
    console: Console,
    engine_out: EngineOutput,
    overlay: OverlayResult,
    shadow_report: dict[str, Any] | None = None,
) -> None:
    """Display the Daily Trade Brief cleanly in the terminal using Rich."""
    snap_str = (
        datetime.datetime.fromtimestamp(engine_out.snapshot_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if engine_out.snapshot_ts > 0
        else "N/A"
    )
    mode_tag = "[bold red]SELL-ONLY[/bold red]" if engine_out.sell_only_mode else f"[bold green]PHASE {engine_out.phase}[/bold green]"
    if engine_out.calibration_mode:
        mode_tag += " [yellow](CALIBRATION PRIOR)[/yellow]"

    header = (
        f"Mode: {mode_tag} | Slot: [cyan]{engine_out.session_slot}[/cyan] | "
        f"Overlay: [magenta]{overlay.mode}[/magenta]\n"
        f"Snapshot: {snap_str} ({engine_out.snapshot_age_minutes:.0f}m old) | "
        f"Cash: [green]{format_copper(engine_out.cash_copper)}[/green] | "
        f"Inv: {format_copper(engine_out.inventory_cost_copper)} | "
        f"Net Worth: [bold]{format_copper(engine_out.net_worth_copper)}[/bold] ({engine_out.deployed_pct:.1%} deployed)\n"
        f"Scanned: {engine_out.universe_scanned} liquid items → {engine_out.universe_passed_filters} passed EV/fill hurdles"
    )
    if engine_out.sell_only_mode:
        header += f"\n[bold red]SELL-ONLY REASON:[/bold red] {engine_out.sell_only_reason}"
    console.print(Panel(header, title="WoW: Forever — Once-a-Day Trade Brief"))

    if engine_out.position_actions:
        pt = Table(title="Open Positions — Sell / Relist / Force-Exit")
        pt.add_column("Lot", justify="right")
        pt.add_column("Item")
        pt.add_column("Qty", justify="right")
        pt.add_column("Cost", justify="right")
        pt.add_column("Floor", justify="right")
        pt.add_column("Action", justify="center")
        pt.add_column("List Price", justify="right")
        pt.add_column("Reason")
        for pa in engine_out.position_actions:
            pt.add_row(
                f"#{pa.lot_id}",
                pa.name,
                str(pa.qty),
                format_copper(pa.unit_cost),
                format_copper(pa.current_floor),
                pa.action,
                format_copper(pa.recommended_price),
                pa.reason,
            )
        console.print(pt)

    applied = apply_overlay_to_candidates(engine_out.candidates, overlay)
    active_buys = [(c, d, q) for (c, d, q) in applied if q > 0]

    if not engine_out.sell_only_mode and active_buys:
        bt = Table(title="Recommended Buys (Ranked by EV / Gold-Day)")
        bt.add_column("Item")
        bt.add_column("Qty", justify="right")
        bt.add_column("Max Buy", justify="right")
        bt.add_column("Entry VWAP", justify="right")
        bt.add_column("Target Sell", justify="right")
        bt.add_column("P_fill", justify="right")
        bt.add_column("Net ROI", justify="right")
        bt.add_column("Regime")
        bt.add_column("Overlay")
        bt.add_column("Spend", justify="right")

        total_spend = 0
        total_ev = 0
        for c, d, q in active_buys:
            spend = c.entry_vwap * q
            total_spend += spend
            total_ev += c.ev_unit_copper * q
            bt.add_row(
                f"{c.name} ({c.item_id})",
                str(q),
                format_copper(c.max_buy_price),
                format_copper(c.entry_vwap),
                f"[cyan]{format_copper(c.target_sell)}[/cyan]",
                f"{c.p_fill:.0%}",
                f"[green]+{c.net_roi:.1%}[/green]",
                c.cross_realm_regime,
                f"{d.action.upper()} {d.multiplier:.2f}x",
                format_copper(spend),
            )
        console.print(bt)
        console.print(
            f"[bold]Planned Spend:[/bold] {format_copper(total_spend)} | "
            f"[bold green]Expected Net EV:[/bold green] {format_copper(total_ev)}"
        )

        run_dt = datetime.datetime.fromtimestamp(engine_out.run_ts, datetime.timezone.utc)
        import_str = build_auctionator_import_string(
            f"WQ {run_dt.strftime('%Y-%m-%d')} {engine_out.session_slot}",
            active_buys,
        )
        console.print(Panel(import_str, title="AuctionatorForever Import String"))
    elif not engine_out.sell_only_mode:
        console.print("[yellow]No buy candidates cleared all EV, P_fill, and overlay filters.[/yellow]")

    if shadow_report:
        console.print(
            f"[dim]Shadow Fill Calibration: {shadow_report['snapshot_hours']}/240 hours | "
            f"{shadow_report['filled_orders']:,} filled / {shadow_report['expired_orders']:,} expired / "
            f"{shadow_report['open_orders']:,} open[/dim]"
        )
    console.print("[dim]Data by Umbral Market (https://umbralmarket.com/forever) + live Blizzard L2 API[/dim]")
