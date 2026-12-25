"""Prediction ledger: every rule's claims, frozen when made and scored when due.

A claim is always "subject beats (or lags) benchmark over N days", so it can be checked
with two prices and no judgment. Each (rule, ticker) makes at most one claim a month:
re-suggesting the same trade every week must not inflate the sample.

``config/experiments.yaml`` ties each rule to the ledger source that scores it and to
the bar it must clear; ``experiment_status`` reports where each one stands.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import yaml

from moi.config import CONFIG_DIR
from moi.logging import get_logger

log = get_logger(__name__)

WASH_BAND = 0.01  # |edge| under one point is a coin flip, not a verdict
MIN_MARK_DAYS = 7  # an open claim younger than this is not marked yet
MAX_PRICE_LAG_DAYS = 5  # a claim is only settled on a close this near its due date

LABELS = {
    "stock_pick": "Stock picks beat their theme ETF (13 wks)",
    "risk_exit": "Stop exits: the sold stock did worse than cash (13 wks)",
    "gate_exit": "Gate exits: the stock sold on a closed entry gate did worse than cash (13 wks)",
    "cluster_cap": "Cap trims: the trimmed ETF did worse than cash (13 wks)",
    "core_pick": "Core picks beat the S&P 500 (1 month)",
    "core_cash": "Core slots held as cash: the ETF did worse than cash (1 month)",
    "market_fund": "Market fund: idle money in it beat cash (13 wks)",
    "trend_gate_closed": "Entry gate closed: the theme did worse than cash (13 wks)",
    "trend_gate_open": "Entry gate open: the theme beat cash (13 wks)",
    "swan_negative": "White Swan negative: the category lagged the S&P 500 (8 wks)",
    "swan_positive": "White Swan positive: the category beat the S&P 500 (8 wks)",
    "desk": "Desk calls: each beats or lags its own benchmark over its own horizon",
}


@dataclass(frozen=True)
class Claim:
    source: str
    subject: str
    benchmark: str
    direction: int  # +1 subject beats benchmark | -1 lags it
    horizon_days: int
    text: str
    confidence: str | None = None


@dataclass(frozen=True)
class SourceScore:
    source: str
    open: int
    resolved: int
    right: int
    wrong: int
    edge: float | None  # mean realized edge of resolved claims, in the claimed direction
    running: float | None  # same for open claims, marked to the latest close

    @property
    def hit_rate(self) -> float | None:
        decisive = self.right + self.wrong
        return self.right / decisive if decisive else None


def _close(con: duckdb.DuckDBPyConnection, ticker: str, day: date) -> tuple[date, float] | None:
    row = con.execute(
        "SELECT date, coalesce(adj_close, close) FROM prices_daily WHERE ticker = ? "
        "AND date <= ? AND coalesce(adj_close, close) IS NOT NULL ORDER BY date DESC LIMIT 1",
        [ticker, day],
    ).fetchone()
    return (row[0], float(row[1])) if row else None


def record(con: duckdb.DuckDBPyConnection, claims: list[Claim], made_on: date | None = None) -> int:
    """Record the claims with today's prices. One per (source, subject, month).

    The prices are kept with the claim as a record; scoring starts from the stored
    history on the same date (see :func:`_base`), which follows splits and dividends.
    """
    made_on = made_on or date.today()
    written = 0
    for c in claims:
        if c.subject == c.benchmark:
            continue
        subject, bench = _close(con, c.subject, made_on), _close(con, c.benchmark, made_on)
        if not subject or not bench:
            continue
        key = f"{c.source}|{c.subject}|{made_on:%Y-%m}"
        pid = hashlib.sha1(key.encode()).hexdigest()[:16]
        if con.execute("SELECT 1 FROM predictions WHERE id = ?", [pid]).fetchone():
            continue
        con.execute(
            """INSERT INTO predictions
               (id, made_at, made_on, source, subject, benchmark, direction, horizon_days,
                due_on, confidence, claim, base_date, base_subject, base_benchmark)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                pid,
                datetime.now(),
                made_on,
                c.source,
                c.subject,
                c.benchmark,
                c.direction,
                c.horizon_days,
                made_on + timedelta(days=c.horizon_days),
                c.confidence,
                c.text,
                subject[0],
                subject[1],
                bench[1],
            ],
        )
        written += 1
    return written


def _base(
    con: duckdb.DuckDBPyConnection, ticker: str, base_date: date, frozen: float | None
) -> float | None:
    """The price a claim starts from, on the basis the stored history is on today.

    The price frozen with the claim is right only until the history is restated: a
    split divides every earlier price, a dividend lowers every earlier adjusted close.
    Compared with a price on the new basis, the frozen one reads a 3-for-1 split as a
    67% fall and drops every dividend. So the start is read from the stored history
    on the claim's own date, and the frozen price is used only when that day is gone.
    """
    stored = _close(con, ticker, base_date)
    return stored[1] if stored and stored[0] == base_date else frozen


def _edge(
    con: duckdb.DuckDBPyConnection, row: tuple[Any, ...], on: date
) -> tuple[float, date] | None:
    """Realized (subject minus benchmark) return from the claim's base date to ``on``."""
    subject, bench, base_date, frozen_subject, frozen_bench = row
    s, b = _close(con, subject, on), _close(con, bench, on)
    base_subject = _base(con, subject, base_date, frozen_subject)
    base_bench = _base(con, bench, base_date, frozen_bench)
    if not s or not b or s[0] <= base_date or not base_subject or not base_bench:
        return None
    return (s[1] / base_subject - 1) - (b[1] / base_bench - 1), min(s[0], b[0])


def score_due(con: duckdb.DuckDBPyConnection, today: date | None = None) -> int:
    """Resolve every claim whose horizon has passed. Returns how many were scored.

    A verdict is permanent, so it is only given on closes near the due date. If the
    price feed stalled, the claim stays open and is settled once prices catch up.
    """
    today = today or date.today()
    rows = con.execute(
        """SELECT id, direction, due_on, subject, benchmark, base_date, base_subject,
                  base_benchmark
           FROM predictions WHERE resolved_at IS NULL AND due_on <= ?""",
        [today],
    ).fetchall()
    scored = 0
    for pid, direction, due_on, *rest in rows:
        got = _edge(con, tuple(rest), due_on)
        if got is None or (due_on - got[1]).days > MAX_PRICE_LAG_DAYS:
            continue
        realized = got[0]
        signed = direction * realized
        outcome = "wash" if abs(signed) < WASH_BAND else ("right" if signed > 0 else "wrong")
        con.execute(
            "UPDATE predictions SET resolved_at = ?, realized = ?, outcome = ? WHERE id = ?",
            [datetime.now(), realized, outcome, pid],
        )
        scored += 1
    if scored:
        log.info("predictions_scored", count=scored)
    return scored


def scoreboard(con: duckdb.DuckDBPyConnection, today: date | None = None) -> list[SourceScore]:
    today = today or date.today()
    rows = con.execute(
        """SELECT source, direction, made_on, outcome, realized, subject, benchmark,
                  base_date, base_subject, base_benchmark
           FROM predictions ORDER BY source, made_on"""
    ).fetchall()
    grouped: dict[str, list[tuple[Any, ...]]] = {}
    for row in rows:
        grouped.setdefault(row[0], []).append(row)
    out: list[SourceScore] = []
    for source, items in grouped.items():
        resolved = [r for r in items if r[3] is not None]
        open_rows = [r for r in items if r[3] is None]
        edges = [r[1] * r[4] for r in resolved if r[4] is not None]
        marks: list[float] = []
        for r in open_rows:
            if (today - r[2]).days < MIN_MARK_DAYS:
                continue
            got = _edge(con, tuple(r[5:]), today)
            if got is not None:
                marks.append(r[1] * got[0])
        out.append(
            SourceScore(
                source=source,
                open=len(open_rows),
                resolved=len(resolved),
                right=sum(r[3] == "right" for r in resolved),
                wrong=sum(r[3] == "wrong" for r in resolved),
                edge=sum(edges) / len(edges) if edges else None,
                running=sum(marks) / len(marks) if marks else None,
            )
        )
    return out


def calibration(con: duckdb.DuckDBPyConnection) -> dict[str, tuple[int, int]]:
    """Confidence grade -> (right, decisive) over resolved claims that carried one."""
    out: dict[str, tuple[int, int]] = {}
    for grade, right, decisive in con.execute(
        """SELECT confidence, sum(CASE WHEN outcome = 'right' THEN 1 ELSE 0 END),
                  sum(CASE WHEN outcome IN ('right', 'wrong') THEN 1 ELSE 0 END)
           FROM predictions WHERE confidence IS NOT NULL AND outcome IS NOT NULL
           GROUP BY 1"""
    ).fetchall():
        out[str(grade)] = (int(right), int(decisive))
    return out


# --------------------------------------------------------------------------- #
# experiments
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Experiment:
    id: str
    status: str
    hypothesis: str
    source: str
    min_resolved: int
    min_hit_rate: float
    verdict: str  # collecting | passing | failing
    detail: str
    next_step: str | None


def load_experiments(path: Path | None = None) -> list[dict[str, Any]]:
    path = path or CONFIG_DIR / "experiments.yaml"
    if not path.exists():
        return []
    return list((yaml.safe_load(path.read_text()) or {}).get("experiments") or [])


def experiment_status(
    board: list[SourceScore], entries: list[dict[str, Any]] | None = None
) -> list[Experiment]:
    entries = load_experiments() if entries is None else entries
    by_source = {s.source: s for s in board}
    out: list[Experiment] = []
    for e in entries:
        measure = e.get("measure") or {}
        source = str(measure.get("source", ""))
        need, bar = int(measure.get("min_resolved", 20)), float(measure.get("min_hit_rate", 0.5))
        score = by_source.get(source)
        # Washes settle nothing, so they do not count toward the sample either:
        # otherwise two decided claims among eighteen washes would read as 100%.
        resolved = score.right + score.wrong if score else 0
        if not score or resolved < need:
            verdict = "collecting"
            detail = f"{resolved} of {need} decided"
            if score and score.resolved > resolved:
                detail += f" ({score.resolved - resolved} too close to call)"
            if score and score.open:
                detail += f", {score.open} open"
                if score.running is not None:
                    detail += f" (running edge {score.running:+.1%})"
            next_step = None
        else:
            rate = score.hit_rate or 0.0
            verdict = "passing" if rate >= bar else "failing"
            detail = f"{rate:.0%} right of {score.right + score.wrong} (bar {bar:.0%})"
            if score.edge is not None:
                detail += f", average edge {score.edge:+.1%}"
            next_step = e.get("if_pass") if verdict == "passing" else e.get("if_fail")
        out.append(
            Experiment(
                id=str(e.get("id")),
                status=str(e.get("status", "shadow")),
                hypothesis=str(e.get("hypothesis", "")),
                source=source,
                min_resolved=need,
                min_hit_rate=bar,
                verdict=verdict,
                detail=detail,
                next_step=str(next_step) if next_step else None,
            )
        )
    return out
