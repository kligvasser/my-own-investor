# my-own-investor (`moi`)

**A rule-based copilot for an Interactive Brokers account that asks you for one
decision a week.**

`moi` collects market data every day, applies a fixed set of risk rules, and once a week
proposes buys and sells. You approve them. Orders go out on their own after the next US
market open, and your phone hears about anything that needs you.

![Approval queue: a stop-loss sell and a capped trim with the desk's number next to the rules' cut, three approved ETF buys, and the Arm button](docs/assets/approval-queue.png)

## Your week

1. **Sunday: log in to TWS.** The weekly report builds itself once the broker is reachable.
2. **Review** when the notification arrives. The approval page opens on its own.
3. **Approve and arm** with your unlock key. That's it until next Sunday.

Between sittings `moi` places the armed orders, retries what did not fill, sends a
digest every morning, and raises an SOS if a rule is breached or a job breaks.

## How it decides

Rules decide, the ranking only proposes, and every rule is scored against what happened.

1. **Risk rules** ([config/risk.yaml](config/risk.yaml)): a 15% drawdown limit, 30% per
   theme counted through ETFs, 5% per stock, 20% trailing stops, and a trend gate that
   says when to get back in.
2. **A diversified ETF core** ([config/core.yaml](config/core.yaml)): about 70% of the
   account, rotated monthly by momentum with a trend filter. A broad market fund holds
   idle money up to a set share; the rest beyond a 3% buffer sits in T-bills.
3. **A capped stock sleeve** ([config/universe.yaml](config/universe.yaml)): at most 30%,
   in ranked small and mid-cap hardware names.
4. **White Swan** ([config/swan.yaml](config/swan.yaml)): reads every news story for
   changes in what drives each category, and can block adding to one that turned bad.
5. **A learning loop** ([config/experiments.yaml](config/experiments.yaml)): every rule's
   output is saved as a claim and scored when due; rules that fail their bar go.

Each week **the desk**, a Claude agent (Fable 5.2, high effort, on your Claude
subscription), studies the week: it reads a brief of the account, the rules' plan and
the data, runs its own statistics on a read-only copy of the database, reviews how its
past calls did, weighs each signal (White Swan included) by its measured record, and
writes a target book with a thesis, a bear case, a confidence grade
and a scoreable claim per position. The risk rules and White Swan then cut that book
(stops stand, caps and the exposure budget hold), and what is left becomes the approval
queue. If the desk fails, the queue is the rules' own plan. Run it yourself with the
`/weekly-desk` skill in Claude Code, or let the Sunday routine run it headless.

## Safety

- Nothing is sent that you did not approve. Arming freezes exactly the approved list,
  signed with your unlock key, and lapses after 5 days.
- One exception you can switch on: a standing approval for stops (`moi standing on`).
  A position that closes past its stop is then sold at the next US open without waiting
  for the weekly sitting, and a wider trailing stop order rests at the broker for the
  days the Mac is off. It can only sell, and only a whole position past its stop.
- Per-order and per-day dollar caps, no margin, no shorting, a ticker whitelist.
- Orders are sized from the live account at the moment they are sent.
- A kill switch (`moi kill on`) blocks everything. Order placement is off until you set
  `MOI_IBKR__READONLY=false`.
- The dashboard serves this machine only. The Telegram bot only sends.

## Get started

```bash
conda env create -f environment.yaml && conda activate my-own-investor
pip install -e ".[dev]"
cp .env.example .env        # identity, API keys, Telegram bot, unlock key
moi db init && moi collect all
moi weekly --no-llm         # a first report, numbers only
moi schedule install        # the weekly routine and the dashboard (macOS)
moi notify test             # check Telegram
```

Broker, keys, Telegram and the TWS settings the routine needs:
[docs/SETUP.md](docs/SETUP.md).

| Command | What it does |
|---|---|
| `moi dashboard` | Approve, arm, and see holdings, rules and results |
| `moi risk` · `moi swan` · `moi learn` | The rules, the news drivers, the scorecard and the lessons |
| `moi notify digest` | Today's digest |
| `moi arm` · `moi disarm` | Arm or withdraw the approved orders |
| `moi standing on\|off\|status` | The standing approval for stops |
| `moi kill on\|off` | Kill switch |

`moi --help` lists the rest.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how it works and where the code lives
- [docs/SETUP.md](docs/SETUP.md): install, broker, scheduling, Telegram
- [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md): build history
- [docs/backtests/](docs/backtests/): dated backtest reports

`reports/` and `data/` hold personal financial information and are git-ignored.

## Honest limits

The rules were written after a concentrated first version took a deep drawdown.
Backtests of rules chosen in hindsight flatter them; the evidence that counts is the
prediction ledger, which only scores claims made in advance. This is a personal
research tool, not financial advice.

[MIT License](LICENSE)
