"""Urgent watcher — cheap daily trigger checks between weekly runs.

Alerts are deduplicated via the ``alerts_sent`` table: the same (kind, key) is not
re-sent within its cool-down, so a stale table or a 3-day filing window doesn't
retrain the reader to ignore Telegram.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import duckdb

from moi.ingest.quality import check_freshness, price_gaps
from moi.logging import get_logger

if TYPE_CHECKING:
    from moi.risk.engine import RiskReport

log = get_logger(__name__)

MOVE_THRESHOLD = 0.12  # daily move that warrants an alert
RESEND_AFTER = timedelta(days=3)  # cool-down before an identical alert repeats
STANDING = timedelta(days=7)  # a breach that persists is repeated weekly, not daily
# Alerts that need the owner now and always ring; the rest go out together as notices.
SOS_KINDS = frozenset({"risk", "stuck_order", "watch_error"})


@dataclass(frozen=True)
class Alert:
    kind: str  # big_move | whale_filing | data_quality | stuck_order | stale_approval
    #           | market_rotation | external_move | risk | jump_in | white_swan | watch_error
    message: str
    key: str = ""  # dedup key within kind (defaults to the message)
    resend_after: timedelta | None = None  # cool-down for this alert (default RESEND_AFTER)

    @property
    def dedup_key(self) -> str:
        return self.key or self.message


def big_move_alerts(
    con: duckdb.DuckDBPyConnection, threshold: float = MOVE_THRESHOLD
) -> list[Alert]:
    """Universe tickers whose latest close moved more than ±threshold day-over-day."""
    rows = con.execute(
        """
        WITH latest AS (
            SELECT ticker, date, coalesce(adj_close, close) AS px,
                   lag(coalesce(adj_close, close)) OVER (
                       PARTITION BY ticker ORDER BY date) AS prev,
                   row_number() OVER (PARTITION BY ticker ORDER BY date DESC) AS rn
            FROM prices_daily
            WHERE ticker IN (SELECT ticker FROM universe WHERE active AND NOT is_benchmark)
        )
        SELECT ticker, date, px / prev - 1 AS ret
        FROM latest WHERE rn = 1 AND prev IS NOT NULL AND abs(px / prev - 1) >= ?
        ORDER BY abs(px / prev - 1) DESC
        """,
        [threshold],
    ).fetchall()
    return [Alert("big_move", f"{t} moved {r:+.1%} on {d}", key=f"{t}:{d}") for t, d, r in rows]


def whale_filing_alerts(con: duckdb.DuckDBPyConnection, days: int = 3) -> list[Alert]:
    """Fresh 13F filings that touch the universe."""
    rows = con.execute(
        """
        SELECT DISTINCT f.manager_name, f.ticker, f.change_status
        FROM filings_13f f
        JOIN universe u ON u.ticker = f.ticker AND u.active AND NOT u.is_benchmark
        WHERE f.filed_at >= current_date - ? * INTERVAL 1 DAY
        """,
        [days],
    ).fetchall()
    return [Alert("whale_filing", f"{m} filed: {t} {c}", key=f"{m}:{t}:{c}") for m, t, c in rows]


def data_quality_alerts(con: duckdb.DuckDBPyConnection) -> list[Alert]:
    bad = [t for t in check_freshness(con) if t.state in ("stale", "empty")]
    # A source that stays stale is a standing problem: repeated weekly, not every few
    # days (the daily digest lists stale sources anyway).
    alerts = [
        Alert("data_quality", f"{t.table} is {t.state}", key=t.table, resend_after=STANDING)
        for t in bad
    ]
    alerts += [
        Alert(
            "data_quality",
            f"price gap: {g.ticker} last bar {g.latest or 'never'} ({g.lag_days}d behind)",
            key=f"gap:{g.ticker}",
        )
        for g in price_gaps(con)
    ]
    return alerts


def execution_alerts(con: duckdb.DuckDBPyConnection) -> list[Alert]:
    """Orders stuck in limbo and approvals nobody executed — the loop-closers."""
    alerts = [
        Alert(
            "stuck_order",
            f"order {t} {side} is '{status}' for {age_h:.0f}h — run `moi orders --sync`; "
            f"if TWS has no record of it, `moi orders --resolve {oid}`",
            key=oid,
        )
        for oid, t, side, status, age_h in con.execute(
            """SELECT order_id, ticker, side, status,
                      extract(epoch FROM (current_timestamp - created_at)) / 3600
               FROM orders WHERE status IN ('submitted', 'unknown')
                 AND created_at < current_timestamp - INTERVAL 24 HOUR"""
        ).fetchall()
    ]
    # Only an approval that can still be sent is worth a reminder: one from before the
    # latest weekly run, or older than the executor accepts, will never go out, and
    # reminding about it every day is noise.
    from moi.execute.executor import MAX_APPROVAL_AGE_DAYS, outdated_suggestions

    outdated = outdated_suggestions(con)
    alerts += [
        Alert(
            "stale_approval",
            f"suggestion {t} {action} approved {age_d:.0f}d ago but never executed "
            f"(expires at {MAX_APPROVAL_AGE_DAYS}d)",
            key=sid,
        )
        for sid, t, action, age_d in con.execute(
            """SELECT s.id, s.ticker, s.action,
                      extract(epoch FROM (current_timestamp - s.decided_at)) / 86400
               FROM suggestions s WHERE s.status = 'APPROVED'
                 AND s.decided_at < current_timestamp - INTERVAL 3 DAY
                 AND NOT EXISTS (SELECT 1 FROM orders o
                                 WHERE o.suggestion_id = s.id
                                   AND o.status NOT IN ('error', 'expired')
                                   AND NOT coalesce(o.part, FALSE))"""
        ).fetchall()
        if sid not in outdated and age_d <= MAX_APPROVAL_AGE_DAYS
    ]
    return alerts


def market_rotation_alerts(
    con: duckdb.DuckDBPyConnection, tracked: set[str] | None = None
) -> list[Alert]:
    """Tracked Polymarket markets that closed or expire soon — rotate the slug.

    Date-dependent markets ("… by July 31") resolve monthly; a closed slug silently
    stops producing signal until someone swaps it in config/polymarket.yaml (or via
    the dashboard's Trends → Manage tracked markets).
    """
    if tracked is None:
        from moi.ingest.polymarket import load_tracked_markets

        try:
            tracked = {m.slug for m in load_tracked_markets()}
        except Exception:  # unreadable config — not this trigger's problem
            return []
    alerts: list[Alert] = []
    now = datetime.now()
    rows = con.execute("SELECT slug, question, closed, end_date FROM polymarket_markets").fetchall()
    for slug, question, closed, end_date in rows:
        if slug not in tracked:
            continue
        if closed:
            alerts.append(
                Alert(
                    "market_rotation",
                    f"polymarket market closed — rotate the slug: {question or slug}",
                    key=f"closed:{slug}",
                )
            )
        elif end_date is not None and end_date < now:
            alerts.append(
                Alert(
                    "market_rotation",
                    f"polymarket market ended {end_date:%Y-%m-%d} — rotate the slug: "
                    f"{question or slug}",
                    key=f"closed:{slug}",
                )
            )
        elif end_date is not None and end_date < now + timedelta(days=3):
            alerts.append(
                Alert(
                    "market_rotation",
                    f"polymarket market ends {end_date:%Y-%m-%d}: {question or slug}",
                    key=f"expiring:{slug}",
                )
            )
    return alerts


def _fresh(con: duckdb.DuckDBPyConnection, alerts: list[Alert]) -> list[Alert]:
    """Drop alerts already sent within the cool-down; journal the ones that pass."""
    out: list[Alert] = []
    now = datetime.now()
    for a in alerts:
        row = con.execute(
            "SELECT last_sent FROM alerts_sent WHERE kind = ? AND key = ?",
            [a.kind, a.dedup_key],
        ).fetchone()
        if row and now - row[0] < (a.resend_after or RESEND_AFTER):
            continue
        con.execute(
            "INSERT OR REPLACE INTO alerts_sent (kind, key, last_sent) VALUES (?, ?, ?)",
            [a.kind, a.dedup_key, now],
        )
        out.append(a)
    return out


def external_move_alerts(con: duckdb.DuckDBPyConnection, days: int = 3) -> list[Alert]:
    """Recently detected position changes that no approved suggestion explains.

    Confirmation, not accusation: the owner made these moves in the IB portal —
    one alert acknowledges the system saw them and is now scoring them.
    """
    rows = con.execute(
        """
        SELECT id, ticker, delta_qty, est_value, detected_at
        FROM external_moves
        WHERE suggestion_id IS NULL AND detected_at >= current_date - ? * INTERVAL 1 DAY
        ORDER BY detected_at
        """,
        [days],
    ).fetchall()
    out = []
    for move_id, ticker, delta, value, detected in rows:
        side = "BUY" if delta > 0 else "SELL"
        size = f" (~${value:,.0f})" if value else ""
        out.append(
            Alert(
                "external_move",
                f"Unadvised move detected: {side} {abs(delta):g} {ticker}{size} "
                f"on {detected:%Y-%m-%d} — tracked in the decision journal",
                key=move_id,
            )
        )
    return out


def _breach_key(breach: str, report: RiskReport) -> str:
    """What a breach is about, without the numbers that change every day.

    A new stop or a second cluster over its cap is a new alert; the same breach with a
    slightly different percentage is not.
    """
    kind = breach.split(":", 1)[0]
    if kind == "STOP":
        return kind + ":" + ",".join(sorted(p.ticker for p in report.positions if p.stop_hit))
    if kind == "SIZE":
        return kind + ":" + ",".join(sorted(p.ticker for p in report.positions if p.over_cap))
    if kind == "CONCENTRATION":
        return breach.split(" is ", 1)[0]
    if kind == "LADDER":
        # Each step down the ladder is news; the same step repeated is not.
        return f"{kind}:{report.exposure_cap:.0%}"
    if kind == "STALE":
        return kind + ":" + ",".join(sorted(p.ticker for p in report.positions if p.stale))
    return kind


def risk_alerts(con: duckdb.DuckDBPyConnection) -> list[Alert]:
    """Rule breaches (blind account, drawdown, stops, concentration) and entry signals.

    A standing breach repeats weekly rather than daily: loud enough to act on, not
    loud enough to mute.
    """
    from moi.risk.engine import assess
    from moi.risk.policy import get_policy

    policy = get_policy()
    report = assess(con, policy)
    alerts = [
        Alert("risk", breach, key=_breach_key(breach, report), resend_after=STANDING)
        for breach in report.breaches
    ]
    for c in report.clusters:
        if c.allowed_tranches > 0:
            alerts.append(
                Alert(
                    "jump_in",
                    f"Entry gate open for {c.name}: {c.trend.proxy} trend allows "
                    f"{c.allowed_tranches}/{policy.entry.tranches} of the stock sleeve "
                    f"({c.trend.proxy} {c.trend.price:,.0f})",
                    key=f"{c.name}:{c.allowed_tranches}",
                    resend_after=STANDING,
                )
            )
    return alerts


def swan_alerts(con: duckdb.DuckDBPyConnection) -> list[Alert]:
    """A category's drivers have just turned negative for long enough to matter.

    Reads the logged states (``moi.swan``) instead of recomputing them, so the watcher
    stays cheap. Fires on the turn: negative now and a week ago, not negative before.
    """
    from moi.swan.config import get_swan_config

    cfg = get_swan_config()
    latest = con.execute("SELECT max(as_of) FROM swan_states").fetchone()
    if not latest or latest[0] is None:
        return []
    as_of = latest[0]

    def reading(key: str, weeks_back: int) -> tuple[int, str | None] | None:
        return con.execute(
            """SELECT state, detail FROM swan_states
               WHERE scope = 'category' AND key = ? AND as_of <= ?
               ORDER BY as_of DESC LIMIT 1""",
            [key, as_of - timedelta(weeks=weeks_back)],
        ).fetchone()

    alerts: list[Alert] = []
    span = max(cfg.persist_weeks - 1, 1)
    for key, cat in cfg.categories.items():
        now, held, before = reading(key, 0), reading(key, span), reading(key, span + 1)
        if not now or not held or now[0] >= 0 or held[0] >= 0:
            continue
        if before and before[0] < 0:
            continue  # already negative before: the turn was reported then
        effect = "adds are blocked" if cfg.binding else "shadow mode, no order changed"
        alerts.append(
            Alert(
                "white_swan",
                f"White Swan: {cat.name} ({cat.proxy}) drivers negative for "
                f"{cfg.persist_weeks}+ weeks ({now[1] or 'n/a'}) — {effect}",
                # The turn condition holds for a week of nightly runs: say it once.
                key=key,
                resend_after=timedelta(days=30),
            )
        )
    return alerts


TRIGGERS: tuple[tuple[str, Callable[[duckdb.DuckDBPyConnection], list[Alert]]], ...] = (
    ("big moves", big_move_alerts),
    ("whale filings", whale_filing_alerts),
    ("data quality", data_quality_alerts),
    ("execution", execution_alerts),
    ("market rotation", market_rotation_alerts),
    ("external moves", external_move_alerts),
    ("risk rules", risk_alerts),
    ("white swan", swan_alerts),
)


def run_watch(con: duckdb.DuckDBPyConnection) -> list[Alert]:
    """Evaluate all triggers; notify anything that fired and isn't a recent repeat.

    Each trigger runs on its own: a broken one (a config typo, a missing table) is
    reported as an alert itself and never silences a stop or a drawdown warning.
    """
    found: list[Alert] = []
    for name, trigger in TRIGGERS:
        try:
            found += trigger(con)
        except Exception as exc:
            log.error("watch_trigger_failed", trigger=name, error=str(exc)[:200])
            found.append(
                Alert(
                    "watch_error",
                    f"The {name} check failed ({type(exc).__name__}) — its alerts are "
                    "missing until this is fixed",
                    key=name,
                    resend_after=STANDING,
                )
            )
    alerts = _fresh(con, found)
    if alerts:
        from moi.report.notify import send

        urgent = [a for a in alerts if a.kind in SOS_KINDS]
        notices = [a for a in alerts if a.kind not in SOS_KINDS]
        if urgent:
            send(
                "moi urgent alerts:\n" + "\n".join(f"• {a.message}" for a in urgent),
                level="sos",
            )
        if notices:
            send("moi notices:\n" + "\n".join(f"• {a.message}" for a in notices), level="warn")
        for a in alerts:
            log.warning("urgent_alert", kind=a.kind, message=a.message)
    else:
        log.info("watch_quiet")
    return alerts
