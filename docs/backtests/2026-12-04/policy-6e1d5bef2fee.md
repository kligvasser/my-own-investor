# Policy backtest — 2015-12-08 to 2026-12-04

The account rules in `config/risk.yaml` and `config/core.yaml`, replayed daily on ETF history with the live rule functions. The theme satellite is the cluster proxy ETF, not picked stocks.

> These rules were chosen after the 2026 drawdown, with this history in view. Read the numbers as an upper bound. The prediction ledger (`moi learn`) is the out-of-sample evidence.

| variant | return / yr | volatility | worst drawdown | worst 12-month drawdown | avg invested | avg satellite |
|---|---|---|---|---|---|---|
| Live policy | +12.9% | 12.4% | -13.2% | -13.2% | 81% | 15% |
| No drawdown ladder | +14.8% | 12.7% | -14.6% | -14.6% | 83% | 16% |
| No look-through cap | +13.4% | 13.9% | -16.2% | -15.6% | 85% | 22% |
| Drawdown limit 10% | +11.3% | 11.1% | -13.2% | -12.2% | 74% | 14% |
| Drawdown limit 20% | +14.5% | 12.6% | -14.6% | -14.6% | 83% | 16% |
| Drawdown limit 25% | +14.8% | 12.7% | -14.6% | -14.6% | 83% | 16% |
| SPY buy and hold | +14.1% | 17.8% | -33.7% | -33.7% | 100% | 0% |

The 15% limit held in this history: the live policy's worst 12-month drawdown was -13.2%.

| stress window | live policy | SPY |
|---|---|---|
| 2018 Q4 (2018-09-20 → 2018-12-24) | -12.8% | -19.3% |
| 2020 crash (2020-02-19 → 2020-03-23) | -10.4% | -33.7% |
| 2022 (2022-01-03 → 2022-12-30) | -8.5% | -18.6% |
| 2026 H2 (2026-06-22 → 2026-12-31) | -3.0% | -1.5% |

| year | live policy | SPY |
|---|---|---|
| 2015 | -0.1% | -0.9% |
| 2016 | +8.9% | +13.6% |
| 2017 | +19.6% | +20.8% |
| 2018 | -6.1% | -5.2% |
| 2019 | +15.8% | +31.1% |
| 2020 | +20.5% | +17.2% |
| 2021 | +24.1% | +30.5% |
| 2022 | -8.5% | -18.6% |
| 2023 | +16.2% | +26.7% |
| 2024 | +18.8% | +25.6% |
| 2025 | +15.6% | +18.0% |
| 2026 | +19.1% | +7.9% |
