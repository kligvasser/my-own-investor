"""Mistakes and lessons: what went wrong, what it cost, and whether it came back.

The ledger (``learn/ledger.py``) scores forecasts. This module looks at the other ways
money is lost, which no forecast covers:

  * **what the trades did**: every filled order since the rules started, grouped by the
    kind of decision behind it, in dollars against not having traded;
  * **checks** that find a mistake in the records without anyone reporting it: fills far
    from the price the owner approved on (``shortfall``), approvals that were never
    carried out (``lapsed``), a plan left with no decision (``unanswered``), a scheduled
    job failing for days (``outage``);
  * **lessons**: a register kept by the weekly desk. Each one says what happened, what
    it cost, what was changed, and names the check that would see it again. A lesson
    marked fixed whose check fires after the fix is reported as having come back.

All of it is computed from the database; nothing here decides or trades.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import duckdb

from moi.logging import get_logger
from moi.risk.policy import get_policy

log = get_logger(__name__)

CHECKS = ("shortfall", "lapsed", "unanswered", "outage")
KINDS = ("decision", "execution", "operations", "process")
STATUSES = ("open", "fixed")
SHORTFALL_NOTE = 0.005  # a day's fills this far (of the money traded) from the approved price
OUTAGE_DAYS = 3  # a job failing this many days running is an outage, not a blip
UNANSWERED_DAYS = 3  # a plan left this long with no decision has missed its sessions
LOOKBACK_DAYS = 28  # how far back the checks are shown; lessons are tested on all of it


@dataclass(frozen=True)
class Finding:
    check: str  # one of CHECKS
    day: date
    detail: str
    cost_usd: float | None  # dollars lost; None when the check cannot price it


@dataclass(frozen=True)
class Lesson:
    id: str
    opened_on: date
    kind: str
    title: str
    what: str
    cost_usd: float | None
    cause: str
    change: str
    watch: str | None
    status: str
    fixed_on: date | None


@dataclass(frozen=True)
class TradeGroup:
    label: str
    fills: int
    traded: float  # dollars bought or sold
    result: float  # dollars made (+) or lost (-) so far against not having traded


# --------------------------------------------------------------------------- #
# What the trades did
# --------------------------------------------------------------------------- #
def _kind(side: str, role: str | None, is_etf: bool) -> str:
    if role == "cash":
        return "T-bills bought or sold (idle cash)"
    if role == "theme":
        return "Theme ETF sold (cap and trims)" if side == "SELL" else "Theme ETF bought"
    if role == "market":
        return "Market fund sold" if side == "SELL" else "Market fund bought (idle money)"
    if is_etf:
        return "Core ETFs bought" if side == "BUY" else "Core ETFs sold"
    return "Stocks sold (stops and sleeve cuts)" if side == "SELL" else "Stocks bought"


def trade_groups(con: duckdb.DuckDBPyConnection, since: date | None = None) -> list[TradeGroup]:
    """Filled orders since ``since`` by kind of decision, marked to the latest close.

    A sale is judged by what the shares sold are worth now (selling at 100 what is worth
    90 today saved 10 a share); a purchase by what the shares bought are worth now.
    Worth now includes what the shares have paid out since the fill.
    """
    since = since or get_policy().policy_start
    rows = con.execute(
        """
        SELECT o.side, u.etf_role, coalesce(u.tradable_etf, FALSE),
               coalesce(o.filled_qty, o.quantity), o.fill_price,
               (SELECT p.close FROM prices_daily p
                WHERE p.ticker = o.ticker AND p.close IS NOT NULL
                ORDER BY p.date DESC LIMIT 1) AS latest,
               -- Close over adjusted close on the day of the fill: one plus what has
               -- been paid out per share since. Without it a fund reads as down by
               -- its own dividend the day it goes ex.
               (SELECT p.close / p.adj_close FROM prices_daily p
                WHERE p.ticker = o.ticker AND p.close IS NOT NULL AND p.adj_close > 0
                  AND p.date <= cast(coalesce(o.filled_at, o.created_at) AS DATE)
                ORDER BY p.date DESC LIMIT 1) AS paid
        FROM orders o LEFT JOIN universe u ON u.ticker = o.ticker
        WHERE o.status = 'filled' AND o.fill_price IS NOT NULL AND o.created_at >= ?
        """,
        [since],
    ).fetchall()
    groups: dict[str, list[float]] = {}
    for side, role, is_etf, qty, fill, latest, paid in rows:
        if not qty or latest is None:
            continue
        label = _kind(str(side), role, bool(is_etf))
        worth = float(latest) * float(paid or 1.0)
        moved = (float(fill) - worth) if side == "SELL" else (worth - float(fill))
        entry = groups.setdefault(label, [0, 0.0, 0.0])
        entry[0] += 1
        entry[1] += float(qty) * float(fill)
        entry[2] += float(qty) * moved
    return [
        TradeGroup(label, int(n), traded, result)
        for label, (n, traded, result) in sorted(groups.items(), key=lambda kv: kv[1][2])
    ]


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
def _shortfall(con: duckdb.DuckDBPyConnection, since: date) -> list[Finding]:
    """Fills against the last close before the owner approved, per day of fills.

    That close is the price the plan was approved on. The gap to the fill is what
    waiting, a stale limit or a bad price cost (or saved), whatever the reason.
    """
    rows = con.execute(
        """
        SELECT cast(o.created_at AS DATE) AS day, o.ticker, o.side,
               coalesce(o.filled_qty, o.quantity) AS qty, o.fill_price,
               cast(s.decided_at AS DATE) AS approved,
               (SELECT p.close FROM prices_daily p
                WHERE p.ticker = o.ticker AND p.close IS NOT NULL
                  AND p.date < cast(s.decided_at AS DATE)
                ORDER BY p.date DESC LIMIT 1) AS approved_at
        FROM orders o
        JOIN suggestions s ON s.id = o.suggestion_id
        LEFT JOIN universe u ON u.ticker = o.ticker
        WHERE o.status = 'filled' AND o.fill_price IS NOT NULL AND s.decided_at IS NOT NULL
          AND o.created_at >= ? AND coalesce(u.etf_role, '') != 'cash'
        """,
        [since],
    ).fetchall()
    days: dict[date, dict[str, Any]] = {}
    for day, _ticker, side, qty, fill, approved, ref in rows:
        if not qty or ref is None:
            continue
        lost = float(qty) * ((float(ref) - float(fill)) if side == "SELL" else (float(fill) - ref))
        entry = days.setdefault(day, {"lost": 0.0, "traded": 0.0, "n": 0, "wait": 0})
        entry["lost"] += lost
        entry["traded"] += float(qty) * float(fill)
        entry["n"] += 1
        entry["wait"] = max(entry["wait"], (day - approved).days)
    findings = []
    for day, e in sorted(days.items()):
        if e["traded"] <= 0 or e["lost"] / e["traded"] < SHORTFALL_NOTE:
            continue
        wait = f", up to {e['wait']} day(s) after the approval" if e["wait"] > 0 else ""
        findings.append(
            Finding(
                "shortfall",
                day,
                f"{e['n']} fill(s), ${e['traded']:,.0f} traded, {e['lost'] / e['traded']:.1%} "
                f"worse than the closes the plan was approved on{wait}",
                e["lost"],
            )
        )
    return findings


def _lapsed(con: duckdb.DuckDBPyConnection, since: date, today: date) -> list[Finding]:
    """Approvals that were never carried out, or only in part: the latest one per ticker.

    An approval replaced by a later one that did trade is not a lapse; the plan was
    simply rebuilt. One still waiting inside its seven days is not a lapse yet.
    """
    from moi.execute.executor import MAX_APPROVAL_AGE_DAYS

    rows = con.execute(
        """
        SELECT s.ticker, s.action, cast(s.decided_at AS DATE) AS approved,
               (SELECT count(*) FROM orders o
                WHERE o.suggestion_id = s.id AND o.status = 'filled') AS fills
        FROM suggestions s
        WHERE s.status = 'APPROVED' AND s.decided_at IS NOT NULL
          AND cast(s.decided_at AS DATE) >= ?
          AND NOT EXISTS (SELECT 1 FROM suggestions later
                          WHERE later.ticker = s.ticker AND later.status = 'EXECUTED'
                            AND later.created_at > s.created_at)
        ORDER BY s.decided_at
        """,
        [since],
    ).fetchall()
    latest: dict[str, tuple[str, date, int]] = {}
    for ticker, action, approved, fills in rows:
        latest[str(ticker)] = (str(action), approved, int(fills))
    findings = []
    for ticker, (action, approved, fills) in sorted(latest.items(), key=lambda kv: kv[1][1]):
        if (today - approved).days <= MAX_APPROVAL_AGE_DAYS:
            continue
        done = f"sent only in part ({fills} fill(s))" if fills else "never sent"
        findings.append(
            Finding("lapsed", approved, f"{action} {ticker} was approved and {done}", None)
        )
    return findings


def _unanswered(con: duckdb.DuckDBPyConnection, since: date, today: date) -> list[Finding]:
    """Plans that waited ``UNANSWERED_DAYS`` or more with not one suggestion decided.

    A plan is the suggestions queued by one run. It stops waiting when the next run
    replaces it, or it is waiting still. What its moves would have made since then is
    measured from the close before it was queued to the latest close (dividends
    included), on the account's value at the time: the price of leaving it unanswered,
    or what leaving it saved.
    """
    rows = con.execute(
        """
        SELECT date_trunc('minute', s.created_at) AS run, s.ticker, s.status, s.decided_at,
               coalesce(s.target_weight, 0) - coalesce(s.current_weight, 0) AS step,
               (SELECT max(n.net_liquidation) FROM portfolio_snapshots n
                WHERE n.taken_at = (SELECT max(m.taken_at) FROM portfolio_snapshots m
                                    WHERE m.taken_at <= s.created_at)) AS account,
               (SELECT coalesce(p.adj_close, p.close) FROM prices_daily p
                WHERE p.ticker = s.ticker AND p.date < cast(s.created_at AS DATE)
                  AND coalesce(p.adj_close, p.close) IS NOT NULL
                ORDER BY p.date DESC LIMIT 1) AS then_px,
               (SELECT coalesce(p.adj_close, p.close) FROM prices_daily p
                WHERE p.ticker = s.ticker AND coalesce(p.adj_close, p.close) IS NOT NULL
                ORDER BY p.date DESC LIMIT 1) AS now_px
        FROM suggestions s
        WHERE cast(s.created_at AS DATE) >= ?
        ORDER BY s.created_at, s.ticker
        """,
        [since],
    ).fetchall()
    plans: dict[datetime, list[tuple[Any, ...]]] = {}
    for run, *rest in rows:
        plans.setdefault(run, []).append(tuple(rest))
    findings = []
    for run, items in plans.items():
        if any(status not in ("PENDING", "SUPERSEDED") for _t, status, *_ in items):
            continue  # the owner answered it, in whole or in part
        ended = [decided for _t, status, decided, *_ in items if status == "SUPERSEDED"]
        until = max(ended) if len(ended) == len(items) else None
        waited = ((until.date() if until else today) - run.date()).days
        if waited < UNANSWERED_DAYS:
            continue
        missed, priced = 0.0, True
        for _ticker, _status, _decided, step, account, then_px, now_px in items:
            if not account or not then_px or not now_px:
                priced = False
                break
            missed += float(step) * float(account) * (float(now_px) / float(then_px) - 1)
        tickers = ", ".join(sorted(str(item[0]) for item in items))
        state = "then replaced" if until else "still waiting"
        detail = (
            f"{len(items)} suggestion(s) queued on {_day(run.date())} waited {waited} day(s) "
            f"with no decision, {state} ({tickers})"
        )
        if priced:
            detail += (
                ". Its moves would have gained since"
                if missed > 0
                else f". Leaving it saved {_money(-missed)} so far"
            )
        findings.append(
            Finding("unanswered", run.date(), detail, missed if priced and missed > 0 else None)
        )
    return findings


def _outage(con: duckdb.DuckDBPyConnection, since: date) -> list[Finding]:
    """A scheduled job with nothing but failed runs for ``OUTAGE_DAYS`` days running."""
    rows = con.execute(
        """
        SELECT job, cast(started_at AS DATE) AS day,
               bool_or(status != 'error') AS worked, arg_max(detail, started_at) AS detail
        FROM run_log WHERE started_at >= ? GROUP BY 1, 2 ORDER BY 1, 2
        """,
        [since],
    ).fetchall()
    findings: list[Finding] = []
    streak: list[tuple[date, str]] = []
    current: str | None = None

    def close() -> None:
        if current is not None and len(streak) >= OUTAGE_DAYS:
            first, last = streak[0][0], streak[-1][0]
            why = (streak[-1][1] or "").strip()
            findings.append(
                Finding(
                    "outage",
                    first,
                    f"{current} failed {len(streak)} days running ({_day(first)} to "
                    f"{_day(last)})" + (f": {why[:80]}" if why else ""),
                    None,
                )
            )

    for job, day, worked, detail in rows:
        if job != current:
            close()
            current, streak = str(job), []
        if worked:
            close()
            streak = []
        elif streak and (day - streak[-1][0]).days > 1:
            close()
            streak = [(day, str(detail or ""))]
        else:
            streak.append((day, str(detail or "")))
    close()
    return sorted(findings, key=lambda f: f.day)


def find_mistakes(
    con: duckdb.DuckDBPyConnection, since: date | None = None, today: date | None = None
) -> list[Finding]:
    """Every check's findings from ``since`` (the day the rules started by default)."""
    today = today or date.today()
    since = since or get_policy().policy_start
    found: list[Finding] = []
    for check in (_shortfall, _outage):
        try:
            found += check(con, since)
        except Exception as exc:  # one broken check must not hide the others
            log.warning("mistake_check_failed", check=check.__name__, error=str(exc)[:160])
    for dated in (_lapsed, _unanswered):
        try:
            found += dated(con, since, today)
        except Exception as exc:
            log.warning("mistake_check_failed", check=dated.__name__, error=str(exc)[:160])
    return sorted(found, key=lambda f: (f.day, f.check))


# --------------------------------------------------------------------------- #
# Lessons
# --------------------------------------------------------------------------- #
def parse_lessons(raw: Any, errors: list[str]) -> list[Lesson]:
    """Validate the ``lessons`` list of a desk plan; problems are appended to ``errors``."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("lessons: a list of lesson objects")
        return []
    lessons: list[Lesson] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        where = f"lessons[{i}]."
        if not isinstance(item, dict):
            errors.append(f"lessons[{i}]: an object is required")
            continue
        slug = str(item.get("id", "")).strip().lower()
        if not slug or not all(c.isalnum() or c == "-" for c in slug) or len(slug) > 40:
            errors.append(f"{where}id: a short slug (letters, digits, hyphens)")
        elif slug in seen:
            errors.append(f"{where}id: {slug} is listed twice")
        seen.add(slug)

        def text(key: str, item: dict[str, Any] = item, where: str = where) -> str:
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{where}{key}: a non-empty string is required")
                return ""
            return value.strip()

        def day(
            key: str, *, required: bool, item: dict[str, Any] = item, where: str = where
        ) -> date | None:
            value = item.get(key)
            if value is None and not required:
                return None
            try:
                return date.fromisoformat(str(value))
            except ValueError:
                errors.append(f"{where}{key}: a date like 2026-12-10")
                return None

        kind = str(item.get("kind", "")).strip().lower()
        if kind not in KINDS:
            errors.append(f"{where}kind: one of {', '.join(KINDS)}")
        status = str(item.get("status", "")).strip().lower()
        if status not in STATUSES:
            errors.append(f"{where}status: one of {', '.join(STATUSES)}")
        watch = item.get("watch")
        if watch is not None and str(watch).split(":", 1)[0] not in CHECKS:
            errors.append(
                f"{where}watch: one of {', '.join(CHECKS)} (optionally 'check:text', to "
                "watch only findings that mention the text), or null"
            )
        cost = item.get("cost_usd")
        if cost is not None and (isinstance(cost, bool) or not isinstance(cost, (int, float))):
            errors.append(f"{where}cost_usd: a number of dollars, or null when not measurable")
            cost = None
        fixed_on = day("fixed_on", required=status == "fixed")
        lessons.append(
            Lesson(
                id=slug,
                opened_on=day("opened_on", required=True) or date.today(),
                kind=kind,
                title=text("title"),
                what=text("what"),
                cost_usd=float(cost) if cost is not None else None,
                cause=text("cause"),
                change=text("change"),
                watch=str(watch) if watch else None,
                status=status,
                fixed_on=fixed_on if status == "fixed" else None,
            )
        )
    return lessons


def store_lessons(con: duckdb.DuckDBPyConnection, lessons: list[Lesson]) -> int:
    """Add new lessons and update the ones already kept (matched by id)."""
    for item in lessons:
        con.execute("DELETE FROM lessons WHERE id = ?", [item.id])
        con.execute(
            """INSERT INTO lessons (id, opened_on, kind, title, what, cost_usd, cause, change,
                                    watch, status, fixed_on, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                item.id,
                item.opened_on,
                item.kind,
                item.title,
                item.what,
                item.cost_usd,
                item.cause,
                item.change,
                item.watch,
                item.status,
                item.fixed_on,
                datetime.now(),
            ],
        )
    return len(lessons)


def load_lessons(con: duckdb.DuckDBPyConnection) -> list[Lesson]:
    rows = con.execute(
        """SELECT id, opened_on, kind, title, what, cost_usd, cause, change, watch, status,
                  fixed_on FROM lessons ORDER BY opened_on, id"""
    ).fetchall()
    return [Lesson(*row) for row in rows]


def _watches(lesson: Lesson, finding: Finding) -> bool:
    """A lesson watches a check, or only the check's findings that mention a text
    (``outage:collect.broker`` watches that job alone)."""
    if not lesson.watch:
        return False
    check, _, needle = lesson.watch.partition(":")
    return check == finding.check and (not needle or needle.lower() in finding.detail.lower())


def came_back(lesson: Lesson, findings: list[Finding]) -> Finding | None:
    """The latest finding the lesson watches for, dated after the lesson was fixed."""
    if lesson.status != "fixed" or lesson.fixed_on is None:
        return None
    later = [f for f in findings if _watches(lesson, f) and f.day > lesson.fixed_on]
    return later[-1] if later else None


def covered_by(finding: Finding, lessons: list[Lesson]) -> Lesson | None:
    """The lesson that already speaks for a finding: the latest one watching for it."""
    watching = [item for item in lessons if _watches(item, finding)]
    return watching[-1] if watching else None


# --------------------------------------------------------------------------- #
# Report text
# --------------------------------------------------------------------------- #
def _day(day: date) -> str:
    return f"{day.day} {day:%b}"


def _money(value: float | None) -> str:
    if value is None:
        return "not measurable"
    return f"-${abs(value):,.0f}" if value < 0 else f"${value:,.0f}"


def _signed(value: float) -> str:
    return f"+${value:,.0f}" if value >= 0 else f"-${abs(value):,.0f}"


def render_mistakes(con: duckdb.DuckDBPyConnection, today: date | None = None) -> str:
    """Markdown: what the trades did, what the checks found, and the lessons kept."""
    today = today or date.today()
    start = get_policy().policy_start
    lines: list[str] = []

    groups = trade_groups(con, start)
    if groups:
        lines += [
            f"**What the trades have done so far** (filled orders since {start}, marked to "
            "the latest close, against not having traded; a sale shows what was saved or "
            "given up on the shares sold):",
            "",
            "| kind of trade | fills | traded | result so far |",
            "|---|---|---|---|",
            *[
                f"| {g.label} | {g.fills} | ${g.traded:,.0f} | {_signed(g.result)} |"
                for g in groups
            ],
            f"| **All** | {sum(g.fills for g in groups)} | "
            f"${sum(g.traded for g in groups):,.0f} | "
            f"**{_signed(sum(g.result for g in groups))}** |",
            "",
        ]

    findings = find_mistakes(con, start, today)
    lessons = load_lessons(con)
    recent = [f for f in findings if (today - f.day).days <= LOOKBACK_DAYS]
    if recent:
        lines += [f"**Found by the checks** (last {LOOKBACK_DAYS} days):", ""]
        for f in recent:
            cost = f" Cost: ${f.cost_usd:,.0f}." if f.cost_usd else ""
            owner = covered_by(f, lessons)
            tag = f"lesson `{owner.id}`" if owner else "**no lesson yet**"
            lines.append(f"- {_day(f.day)}, {f.check}: {f.detail}.{cost} ({tag})")
        lines.append("")
    elif groups or lessons:
        lines += [f"**Found by the checks** (last {LOOKBACK_DAYS} days): nothing.", ""]

    if lessons:
        known = sum(item.cost_usd for item in lessons if item.cost_usd)
        lines += [
            f"**Lessons** ({len(lessons)} kept; measured cost ${known:,.0f}):",
            "",
            "| lesson | what happened | cost | what was changed | status |",
            "|---|---|---|---|---|",
        ]
        for item in lessons:
            if item.status == "fixed":
                again = came_back(item, findings)
                status = f"fixed {_day(item.fixed_on)}" if item.fixed_on else "fixed"
                if again is not None:
                    status += f"; **came back {_day(again.day)}**"
                elif item.watch:
                    status += "; not seen since"
            else:
                status = "**open**"
            lines.append(
                f"| **{item.title}** ({item.kind}, {_day(item.opened_on)}) | {item.what} "
                f"Cause: {item.cause} | {_money(item.cost_usd)} | {item.change} | {status} |"
            )
    return "\n".join(lines).strip()


def lessons_due(con: duckdb.DuckDBPyConnection, today: date | None = None) -> list[str]:
    """What the desk owes this week: findings with no lesson, and lessons that came back."""
    today = today or date.today()
    findings = find_mistakes(con, today=today)
    lessons = load_lessons(con)
    due = [
        f"{_day(f.day)} {f.check}: {f.detail}: write a lesson for it"
        for f in findings
        if (today - f.day) <= timedelta(days=LOOKBACK_DAYS) and covered_by(f, lessons) is None
    ]
    for item in lessons:
        again = came_back(item, findings)
        if again is not None and item.fixed_on is not None:
            due.append(
                f"lesson `{item.id}` was marked fixed on {_day(item.fixed_on)} and its check "
                f"fired again on {_day(again.day)}: the fix did not hold; reopen it"
            )
    return due
