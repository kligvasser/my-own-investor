# Setup

## 1. Environment

```bash
conda env create -f environment.yaml
conda activate my-own-investor
pip install -e ".[dev]"
pre-commit install
```

## 2. Configuration

```bash
cp .env.example .env
```

Edit `.env`:

| Variable | Required | Purpose |
|---|---|---|
| `MOI_EDGAR_IDENTITY` | yes (for 13F/insider data) | SEC-mandated contact, e.g. `Jane Doe jane@example.com` |
| `MOI_FRED_API_KEY` | recommended | macro series — free at fred.stlouisfed.org |
| `MOI_QUIVER_API_KEY` | optional (paid) | congressional trades |
| `MOI_IBKR__PORT` | if not default | 7496 TWS live · 7497 TWS paper · 4001/4002 Gateway |
| `MOI_TELEGRAM_BOT_TOKEN` / `MOI_TELEGRAM_CHAT_ID` | recommended | alerts, daily digest, weekly summary on your phone ([setup](#7-telegram)) |
| `MOI_IBKR__READONLY` | default true | while true, `moi execute` refuses every order; set to `false` once you want moi to place approved orders |
| `MOI_ALLOW_LIVE` | opt-in, default false | lets `moi execute` trade a live (`U…`) account; per-order/daily caps still apply |
| `MOI_TRADING_UNLOCK_KEY` | recommended for live | arming rail: live execution requires `moi unlock` (or the dashboard unlock), opening a 60-min window — generate with `openssl rand -hex 24` |

Machine-specific non-secret overrides go in `config/settings.local.yaml`
(see `config/settings.example.yaml`). Precedence: env vars > `.env` >
`settings.local.yaml` > `settings.yaml`.

### Community sentiment (optional, free)

`moi collect social` shells out to a pinned checkout of the
[last30days](https://github.com/mvanhorn/last30days-skill) research engine for
Hacker News and GitHub discussion of holdings and top candidates (keyless; the
sources are set in `social.sources` in `config/settings.yaml`. Reddit refuses keyless
access since November 2026 and needs Reddit credentials in
`~/.config/last30days/.env` before it can be added back):

```bash
git clone --branch v3.19.0 --depth 1 \
  https://github.com/mvanhorn/last30days-skill ~/.moi/last30days-skill
```

Without the checkout the collector logs a warning and skips — nothing else breaks.
Knobs (cadence, ticker cap, source restriction) live under `social:` in
`config/settings.yaml`. To bump the pinned version, `git fetch --tags && git checkout
v3.x.y` in that directory — the collector validates the export's `schema_version` and
skips a run rather than store misparsed evidence.

### Trading outside moi (IB portal)

You can trade directly in the IB portal / TWS — the decision journal follows
silently. The daily job snapshots the account (when TWS/Gateway is reachable),
diffs consecutive snapshots, and records any change moi's own orders don't explain
(`moi collect broker` runs it on demand). Detected moves are matched to a recent
APPROVED suggestion when one exists; otherwise they're tracked as UNADVISED and
marked to market vs SPY just like queue decisions. Practical notes:

- Leave TWS or IB Gateway running at the daily collect so snapshots land
  daily; with daily snapshots the detection date ≈ the trade date. After a gap the
  next snapshot still catches everything — the window is just wider and the
  mark-to-market baseline is the detection date, not the (unknown) trade date.
- Fill prices are estimates: avg-cost algebra for buys, the latest close for sells.
- `moi watch` raises a one-time `external_move` alert per detected unadvised move.

## 3. Interactive Brokers

1. Install **Trader Workstation** (or IB Gateway) and log in.
   - *Reading your live account* (reports, snapshots) is safe: use your live login
     with **Read-Only API** checked.
   - *Executing approved orders* requires the **paper** account (`DU…` login) — the
     executor refuses live accounts unless `allow_live: true` is set deliberately.
2. Enable the API: *File → Global Configuration → API → Settings*
   - ☑ Enable ActiveX and Socket Clients
   - ☑ **Read-Only API** (uncheck only on the paper account when you want fills)
   - Socket port matching your `.env`; add `127.0.0.1` to Trusted IPs
3. Verify: `moi ibkr ping`

## 4. First run

```bash
moi db init            # create DuckDB + apply migrations
moi collect all        # all sources; congress/macro skip without keys
moi status             # freshness board — aim for green
moi weekly             # full pipeline: the desk decides, the rules cut (or --no-desk, --no-llm)
moi dashboard          # browse it — start at Mission control (this machine only)
```

From here on you rarely need the terminal: the dashboard's **Mission control** page
shows every connection and data source green/red and runs any pipeline command
(collect, report, full `moi run`, fill sync, …) as a background job with a live log
(written to `data/joblogs/`). **Send armed orders** runs the hourly trading job on
demand: the same batch, the same caps, US market hours only. Outside them it says so
and sends nothing.

Two of the jobs build a trade plan, and they are not the same. **Report (AI)** is
`moi weekly`: the desk agent decides and the rules cut. **Full pipeline** is `moi run`:
it collects everything and builds the rules' plan, without the desk. Either one replaces
the plan in the queue: suggestions approved before it are marked outdated and are never
sent, and the batch is disarmed. Approve and arm again after every run.

Notes:
- **DuckDB is single-writer** — don't run two `moi` pipeline processes at once.
  Mission control refuses to launch a job while another process holds the lock, the
  scheduled jobs wait up to 15 minutes for a competing writer, and data pages degrade
  to a "database busy" notice while a job runs.
- Price collection is incremental **per ticker** (new/lagging tickers heal
  automatically) and self-repairs after splits/dividend restatements by comparing the
  refetch overlap and re-pulling a diverged ticker's full history. `--full` remains
  for a complete rebuild.
- **Executing live orders by hand:** `moi execute` prints the whole batch and asks for
  typed confirmation on a live account; with `MOI_TRADING_UNLOCK_KEY` set, you must also
  `moi unlock` (or use the dashboard sidebar) first — the window auto-relocks after
  60 minutes. `moi kill on` (or `data/KILL`) blocks everything regardless. To have
  approved orders sent for you instead, see [the weekly routine](#6-the-weekly-routine-macos-launchd).
- The dashboard has no login and can approve suggestions. It listens on `127.0.0.1`
  only; `moi dashboard --host 0.0.0.0` opens it to your network, at your own risk.
- Streamlit's first launch asks for an email on stdin; this repo's setup writes
  `~/.streamlit/credentials.toml` to skip it (done automatically if you used the
  bundled instructions).

## 5. The rules

Four files hold the decisions; change them, not the code:

| File | What it sets | See it with |
|---|---|---|
| `config/risk.yaml` | drawdown limit, caps, stops, the re-entry trend gate | `moi risk` |
| `config/core.yaml` | the diversified ETF core: weight, slots, momentum and trend windows | `moi weekly` |
| `config/swan.yaml` | White Swan drivers, categories, thresholds, `mode: shadow` or `binding` | `moi swan` |
| `config/experiments.yaml` | the bar each rule must clear in the prediction ledger | `moi learn` |

Notes:
- Set `policy_start` in `config/risk.yaml` to the day you adopt the rules. The drawdown
  is measured from the highest account value since then (at most 12 months back).
- White Swan labels news with a small Claude model through your Claude login (the
  Agent SDK). The daily job labels only new stories. To label the stored history
  once, run `moi swan --backfill`; `moi swan --history 26` then rebuilds the weekly
  record, marked as backfilled.
- The weekly desk (`desk:` in `config/settings.yaml`) runs Claude Code through the
  Agent SDK on your Claude login: `claude-fable-5-2`, effort `high`, falling back to
  `claude-opus-5-5`, with a dollar budget, a turn limit and a timeout. It needs
  `claude-agent-sdk>=0.2.190` (older bundled CLIs reject these models). It works in a
  sandbox: no network, writes only under `data/desk/`, the database read-only. Step by
  step: `moi desk prepare` (writes the brief), `moi desk sql "SELECT …"`, `moi desk
  check`, `moi desk submit`; or `moi desk run` for the whole thing headless. In Claude
  Code, `/weekly-desk` does the same interactively (set `/model` to Fable 5.2, high).
- `moi swan --study` checks every driver-to-category edge against what happened next.
  `moi backtest policy` replays the risk rules and the core on ETF history.
- Deposits and withdrawals are not performance. List them in
  `config/flows.local.yaml` (git-ignored), one per line, for example
  `- {date: 2027-01-15, amount: -15000}`. Without it a withdrawal looks like a loss and
  can engage the drawdown ladder.
- Alerts always go to `data/alerts.log` and, on macOS, a desktop banner. Telegram is
  used as well when its two variables are set ([setup](#7-telegram)).

## 6. The weekly routine (macOS launchd)

```bash
moi schedule install     # write and load the jobs; run again after changing settings
moi schedule status
moi schedule remove
```

This installs four user agents in `~/Library/LaunchAgents`:

| Job | When (local time) | Log |
|---|---|---|
| `com.moi.collect` | daily 06:30 | `data/collect.log` |
| `com.moi.weekly` | hourly on `weekly_day` and the next morning | `data/weekly.log` |
| `com.moi.trade` | every hour at :40 | `data/trade.log` |
| `com.moi.dashboard` | always running, `http://127.0.0.1:8501` | `data/dashboard.log` |

`weekly_day`, `arm_days` and `dashboard_port` are in `config/settings.yaml`. Job logs
over 5 MB are moved to `<name>.log.1`.

Your week:

1. On the sitting day, log in to TWS. If you forget, a notification asks once, and an
   SOS on Monday afternoon says the week went without a report.
2. When the report is ready a notification arrives and the approval page opens.
   Approve (one by one, or **Approve all**), then **Arm** with your unlock key.
3. Nothing else. Orders go out after the next US open, priced from the price at that
   moment. One still unfilled an hour later is cancelled and sent again at the price
   then (you get a message when that happens). The batch is retried daily until it
   lapses, and a summary arrives after each close with activity.

To sit down a day or two early, build the report (`moi weekly`, or the desk skill) and
run `moi weekly --early`. The report already built then stands in for the coming
sitting day: the routine does not rebuild it, so approvals and the armed batch stay in
force. It applies to that one week.

One-time setup for unattended orders:

- `.env`: `MOI_IBKR__READONLY=false`, `MOI_ALLOW_LIVE=true` for a live account, and
  `MOI_TRADING_UNLOCK_KEY` so that arming needs a secret. Run `moi schedule install`
  afterwards so the dashboard picks the change up.
- TWS, *Global Configuration → Lock and Exit*: choose **Auto restart**, so the session
  survives the week. IBKR still asks for a full login after its weekly reset; that
  login is step 1.
- TWS, *Global Configuration → API → Settings*: **Read-Only API** unchecked.
- Keep the Mac awake and logged in. A job missed during sleep runs on wake.

After time away (a week or more), two logins have usually lapsed, and each one stops a
different part of the routine:

- **TWS.** Without it no account snapshot is taken, the Sunday report waits and then
  gives up, and armed orders are not sent. The daily Telegram message says "Account:
  not read since …". Log in to TWS; the next daily job takes a fresh snapshot.
- **Claude.** The news labelling and the weekly desk run on your Claude login, and an
  unused login expires. The daily message then shows `collect.swan` failing, and the
  logs say "OAuth session expired". Open Claude Code once (or run `claude` and log in);
  the next daily job labels the backlog, or run `moi swan --extract` right away.

An armed batch lapses after `arm_days` (five) and an approval after seven, so orders
that did not go out in that time need a new report, approval and arming. `moi status`
shows which sources are stale, and `moi risk` the account against its stops.

Stopping things: **Revoke** on the approval page removes one order, `moi disarm`
withdraws the batch, `moi standing off` withdraws the standing approval for stops and
cancels the stop orders at the broker, `moi kill on` blocks everything,
`moi schedule remove` uninstalls.

### Stops that do not wait for Sunday

By default a stop only reports: the sale is proposed in the next weekly report and
waits for your approval. `moi standing on` changes that. It shows what it would do
right away, asks you to confirm, and takes the unlock key. From then on:

- **Stop exits.** Every hour in US market hours the trading job re-reads the stop rule.
  A managed position past its stop is queued as a sale, already approved, and sent as a
  one-day limit order 5% under the price at that moment (so it fills in a falling market). You get
  an SOS when it is queued. Rejecting it on the approval page holds it for a week.
- **Broker backstop.** For each stock and theme ETF the stop rule covers, a GTC trailing
  stop order rests at the broker, `exit.broker_stop` below the high (25%; the rule
  itself is 20%, so the rule normally acts first). It works with the Mac off. The
  hourly job replaces it when the position changes and cancels it before moi sells the
  same shares.

Things to know:

- `moi standing status` shows the approval, the positions past their stop, and the stop
  orders journaled at the broker. `moi standing off` withdraws it; the kill switch
  overrides it without cancelling what already rests at the broker.
- If you sell a position by hand in TWS, cancel its trailing stop there too. Otherwise
  the stop still covers shares you no longer hold until the next hourly run cancels it.
- A backstop sells the whole position in one market order when it fires. It is not
  bound by `max_order_usd`, and in a gap it fills below its stop price.
- A stop you cancel in TWS is placed again within the hour; turn the approval off to
  stop that.
- TWS must allow orders from the API (the same settings as above). The first real stop
  order is worth watching in TWS: this order type is tested against a simulated broker,
  not against a live one.

A sell larger than `max_order_usd` goes out in parts, one per hour, until it is done.
So does a purchase of T-bills (the cash ETF): it is bought last, with cash already in
the account, a part at a time. Any other buy over the cap is refused.
An order refused because "the stored price is far from the broker's" is waiting for a
split to reach the price history: moi refetches the prices every hour and sends the
order once they agree. `moi collect prices` does the same by hand.
An order stuck as `submitted` or `unknown` for a day raises an SOS. Run
`moi orders --sync` with TWS up; if TWS has no record of it, check the account and
settle it with `moi orders --resolve ORDER_ID --as cancelled` (or `--as filled`).
`moi orders` lists the ids.
An `UNKNOWN` line means TWS took an order and did not send it on: look at TWS for a
confirmation it is waiting for, a read-only login, or the API settings ("Read-Only
API" off, "Bypass Order Precautions for API Orders" on). The batch stops at that order.
If you release the order in TWS, the next run picks it up. If TWS has no trace of it,
`moi orders --resolve ORDER_ID --as unsent` puts its approval back and the next run
sends it again.

Notifications always go to `data/alerts.log` and a desktop banner; Telegram is added
when its token is set.

## 7. Telegram

1. In Telegram, talk to **@BotFather**, send `/newbot`, and copy the token it gives you.
2. Open your new bot and press **Start** (a bot cannot write to you first).
3. Find your chat id: message **@userinfobot**, or reuse the id you use for another bot
   of yours. In a private chat it is your own user id, the same for every bot.
4. Put both in `.env` as `MOI_TELEGRAM_BOT_TOKEN` and `MOI_TELEGRAM_CHAT_ID`.
5. `moi notify test` sends a test message. `moi notify digest` shows today's digest
   without sending it; add `--send` to deliver it.

What arrives:

| Message | When | Rings |
|---|---|---|
| 🆘 SOS | a stop or the drawdown ladder, an order whose fate is unknown, armed orders that could not be sent, a scheduled job that stopped working | always |
| ⚠️ Notice | TWS login needed, suggestions not approved or armed, big moves, stale data | yes |
| ✅ Done | orders placed, a failed job working again | yes |
| 📈 Daily digest | each morning after the collection: account against the market, drawdown and ladder, movers, orders, what needs you, data health | silent |
| The week | in the digest on the day before the sitting: the week against the market, orders, claims scored (and how many were the desk's) | silent |
| 📋 Report ready | when the weekly report is built: who made the plan (the desk and its model, or the rules and why the desk did not), the desk's summary, the proposed actions with the desk's confidence and ✂️ where the rules cut what it asked for, the desk's record against the rules', the risk position | yes |
| ⚠️ Desk fallback | the desk failed or its plan did not match the brief: the queue is the rules' plan | yes |
| After the close | on a day orders were sent or are still waiting | yes |

Settings in `config/settings.yaml`: `daily_digest`, `notify_amounts` (dollar amounts are
left out unless this is true), `notify_attach_report` (also upload the weekly HTML
report, which carries the desk's full analysis and its review of past calls; off by
default because a bot chat is not end-to-end encrypted).

A failing job alerts once, stays quiet while it keeps failing, and says when it works
again; a data source alerts after two bad days in a row. Account numbers are masked in
Telegram messages, and dollar amounts too unless `notify_amounts` is on. A message that could not be delivered is kept in `data/outbox.jsonl` and sent by
the next hourly run, marked as delayed. The bot only sends: it reads no messages and
takes no commands. Bot chats are not end-to-end encrypted, which is why amounts and the
full report are off by default.

## 8. Development

```bash
ruff check . && ruff format --check .   # lint / format
mypy                                     # strict type-check
pytest                                   # no network or broker needed
moi backtest run                         # gated walk-forward backtest of the ranking
moi backtest policy                      # replay of the account rules
```

Conventions: the design is in [ARCHITECTURE.md](ARCHITECTURE.md), the build log in
[IMPLEMENTATION.md](IMPLEMENTATION.md); collectors are idempotent upserts; anything
touching money lives behind the executor's safety rails and its tests.
