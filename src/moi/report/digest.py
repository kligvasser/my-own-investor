"""The messages worth reading on a phone: the daily digest and the weekly ones.

- **Daily digest.** One message each morning after the collection: how the account
  moved against the market, where it stands against the drawdown limit, what the
  routine did, and whether anything needs the owner. On the day before the sitting it
  carries a review of the week. One per day, however often it is asked for: the day is
  recorded before sending, so a crash or a timeout costs a digest instead of doubling
  one.
- **Report ready.** Sent when the weekly report is built: who made the plan (the desk
  or, when it failed, the rules), its summary, the proposed actions with the desk's
  confidence and where the rules cut it, the desk's scored record against the rules',
  and the risk position, so the review can start before the Mac is open.

Messages use Telegram's HTML mode, so every value that comes from data goes through
``esc``. Dollar amounts are left out unless ``notify_amounts`` is on: percentages say
what happened, and a bot chat is not end-to-end encrypted.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import duckdb

from moi.config import get_settings
from moi.db import get_control, set_control
from moi.logging import get_logger
from moi.report.decisions import BENCHMARK
from moi.report.notify import esc, send, send_file

log = get_logger(__name__)

NEW_YORK = ZoneInfo("America/New_York")
DIGEST_KEY = "digest_day"
SUMMARY_KEY = "weekly_summary"  # the report's summary paragraph, kept for the message
DESK_KEY = "weekly_desk"  # "desk|<model>", "fallback|<why>" or "" (rules only, by choice)
DESK_SOURCE = "desk"  # the ledger source of the desk's calls (moi.desk.book)
ASKED = re.compile(r"the desk asked for (\d+(?:\.\d+)?%)")
MIN_GAP = timedelta(hours=18)  # two snapshots closer than this are the same day
STALE_ACCOUNT = timedelta(hours=36)
OLD_READING = timedelta(hours=20)  # older than this, the digest says when it was read
MOVER = 0.015
MAX_ACTIONS = 24  # a full exit of the sleeve plus the core's entries still fits
MAX_BREACHES = 4
MAX_SUMMARY = 1500  # the desk's summary is at most 200 words
BOLD = re.compile(r"\*\*(.+?)\*\*")


@dataclass(frozen=True)
class Reading:
    at: datetime
    nlv: float


def _pct(value: float) -> str:
    return f"{value:+.1%}"


def _readings(con: duckdb.DuckDBPyConnection) -> list[Reading]:
    rows = con.execute(
        """SELECT taken_at, max(net_liquidation) FROM portfolio_snapshots
           WHERE net_liquidation > 0 GROUP BY taken_at ORDER BY taken_at"""
    ).fetchall()
    return [Reading(at, float(nlv)) for at, nlv in rows]


def _before(readings: list[Reading], moment: datetime) -> Reading | None:
    """The last reading at or before ``moment``."""
    earlier = [r for r in readings if r.at <= moment]
    return earlier[-1] if earlier else None


def _session(moment: datetime) -> date:
    """The New York date a local timestamp falls on: whose close it reflects."""
    return moment.astimezone(NEW_YORK).date()


def _close(con: duckdb.DuckDBPyConnection, ticker: str, on: date) -> float | None:
    row = con.execute(
        "SELECT close FROM prices_daily WHERE ticker = ? AND date <= ? ORDER BY date DESC LIMIT 1",
        [ticker, on],
    ).fetchone()
    return float(row[0]) if row and row[0] else None


def _change(
    con: duckdb.DuckDBPyConnection, then: Reading, now: Reading
) -> tuple[float, float | None]:
    """Account return between two readings, net of deposits, and the benchmark's."""
    from moi.risk.policy import get_policy

    policy = get_policy()
    flows = policy.net_flows(now.at.date()) - policy.net_flows(then.at.date())
    account = (now.nlv - flows) / then.nlv - 1
    start, end = _close(con, BENCHMARK, _session(then.at)), _close(con, BENCHMARK, _session(now.at))
    return account, (end / start - 1 if start and end else None)


def _versus(account: float, market: float | None) -> str:
    return _pct(account) + (f" ({BENCHMARK} {_pct(market)})" if market is not None else "")


def _span(start: datetime, end: datetime) -> str:
    """How to name the period between two readings."""
    gap = end - start
    if gap < timedelta(days=2):
        return "day"
    if gap < timedelta(days=6):
        return f"since {start:%a}"
    return f"since {start:%-d %b}"  # a long gap: the account went unread in between


def _account_lines(con: duckdb.DuckDBPyConnection, now: datetime) -> list[str]:
    from moi.risk.engine import assess

    readings = _readings(con)
    if not readings:
        return ["<b>Account</b>: never read. Log in to TWS."]
    latest = readings[-1]
    if now - latest.at > STALE_ACCOUNT:
        return [f"<b>Account</b>: not read since {latest.at:%a %-d %b}. Is TWS logged in?"]

    lines = []
    previous = _before(readings, latest.at - MIN_GAP)
    if previous is not None:
        account, market = _change(con, previous, latest)
        lines.append(
            f"<b>Account</b>: {_versus(account, market)} · {_span(previous.at, latest.at)}"
        )
    else:
        lines.append("<b>Account</b>: first reading, nothing to compare with yet")
    if get_settings().notify_amounts:
        lines[-1] += f" · ${latest.nlv:,.0f}"
    if now - latest.at > OLD_READING:
        lines[-1] += f" · as of {latest.at:%a %H:%M}"

    risk = assess(con, now=now)
    ladder = "ladder off" if risk.exposure_cap >= 1 else f"ladder ON, cap {risk.exposure_cap:.0%}"
    lines.append(
        f"<b>Risk</b>: {abs(risk.drawdown):.1%} below the high · {ladder} · "
        f"invested {risk.invested:.0%}"
    )
    lines += [f"🆘 {esc(breach)}" for breach in risk.breaches[:MAX_BREACHES]]
    return lines


def _movers(con: duckdb.DuckDBPyConnection) -> str | None:
    rows = con.execute(
        """
        WITH held AS (
            SELECT DISTINCT ticker FROM portfolio_snapshots
            WHERE taken_at = (SELECT max(taken_at) FROM portfolio_snapshots) AND quantity > 0
        ), px AS (
            SELECT p.ticker, p.close,
                   lag(p.close) OVER (PARTITION BY p.ticker ORDER BY p.date) AS prev,
                   row_number() OVER (PARTITION BY p.ticker ORDER BY p.date DESC) AS rn
            FROM prices_daily p JOIN held h USING (ticker)
        )
        SELECT ticker, close / prev - 1 FROM px WHERE rn = 1 AND prev > 0
        """
    ).fetchall()
    big = sorted(((t, float(m)) for t, m in rows if abs(m) >= MOVER), key=lambda r: -abs(r[1]))
    if not big:
        return None
    return "<b>Movers</b>: " + ", ".join(f"{esc(t)} {_pct(m)}" for t, m in big[:5])


def _orders_line(con: duckdb.DuckDBPyConnection, since: datetime) -> str | None:
    rows = con.execute(
        "SELECT status, count(*), sum(est_value) FROM orders WHERE created_at >= ? GROUP BY status",
        [since],
    ).fetchall()
    if not rows:
        return None
    parts = ", ".join(f"{int(n)} {esc(status)}" for status, n, _v in sorted(rows))
    line = f"<b>Orders</b>: {parts}"
    if get_settings().notify_amounts:
        line += f" · ${sum(float(v or 0) for _s, _n, v in rows):,.0f}"
    return line


def _needs_you(con: duckdb.DuckDBPyConnection, now: datetime, breaches: int = 0) -> list[str]:
    from moi.execute.arming import armable, armed_batch
    from moi.execute.executor import kill_switch_on
    from moi.schedule import health
    from moi.schedule.sitting import READY_KEY

    needs = []
    if breaches:
        needs.append(f"{breaches} risk rule breach(es), listed above")
    raw = get_control(con, READY_KEY)
    recent = False
    with contextlib.suppress(ValueError):
        recent = bool(raw) and now - datetime.fromisoformat(str(raw)) < timedelta(days=5)
    row = con.execute("SELECT count(*) FROM suggestions WHERE status = 'PENDING'").fetchone()
    pending = int(row[0]) if row else 0
    if recent and pending:
        needs.append(f"{pending} suggestion(s) waiting for your decision")
    batch = armed_batch(now)
    armed = set(batch.ids) if batch else set()
    approved = [sid for sid, *_ in armable(con)]
    unarmed = [sid for sid in approved if sid not in armed]
    if unarmed:
        needs.append(f"{len(unarmed)} approved but not armed")
    if kill_switch_on(con):
        needs.append("the kill switch is ON: nothing can trade")
    for name, entry in health.failing().items():
        needs.append(f"job {esc(name)} failing since {esc(entry.get('since', '?'))}")
    lines = [f"<b>Needs you</b>: {'; '.join(needs) if needs else 'nothing'}"]
    waiting = [sid for sid in approved if sid in armed]
    if waiting:
        lines.append(f"<b>Armed</b>: {len(waiting)} order(s) go out at the next US open")
    return lines


def _health_lines(con: duckdb.DuckDBPyConnection, since: datetime) -> list[str]:
    from moi.ingest.quality import check_freshness

    lines = []
    alerts = con.execute(
        """SELECT kind, count(*) FROM alerts_sent
           WHERE kind != 'routine' AND last_sent >= ? GROUP BY kind ORDER BY 2 DESC""",
        [since],
    ).fetchall()
    if alerts:
        detail = ", ".join(f"{int(n)} {esc(str(kind).replace('_', ' '))}" for kind, n in alerts)
        lines.append(f"<b>Alerts sent</b>: {detail}")
    checks = [t for t in check_freshness(con) if t.state != "skipped"]
    bad = [t.table for t in checks if t.state != "ok"]
    line = f"<b>Data</b>: {len(checks) - len(bad)}/{len(checks)} sources fresh"
    if bad:
        line += f" (stale: {esc(', '.join(bad[:6]))})"
    lines.append(line)
    return lines


def _week_review(con: duckdb.DuckDBPyConnection, now: datetime) -> list[str]:
    from moi.schedule.sitting import WEEKDAYS, weekday_index

    since = now - timedelta(days=7)
    lines = ["", "<b>The week</b>"]
    readings = _readings(con)
    if readings and now - readings[-1].at > timedelta(days=2):
        # The last reading is old: a figure built on it would describe an earlier week
        # under this week's heading.
        lines.append(f"• Account: not read since {readings[-1].at:%a %-d %b}, so no figure")
    elif readings:
        start = _before(readings, readings[-1].at - timedelta(days=6, hours=12))
        if start is not None:
            account, market = _change(con, start, readings[-1])
            lines.append(
                f"• Account {_versus(account, market)}, "
                f"{start.at:%-d %b} to {readings[-1].at:%-d %b}"
            )
    orders = _orders_line(con, since)
    lines.append(f"• {orders}" if orders else "• No orders")
    claims = {
        str(outcome): int(n)
        for outcome, n in con.execute(
            "SELECT outcome, count(*) FROM predictions WHERE resolved_at >= ? GROUP BY outcome",
            [since],
        ).fetchall()
    }
    if claims:
        lines.append(
            f"• Claims scored: {claims.get('right', 0)} right, {claims.get('wrong', 0)} wrong, "
            f"{claims.get('wash', 0)} too close to call"
        )
        desk = _record(con, since=since)
        if desk[0] + desk[1]:
            lines.append(f"• The desk's calls among them: {desk[0]} right, {desk[1]} wrong")
    day = WEEKDAYS[weekday_index(get_settings().weekly_day)].capitalize()
    lines.append(f"• {day}: log in to TWS and the new report builds itself")
    return lines


def compose_daily(con: duckdb.DuckDBPyConnection, now: datetime | None = None) -> str:
    """The daily digest as Telegram HTML."""
    from moi.schedule.sitting import weekday_index

    now = now or datetime.now()
    since = now - timedelta(hours=24)
    lines = [f"📈 <b>moi daily</b> · {now:%a %-d %b}"]
    lines += _account_lines(con, now)
    breaches = sum(line.startswith("🆘") for line in lines)
    for line in (_movers(con), _orders_line(con, since)):
        if line:
            lines.append(line)
    lines += _needs_you(con, now, breaches)
    lines += _health_lines(con, since)
    if now.weekday() == (weekday_index(get_settings().weekly_day) - 1) % 7:
        lines += _week_review(con, now)
    return "\n".join(lines)


def send_daily(
    con: duckdb.DuckDBPyConnection, now: datetime | None = None, *, force: bool = False
) -> bool:
    """Send today's digest unless it already went out. True when it was sent now."""
    now = now or datetime.now()
    if not get_settings().daily_digest and not force:
        return False
    today = now.date().isoformat()
    if not force and get_control(con, DIGEST_KEY) == today:
        return False
    text = compose_daily(con, now)
    set_control(con, DIGEST_KEY, today)  # before sending: never two for one day
    send(text, html=True, silent=True)
    return True


def _summary_html(summary: str) -> str:
    """The report's summary for Telegram: cut to length, escaped, markdown bold kept as bold."""
    if len(summary) > MAX_SUMMARY:
        summary = summary[:MAX_SUMMARY].rsplit(" ", 1)[0] + "…"
    # Escape first, so nothing the summary carries can open a tag; then bold, then drop a
    # marker the cut left without its pair.
    return BOLD.sub(r"<b>\1</b>", esc(summary)).replace("**", "")


def _record(
    con: duckdb.DuckDBPyConnection, *, desk: bool = True, since: datetime | None = None
) -> tuple[int, int]:
    """(right, wrong) among scored calls: the desk's, or everyone else's."""
    row = con.execute(
        f"""SELECT count(*) FILTER (WHERE outcome = 'right'),
                   count(*) FILTER (WHERE outcome = 'wrong')
            FROM predictions
            WHERE source {"=" if desk else "!="} ? AND resolved_at >= ?""",
        [DESK_SOURCE, since or datetime(1970, 1, 1)],
    ).fetchone()
    return (int(row[0] or 0), int(row[1] or 0)) if row else (0, 0)


def _record_line(con: duckdb.DuckDBPyConnection) -> str:
    """The desk's scored record next to the rules': is it earning its place?"""
    right, wrong = _record(con)
    if not right + wrong:
        row = con.execute(
            "SELECT count(*) FROM predictions WHERE source = ? AND resolved_at IS NULL",
            [DESK_SOURCE],
        ).fetchone()
        return f"<b>Desk record</b>: no calls scored yet ({int(row[0]) if row else 0} running)"
    line = f"<b>Desk record</b>: {right} of {right + wrong} right ({right / (right + wrong):.0%})"
    r_right, r_wrong = _record(con, desk=False)
    if r_right + r_wrong:
        line += f" · rules {r_right / (r_right + r_wrong):.0%} of {r_right + r_wrong}"
    return line


def compose_ready(con: duckdb.DuckDBPyConnection) -> str | None:
    """The 'weekly report is ready' message, or None when nothing is proposed."""
    from moi.risk.engine import assess
    from moi.schedule.trade import queue_url

    rows = con.execute(
        """SELECT action, ticker, current_weight, target_weight, thesis, week_end, confidence
           FROM suggestions WHERE status = 'PENDING' ORDER BY action, ticker"""
    ).fetchall()
    if not rows:
        return None
    lines = [f"📋 <b>Weekly report ready</b> · week ending {rows[0][5]:%-d %b}"]
    kind, _, detail = (get_control(con, DESK_KEY) or "").partition("|")
    by_desk = kind == "desk"
    if by_desk:
        lines.append(f"🧠 Plan by the desk ({esc(detail)}), cut by the risk rules")
    elif kind == "fallback":
        why = detail if len(detail) <= 200 else detail[:200].rsplit(" ", 1)[0] + "…"
        lines.append(f"⚙️ The rules' plan: the desk did not produce one ({esc(why)})")
    summary = (get_control(con, SUMMARY_KEY) or "").strip()
    if summary:
        lines += ["", _summary_html(summary)]
    lines += ["", f"<b>Proposed ({len(rows)})</b>"]
    for action, ticker, cw, tw, thesis, _week, confidence in rows[:MAX_ACTIONS]:
        flag = " ⚠️ risk rule" if str(thesis or "").startswith("[RISK") else ""
        if by_desk:
            asked = ASKED.search(str(thesis or ""))
            if asked:
                flag += f" ✂️ desk asked {asked.group(1)}"
            if confidence:
                flag += f" · {esc(confidence)}"
        lines.append(f"• {esc(action)} {esc(ticker)} {cw or 0:.1%} → {tw or 0:.1%}{flag}")
    if len(rows) > MAX_ACTIONS:
        lines.append(f"• and {len(rows) - MAX_ACTIONS} more")
    if by_desk:
        lines += ["", _record_line(con)]
    risk = assess(con)
    ladder = "ladder off" if risk.exposure_cap >= 1 else f"ladder ON, cap {risk.exposure_cap:.0%}"
    lines += [
        "",
        f"<b>Risk</b>: {abs(risk.drawdown):.1%} below the high · {ladder}",
        f"Approve and arm on the Mac: {queue_url()}",
    ]
    return "\n".join(lines)


def send_ready(con: duckdb.DuckDBPyConnection) -> int:
    """Announce the finished weekly report. Returns the number of suggestions."""
    from moi.report.weekly import REPORTS_DIR

    text = compose_ready(con)
    if text is None:
        send("moi weekly report:\n• Ready. The rules ask for no changes this week.")
        return 0
    send(text, html=True)
    if get_settings().notify_attach_report:
        reports = sorted(REPORTS_DIR.glob("*.html"), key=lambda p: p.stat().st_mtime)
        if reports:
            send_file(reports[-1], caption="This week's full report")
    row = con.execute("SELECT count(*) FROM suggestions WHERE status = 'PENDING'").fetchone()
    return int(row[0]) if row else 0
