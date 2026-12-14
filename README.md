# wow-forever-quant

A **100% ToS-compliant, once-a-day quantitative + LLM decision-support system** for the *World of Warcraft: Forever* Auction House.

> **Not a bot.** This project never interacts with the WoW client, automates gameplay, or simulates input. It collects public Auction House API snapshots, computes Level-2 order-book microstructure signals, overlays structured LLM hotfix/regime analysis, and outputs a concise **Daily Trade Brief** for manual execution in ~10–15 minutes per day.

## Core Design Principles

1. **Patient Liquidity Provision (Once-a-Day Native):** Never play the 1-copper undercut war. Buy off-peak supply surpluses with strict limit-sweep rules and list depth-priced 24h/48h resting orders that clear during NA evening & Tuesday–Thursday raid demand.
2. **Level-2 Order-Book Microstructure:** Powered by Blizzard's official Battle.net API (`dynamic-forever-{region}`), computing exact sweep VWAPs, auction-ID diff absorption ("tape"), undercut refill rates, supply wall detection, and an empirically calibrated **Shadow Fill Surface** (`P_fill`).
3. **Zero LLM Arithmetic:** All prices, VWAPs, deposit-adjusted EVs, position caps, and risk guardrails are strictly deterministic code. The LLM analyst layer reads a structured market + news packet and outputs **schema-validated labels only** (`ok` / `reduce` / `veto` + hotfix classification), audited against a parallel pure-quant paper portfolio.
4. **Zero-Typing Reconciliation:** Unique copper-fingerprinted listing prices (e.g., `...37c`) plus optional SavedVariables / 30-second CLI sync keep your cash & inventory ledger accurate.

## Planned Architecture

```text
wow-forever-quant/
├── config/          # Markets, risk guardrails, phase calendar, recipe overrides
├── docs/            # Full architecture & quant methodology
├── src/wow_quant/
│   ├── collectors/  # Blizzard L2 API, Umbral Market metadata/TSM priors, Blizzard hotfix watcher
│   ├── storage/     # DuckDB + Zstd Parquet (29-day rolling raw Blizzard retention) + SQLite ledger
│   ├── quant/       # L2 sweep VWAP, ID-diff tape, shadow fill surface, seasonality, recipe NAV, x-realm
│   ├── strategy/    # Deposit-adjusted EV ranker, exit ladder, deterministic guardrails
│   ├── overlay/     # Structured LLM analyst packet, schema validation, quant-vs-LLM audit
│   ├── ledger/      # Copper fingerprint tracker, SavedVariables parser, CLI reconciliation
│   └── brief/       # Daily Trade Brief renderer + Auctionator/TSM import strings
└── tests/
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design, formulas, and Phase 0 → Phase 4 scaling plan.

## Data Sources & Attribution

- **Blizzard Battle.net Game Data API** (`dynamic-forever-us` / `dynamic-forever-eu`) — hourly Level-2 Auction House order books.
- **[Data by Umbral Market](https://umbralmarket.com/forever)** — item names, TSM regional velocity priors, historical series, and base profession recipes.

*World of Warcraft and Battle.net are trademarks of Blizzard Entertainment, Inc. This is an independent open-source analytics project with no affiliation with Blizzard Entertainment.*
