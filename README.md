# wow-forever-quant

Open-source, 100% ToS-compliant **once-a-day quant + LLM trading toolkit** for *World of Warcraft: Forever* (default target: **US Normal Alliance — AH 111**).

Designed for players who can only log in **once per day (~10–15 minutes)** and want disciplined, data-driven gold compounding without bots, automation, or daytime babysitting.

## Features

- **Hourly Level-2 Collector:** Polls Blizzard's live `dynamic-forever-us` / `dynamic-forever-eu` Auction House APIs with conditional `If-Modified-Since` caching, persisting Zstd-compressed Parquet snapshots + DuckDB hourly order books and auction-ID diff absorption tapes (with rolling 29-day raw retention).
- **Shadow Fill Surface Simulator:** Places virtual 24h & 48h orders across offsets (`-2%` to `+25%`) every hour and settles them against real subsequent L2 books & tapes to calibrate empirical `P_fill` and compare **Morning (`15:30 UTC`)** vs. **Late Night (`07:00 UTC`)** login slots.
- **Deterministic Quant Engine:** Lag-buffered sweep VWAP, supply-wall ceiling detection, cross-realm regime checks (`US 111` vs `US PvP 110` & `EU 111`), versioned hotfix recipe NAV overrides (`config/calendar.yaml`), deposit-adjusted EV ranking, copper fingerprinting (`...37c`), and FIFO lot management.
- **Schema-Gated Analyst Overlay:** Downside-only risk multipliers (`ok` / `reduce` / `veto`) with strict JSON validation (`can_create_trades=false`, `can_write_prices=false`), deterministic calendar/hotfix rules baseline, optional OpenAI-compatible LLM provider (`WOW_QUANT_LLM_API_KEY`), and parallel Quant-Only vs. Quant+Overlay audit logging in DuckDB.
- **Daily Trade Brief + `AuctionatorForever` Export:** Generates Markdown + terminal execution briefs with one-click caret-separated shopping import strings.

## Quickstart

```bash
pip install -e ".[dev]"
```

Store your Battle.net API credentials outside the repo (never commit secrets):

```bash
mkdir -p ~/.config/wow-quant
cat > ~/.config/wow-quant/blizzard.env << 'EOF'
BLIZZARD_CLIENT_ID="your_client_id"
BLIZZARD_CLIENT_SECRET="your_client_secret"
EOF
chmod 600 ~/.config/wow-quant/blizzard.env
```

### Core CLI Commands

```bash
# 1. Pull latest Level-2 snapshots + update Shadow Fill Surface + check Blizzard news
wq collect --with-news

# 2. Check database, tape, and shadow status
wq status
wq shadow status

# 3. Inspect a live Level-2 commodity order book
wq book "Demonsage"

# 4. Initialize your manual FIFO ledger (e.g. 150g starting bankroll)
wq ledger init 150
wq ledger status

# 5. Generate your Once-a-Day Trade Brief + AuctionatorForever shopping import string
wq brief --slot morning
```

### Automated Hourly Collection (`systemd --user`)

Copy the templates in [`deploy/systemd/`](deploy/systemd/) to `~/.config/systemd/user/`, adjust `WorkingDirectory` to your clone path, and enable:

```bash
systemctl --user daemon-reload
systemctl --user enable --now wow-quant-collect.timer
systemctl --user list-timers wow-quant-collect.timer
```

## Architecture & Methodology

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full microstructure math, shadow fill calibration, LLM guardrails, and Phase 0 → Phase 3 scaling roadmap.

## Attribution & Compliance

- **100% Manual Execution:** This tool only reads public APIs and generates offline analytical briefs. It never interacts with the World of Warcraft client or automates gameplay.
- Item names and TSM velocity priors: [Data by Umbral Market](https://umbralmarket.com/forever).
- Auction house order-book snapshots: Official Blizzard Battle.net Game Data APIs.

## License

MIT — see [`LICENSE`](LICENSE).
