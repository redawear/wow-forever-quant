# Architecture & Quant Methodology

Target market (default): **WoW: Forever — US Normal (PvE) Alliance (AH 111)**  
Execution profile: **Once-a-day manual login (~12 minutes)**, no daytime monitoring required.

---

## 1. Data Layer & Retention

| Source | Cadence | Purpose | Retention |
|---|---|---|---|
| **Blizzard API (`dynamic-forever-us` / `eu`)** | Hourly (poll on `Last-Modified`) | Full Level-2 order book: every auction `id`, `item`, `buyout`/`unit_price`, `bid`, `quantity`, `time_left` for AH 111 + reference houses (US PvP, EU Normal) | Rolling **29 days** for raw snapshots (configurable) |
| **Umbral Market API** | Daily / on-demand | Complete Forever item names (works around Blizzard `/item/{id}` 404s), TSM `sold_per_day` / `sale_rate` priors, base recipes | Cached metadata |
| **Blizzard Hotfix & News Watcher** | Every 30 min | Official Blizzard hotfix notes & Blue Tracker posts | Permanent structured log |
| **User Ledger (SQLite)** | After each session | Realized cash, inventory cost basis, open lots, copper-fingerprinted auction tracking, farming vs. trading accounting | Permanent |

Storage stack: **DuckDB + Zstd-compressed Parquet** for columnar hourly order books and shadow simulations; **SQLite** for transactional portfolio state.

---

## 2. Deterministic Quant Engine

All numerical decisions live in pure Python/SQL.

1. **Robust Floor (`F`) & Sweep VWAP:**
   - Sort active buyouts by per-unit copper price (excluding bid-only listings).
   - Drop the cheapest 5% of daily volume when estimating executable entry cost (buffer for 1-hour API lag & bait listings).
   - Compute exact cumulative `VWAP(Q)` across whole auctions / commodity tiers.
2. **ID-Diff Absorption Tape:**
   - Diff consecutive hourly auction IDs to classify `ACTIVE`, `PARTIAL_SALE` (commodity qty drop), `EXPIRED` (disappeared from `SHORT`), `SOLD`, or `CANCELLED` (re-posted lower).
   - Calibrate per-item absorption against TSM `sold_per_day` priors and realized fills.
3. **Undercut Decay & Shadow Fill Surface (`P_fill`):**
   - Every hour, place virtual 24h and 48h shadow sell orders at offsets `[-2%, 0%, +3%, +6%, +10%, +15%, +25%]` from floor.
   - Track exact clearance across subsequent hours to estimate empirical `P_fill(item_class, hour_of_week, price_offset, duration)`.
   - Simulate both **Morning (13:00–16:00 UTC)** and **Late Night (06:00–09:00 UTC)** login slots so real fill/sweep data picks the winning window.
4. **Regime & Cross-Realm Safety Filters:**
   - **Break test:** Block dip buys if floor is below 7d min for 3 days or listed supply exceeds `2.5×` 7d mean without rising absorption.
   - **Cross-realm check:** Compare AH 111 vs. US PvP & EU Normal — local dip = opportunity; synchronized multi-realm drop = hotfix/regime shift.
   - **Versioned Recipe NAV:** Combine Umbral recipes with local hotfix overrides (blocking conflicting NAV signals until reconciled).
5. **Deposit-Adjusted EV:**
   ```text
   EV = Q * [P_fill * S * (1 - fee) + (1 - P_fill) * S_exit] - B - D_expected
   ```
   Rank by `EV / (B * expected_holding_days)` after applying the 5% AH cut and verified Forever deposits.

---

## 3. Schema-Gated LLM Analyst Overlay

- **Input packet:** Top 25–40 quant candidates + open positions + regime anomalies (`|z| > 3`) + recent Blizzard hotfix/Blue Tracker digest (treated strictly as untrusted data) + event calendar.
- **Allowed outputs (JSON schema enforced):**
  - News classification: affected items, direction (`supply_up`, `supply_down`, `demand_up`, `demand_down`, `recipe_cut`, `none`), horizon, source quote.
  - Per-candidate label: `ok` (`1.00`), `reduce` (`0.75` / `0.50` / `0.25`), or `veto` (`0.00`) + reason code.
  - Downside-only in Phases 0–1 (cannot invent trades, write prices, or upsize beyond quant limits).
- **Fail-safe & Audit:**
  - Any schema/timeout error falls back cleanly to pure quant (`NO OVERLAY`).
  - Parallel paper portfolios (**Quant-Only** vs. **Quant+LLM**) audit whether LLM vetoes actually save gold over 30+ decisions.

---

## 4. Phased Scaling Roadmap

| Phase | Bankroll | Max Deployed | Per-Item Cap | Focus & Exit Gate |
|---|---:|---:|---:|---|
| **Phase 0 (Calibration)** | 150g | 30% (45g) | 6% (9g) | Collect 10–14 days of hourly L2 data, calibrate Shadow Fill Surface & deposits, run pilot trades; compare Morning vs. Late Night slots |
| **Phase 1 (Core Compounding)** | 150g → 500g | 65–70% | 12–15% | High-liquidity mats/herbs/consumables (≥200 sold/day, ≤5g/unit), dip + weekly reset cycles |
| **Phase 2 (Mount Push)** | 500g → 1,000g | 70–75% | 10% | Add mid-ticket raid consumables & flasks, recipe NAV lag trades, holiday/patch calendar swings |
| **Phase 3 (Scale)** | 1,000g → 5,000g+ | 65% | 4–6% | Larger sweeps, selective low-competition markets, next-tier prep — capped strictly by 15-min daily execution budget |
