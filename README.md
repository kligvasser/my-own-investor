# my-own-investor (`moi`)

**A rule-based, human-approved portfolio copilot for Interactive Brokers.**

Every week `moi` reads the market, applies a fixed set of risk rules, and queues buy and
sell suggestions on a dashboard. You approve or reject each one. Nothing trades without
your click.

![Approval queue](docs/assets/dashboard.png)

## How it decides

1. **Risk rules come first** ([config/risk.yaml](config/risk.yaml)). A 15% account
   drawdown limit, caps on any single theme (counted whether held as stocks or as an
   ETF), trailing stops, and a trend gate that says when to get back in and how much.
2. **A diversified core** ([config/core.yaml](config/core.yaml)). About 70% of the
   account rotates monthly across sector, international, bond, gold and commodity ETFs,
   by momentum with a trend filter. A slot with no good pick sits in T-bills.
3. **A capped stock sleeve** ([config/universe.yaml](config/universe.yaml)). At most 30%
   in ranked small and mid-cap hardware stocks.
4. **White Swan** ([config/swan.yaml](config/swan.yaml)). A map of what moves each
   category: rates, credit, oil, AI spending and so on. A cheap model reads every news
   story and records which drivers it reports a change in. It can block adding to a
   category whose drivers turned negative. It runs in shadow mode until it earns trust.
5. **A learning loop** ([config/experiments.yaml](config/experiments.yaml)). Every rule
   output is saved as a checkable claim ("X beats Y over N days") and scored when due.
   A rule that fails its bar gets removed; a shadow rule that passes gets switched on.

Claude agents then write a thesis, a bear case and a confidence grade for each
suggestion. They explain the rules. They cannot change them.

## Once a week

`moi schedule install` sets up the routine (macOS). Your part is one sitting a week:

1. **Log in to TWS** on the sitting day (Sunday by default). The report builds itself
   once the broker is reachable.
2. **Review** when the notification arrives. The approval page opens on its own.
3. **Approve and arm.** Arming, with your unlock key, lets the scheduled job send
   exactly the orders you approved after the next US market open.

After that the job places the orders, retries what did not fill, and sends one summary
a day while anything is in flight. Data collection and alerts run daily on their own.

With a Telegram bot configured ([setup](docs/SETUP.md#7-telegram)) your phone gets an
SOS when a rule is breached or a job breaks, a digest every morning, and the report
summary when it is ready.

## Safety

- Only suggestions you approved can execute, and approvals expire after 7 days.
- Paper accounts by default. Live trading needs an explicit opt-in and your
  confirmation: typed at the terminal, or given in advance by arming the reviewed
  batch with your unlock key. An approval made after arming is not sent until you arm
  again.
- No shorting, no margin, per-order and per-day dollar caps, a ticker whitelist.
- Order placement is off until you set `MOI_IBKR__READONLY=false`.
- The dashboard serves this machine only.
- Orders are sized from live broker state, never from stored weights.
- A kill switch (`moi kill on`) blocks everything.

## Quickstart

```bash
conda env create -f environment.yaml && conda activate my-own-investor
pip install -e ".[dev]"

cp .env.example .env     # set MOI_EDGAR_IDENTITY, optional API keys
moi db init
moi collect all          # prices, filings, news, macro
moi weekly --no-llm      # first report, numbers only
moi dashboard
```

Broker, API keys and scheduling: [docs/SETUP.md](docs/SETUP.md).

## Everyday commands

| Command | What it does |
|---|---|
| `moi run` | Collect data, write the weekly report, queue suggestions |
| `moi dashboard` | Review and approve suggestions, see holdings, rules and results |
| `moi risk` | Drawdown, concentration, stops, and whether re-entry is allowed |
| `moi swan` | What is moving each category right now |
| `moi learn` | How past claims turned out, and which rules are passing |
| `moi schedule install` | Install the weekly routine's scheduled jobs |
| `moi arm` / `moi disarm` | Let the scheduled job send the approved orders, or withdraw that |
| `moi execute` | Place approved orders yourself, with a typed confirmation |
| `moi watch` | Urgent alerts: stops hit, drawdown, big moves, a blind account |
| `moi kill on\|off` | Kill switch |

`moi --help` lists the rest.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the system works and where the code lives
- [docs/SETUP.md](docs/SETUP.md): environment, broker, scheduling
- [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md): build history with acceptance gates
- [docs/backtests/](docs/backtests/): dated backtest reports

`reports/` and `data/` hold personal financial information and are git-ignored.

## Honest limits

The rules were written after a concentrated first deployment took a deep drawdown, with
that episode in view. Backtests of rules chosen in hindsight flatter them. The evidence
that counts is the prediction ledger, which only scores claims made in advance.

This is a personal research tool. Its output is not financial advice.

## License

[MIT](LICENSE)
