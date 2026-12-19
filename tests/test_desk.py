"""The weekly desk: its plan's format, the rules cutting it, and the guard rails."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from moi.desk import book as desk_book
from moi.desk.book import BriefContract, DeskError, check_against, parse_book
from tests.test_weekly import _seed, stubs  # noqa: F401  (fixture)


def _entry(ticker: str, weight: float, **extra: Any) -> dict[str, Any]:
    return {
        "ticker": ticker,
        "target_weight": weight,
        "thesis": f"{ticker} thesis with a number: +12% momentum.",
        "bear_case": f"{ticker} could reverse.",
        "confidence": "moderate",
        "claim": {"benchmark": "SMH", "direction": "beat", "horizon_days": 30},
        **extra,
    }


def _book(*entries: dict[str, Any]) -> dict[str, Any]:
    return {
        "summary": "Summary.",
        "analysis": "Rank IC over 52 weeks: 0.06 (t = 2.1).",
        "review": "No past calls yet.",
        "positions": list(entries),
        "holdings_review": {"aaa": "EXIT — the stop decides."},
    }


# --------------------------------------------------------------------------- #
# the plan file
# --------------------------------------------------------------------------- #
def test_a_valid_plan_parses() -> None:
    book = parse_book(_book(_entry("xle", 0.05)))
    (entry,) = book.entries
    assert entry.ticker == "XLE" and entry.claim is not None and entry.claim.direction == 1
    assert book.holdings_review == {"AAA": "EXIT — the stop decides."}


def _lesson(**changes: Any) -> dict[str, Any]:
    return {
        "id": "stale-limits",
        "opened_on": "2026-12-08",
        "kind": "execution",
        "title": "Limits priced from an old close",
        "what": "Sales filled 5% under the approved closes.",
        "cost_usd": 500,
        "cause": "The limit came from the last stored close.",
        "change": "Orders are priced at the moment they are sent.",
        "watch": "shortfall",
        "status": "open",
        **changes,
    }


def test_a_plan_can_carry_lessons_and_a_bad_one_stops_it() -> None:
    raw = _book(_entry("xle", 0.05))
    raw["lessons"] = [_lesson()]
    (kept,) = parse_book(raw).lessons
    assert kept.id == "stale-limits" and kept.cost_usd == 500 and kept.fixed_on is None

    raw["lessons"] = [_lesson(status="fixed")]  # fixed, but not said when
    with pytest.raises(DeskError) as err:
        parse_book(raw)
    assert "fixed_on" in str(err.value)


def test_a_bad_plan_lists_every_problem() -> None:
    raw = _book(
        _entry("XLE", 5, confidence="sure"),
        _entry("XLE", 0.1, claim={"benchmark": "", "direction": "up", "horizon_days": 2}),
    )
    raw["summary"] = ""
    with pytest.raises(DeskError) as err:
        parse_book(raw)
    text = str(err.value)
    for problem in (
        "summary",
        "outside 0 to 1",
        "confidence",
        "listed twice",
        "claim.benchmark",
        "claim.direction",
        "claim.horizon_days",
        "more than the account",
    ):
        assert problem in text


def test_the_plan_must_cover_the_brief() -> None:
    contract = BriefContract(
        week="2026-W49",
        required=["AAA", "SMH"],
        stocks=["AAA", "BBB"],
        etfs=["SMH", "XLE"],
        benchmarks=["SPY", "SMH", "XLE", "AAA"],
    )
    book = parse_book(
        _book(
            _entry("AAA", 0.0),
            _entry("ZZZ", 0.02),
            _entry(
                "XLE", 0.05, claim={"benchmark": "QQQ", "direction": "beat", "horizon_days": 30}
            ),
        )
    )
    problems = "\n".join(check_against(book, contract))
    assert "ZZZ: moi cannot trade it" in problems
    assert "QQQ has no prices" in problems
    assert "no decision for SMH" in problems


# --------------------------------------------------------------------------- #
# the rules cut the desk
# --------------------------------------------------------------------------- #
def test_the_desk_decides_and_the_rules_cut(db: Any, stubs: dict[str, Any]) -> None:
    from moi.desk.plan import plan_desk
    from moi.report import weekly

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    rules = weekly.plan_week(db)
    rules_xle = rules.etf_target["XLE"]
    book = parse_book(
        _book(
            _entry("AAA", 0.0),  # the ranking's pick: the desk passes
            _entry("BBB", 0.04),
            _entry("CCC", 0.09),  # over the 5% position cap
            _entry("XLE", 0.30),  # far above the staged entry
            _entry("BIL", 0.0),
            _entry("ZZZ", 0.10),  # not something moi manages
        )
    )
    plan, undecided = plan_desk(rules, book)
    assert plan.target == {"BBB": pytest.approx(0.04), "CCC": pytest.approx(0.05)}
    assert "AAA" not in plan.target  # the ranking's pick, not the desk's
    assert plan.etf_target["XLE"] == pytest.approx(rules_xle)
    assert "ZZZ" not in plan.target and "ZZZ" not in plan.etf_target
    assert "BIL" not in plan.etf_target
    by = {a.ticker: a for a in plan.actions}
    assert by["CCC"].thesis and "the rules allow 5.0%" in (by["CCC"].risk_note or "")
    assert "the desk asked for 30.0%" in (by["XLE"].risk_note or "")
    assert undecided == []


def test_an_interactive_plan_can_name_its_model() -> None:
    raw = _book(_entry("BBB", 0.04))
    assert parse_book(raw).model is None
    assert parse_book({**raw, "model": " claude-fable-5-2 <b>"}).model == "claude-fable-5-2 b"
    assert parse_book({**raw, "model": 7}).model is None


def test_a_stop_stands_whatever_the_desk_wants(db: Any, stubs: dict[str, Any]) -> None:
    from datetime import timedelta

    from moi.desk.plan import plan_desk
    from moi.report import weekly
    from tests.test_weekly import NOW, _prices

    _seed(db, smh=[300.0 - i for i in range(260)], holdings={"AAA": 18_000}, nlv=80_000)
    _prices(db, "AAA", [100.0] * 30 + [60.0] * 10)
    db.execute(
        """INSERT INTO portfolio_snapshots
           (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
           VALUES (?, 'DU1', 'AAA', 10, 1, 30000, 100000)""",
        [NOW - timedelta(days=30)],
    )
    stubs["held"] = {"AAA": 0.225}
    rules = weekly.plan_week(db)
    plan, _ = plan_desk(rules, parse_book(_book(_entry("AAA", 0.225), _entry("BBB", 0.05))))
    by = {a.ticker: a for a in plan.actions}
    assert by["AAA"].action == "SELL" and (by["AAA"].rule or "").startswith("RISK EXIT")
    assert "BBB" not in plan.target  # no new names in a drawdown with the gate shut


def test_what_the_desk_leaves_out_follows_the_rules(db: Any, stubs: dict[str, Any]) -> None:
    from moi.desk.plan import plan_desk, required_tickers
    from moi.report import weekly

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    rules = weekly.plan_week(db)
    plan, undecided = plan_desk(rules, parse_book(_book(_entry("BBB", 0.03))))
    assert set(undecided) == set(required_tickers(rules)) - {"BBB"}
    assert plan.etf_target.get("XLE") == pytest.approx(rules.etf_target["XLE"])
    xle = next(a for a in plan.actions if a.ticker == "XLE")
    assert "the rules' plan applies" in (xle.risk_note or "")


def test_tbills_hold_what_the_desk_leaves_idle(db: Any, stubs: dict[str, Any]) -> None:
    """Money the desk holds back is parked too; the desk may park less, never more."""
    from moi.core.rotation import get_core_config
    from moi.desk.plan import plan_desk
    from moi.report import weekly

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    rules = weekly.plan_week(db)
    cash = rules.core.cash_etf
    assert cash is not None
    buffer = get_core_config().cash_buffer
    passes = [_entry(t, 0.0) for t in rules.etf_target if t != cash]

    def parked(*entries: dict[str, Any]) -> tuple[float, float]:
        plan, _ = plan_desk(
            rules, parse_book(_book(_entry("AAA", 0.0), _entry("BBB", 0.04), *passes, *entries))
        )
        used = sum(plan.target.values()) + sum(w for t, w in plan.etf_target.items() if t != cash)
        return plan.etf_target.get(cash, 0.0), used

    # The desk passes on every ETF and says nothing about T-bills: all idle money parks.
    weight, used = parked()
    assert used == pytest.approx(0.04)
    assert weight == pytest.approx(1.0 - 0.04 - buffer)
    assert weight > rules.etf_target.get(cash, 0.0)  # more than the rules' own book leaves
    # A smaller ask is the desk's call; a larger one is cut to the money left over.
    assert parked(_entry(cash, 0.20))[0] == pytest.approx(0.20)
    assert parked(_entry(cash, 0.95))[0] == pytest.approx(1.0 - 0.04 - buffer)


def test_run_weekly_queues_the_desk_plan_and_scores_both(db: Any, stubs: dict[str, Any]) -> None:
    from moi.report import weekly

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    rules = weekly.plan_week(db)
    # T-bills are left out: they take what the rest of the desk's book leaves.
    cash = rules.core.cash_etf
    entries = [_entry(t, w) for t, w in sorted(rules.etf_target.items()) if t != cash]
    book = parse_book(_book(_entry("AAA", 0.0), _entry("BBB", 0.04), _entry("CCC", 0.09), *entries))
    book.model = "claude-fable-5-2"
    path = weekly.run_weekly(db, with_llm=False, desk=book)

    queued = {
        t: th
        for t, th in db.execute(
            "SELECT ticker, thesis FROM suggestions WHERE status = 'PENDING'"
        ).fetchall()
    }
    assert "BBB" in queued and "AAA" not in queued
    assert "BBB thesis" in queued["BBB"]
    # The card shows the desk's number next to the cut.
    assert "the desk asked for 9.0%; the rules allow 5.0%" in queued["CCC"]
    sources = {s for (s,) in db.execute("SELECT DISTINCT source FROM predictions").fetchall()}
    assert "desk" in sources and len(sources) > 1  # the rules keep being scored too
    text = path.read_text()
    assert "## Desk analysis" in text and "Rank IC over 52 weeks" in text
    assert "claude-fable-5-2" in text
    # The shadow book stays the rules' book.
    book_tickers = {t for (t,) in db.execute("SELECT ticker FROM target_books").fetchall()}
    assert "BBB" not in book_tickers or "BBB" in rules.target


def test_secrets_never_reach_the_queue(db: Any, stubs: dict[str, Any]) -> None:
    from moi.report import weekly

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    leaky = _entry("BBB", 0.04, thesis="see https://x.test/q?api_key=SECRET123 for more")
    weekly.run_weekly(db, with_llm=False, desk=parse_book(_book(leaky)))
    (thesis,) = db.execute("SELECT thesis FROM suggestions WHERE ticker = 'BBB'").fetchone()
    assert "SECRET123" not in thesis


def test_the_weeks_lessons_are_kept_and_reach_the_report(db: Any, stubs: dict[str, Any]) -> None:
    from moi.learn.mistakes import load_lessons
    from moi.report import weekly

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    raw = _book(_entry("BBB", 0.04))
    raw["lessons"] = [_lesson(cause="see https://x.test/q?api_key=SECRET123 for more")]
    path = weekly.run_weekly(db, with_llm=False, desk=parse_book(raw))

    (kept,) = load_lessons(db)
    assert kept.id == "stale-limits" and "SECRET123" not in kept.cause
    text = path.read_text()
    assert "Limits priced from an old close" in text and "SECRET123" not in text


# --------------------------------------------------------------------------- #
# the flow: the desk fails, the rules carry the week
# --------------------------------------------------------------------------- #
def _flow_env(db: Any, monkeypatch: pytest.MonkeyPatch, sent: list[str]) -> dict[str, Any]:
    import moi.features.store as store
    from moi.desk import flow
    from moi.report import notify, weekly

    calls: dict[str, Any] = {}

    def fake_run_weekly(con: Any, **kwargs: Any) -> Path:
        calls.update(kwargs)
        return Path("report.md")

    monkeypatch.setattr(store, "build_features", lambda con: None)
    monkeypatch.setattr(weekly, "run_weekly", fake_run_weekly)
    monkeypatch.setattr(notify, "send", lambda text, **kw: sent.append(text) or True)
    monkeypatch.setattr(flow, "_warn_fallback", flow._warn_fallback)

    class Keep:
        def __getattr__(self, name: str) -> Any:
            return getattr(db, name)

        def close(self) -> None:
            return None

    calls["connect"] = lambda: Keep()
    return calls


def test_a_failed_desk_falls_back_to_the_rules(
    db: Any,
    stubs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moi.desk import flow, runner

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    sent: list[str] = []
    env = _flow_env(db, monkeypatch, sent)
    monkeypatch.setattr(runner, "run_desk", lambda folder: runner.DeskRun(ok=False, error="boom"))
    flow.build_week(env["connect"], use_desk=True)
    assert env["desk"] is None and "boom" in env["desk_note"]
    assert sent and "rules' plan" in sent[0]


def test_a_finished_desk_is_submitted(
    db: Any,
    stubs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moi.desk import flow, runner

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    sent: list[str] = []
    env = _flow_env(db, monkeypatch, sent)

    def desk(folder: Path) -> runner.DeskRun:
        brief = json.loads((folder / "brief.json").read_text())
        entries = [_entry(t, 0.0, claim=None) for t in brief["required"]] + [_entry("BBB", 0.04)]
        (folder / "proposals.json").write_text(json.dumps(_book(*entries)))
        text = (folder / "brief.md").read_text()
        assert text.startswith("# Desk brief") and "## White Swan's record" in text
        return runner.DeskRun(ok=True, model="claude-fable-5-2")

    monkeypatch.setattr(runner, "run_desk", desk)
    flow.build_week(env["connect"], use_desk=True)
    assert env["desk"] is not None, env["desk_note"]
    assert env["desk"].model == "claude-fable-5-2"
    assert env["desk_note"] is None and not sent


def test_a_plan_naming_an_untradable_ticker_is_not_used(
    db: Any,
    stubs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moi.desk import flow, runner

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    sent: list[str] = []
    env = _flow_env(db, monkeypatch, sent)

    def desk(folder: Path) -> runner.DeskRun:
        (folder / "proposals.json").write_text(json.dumps(_book(_entry("TSLA", 0.05))))
        return runner.DeskRun(ok=True)

    monkeypatch.setattr(runner, "run_desk", desk)
    flow.build_week(env["connect"], use_desk=True)
    assert env["desk"] is None and "TSLA" in env["desk_note"]


# --------------------------------------------------------------------------- #
# guard rails
# --------------------------------------------------------------------------- #
def test_the_desk_writes_only_in_its_folder_and_never_reads_secrets(
    _isolated_desk: Path,
) -> None:
    from moi.config import ROOT
    from moi.desk.runner import allow_tool

    week = _isolated_desk / "2026-W49"
    assert allow_tool("Write", {"file_path": str(week / "proposals.json")}, week) is None
    assert allow_tool("Edit", {"file_path": str(_isolated_desk / "notebook.md")}, week) is None
    assert allow_tool("Write", {"file_path": "scratch.py"}, week) is None  # relative: in folder
    assert allow_tool("Write", {"file_path": str(ROOT / "config" / "risk.yaml")}, week)
    assert allow_tool("Write", {"file_path": str(week / ".." / ".." / "x")}, week)
    assert allow_tool("Read", {"file_path": str(ROOT / ".env")}, week)
    assert allow_tool("Read", {"file_path": str(ROOT / "data" / "ARMED")}, week)
    assert allow_tool("Read", {"file_path": "/etc/hosts"}, week)
    assert allow_tool("Read", {"file_path": str(ROOT / "src" / "moi" / "cli.py")}, week) is None
    assert allow_tool("WebFetch", {"url": "https://example.com"}, week)


def test_desk_sql_runs_one_select_only() -> None:
    from moi.desk.sql import QueryRefused, check_select

    check_select("WITH x AS (SELECT 1) SELECT * FROM x")
    for bad in ("DELETE FROM orders", "SELECT 1; DROP TABLE orders", "ATTACH 'x.db'"):
        with pytest.raises(QueryRefused):
            check_select(bad)


def test_the_instructions_ship_with_the_package() -> None:
    from moi.desk.runner import INSTRUCTIONS

    text = INSTRUCTIONS.read_text()
    assert "proposals.json" in text and "White Swan" in text and "Headless mode" in text
    assert desk_book.PROPOSALS in text
