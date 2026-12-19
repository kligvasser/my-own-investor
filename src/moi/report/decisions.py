"""Decision outcomes — were our approvals and rejections right, marked to market?

Every decided suggestion is scored by forward alpha vs SPY from the decision date:
an approved BUY is good when the name has since beaten SPY, a rejected BUY is good
when the name has since lagged it (the miss we dodged), and sells mirror that. So
both action *and* inaction are judged against the same benchmark, and a decision is
never called "correct" just because the stock went up in a market that went up more.

All deterministic SQL — the agents narrate these numbers, they never compute them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import duckdb

BENCHMARK = "SPY"
WASH_BAND = 0.01  # |alpha| below one point is a coin flip, not a verdict
MIN_DAYS = 7  # younger decisions are "too-early" to judge
BUY_SIDE = {"BUY", "ADD"}
DECIDED = ("APPROVED", "REJECTED", "EXECUTED")
# Statuses where the book actually holds the exposure the action names — an
# UNADVISED buy took exposure exactly like an approved one, just without asking.
EXPOSURE_STATUSES = {"APPROVED", "EXECUTED", "UNADVISED"}


@dataclass(frozen=True)
class DecisionOutcome:
    suggestion_id: str
    decided_at: datetime
    ticker: str
    action: str  # BUY | ADD | TRIM | SELL
    status: str  # APPROVED | REJECTED | EXECUTED
    confidence: str | None
    baseline_price: float | None  # fill price when an order filled, else next close
    baseline_date: date | None
    latest_price: float | None
    latest_date: date | None
    ticker_ret: float | None  # since decision
    bench_ret: float | None  # SPY over the same window
    alpha: float | None  # ticker_ret - bench_ret
    verdict: str  # good | bad | wash | too-early | no-data


def _first_close_on_or_after(
    con: duckdb.DuckDBPyConnection, ticker: str, day: date
) -> tuple[date, float] | None:
    return con.execute(
        "SELECT date, close FROM prices_daily WHERE ticker = ? AND date >= ? "
        "AND close IS NOT NULL ORDER BY date LIMIT 1",
        [ticker, day],
    ).fetchone()


def _last_close(con: duckdb.DuckDBPyConnection, ticker: str) -> tuple[date, float] | None:
    return con.execute(
        "SELECT date, close FROM prices_daily WHERE ticker = ? AND close IS NOT NULL "
        "ORDER BY date DESC LIMIT 1",
        [ticker],
    ).fetchone()


def _outcome(
    con: duckdb.DuckDBPyConnection,
    *,
    suggestion_id: str,
    decided_at: datetime,
    ticker: str,
    action: str,
    status: str,
    confidence: str | None,
    fill_price: float | None,
) -> DecisionOutcome:
    # A real fill beats a close: the executed price is what the decision cost, and it
    # anchors the window at the decision date itself, not the next stored price row.
    if fill_price:
        baseline_price: float | None = fill_price
        baseline_date: date | None = decided_at.date()
    else:
        base = _first_close_on_or_after(con, ticker, decided_at.date())
        baseline_date, baseline_price = base if base else (None, None)
    last = _last_close(con, ticker)
    latest_date, latest_price = last if last else (None, None)

    ticker_ret = bench_ret = alpha = None
    age_days = 0
    if baseline_price and latest_price and baseline_date and latest_date:
        age_days = (latest_date - baseline_date).days
        if latest_date > baseline_date:
            ticker_ret = latest_price / baseline_price - 1
            b0 = _first_close_on_or_after(con, BENCHMARK, baseline_date)
            b1 = _last_close(con, BENCHMARK)
            if b0 and b1:
                bench_ret = b1[1] / b0[1] - 1
                alpha = ticker_ret - bench_ret

    if baseline_date is None or latest_price is None:
        verdict = "no-data"
    elif age_days < MIN_DAYS:
        verdict = "too-early"
    elif alpha is None:
        verdict = "no-data"
    elif abs(alpha) < WASH_BAND:
        verdict = "wash"
    else:
        wanted_exposure = (action in BUY_SIDE) == (status in EXPOSURE_STATUSES)
        verdict = "good" if (alpha > 0) == wanted_exposure else "bad"

    return DecisionOutcome(
        suggestion_id=suggestion_id,
        decided_at=decided_at,
        ticker=ticker,
        action=action,
        status=status,
        confidence=confidence,
        baseline_price=baseline_price,
        baseline_date=baseline_date,
        latest_price=latest_price,
        latest_date=latest_date,
        ticker_ret=ticker_ret,
        bench_ret=bench_ret,
        alpha=alpha,
        verdict=verdict,
    )


def decision_outcomes(con: duckdb.DuckDBPyConnection) -> list[DecisionOutcome]:
    """Forward-return accounting for every decided suggestion, oldest first."""
    rows = con.execute(
        """
        SELECT s.id, s.decided_at, s.ticker, s.action, s.status, s.confidence,
               max_by(o.fill_price, o.filled_at) FILTER (o.status = 'filled') AS fill_price
        FROM suggestions s
        LEFT JOIN orders o ON o.suggestion_id = s.id
        WHERE s.status IN ('APPROVED', 'REJECTED', 'EXECUTED') AND s.decided_at IS NOT NULL
          -- An approval that never traded and was replaced by a later plan for the same
          -- ticker put no money anywhere: judging it again next to the one that did
          -- trade counts one decision two or three times.
          AND NOT (s.status = 'APPROVED'
                   AND NOT EXISTS (SELECT 1 FROM orders f
                                   WHERE f.suggestion_id = s.id AND f.status = 'filled')
                   AND EXISTS (SELECT 1 FROM suggestions later
                               WHERE later.ticker = s.ticker AND later.created_at > s.created_at
                                 AND later.status IN ('APPROVED', 'EXECUTED', 'PENDING')))
        GROUP BY ALL
        ORDER BY s.decided_at, s.ticker
        """
    ).fetchall()
    return [
        _outcome(
            con,
            suggestion_id=sid,
            decided_at=decided_at,
            ticker=ticker,
            action=action,
            status=status,
            confidence=confidence,
            fill_price=fill_price,
        )
        for sid, decided_at, ticker, action, status, confidence, fill_price in rows
    ]


def external_outcomes(con: duckdb.DuckDBPyConnection) -> list[DecisionOutcome]:
    """Unadvised broker moves (position-diff detections with no matching suggestion),
    judged exactly like decisions: the exposure was taken, mark it to market."""
    rows = con.execute(
        "SELECT id, detected_at, ticker, delta_qty, est_price FROM external_moves "
        "WHERE suggestion_id IS NULL ORDER BY detected_at, ticker"
    ).fetchall()
    return [
        _outcome(
            con,
            suggestion_id=f"ext-{move_id}",
            decided_at=detected_at,
            ticker=ticker,
            action="BUY" if delta_qty > 0 else "SELL",
            status="UNADVISED",
            confidence=None,
            fill_price=est_price,
        )
        for move_id, detected_at, ticker, delta_qty, est_price in rows
    ]


def decision_alpha(o: DecisionOutcome) -> float | None:
    """Sign-normalized alpha: positive always means the call helped vs the benchmark.

    Taking exposure (approved/unadvised BUY, rejected SELL) earns raw alpha; shedding
    or refusing it (approved SELL, rejected BUY) earns the negated alpha it dodged.
    """
    if o.alpha is None:
        return None
    wanted_exposure = (o.action in BUY_SIDE) == (o.status in EXPOSURE_STATUSES)
    return o.alpha if wanted_exposure else -o.alpha


def scorecard(outcomes: list[DecisionOutcome]) -> dict[str, Any]:
    """Aggregate hit rates and alpha for dashboard tiles and the digest summary."""
    approvals = [o for o in outcomes if o.status in ("APPROVED", "EXECUTED")]
    rejections = [o for o in outcomes if o.status == "REJECTED"]

    def _hits(rows: list[DecisionOutcome]) -> tuple[int, int]:
        decisive = [o for o in rows if o.verdict in ("good", "bad")]
        return sum(o.verdict == "good" for o in decisive), len(decisive)

    def _avg(rows: list[DecisionOutcome]) -> float | None:
        vals = [a for o in rows if (a := decision_alpha(o)) is not None]
        return sum(vals) / len(vals) if vals else None

    return {
        "total": len(outcomes),
        "too_early": sum(o.verdict == "too-early" for o in outcomes),
        "approval_hits": _hits(approvals),
        "rejection_hits": _hits(rejections),
        "avg_approval_alpha": _avg(approvals),
        "avg_rejection_dodged": _avg(rejections),
    }


def _digest_line(o: DecisionOutcome) -> str:
    head = f"- {o.decided_at:%Y-%m-%d} {o.status} {o.action} {o.ticker}"
    if o.alpha is not None and o.baseline_date and o.latest_date:
        return (
            f"{head} @ {o.baseline_price:.2f}: {o.ticker_ret:+.1%} vs "
            f"{BENCHMARK} {o.bench_ret:+.1%} → alpha {o.alpha * 100:+.1f}pp "
            f"({(o.latest_date - o.baseline_date).days}d) — {o.verdict}"
        )
    return f"{head}: {o.verdict}"


def decisions_digest(con: duckdb.DuckDBPyConnection, limit: int = 25) -> str:
    """Human/agent-readable decision review: recent decisions, then the running score."""
    outcomes = decision_outcomes(con)
    unadvised = external_outcomes(con)
    if not outcomes and not unadvised:
        return (
            "No decided suggestions yet — approve or reject on the dashboard and every "
            "decision will be marked to market against SPY here."
        )
    lines = [f"Decision review (forward alpha vs {BENCHMARK} since each decision):"]
    if outcomes:
        lines += [_digest_line(o) for o in outcomes[-limit:]]
        if len(outcomes) > limit:
            lines.append(f"(… {len(outcomes) - limit} older decisions counted in the summary)")
    else:
        lines.append("- no decided suggestions yet.")
    if unadvised:
        lines.append(
            "Unadvised broker moves (position changes made outside moi, detected from "
            "account snapshots and judged identically):"
        )
        lines += [_digest_line(o) for o in unadvised[-limit:]]

    card = scorecard(outcomes)
    good_a, n_a = card["approval_hits"]
    good_r, n_r = card["rejection_hits"]
    summary: list[str] = []
    if n_a:
        avg = card["avg_approval_alpha"]
        summary.append(f"approvals {good_a}/{n_a} good (avg alpha {avg * 100:+.1f}pp)")
    if n_r:
        avg = card["avg_rejection_dodged"]
        summary.append(f"rejections {good_r}/{n_r} good (avg dodged {avg * 100:+.1f}pp)")
    if card["too_early"]:
        summary.append(f"{card['too_early']} too early to judge")
    if summary:
        lines.append("Summary: " + "; ".join(summary) + ".")
    return "\n".join(lines)
