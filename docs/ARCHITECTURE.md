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

`moi weekly` runs `report/weekly.py`. The scheduled routine starts it on the sitting day
once the broker is logged in (see [The weekly routine](#the-weekly-routine)):

```
ranking ──► risk rules ──► White Swan gate ──► diversified core ──► rules' plan
(proposes)  (clamp)        (may block adds)    (fills the rest)        │
                                                                       ▼
            brief ──► the desk (agent: reads, queries, tests, decides) ──► target book
                                                                       │
            the same rules and White Swan cut the desk's book ◄────────┘
                                   │
                                   ▼
            suggestions (PENDING) ──► you approve ──► executor
            learning loop records the desk's and the rules' claims
```

1. **Ranking** (`ml/`). A zero-parameter composite (52-week-high proximity, 26/52-week
   momentum, size tilt) ranks the stock universe and proposes a sleeve.
2. **Risk rules** (`risk/`, `config/risk.yaml`). `assess` reads the account first, so
   names the rules are selling or have locked out never take a slot in the ranking;
   `apply_policy` then clamps the proposal. See the table below.
3. **White Swan** (`swan/`, `config/swan.yaml`). In `binding` mode, a category whose
   score stayed negative for two weekly readings blocks *adding* to its tickers. In
   `shadow` mode it is only logged and shown.
4. **Diversified core** (`core/`, `config/core.yaml`). The month's ETF picks, sized into
   whatever the stock sleeve left, under the same risk verdict.
5. **Actions** are the difference between target and held weights. That is stage 1
   (`plan_week`); no model is involved.
6. **The desk** (`desk/`). `prepare` writes a brief (`data/desk/YYYY-Www/brief.md`
   and `brief.json`): the rules' plan, risk, core, White Swan, holdings, the ranking,
   White Swan's record category by category, how the desk's past calls scored, and a
   map of the database. Every signal, White Swan included, counts in proportion to
   its measured record: the desk keeps a signal scoreboard in its notebook, goes with
   the better record when signals disagree, and records a claim for the path it did
   not take so the ledger learns which was right. A Claude agent
   (`desk.model`, Fable 5.2 at high effort) works through `desk/instructions.md`: it
   reviews its notebook and past calls, queries the database read-only, runs its own
   tests, and writes `proposals.json`, a target weight per ticker with a thesis, a bear
   case, a confidence grade and a claim the ledger can score. `plan_desk` puts that
   book through the same rules: `apply_policy` for stocks, White Swan blocks, the rules'
   ETF sizes as ceilings where they are risk limits, and the exposure budget. Tickers
   the desk did not decide on follow the rules' plan. The agent runs sandboxed (no
   network, writes only under `data/desk/`) and the database is not held while it
   works. If it fails twice, or its plan does not match the brief, the week falls back
   to the rules' plan, with the agent roles in `orchestrator/agents.py` writing the
   commentary, and Telegram says why.
7. **Suggestions** are stored as `PENDING`. If the broker was unreachable, nothing is
   stored: sizes against a stale book would be wrong.
8. **Learning loop** (`learn/`) freezes this week's claims and reports how earlier ones
   turned out.

## The weekly routine

`moi schedule install` writes four launchd jobs (`schedule/launchd.py`). Between two
sittings everything runs on its own; the owner logs in to TWS, reviews, approves, arms.

| Job | When | What it does |
|---|---|---|
| `com.moi.collect` | daily 06:30 | Collects data, labels stories, scores due claims, runs the alert checks |
| `com.moi.weekly` | hourly on the sitting day and the next morning | `moi weekly --auto`: builds the week's report once, then exits at once |
| `com.moi.trade` | hourly | `moi execute --armed`: sends armed orders in US market hours on trading days, nothing outside them |
| `com.moi.dashboard` | always | The dashboard on `127.0.0.1` |

**The report waits for the broker** (`schedule/sitting.py`). Every order is sized
against the live account, so a report built with TWS logged out would queue nothing.
The job says once that it is waiting, polls, builds the report when the account can be
read, then notifies and opens the approval page. A report built but never announced is
announced by the next run. If the last run of the week (Monday afternoon) still finds
no report, it raises an SOS: no report means no orders that week.

**Arming** (`execute/arming.py`) is how orders go out unattended. It freezes the list of
approved suggestion ids, signs it with the unlock key, and lapses after `arm_days`. The
trading job sends only what is on that list. An approval given later is not sent until
the owner arms again; a new weekly report clears the list.

**The trading job** (`schedule/trade.py`) asks the New York clock what to do:

- *Open* (09:35 to 15:50 ET): reconcile earlier orders, check every order still live
  against the price now, then send what is left of the armed batch. A buy waiting for
  cash from a sell goes out an hour later.
- *After the close*: orders last one day. One that lapsed unfilled (or part-filled)
  goes back on the list and the rest is priced afresh at the next open. One summary is
  sent.
- *Closed*: nothing, except caretaking: it retries undelivered messages, rotates the
  job logs, and notices a daily collection that stopped running.

A sell larger than the per-order cap goes out in cap-sized parts, one per hourly run,
until the position reaches its target; a buy that large is refused. Cash for buys sent
but not filled yet counts as spent.

**The price of an order is the price at the moment it is sent**: the broker's own
mark for a share already held, a fresh one-minute quote for a ticker bought for the
first time (`ingest/quotes.py`, used only when newer than 20 minutes), and the last
stored close when neither is known. The limit sits 1% beyond it. The stored close stays
as a sanity check: an order is refused while the two are more than 25% apart.

**A live order is checked every hour** (`reprice_working`). A sell whose limit is above
the price now, or a buy whose limit is below it, cannot fill where it is. The job
cancels it and, once the broker confirms, sends it again at the price now, sized from
the live position, so shares that filled in the meantime are not sold or bought twice.
An order whose limit can still fill is left alone, and one whose cancellation is not
confirmed stays as it is and keeps its ticker blocked. The broker lets only the client
that placed an order cancel it, so the armed run always connects under one client id
(`TRADE_CLIENT_OFFSET`). An order that ended unfilled does not count against the daily
cap; only its filled share does.

**A cancellation counts only on the broker's word** (`cancel_confirmed`). The client
library shows an order as cancelled on any error the broker returns for it, and that
includes a refused cancellation of an order that is still live. So after a cancel
request the open orders are asked for again, and an order still on that list is not
cancelled: nothing new is sent for it. The same check guards the backstop stop that
is cancelled before a sale. The order row is stamped before the request, so a
confirmation that arrives after the run is recognised by the next fill sync as moi's
own cancellation (the order goes back on the list) and not as one made by hand (which
is never sent again). Nothing is cancelled where the send that follows is not allowed:
under the kill switch, with order placement off, or for a stop exit without the
standing approval.

**The trading session must start complete.** A session whose start-up requests
(positions, open orders, account values) did not all come back is refused
(`ib_connection(strict=True)`): orders are sized from the positions, and an empty list
read as "nothing held" would buy a position a second time. The orders wait for the
next hourly run.

The broker forgets a day's orders when it restarts. A one-day order from a session that
has ended and that the broker no longer lists cannot be live: it is closed as expired
and its suggestion goes back on the list (`orders.tif` records each order's lifetime).

An order cancelled by hand in TWS during its session stays cancelled: the broker's log
says when the cancel happened, and only a cancel at the close counts as lapsed. To stop
an armed order, revoke it on the approval page, disarm, or use the kill switch. An
order TWS has no record of is settled with `moi orders --resolve ORDER_ID`.

### Stops between sittings

Arming covers what was approved at the sitting. A stop that fires on a Tuesday is not
in that list, so by default it only reports. The owner can give a second, narrower
advance confirmation: the standing approval (`execute/standing.py`, signed with the
unlock key like an armed batch, without an expiry).

- The hourly job calls `queue_stop_exits` before it sends. A managed position past its
  trailing stop gets a `SELL` to zero with `origin = 'stop'`, already approved. The
  executor's unattended path accepts the armed batch and these, nothing else, and
  refuses a stop-origin suggestion that is not a full sale. Its limit sits 5% under the
  price now instead of 1%.
- Stop exits are outside the weekly cycle: they do not date the latest run and a new
  report does not void them. The rule is re-read on every run instead, and an exit whose
  stop no longer holds is withdrawn while no order of its is working.
- `execute/backstop.py` keeps one GTC trailing stop order per covered position at the
  broker, `exit.broker_stop` below the high. A stop that fires is journaled as a
  suggestion and a filled order, so the decision journal, the outside-trade detector
  and the 28-day lockout all see it as moi's own sale.
- Two sell orders on one position could sell it twice. So no backstop is placed for a
  position whose exit is working, the executor cancels a ticker's backstop immediately
  before it sells and holds the sale if the broker does not confirm, and a trailing
  stop found at the broker that moi did not journal is left alone and not doubled.
- The broker lets only the API client that placed an order cancel it, so all backstop
  calls connect under one fixed client id.

## The rules

| Rule | Setting | What it does |
|---|---|---|
| Drawdown ladder | limit 15%, starts at 7.5% | Full exposure until the account is 7.5% below its 12-month high, then cut linearly to 25% invested at 15%. While it is active no new stocks are bought; the core may still rotate, sized to the cap. Deposits and withdrawals are not counted as gains or losses. |
| Cluster cap | 30%, look-through | A theme counts whether it is held as stocks or as an ETF (a broad ETF counts in part). |
| Stock sleeve cap | 30% | All single stocks together. |
| Position cap | 5% | One stock. |
| Trailing stop | 20% from the high since entry | Forces an exit; a name a stop sold cannot be re-bought for 28 days. Other sales (rotation, trims, sales by hand) lock nothing. Under the standing approval the exit goes out at the next open, and a 25% trailing stop order rests at the broker. |
| Trend gate | 50 and 200-day averages, 2% band, 5 confirming days | Says when re-entry into a theme is allowed: one third above the fast average, the rest above the slow one. Closed until prices open it; a closed gate exits the stock sleeve. Never adds to a loser. |
| Stale prices | no close in 7 days | A stale theme proxy reads as *unknown*, not closed: the sleeve is held, no buys and no exits. A holding with stale prices gets no stop. Both are reported. |
| Blind account | snapshot older than 3 days | Reported as blind, never as empty. Nothing is queued. |
| Core rotation | top 5 of 17 ETFs, 3/6/12-month momentum | A pick must be above its 10-month average, else the slot holds T-bills. Entries are staged 5% a week. A 3% cash buffer is always kept; T-bills hold all other idle money. |
| Market fund | up to 15% of the account (`market_weight`) | A broad fund (`role: market`) holds money the picks and the theme ETF leave unused, in place of T-bills. Entered 5% a week; sold first when a pick, a cap or the ladder needs the room. `market_weight: 0` switches it off. |

Everything is sized against the whole account. Holdings the system does not manage
(a benchmark ETF, a stock outside the universe) still use up cluster room, exposure
under the ladder, and cash; they are listed in the risk summary and kept in the shadow
book. When they alone break a cap, the breach says to reduce them by hand. A stock
dropped from the universe is still managed until it is sold: it keeps its stop.

Inside a theme's 30%, stocks have the first claim; a theme ETF gets what is left. Under
the drawdown ladder the exposure budget is filled core first (as held, then this week's
staged adds) and the theme ETF last, so the concentrated bet is cut before the
diversified one.

The market fund is the owner's decision, not a signal: it is not ranked with the core
funds and needs no trend. It takes what is left after the picks and the theme ETF, up to
its share, and is the first thing sold when room is short (a fifth slot filling, the
ladder, a cluster cap if the fund is partly the theme). A cut for room is a limit the
desk cannot overrule, and the desk cannot buy more of it than the rules size. While it
is held or bought the ledger carries its claim (`market_fund`: it beats T-bills over 13
weeks), so the decision is scored like any rule.

T-bills hold everything the week's plan leaves unused beyond the 3% buffer and the
market fund. That includes money a staged entry will take over the next weeks, and whatever the desk
holds back: the T-bills are sold down again as each step is bought. A T-bill purchase
is the one buy that may exceed `max_order_usd`: it goes out in cap-sized parts, last in
the batch and only with cash already in the account.

A split reaches the broker's share count before the price history is restated. While
the stored close of a held share is more than 25% from the broker's own price, no
order is sized from it and no stop order is placed or cancelled on it; the hourly job
refetches the prices, and the restated history replaces the stored one. The change in
share count is not logged as a trade.

The drawdown is measured from `policy_start` in `config/risk.yaml` (the day these rules
were adopted), not from the account's all-time high: losses taken before the rules
existed do not hold the ladder on forever. Moving that date resets the ladder.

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
  direction, horizon. The prices of the day are kept with it as a record; scoring
  starts from the stored history on that same date, which follows a later split or
  dividend. It is scored when due. One claim per source, subject and month.
- **Experiments** (`config/experiments.yaml`). Each rule has a minimum number of
  resolved claims and a hit-rate bar, and a status: collecting, passing or failing.
  A shadow rule goes live only after it passes.
- **Attribution.** The account's return is split into market, category choice, stock
  selection and the rest.
- **Shadow book.** What the account would have returned had every weekly target been
  followed exactly, with the unmanaged holdings left as they were.

Only exits that forecast something are claimed: a trailing stop and a closed trend
gate. An exit forced by the ladder or a blind account says nothing about the stock.

### Mistakes and lessons

The ledger scores forecasts. Most of what goes wrong is not a forecast, so a second
loop (`learn/mistakes.py`) looks at what was done:

- **What the trades have done so far.** Every filled order since the rules started,
  grouped by kind (stocks sold, theme ETF sold, core ETFs bought, T-bills) and marked
  to the latest close, with what the shares have paid out since the fill. A sale is
  judged by what the shares sold are worth now.
- **Four checks**, run from the journal and the run log, each finding dated and, where
  it can be measured, priced in dollars:
  - `shortfall`: a day's fills landed more than 0.5% of their value away from the
    closes the plan was approved on.
  - `lapsed`: an approval older than a week that was never sent, or sent only in part,
    and not replaced by a later trade in the same ticker.
  - `unanswered`: a plan left three days or more with not one suggestion decided,
    priced by what its moves have done since it was queued.
  - `outage`: a scheduled job that did nothing but fail for three days or more.
- **Lessons** (table `lessons`). One row per mistake: what happened, its cost, the
  cause, what was changed, and the check that would see it again (`shortfall`, or
  `outage:collect.broker` to watch one job). A lesson is `open` or `fixed` with a date.
  A finding dated after the fix means the fix did not hold, and the report says so.

The checks cannot write a lesson; they only find. The desk owes one for every finding
no lesson speaks for (the brief lists them), adds the mistakes no check can see (a
decision made on an unchecked number, a figure passed on wrongly), and says in its
review what the week's plan does about each open lesson. Lessons arrive in
`proposals.json` and are stored when the plan is submitted; the weekly report prints
the trade table, the findings and the lessons in its learning section.

The decision review counts each decision once: an approval that never traded and was
replaced by a later plan for the same ticker is left out.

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
- Per-order and per-day dollar caps. A sell over the order cap is split into parts; a
  buy over it is refused. An order whose fate is unknown keeps consuming the daily
  budget until reconciled.
- The account must report in USD; moi does not guess exchange rates.
- Orders are sized from live broker state at execution time. Prices older than 7 days
  size nothing.
- Paper sessions only unless `allow_live` is set. A live batch needs the owner's
  confirmation: typed at the terminal inside a 60-minute unlock window, or given in
  advance by arming the reviewed batch with the unlock key. Paper is read from the
  broker session, not from a setting, and every order names its account.
- Arming bypasses only those interactive steps. Every other check here applies to each
  unattended order. Arming is refused while `ibkr.readonly` is on, and on a live account
  without an unlock key.
- Kill switch backed by a file, so it works while the database is locked.

Untrusted text (headlines, social posts, filings) is treated as data everywhere: it is
escaped in the HTML report, passed as an argument to the desktop notifier, bound as SQL
parameters, and shown to models that have no tools, inherit no permissions, and whose
output is either prose or a schema-checked label.

The dashboard has no login and can approve suggestions, so it serves this machine only
unless started with `moi dashboard --host`.

## Notifications

Every message goes to `data/alerts.log` and a desktop banner, and to Telegram when a bot
is configured (`report/notify.py`, `report/telegram.py`). Four levels: SOS, notice,
done, routine.

- **Alerts** (`orchestrator/watch.py`) run with the daily collection. Rule breaches,
  stuck orders and broken checks are SOS; the rest go out together as notices. Each is
  sent once per cool-down. The reminder about an approval that was never executed
  covers only approvals that can still be sent: not one from before the latest weekly
  run, and not one older than the executor accepts.
- **Job health** (`schedule/health.py`). Every scheduled run reports its outcome. A job
  that starts failing raises one SOS, stays quiet while it keeps failing, and sends one
  message when it works again. A data source alerts after two bad days in a row, so a
  one-day blip says nothing. A job that keeps finding the database held by something
  else is reported after a few runs. The daily collection leaves a heartbeat, and the
  hourly trading job raises an SOS when it is more than 30 hours old. The state is a
  file, so it works when the database is the thing that broke.
- **Digests** (`report/digest.py`). One daily message after the collection, with a
  review of the week on the day before the sitting, and a summary when the weekly
  report is ready. A digest is recorded before it is sent, so there is never a second
  one for the same day.
- **Outbox.** A Telegram message that could not be delivered is kept and sent by the
  next hourly run, marked as delayed, for up to three days.

Messages built from data are escaped. URL query strings, key and token parameters and
bot tokens are stripped from every message; account numbers, and dollar amounts unless
`notify_amounts` is on, are masked before a message goes to Telegram (the local log
keeps them). A message Telegram refuses (bad markup) is sent again as plain text, and
dropped if that is refused too, so it never blocks the outbox. Telegram errors never
carry the request URL. The bot is outgoing only.

## Data

Collectors (`ingest/`) are idempotent upserts into one DuckDB file, `data/moi.duckdb`.
DuckDB allows one writer, so only one `moi` pipeline process runs at a time.

| Source | Used for |
|---|---|
| yfinance, IBKR | Daily prices, account snapshots |
| SEC EDGAR | 13F whale holdings, insider Form 4 |
| FRED | Rates, inflation, jobs, credit spreads, oil, dollar |
| RSS feeds | News stories for White Swan and the digests |
| Polymarket (Gamma for metadata, the Data API for daily history) | Event probabilities |
| last30days engine | Community sentiment |
| Quiver / Unusual Whales (optional) | Congressional trades |

The daily job (`moi collect all`) runs the collectors, then labels new stories, logs
driver and category states, scores due predictions, and runs the alert checks. It opens
the database for each step and lets go in between, so the hourly trading run is never
shut out for the length of a collection (on a machine that sleeps, that can be hours).

Prices are stored with a dividend-adjusted close, and every return is measured on it.
A dividend restates the adjusted close of every earlier day, so when the days refetched
each morning disagree with the stored ones on either close, that ticker's whole history
is fetched again. A split is handled the same way.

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
  report/        weekly pipeline, digests, markdown and HTML, notifications, Telegram
  desk/          the weekly desk: brief, agent runner, its plan cut by the rules
  orchestrator/  agent roles (fallback commentary), urgent alerts
  execute/       approval queue, arming, and the order layer with its safety rails
  schedule/      the weekly routine: scheduled report, armed orders, job health, launchd
  ingest/        collectors and the daily runner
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
  moment an order is sent, only the executor's own rails apply.
- Unattended orders are limit orders 1% beyond the price at the moment of sending, and
  are re-priced once an hour. A price that moves more than 1% between the reading and
  the order's arrival leaves it unfilled until the next hourly run. The quote for a
  ticker not yet held comes from Yahoo and can lag by a minute or more.
- The trading job knows the exchange's holidays and short days by rule
  (`schedule/market_days.py`), not a closure the exchange announces on its own. An order
  sent on such a day waits for the next session.
- The routine needs TWS to stay logged in through the week (its auto-restart setting)
  and a fresh login after IBKR's weekly reset. Without it the job reports that it could
  not send.
- Deposits and withdrawals must be listed by hand (`config/flows.local.yaml`). An
  unlisted withdrawal reads as a loss; an unlisted deposit reads as a gain and raises
  the high the drawdown is measured from.
- The ranking backtest covers one bullish regime.
- 13F and congressional data arrive weeks late and are treated as context.
- Attribution is exact for buy-and-hold and approximate when trades happen between
  snapshots; the remainder is reported as "other".
- White Swan has one live episode behind it. It stays in shadow mode until the ledger
  says otherwise.
