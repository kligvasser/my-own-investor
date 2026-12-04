# Architecture

How `moi` works today and where the code lives. For the build history see
[IMPLEMENTATION.md](IMPLEMENTATION.md); the original design is kept in
[PLAN.md](PLAN.md).

## The idea in one paragraph

The first version ranked hardware stocks and bought the top of the list. It had no
account-level rules, so when its one theme unwound the account went down with it. The
current version turns that around: **rules decide, the ranking only proposes, and every
rule is scored against what happened next.** Most of the money sits in a diversified
ETF core. Stock picking is a capped sleeve. A human approves every order.

## The weekly decision, step by step

`moi weekly` (Saturday job) runs `report/weekly.py`:

```
ranking ──► risk rules ──► White Swan gate ──► diversified core ──► actions
(proposes)  (clamp)        (may block adds)    (fills the rest)        │
                                                                       ▼
            agents write thesis, bear case, grade ──► suggestions (PENDING)
                                                                       │
            learning loop records this week's claims                   ▼
                                                          you approve ──► executor
```

1. **Ranking** (`ml/`). A zero-parameter composite (52-week-high proximity, 26/52-week
   momentum, size tilt) ranks the stock universe and proposes a sleeve.
2. **Risk rules** (`risk/`, `config/risk.yaml`). `assess` reads the account and
   `apply_policy` clamps the proposal. See the table below.
3. **White Swan** (`swan/`, `config/swan.yaml`). In `binding` mode, a category whose
   score stayed negative for two weekly readings blocks *adding* to its tickers. In
   `shadow` mode it is only logged and shown.
4. **Diversified core** (`core/`, `config/core.yaml`). The month's ETF picks, sized into
   whatever the stock sleeve left, under the same risk verdict.
5. **Actions** are the difference between target and held weights. That is stage 1
   (`plan_week`); no model is involved.
6. **Agents** (`orchestrator/agents.py`) annotate each action and review every held
   position. They get no tools and cannot change an action.
7. **Suggestions** are stored as `PENDING`. If the broker was unreachable, nothing is
   stored: sizes against a stale book would be wrong.
8. **Learning loop** (`learn/`) freezes this week's claims and reports how earlier ones
   turned out.

## The rules

| Rule | Setting | What it does |
|---|---|---|
| Drawdown ladder | limit 15%, starts at 7.5% | Full exposure until the account is 7.5% below its 12-month high, then cut linearly to 25% invested at 15%. While it is active no new stocks are bought; the core may still rotate, sized to the cap. Deposits and withdrawals are not counted as gains or losses. |
| Cluster cap | 30%, look-through | A theme counts whether it is held as stocks or as an ETF (a broad ETF counts in part). |
| Stock sleeve cap | 30% | All single stocks together. |
| Position cap | 5% | One stock. |
| Trailing stop | 20% from the high since entry | Forces an exit; the name cannot be re-bought for 28 days. |
| Trend gate | 50 and 200-day averages, 2% band, 5 confirming days | Says when re-entry into a theme is allowed: one third above the fast average, the rest above the slow one. Closed until prices open it. Never adds to a loser. |
| Blind account | snapshot older than 3 days | Reported as blind, never as empty. Nothing is queued. |
| Core rotation | top 5 of 17 ETFs, 3/6/12-month momentum | A pick must be above its 10-month average, else the slot holds T-bills. Entries are staged 5% a week. A 3% cash buffer is always kept. |

Everything is sized against the whole account. Holdings the system does not manage
(a benchmark ETF, a stock outside the universe) still use up cluster room, exposure
under the ladder, and cash.

The ladder is a brake, not a guarantee: a gap down can overshoot the limit.
`moi backtest policy` replays these rules on ETF history and shows what each one costs
and saves. The rules were chosen after the 2026 drawdown, so that backtest is an upper
bound.

## White Swan

A black swan is a rare shock nobody modelled. White Swan is the opposite: ordinary,
visible changes in the forces that move a category.

- **Drivers** are forces such as rates, credit stress, oil, the dollar, AI spending,
  hardware orders, crowding. Each has one fixed question.
- **Categories** are what the account can buy. Each lists the drivers it is exposed to
  and the sign.
- **News side.** Items are merged into stories. A cheap model answers, per story: what
  kind of item is this, is the change lasting, and which drivers does it *report* a
  change in, up or down. It extracts. It never forecasts. Opinion pieces, price recaps
  and promotions carry no weight. A driver's news state is the *shift* of its net
  direction over 28 days against its own previous 91 days, because raw news is
  permanently bullish.
- **Market side.** Sensors read the same drivers from stored data (yields, CPI,
  unemployment, credit spreads, oil, the dollar), as a z-score of the recent change
  against three years of history, with publication lags respected.
- **Category score** is the mean of sign × driver state. At or below −0.25 the category
  is negative.
- **The gate is asymmetric.** A negative reading can block adds. A positive reading
  never sizes anything.

`moi swan --study` scores every edge of the map against what the category did next.
So far the study finds almost no edge with enough evidence, which is why the gate is in
shadow mode. Labels created after the fact are stored as backfilled and do not count as
proof.

## Learning loop

- **Prediction ledger.** Every rule output becomes a claim: subject, benchmark,
  direction, horizon. Base prices are frozen when it is made. It is scored when due.
  One claim per source, subject and month.
- **Experiments** (`config/experiments.yaml`). Each rule has a minimum number of
  resolved claims and a hit-rate bar, and a status: collecting, passing or failing.
  A shadow rule goes live only after it passes.
- **Attribution.** The account's return is split into market, category choice, stock
  selection and the rest.
- **Shadow book.** What the account would have returned had every weekly target been
  followed exactly.

## Safety

The executor (`execute/executor.py`) is the only code that places orders. Its checks are
in code and covered by tests:

- Only `APPROVED` suggestions execute. Approvals expire after 7 days, and at once when
  the weekly report runs again (the rules were re-evaluated).
- One order per ticker, and none while an earlier order for it may still be working.
- `ibkr.readonly` is on by default and refuses every order until you turn it off.
- Ticker whitelist: active universe stocks and ETFs marked tradable.
- No shorting (sells capped at held quantity) and no margin (a buy must be covered by
  cash).
- Per-order and per-day dollar caps. An order whose fate is unknown keeps consuming the
  daily budget until reconciled.
- Orders are sized from live broker state at execution time. Prices older than 7 days
  size nothing.
- Paper sessions only unless `allow_live` is set; live batches are printed and need a
  typed confirmation; an optional unlock key opens a 60-minute window. Paper is read
  from the broker session, not from a setting, and every order names its account.
- Kill switch backed by a file, so it works while the database is locked.

Untrusted text (headlines, social posts, filings) is treated as data everywhere: it is
escaped in the HTML report, passed as an argument to the desktop notifier, bound as SQL
parameters, and shown to models that have no tools, inherit no permissions, and whose
output is either prose or a schema-checked label.

The dashboard has no login and can approve suggestions, so it serves this machine only
unless started with `moi dashboard --host`.

## Data

Collectors (`ingest/`) are idempotent upserts into one DuckDB file, `data/moi.duckdb`.
DuckDB allows one writer, so only one `moi` pipeline process runs at a time.

| Source | Used for |
|---|---|
| yfinance, IBKR | Daily prices, account snapshots |
| SEC EDGAR | 13F whale holdings, insider Form 4 |
| FRED | Rates, inflation, jobs, credit spreads, oil, dollar |
| RSS feeds | News stories for White Swan and the digests |
| Polymarket | Event probabilities |
| last30days engine | Community sentiment |
| Quiver / Unusual Whales (optional) | Congressional trades |

The nightly job (`moi collect all`) runs the collectors, then labels new stories, logs
driver and category states, scores due predictions, and runs the alert checks.

## Code map

```
config/
  risk.yaml  core.yaml  swan.yaml  experiments.yaml   the rules
  universe.yaml  whales.yaml  news.yaml  macro.yaml  polymarket.yaml   the inputs
src/moi/
  risk/          drawdown ladder, caps, stops, trend gate
  core/          the diversified ETF rotation
  swan/          drivers, story labelling, states, the edge study
  learn/         prediction ledger, experiments, attribution, shadow book
  ml/            stock ranking and the stock sleeve
  features/      point-in-time features for the ranking
  backtest/      walk-forward ranking backtest; policy replay
  report/        weekly pipeline, digests, markdown and HTML, notifications
  orchestrator/  agent roles, urgent alerts
  execute/       approval queue and the order layer with its safety rails
  ingest/        collectors and the nightly runner
  migrations/    SQL, applied in order on connect
  cli.py  ops.py  db.py  config.py
dashboard/       Streamlit app: Operate, My money, Rules, Research
tests/
```

## Dashboard

| Group | Pages |
|---|---|
| Operate | Mission control (connections, freshness, one-click jobs), weekly report, approval queue |
| My money | Portfolio, holdings X-ray, journal with the decision scorecard |
| Rules | Risk, White Swan, learning loop |
| Research | Candidates, whales, trends, model health |

The dashboard never runs pipeline code in-process. Mission control starts one background
job at a time and data pages show a "database busy" notice while it holds the lock.

## Known limits

- The stock universe is hand-curated, so absolute backtest returns carry survivorship
  bias. The crowding sensor has the same bias when replayed on past dates.
- The risk rules bind when a suggestion is created. Between the weekly run and the
  moment you execute, only the executor's own rails apply.
- Deposits and withdrawals must be listed by hand (`config/flows.local.yaml`);
  an unlisted withdrawal reads as a loss.
- The ranking backtest covers one bullish regime.
- 13F and congressional data arrive weeks late and are treated as context.
- Attribution is exact for buy-and-hold and approximate when trades happen between
  snapshots; the remainder is reported as "other".
- White Swan has one live episode behind it. It stays in shadow mode until the ledger
  says otherwise.
