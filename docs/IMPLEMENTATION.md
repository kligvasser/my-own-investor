# my-own-investor — Implementation Plan

The build log: phases, tasks, files, and the acceptance gate each phase had to pass.
How the system works today is in [ARCHITECTURE.md](ARCHITECTURE.md); section numbers
below (PLAN §N) refer to the original design in [PLAN.md](PLAN.md).

> **Status (2026-07-11): Phases 0–4 complete, all gates passed.** Phase 5
> (evaluation) is the current phase — it is calendar time, not code:
> weekly runs, queue decisions, and live-vs-backtest tracking for 8–12 weeks.
>
> **Post-plan additions (2026-07-07):**
> - Full-pipeline audit: 8 bugs fixed (13F partial-filing baseline guard,
>   suggestion supersede, benchmark-ETF consistency, incremental prices,
>   absolute .env path, insider digest, model_runs pollution, fill sync)
> - Dashboard Portfolio page: per-holding P&L + trailing returns vs SPY, charts;
>   price collector tracks held non-universe tickers
> - Scheduling installed (launchd): nightly `collect all` 22:00,
>   Saturday `weekly --collect` 09:00
> - Owner opted to skip the paper stage: `MOI_ALLOW_LIVE=true` with the
>   $8k/order + $30k/day caps as the binding rails; reports/ made private
>   and purged from git history
>
> **Post-plan additions (2026-07-11):**
> - Holdings X-ray page (`src/moi/report/xray.py`): frozen-weights risk, contribution,
>   correlation, and computed plain-language insights
> - `moi run` — one-shot collect → report → urgent triggers → queue summary
> - Dashboard overhaul: grouped `st.navigation` (Operate / My money / Research) and a
>   **Mission control** landing page — connection board, data-source freshness ×
>   last-run board, run history, and one-click pipeline commands running as detached
>   `python -m moi` subprocesses (job control in `src/moi/ops.py`, unit-tested);
>   data pages degrade gracefully while a job holds the single-writer DB lock
> - **Second full audit (4 parallel review agents, ~40 findings, all fixed):**
>   execution safety (live-state sizing kills fresh-build double-buys; 'unknown'
>   order status after mid-submit failures; approval expiry + revocation; sleeve
>   NLV; price-freshness rail; batch confirmation for live accounts; GTC fill
>   reconciliation; kill-switch file sentinel; per-process IBKR clientId), the
>   **trading unlock window** (`MOI_TRADING_UNLOCK_KEY`, `moi unlock`, 60 min),
>   data layer (per-ticker incremental prices with split/dividend self-healing;
>   13F amendment restatement + EXITED rows; Form 4 amendment dedup; congress/news
>   dedup keys, migration 007; 'partial' run status; per-ticker price-gap
>   detector), quant (composite requires all features; floor sector caps; regime
>   staleness fallback; additive X-ray contribution; backtest entry cost +
>   `--lag-weeks`), ops (job concurrency guard + DB-lock pre-probe; real exit
>   codes; cancel/force-clear; lock-wait for scheduled jobs; alert dedup +
>   stuck-order/stale-approval triggers), and gitleaks pre-commit scanning.
>   Tests 69 → 105.
>
> **Post-plan additions (2026-07-14) — weekly report v2:**
> - **Signal-first ordering contract** (`src/moi/report/weekly.py`): every digest
>   (holdings, whales/insiders, macro, Polymarket, news) is assembled into one
>   bundle *before* any agent runs; every agent receives the full bundle with the
>   proposed actions listed last. Previously theses were written from actions +
>   news alone.
> - **Sell-side assessment:** new `risk` agent grades each action
>   strong/moderate/weak (stored in `suggestions.confidence`, shown in queue and
>   report); new `exit` agent issues KEEP/WATCH/EXIT on every held position,
>   backed by a deterministic `holdings_digest` (composite rank, in/out of target,
>   90-day insider net sells, unrealized P&L). Analyst/bear prompts are
>   direction-aware: SELL/TRIM rows get an exit thesis and the bear argues what
>   selling gives up.
> - **Report layout:** compact action table (score + confidence) with per-ticker
>   detail blocks (thesis / bear case / risk vet) replacing the mega-table; new
>   "Holdings review — sell side" section with a collapsible signal-data appendix.
> - **Phone-friendly HTML:** `src/moi/report/html.py` renders each report to a
>   self-contained `reports/YYYY-Wnn.html` (responsive, dark-mode aware, no
>   external assets); the dashboard offers Markdown and HTML downloads and renders
>   legacy reports on the fly. New dep: `markdown`. Tests 105 → 112.
>
> **Post-plan additions (2026-08-14) — community sentiment + decision scorecard:**
> - **Community-sentiment collector** (`src/moi/ingest/social.py`, migration 009):
>   shells out to a pinned checkout of the last30days engine
>   (`~/.moi/last30days-skill`, v3.19.0; keyless Reddit/HN/StockTwits/GitHub) per
>   ticker — holdings + top-scored candidates, per-ticker cadence window so
>   nightly runs stay cheap. The versioned agent-JSON export lands in
>   `social_signals` + `social_runs`; per-source outcomes are stored so digests
>   report a failed source as a coverage gap, never as "no discussion". The same
>   checkout is symlinked to `~/.claude/skills/last30days` for interactive use.
> - **On-topic gate** (`digests.social_digest`): the engine's relevance score is
>   unreliable at small-cap scale, so digest items must name the company in the
>   title (uppercase-ticker word, $cashtag, distinctive name token, or leading
>   name phrase) — kills keyword-collision junk (FORM/LITE/ONTO are English words).
> - **Decision scorecard** (`src/moi/report/decisions.py`): every approved/rejected
>   suggestion marked to market vs SPY from its decision date (fill price when an
>   order filled, else next close). Approvals are judged by the alpha they earned,
>   rejections by the alpha they dodged; verdicts good/bad/wash/too-early/no-data.
>   Digest joins the signal bundle (agents see how past calls resolved) and the
>   report gains "Community pulse" + "Decision review" sections; the dashboard
>   Journal page now leads with hit-rate tiles, a marked-to-market decisions
>   table, and a per-decision alpha chart.
> - **External-move tracking** (`src/moi/ingest/moves.py`, migration 010): trades
>   made directly in the IB portal are followed silently — the nightly job
>   snapshots the account, diffs consecutive snapshots per account, subtracts what
>   moi's own filled orders explain, and records the rest (`moi collect broker` on
>   demand). Moves matching a recent APPROVED suggestion upgrade it to EXECUTED
>   with a synthetic filled order at the estimated price (avg-cost algebra for
>   buys, latest close for sells); unmatched moves are judged as UNADVISED
>   decisions in the same scorecard (`decision_alpha` sign-normalization: up =
>   good call for any action/status combination). `moi watch` gains a one-time
>   `external_move` alert. First live run retroactively detected 3 real portal
>   trades (MCD/SBUX/MAGS sells). Social sweep selection draws from the *built*
>   (sector-capped) target portfolio, not raw top-N scores, so cap-promoted names
>   are covered too. Tests 112 → 130.

**Working conventions (all phases):**
- Environment: conda via [`environment.yaml`](../environment.yaml); package installed
  editable (`pip install -e .`) from `pyproject.toml`.
- Every phase ends with: `ruff check` + `mypy` clean, `pytest` green, a git commit per
  milestone, and its acceptance gate demonstrated.
- All external I/O goes through a collector class with a common interface
  (`collect(since) -> rows`, idempotent upsert into DuckDB by natural key).
- Secrets only in `.env` (gitignored); every config file has a committed `*.example` twin.
- No phase may consume data the previous phase didn't validate (freshness check first).

**Milestone overview:**

| Phase | Weeks | Deliverable | Gate |
|---|---|---|---|
| 0 | 1–2 | Scaffold + IBKR connectivity + prices | `moi collect prices` idempotent, tests green |
| 1 | 3–5 | All collectors + nightly refresh | `moi collect all` green on `moi status` |
| 2 | 6–9 | Features, ranker, backtest, portfolio | Backtest beats equal-weight after costs |
| 3 | 10–12 | Agents + weekly report + urgent watcher | Full weekly report from real data |
| 4 | 13–15 | Dashboard + approval + paper execution | UI approve → paper fill → journal row |
| 5 | 16–24 | Paper-trade evaluation | 8–12 clean weeks, tracking within tolerance |
| 6 | 25+ | Go live small | Kill-switch drill passed, reduced size live |

---

## Phase 0 — Foundations (weeks 1–2)

**Goal:** a running skeleton — env, config, DB, IBKR paper connection, first data in.

### Tasks
- [x] **0.1 Project scaffold**
  - `pyproject.toml` (name `moi`, `src/` layout, `moi` CLI entry point via typer)
  - `src/moi/__init__.py`, empty subpackages: `ingest/`, `features/`, `ml/`,
    `backtest/`, `risk/`, `report/`, `execute/`, `orchestrator/`
  - `tests/` with a trivial smoke test; `pre-commit` (ruff, ruff-format, mypy)
- [x] **0.2 Config system** — `src/moi/config.py` (pydantic-settings):
  - layered: `config/settings.yaml` (committed defaults) → `config/settings.local.yaml`
    (gitignored) → `.env` (secrets: IBKR port/client-id, API keys, Telegram token)
  - commit `config/settings.example.yaml` and `.env.example`
- [x] **0.3 Database layer** — `src/moi/db.py`:
  - DuckDB file at `data/moi.duckdb`; versioned schema migrations (plain SQL files in
    `src/moi/migrations/`, applied in order, tracked in `schema_version` table)
  - v1 tables: `prices_daily`, `universe`, `run_log` (rest added by later phases)
- [x] **0.4 IBKR connectivity**
  - open IBKR **paper account**; install IB Gateway; document setup in `docs/SETUP.md`
  - `src/moi/ingest/ibkr.py`: connect via ib_async, fetch account summary + positions
  - `moi ibkr ping` CLI command proving connect/disconnect works
- [x] **0.5 Seed universe** — `config/universe.yaml`:
  - hand-curated seed list (~60 tickers across the six sub-sectors of PLAN §2) with
    sub-sector tags; screener automation deferred to Phase 2
- [x] **0.6 Price collector** — `src/moi/ingest/prices.py`:
  - daily OHLCV for universe + benchmarks (SMH, SOXX, SPY): IBKR primary,
    yfinance fallback; 3y backfill; idempotent upsert
  - `moi collect prices` CLI; unit tests with recorded fixtures (respx / parquet fixtures)

### Gate
`moi collect prices` run twice in a row produces identical row counts (idempotency),
3 years of history for the seed universe is present in DuckDB, `moi ibkr ping`
succeeds against the paper gateway, CI-style local checks all green.

---

## Phase 1 — Data spine (weeks 3–5)

**Goal:** every data source from PLAN §4.1 flowing on a nightly schedule, with quality checks.

### Tasks
- [x] **1.1 Whale 13F collector** — `src/moi/ingest/edgar_13f.py` (edgartools):
  - `config/whales.yaml`: tracked managers (Berkshire, Pershing Square, + your picks)
    with CIKs; fetch latest 13F-HR per manager, store holdings + QoQ diff status
    (NEW/INCREASED/DECREASED/CLOSED) into `filings_13f`
- [x] **1.2 Insider collector** — `src/moi/ingest/edgar_form4.py`: Form 4 buys/sells for
  universe tickers → `insider_form4`; cluster-buy detection helper
- [x] **1.3 Congress collector** — `src/moi/ingest/congress.py`:
  - provider adapter interface (`CongressProvider`) with two implementations:
    Quiver Quantitative and Unusual Whales; selected by which API key is present
  - normalize to `congress_trades` (politician, ticker, direction, size band,
    transaction date vs disclosure date — keep both for lag-aware features)
- [x] **1.4 Polymarket collector** — `src/moi/ingest/polymarket.py`:
  - `config/polymarket.yaml`: tracked market slugs/tags (Fed decisions, tariffs,
    AI regulation, elections); Gamma API for metadata, CLOB prices-history for series
    → `polymarket_series` (market, ts, prob)
- [x] **1.5 News ingester** — `src/moi/ingest/news.py`: RSS/PR feeds per ticker +
  sector feeds → `news_items` (dedup by URL hash); no LLM scoring yet (Phase 3)
- [x] **1.6 Macro collector** — `src/moi/ingest/macro.py`: FRED series (rates, PMI,
  etc. from `config/macro.yaml`) → `macro_series`
- [x] **1.7 Data quality** — `src/moi/ingest/quality.py`:
  - per-table freshness/row-count/gap checks; `moi status` prints a red/green table;
    results logged to `run_log`
- [x] **1.8 Scheduling** — `moi collect all` orchestrating every collector with
  structlog output; launchd/cron job nightly 22:00 + `docs/SETUP.md` instructions

### Gate
`moi collect all` completes end-to-end; `moi status` fully green; a week of unattended
nightly runs without manual fixes; each collector has tests with mocked HTTP.

---

## Phase 2 — Features & ML (weeks 6–9)

**Goal:** the quant core — features, ranking model, honest backtest, portfolio constructor.
*This is the phase where the project earns (or loses) its keep. Do not rush the gate.*

> **Gate outcome (2026-07-06): PASSED — with a finding.** The LightGBM ranker had zero
> out-of-sample IC on this 29-name weekly universe (overfits; first run failed the gate).
> A zero-parameter **rank composite** (dist_52w_high + ret_52w + ret_26w − size) achieves
> OOS rank-IC +0.061 (t=3.8), and the top-12 portfolio beats equal-weight after costs
> (Sharpe 1.74 vs 1.51, ann +74% vs +58%). The composite is the production scorer
> (`moi/ml/composite.py`); LightGBM remains a challenger that must beat it OOS to be
> promoted (`moi ml train` reports both). Backtester is a transparent in-house weekly
> engine instead of vectorbt. Caveats: single bull-regime test window; hand-picked 2026
> universe implies survivorship bias in *absolute* returns (relative comparison remains fair).

### Tasks
- [ ] **2.1 Universe screener v2** *(deferred to Phase 5 tuning)* — `src/moi/features/screener.py`: automate PLAN §2
  rules (cap $300M–$30B, ADV > $5M, sector match) on top of the seed list; weekly
  snapshot into `universe` (point-in-time membership — critical for backtests)
- [x] **2.2 Feature store** — `src/moi/features/` one module per family from PLAN §5:
  - `momentum.py`, `fundamentals.py`, `whales.py`, `macro_theme.py`
  - builder writes `features_weekly` (ticker, week, feature, value) with an
    `as_of` discipline: every feature computed only from data available that Friday
- [x] **2.3 Labels** — 13-week forward return relative to universe median;
  `src/moi/ml/labels.py`
- [x] **2.4 Ranking model** — `src/moi/ml/ranker.py`:
  - LightGBM cross-sectional ranker; purged + embargoed walk-forward CV
    (`src/moi/ml/cv.py`); SHAP feature attribution stored per run
  - experiment notebook `notebooks/01_ranker.ipynb`, production entry `moi ml train`
- [x] **2.5 Backtester** — `src/moi/backtest/engine.py`:
  - vectorbt weekly rebalance sim with IBKR-realistic costs (commission + spread by
    ADV bucket); baselines: equal-weight universe, SMH, SPY
  - `moi backtest run` → metrics report (IC, decile spread, Sharpe, maxDD, turnover)
    saved under `docs/backtests/YYYY-MM-DD/`
- [x] **2.6 Regime model v1** — `src/moi/ml/regime.py`: rules on SOX trend, rate-cut
  odds (Polymarket), credit spreads → risk-on/neutral/risk-off scalar
- [x] **2.7 Portfolio constructor** — `src/moi/ml/portfolio.py` (skfolio):
  - constraints from `config/limits.yaml`: max 8%/name, 30%/sub-sector, 10–25
    positions, turnover penalty, ≥8-week min hold, regime-scaled gross exposure
- [ ] **2.8 Conformal confidence** *(deferred; composite has no fitted uncertainty — revisit if LGBM is promoted)* — mapie intervals on ranker output; suggestions
  below confidence threshold marked "weak signal"
- [ ] **2.9 Trend/correlation miner** — `src/moi/features/trends.py`: rolling
  Polymarket/macro ↔ universe-return correlations, regime-change flags → `signals`

### Gate
Walk-forward backtest (≥3y, costs included) beats equal-weight universe on Sharpe **and**
the result is written up in `docs/backtests/` with parameters frozen in config. If the
gate fails: iterate features/labels here — do **not** proceed and compensate with agents.

---

## Phase 3 — Agents & weekly report (weeks 10–12)

**Goal:** the Claude layer — seven agents (PLAN §7), weekly report, urgent watcher.

### Tasks
- [x] **3.1 Agent toolkit** — `src/moi/orchestrator/tools.py`: typed Python functions
  the agents may call (read-only DB queries, feature lookups, filing text fetch);
  no order-placement tool exists in this layer at all
- [x] **3.2 Agent definitions** — `src/moi/orchestrator/agents.py` (Claude Agent SDK):
  Scanner, Quant, Fundamental, Whale-watcher, Macro/trends, Bear, PM — each with a
  focused system prompt and only the tools it needs
- [x] **3.3 Weekly pipeline** — `moi weekly`:
  collect → quality gate → features → ML scores → agents (parallel analysts → Bear
  red-teams every proposed buy → PM merges) → suggestions rows (`PENDING`) +
  markdown report `reports/YYYY-WW.md` (jinja2 template, sections per PLAN §9 p.1)
- [ ] **3.4 Text features** *(deferred: needs a transcript source)* — Claude-scored earnings-call tone / guidance /
  AI-exposure (PLAN §5) cached in `news_items`/`features_weekly` so re-runs are free
- [x] **3.5 Urgent watcher** — `moi watch` (daily 17:30 ET via cron):
  triggers from PLAN §7 (±12% move, earnings surprise, whale filing touching a
  holding, thesis-break level, Polymarket jump >20pts); on fire → mini-report +
  Telegram/email push (`src/moi/report/notify.py`)
- [ ] **3.6 Cost control** — token budget per weekly run logged to `run_log`;
  target < a few $ per week (cache filing texts, only re-analyze changed inputs)

### Gate
`moi weekly` produces a complete, readable report from real data with ≥3 actionable,
explained suggestions (each with thesis, bear-case, confidence); urgent watcher fires
correctly on a replayed historical trigger day; two consecutive weekend runs succeed
unattended.

---

## Phase 4 — Dashboard & approval loop (weeks 13–15)

**Goal:** the friendly UI and the only path to execution — approve on screen, paper-trade.

### Tasks
- [x] **4.1 Streamlit app** — `dashboard/` (`app.py` navigation, `mission.py`,
  `views.py`, `common.py`) implementing the pages from PLAN §9; read-only against
  DuckDB except the approval queue and kill switch, with short-lived connections
  (single-writer DB)
- [x] **4.2 Approval queue** — Approve / Edit size / Reject / Snooze buttons writing
  status transitions to `suggestions` (`PENDING → APPROVED/REJECTED/SNOOZED`),
  with the full card: action, size, limit price, thesis, bear-case, confidence,
  portfolio impact
- [x] **4.3 Executor** — `src/moi/execute/executor.py` (ib_async, paper):
  - consumes only `APPROVED` rows; limit orders GTC with max-slippage guard;
    fill monitoring → `orders` + `portfolio_snapshots`
  - hard rails in code (PLAN §8): universe whitelist, max order value, max daily
    total, no short/derivatives, kill-switch flag in DB checked before every order
  - `moi execute run` (manual or post-approval trigger), full journaling
- [x] **4.4 Safety tests** — unit tests proving the executor refuses: non-whitelisted
  ticker, oversized order, unapproved suggestion, kill-switch on
- [x] **4.5 Report delivery** — weekly report emailed/Telegrammed with dashboard link

### Gate
End-to-end demo: weekly run → suggestion appears in queue → approve in UI → paper
order placed and filled → journal and portfolio pages reflect it. All four safety
tests pass. A rejected suggestion provably never reaches the executor.

---

## Phase 5 — Paper-trade evaluation (weeks 16–24)

**Goal:** 8–12 weeks of full-system paper trading; prove live behavior matches backtest.

### Tasks
- [ ] **5.1 Run the loop** — weekly runs + approvals on the paper account, treating it
  as real money (respond to every queue item within 48h)
- [ ] **5.2 Tracking monitor** — `src/moi/backtest/tracking.py`: weekly live-vs-backtest
  attribution (signal decay, slippage, approval overrides); shown on Model health page
- [ ] **5.3 Review ritual** — 15-minute weekly checklist in `docs/REVIEW.md`
  (data green? model IC in range? suggestions sane? any near-misses?); log kept in repo
- [ ] **5.4 Tuning** — adjust thresholds/limits from evidence; every change goes through
  the Phase 2 backtest gate before deployment; no mid-week strategy edits
- [ ] **5.5 Failure drills** — once during the phase: kill IB Gateway mid-run, corrupt a
  collector response, flip the kill switch — system must degrade to report-only mode

### Gate
≥8 consecutive clean weeks; live weekly returns within agreed tolerance of backtest
expectation (define numerically in week 16, e.g. tracking error < 2%/wk); zero
safety-rail violations; you still *want* to read the Monday report (UX gate).

---

## Phase 6 — Go live, small (week 25+)

- [ ] Switch executor to the real account at **≤25% of intended size**; paper account
  keeps running in parallel as control
- [ ] Re-run kill-switch and max-order drills against the live account (tiny order)
- [ ] Scale in thirds over ~6 weeks only while live matches paper
- [ ] Quarterly: re-validate model (walk-forward re-fit), refresh universe & whale list,
  review costs (API subscriptions, LLM tokens)

---

## Phase 7 — Risk rules, diversified core, White Swan, learning loop

Built after the first live deployment showed the system had a stock picker and no
account-level risk control. The ranking still proposes; these layers decide.

### Tasks
- [x] **Risk engine** (`moi.risk`, `config/risk.yaml`): account drawdown ladder,
  look-through cluster caps, stock-sleeve cap, trailing stops with a re-buy lockout,
  two-speed trend gate with staged tranches, blind-account detection; `moi risk`
- [x] **Executor rails**: tradable-ETF whitelist, whole-account sizing, no-margin cash check
- [x] **Diversified core** (`moi.core.rotation`, `config/core.yaml`): monthly ETF rotation with
  a trend filter, T-bill parking, staged entries, clamped by the risk verdict
- [x] **Watcher on the nightly job**: rule breaches, entry signals, alerts to a log and
  a desktop banner when Telegram is not configured
- [x] **White Swan** (`moi.swan`, `config/swan.yaml`): driver/category map; story
  de-duplication; schema-constrained extraction on a cheap model (extract, never
  forecast); self-calibrating market sensors; shift-versus-baseline news states;
  asymmetric gate; event study of every edge (`moi swan --study`)
- [x] **Learning loop** (`moi.learn`, `config/experiments.yaml`): prediction ledger,
  P&L attribution, shadow book, rules on trial; `moi learn`
- [x] **Policy backtest** (`moi backtest policy`): the account rules replayed on ETF
  history with the live rule functions, with ablations and stress windows
- [x] Dashboard pages: Risk, White Swan, Learning loop
- [x] **Review pass (three independent reviewers; about 30 confirmed findings fixed):**
  model calls given no tools and no inherited permissions; order account verified
  against the broker session; one order per ticker; approvals void after a rerun;
  `ibkr.readonly` made a real rail; dashboard bound to localhost; HTML report escaped;
  drawdown ladder no longer starves the core on rotation; holdings outside the system
  counted in caps, exposure and cash; deposits and withdrawals excluded from the
  drawdown; trend gate starts closed; small risk-driven trims proposed; backtest
  month-ends and stop aligned with live; ledger settles only on fresh prices; story
  de-duplication no longer merges opposite headlines; strict `swan.yaml` validation;
  alert checks isolated from each other. Tests 183 → 223.
- [x] **Weekly routine**: `moi schedule install` (launchd jobs for collection, the
  report, armed orders and the dashboard); the report waits for the broker login and
  announces itself; arming a reviewed batch replaces the typed confirmation; unattended
  orders last one day and are re-priced if unfilled. Tests 223 → 266.
- [ ] Survivorship-free stock universe (needs a source of delisted tickers)
- [x] **Telegram**: SOS, notices and confirmations by level; job-failure alerts with
  recovery; daily digest with a weekly review; report-ready summary; an outbox that
  retries undelivered messages. Tests 266 → 291.
- [x] **Second review pass (three reviewers plus a check against the real plan):**
  sells over the order cap go out in parts; unfilled buys hold their cash across the
  hourly runs; part-fills and cancels at the close re-priced, cancels by hand respected
  (from the broker's log); stuck orders resolvable by hand; USD-only rail; live arming
  needs a key; a report with no actions still voids old approvals. Rules: stale prices
  read as unknown (hold, no stop) instead of a closed gate; dropped universe stocks keep
  their stop; only stop exits lock a name out; locked and stopped names give up their
  ranking slot; stocks first in a theme's room, theme ETF last under the ladder; T-bills
  parked only where the core is not heading; unmanaged holdings shown, kept in the
  shadow book, and named when they break a cap. Ops: missed-week SOS, re-announce,
  collection heartbeat, busy-database counting, two-day threshold for flaky sources,
  log rotation, dashboard restart throttle; Telegram refusals fall back to plain text
  and never block the outbox; account numbers and amounts masked. Tests 291 → 323.
- **Report review (2026-12-05).** A real run read back for mistakes. Polymarket:
  questions past their end date (Polymarket keeps them open while they resolve) are
  dropped from the report, the model features and the freshness check, and alerted as
  ended; nine expired questions replaced. Insiders are counted in people, filings and
  dollars, not transaction lines (one sale filled at twenty prices was twenty "sells").
  The holdings review sees each holding's drop from its high and the rule's decision,
  so it no longer contradicts the rules or mixes P&L with the stop distance. The
  regime figure is labelled as stock-pick sizing, not account exposure. Community:
  only the configured sources (Hacker News, GitHub), never job-board pages; a source
  failing for every ticker two runs in a row raises an alert. Attribution measures
  holdings at the prices each snapshot carried, so a mid-session snapshot no longer
  pushes the day's move into "other". The drawdown high is named "high since the rules
  started" until the rules are a year old, not "12-month high". ib_async logging
  quietened (it printed the account number). Tests 323 → 333.
- **The weekly desk (2026-12-05).** The week's trade plan now comes from an agent, not
  from the ranking alone. `moi desk prepare` writes a brief and a contract of what must
  be decided; a Claude agent (Fable 5.2, high effort, through the Agent SDK on the
  owner's Claude login) reviews its notebook and past calls, queries a read-only copy
  of the database, runs its own tests and writes a target book with a scoreable claim
  per position. The book goes through the same rules (stock policy, White Swan, the
  rules' ETF sizes where they are risk limits, the exposure budget) and becomes the
  queue; the rules' plan is kept as the shadow book, and both sets of claims go to the
  ledger (`weekly-desk` experiment, source `desk`). Sandboxed: no network, writes only
  under `data/desk/`, secret files unreadable, output redacted. Two failures in a week,
  or a plan that does not match the brief, fall back to the rules' plan with a Telegram
  warning. Interactive twin: the `/weekly-desk` skill. Broker requests now time out
  after 60 seconds (ib_async waited forever when TWS lost its link to IBKR). Agent SDK
  0.2.190. The approval card shows the desk's number next to the rules' cut ("the
  desk asked for 33.0%; the rules allow 30.0%"). On Telegram the report-ready message
  names who made the plan (the desk and its model, or the fallback and why), marks the
  rules' cuts and the desk's confidence per action, and gives the desk's scored record
  next to the rules'; the week in review counts the desk's calls. After the first real
  run: the summary keeps its bold and is no longer cut short, a full exit fits in the
  action list, the drawdown reads as a distance (no minus sign), an interactive plan
  names its model, and tests ignore the developer's own bot. White Swan counts as one
  of the desk's signals whatever its mode: the brief carries its record per category
  (did blocking help?), the desk weighs it by that record and keeps a signal
  scoreboard in the notebook, and claims are recorded for the path not taken. Tests
  333 → 353.
- [x] **Stops that act between sittings** (2026-12-05): positions could go through
  the 20% stop with nothing sold, because a stop only proposed a sale for the next
  sitting. `moi standing on` (unlock key) gives a standing approval: the hourly
  job queues and sends the sale of any position past its stop (`execute/standing.py`),
  and keeps a 25% GTC trailing stop order per covered position at the broker
  (`execute/backstop.py`, `exit.broker_stop`). Rails: sell-only and whole-position,
  the backstop is cancelled before moi sells the same shares, never two stops on one
  position, a fired backstop is journaled as moi's own sale. Also fixed: a full exit
  could leave one share behind (the weight arithmetic rounded 20 shares down to 19).
  Migrations 017 and 018. Tests 353 → 376.
- [x] **T-bills hold all idle cash** (2026-12-05, the owner's decision): the parking
  rule used to skip money a staged entry was heading for, which left money
  waiting for staged entries earning nothing for weeks. Now everything beyond the 3% buffer is
  parked (`core/rotation.py` `parkable`), including what the desk holds back
  (`desk/plan.py`); `cash_step` is 1.0. A T-bill purchase over the order cap goes out
  in parts like a sell, last in the batch and only with cash in the account; every
  other buy over the cap is still refused. Tests 376 → 382.
- [x] **Splits** (2026-12-05, found by replaying the week's plan on a copy of the
  database): the broker applies a split to the share count days before the price
  source restates its history, so for a while the shares held are the new count and
  the stored close is the old price. In that window an order would have been priced
  from the wrong close, a new backstop would have been set from the old high (above
  the market, so it would sell at once), and the change in share count would have been
  logged as a trade made outside moi. Now: an order for a held share is refused while
  its stored close is more than 25% from the broker's own price, and the hourly job
  refetches that ticker's prices; the backstop neither places nor cancels a stop on
  such a position; a share-count change that leaves the total cost and the value
  unchanged is read as a split. Also: the standing approval leaves a position to the
  weekly batch when its full sale is already approved and armed there. Tests 382 → 389.
- [x] **Sitting early** (2026-12-05): `moi weekly --early` names the report already
  built as the coming sitting day's, once, so the scheduled routine does not rebuild it
  and void the approvals (`schedule/sitting.py` `hold_early`). Tests 389 → 390.
- [x] **Price history survives a split, and a forming bar is not a close** (2026-12-07):
  a price source that is part-way through restating a split can answer a full refetch
  with a few days. The collector took that for the restated history and replaced the
  stored one with it. Now a refetch shorter than 90% of what is stored never replaces
  it: when every overlapping close differs by one factor and the factor is a split's
  (a whole number or a half, forward or reverse), the stored history is rescaled and
  only new dates are added; otherwise the ticker is left alone and reported as failed
  (`ingest/prices.py` `heal_diverged`, `split_factor`). The collector also drops the bar
  of a New York session that has not closed (before 16:30 there), so a refresh during
  market hours cannot store a moving price as a close. The trading job treats a broker
  that connects and then does not answer (a timeout) like a broker that is down: one
  message, try again next hour. The daily digest's risk check uses the digest's own
  clock. Tests 390 → 395.
- [x] **An order the broker has not acknowledged is not recorded as sent** (2026-12-07):
  TWS can hold an API order without sending it on (a confirmation it is waiting for, a
  read-only login). The executor journaled such an order as submitted, marked its
  suggestion executed and went on to the next one. Now an order with no permId after
  the wait is recorded as `unknown` when TWS has said nothing, or as an `error` with
  the broker's reason when it was turned down; the suggestion stays approved, the batch
  stops at that order, and the line goes out as an SOS message
  (`execute/executor.py` `UNACKNOWLEDGED`, `TURNED_DOWN`). `moi orders --resolve ID
  --as unsent` closes an order that never reached the broker and puts its approval
  back for the next run. An order released late in TWS and filled is found through its
  executions: a completed order comes back without its order id, its shares or its
  price, and the executions carry all three (`_executions`). Tests 395 → 400.
- [x] **The armed batch can be sent on demand** (2026-12-09): Mission control has a
  "Send armed orders" job that runs `moi execute --armed`, the command the hourly job
  runs. Nothing about what may be sent changes: only a batch the owner armed, inside
  the caps, in market hours. Run outside the session, the command now says the market
  is closed where it used to end without a word (`ops.JOBS`, `cli.py`).
- [x] **Orders follow the price now** (2026-12-10): limits were set from the last stored
  close, so after a gap they rested away from the market: no sale filled on one day and
  a third of them on the next. Now an order is sized and priced from the price at the
  moment it is sent (the broker's mark for a share held, a fresh quote for a first
  purchase, the stored close as the fallback), and every hourly run checks the orders
  still live: one whose limit can no longer fill is cancelled and, once the broker
  confirms, sent again at the price now (`reprice_working`, `ingest/quotes.py`). The
  armed run connects under one fixed client id so that it can cancel its own orders. An
  order that ended unfilled no longer uses the daily cap. A one-day order from an ended
  session that the broker no longer lists is closed as expired and goes back on the
  list; before, it stayed "submitted" and blocked its ticker (`orders.tif`, migration
  019). A broker that accepts the connection but does not answer (a timeout) used to end
  the hourly run during the fill sync, before anything was sent; the sync and the stop
  check now skip and the send still runs. Tests 400 → 410.
- [x] **Review of the re-pricing step** (2026-12-10): an independent read of the change
  found that the client library marks an order cancelled on any broker error for it, so
  a refused cancellation looked like a confirmed one and a second live order could have
  followed. A cancellation now counts only when the broker's own open-order list no
  longer holds the order (`cancel_confirmed`, also used for the backstop before a sale).
  Also fixed: a cancellation confirmed after the run was read as a cancel by hand and
  the trade was dropped (the row is now stamped before the request); an order already
  being cancelled was asked twice; an ended one-day order was closed as unfilled without
  consulting its executions; the trading session accepted a start-up that had timed out
  on positions (`strict`); the step cancelled where the send was not allowed. The
  trading connection retries once, and the two updates that put an order back on the
  list are one transaction. `.gitignore` also covers database files outside `data/`,
  key files and Streamlit secrets. Checked read-only against live TWS: the fixed
  client id connects and reconnects at once, with a complete start-up. Not yet seen
  live: an actual cancel and re-send. Tests 410 → 417.
- [x] **Scan after a week offline** (2026-12-19): Polymarket retired the CLOB
  `prices-history` endpoint (it answers 410), so the prediction-market series stopped
  on 10 December; the collector now reads the Data API (`token_id`, `bucket_seconds`,
  paged) and parses both shapes. The stale-approval reminder fired for every approved
  suggestion from an earlier run and for approvals past the executor's age limit, none
  of which can be sent (31 reminders in a week for one real case); it now covers only
  approvals that can still go out. Tests 417 → 418.
- [x] **Mistakes and lessons** (2026-12-19): the ledger scores forecasts, and none of
  the first two weeks' real losses were forecasts (limits priced from an old close, a
  host asleep during the session, a batch that lapsed half sent, a collector failing
  for a week unnoticed). `learn/mistakes.py` adds what the trades have made or cost by
  kind, three checks over the journal and the run log (`shortfall`, `lapsed`,
  `outage`) and a `lessons` table (migration 020): what happened, cost, cause, what
  was changed, and the check that would see it again. A fixed lesson whose check fires
  after its fix date is reported as come back. The desk owes a lesson for every
  finding without one (a new brief section and method step) and files them through
  `proposals.json`; the weekly report prints the result. Fixed alongside: the decision
  review judged one decision up to three times when a plan was rebuilt before it
  traded; the Saturday message gave a "week" figure built on a reading a week old (it
  now says the account was not read, and otherwise names the two dates); `moi desk
  prepare` failed when no single stock was held. Tests 418 → 433.
- [x] **Scan after a second week offline** (2026-12-25): five faults, none found by a
  loss. (1) Stored adjusted closes were refreshed for the last seven days only, so a
  dividend never restated the older history and every return across a payment date
  lost the payment (the ledger, the trade table, the core rule's month-end reading). A
  mismatch in the adjusted close now refetches the ticker's history, as a mismatch in
  the close already did. (2) The ledger scored from the price frozen with the claim,
  which reads a split as a crash; it now starts from the stored history on the
  claim's date. (3) The trading run treated every weekday as a session: on a holiday
  an armed order would have waited at the broker and filled at the next open on an old
  price. `schedule/market_days.py` holds the exchange's holidays and short days by
  rule. (4) The daily collection held the database from its first step to its last;
  on a sleeping machine that was most of a day and the hourly trading run found it
  busy. It now opens the database per step (`collect_in_turns`). (5) The learning
  section's account return ignored listed deposits. New check `unanswered`: a plan
  left three days with nothing decided, priced by what its moves have done since.
  Tests 433 → 453.
- [x] **A market fund for idle money** (2026-12-25): the owner's goal is to beat the
  S&P 500, and an account half in T-bills cannot. The rules could only buy an ETF the
  rotation picked, so idle money had one home. A tradable ETF with `role: market`
  (`config/universe.yaml`) now takes what the picks and the theme ETF leave unused, up
  to `market_weight` of the account (`config/core.yaml`), in the same weekly steps as
  a pick (`core/rotation.py` step 3b). It is last in the exposure budget: a pick, the
  cash buffer, a cluster cap or the drawdown ladder take its room first, and such a
  cut is a ceiling for the desk. New ledger source `market_fund` and experiment
  `market-fund`, live by the owner's decision, not by a passed gate. Tests 453 → 460.

### Gate
A rule that can add risk or change sizing stays in shadow until its ledger source has
the number of scored claims and the hit rate set in `config/experiments.yaml`; flipping
it to binding is a human edit, recorded in git. Rules that only reduce risk are live at
once and measured for what they cost. The policy backtest is an upper bound (the rules
were designed in hindsight); the ledger is the evidence.

---

## Cross-cutting notes

- **Testing:** collectors mocked with respx/fixtures; ML tested on synthetic frames
  (leakage tests: shuffle-future must destroy IC); executor tested against IBKR paper.
- **Ordering rationale:** data before features, features before ML, ML gate before
  agents (so the LLM narrates a validated signal instead of masking a weak one),
  agents before UI, UI before any order ever leaves the machine.
- **Biggest schedule risks:** Phase 2 gate (may take extra weeks — accept it),
  IBKR market-data subscriptions (order early in Phase 0), congress-API choice
  (adapter interface keeps it swappable).
