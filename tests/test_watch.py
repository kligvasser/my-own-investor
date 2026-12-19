"""Urgent trigger checks on synthetic data."""

from __future__ import annotations

from datetime import date, timedelta

from moi.orchestrator.watch import big_move_alerts, whale_filing_alerts


def _seed_universe(db, ticker: str = "ALAB") -> None:
    db.execute(
        "INSERT OR REPLACE INTO universe (ticker, is_benchmark, active) VALUES (?, FALSE, TRUE)",
        [ticker],
    )


def test_big_move_fires(db) -> None:
    _seed_universe(db)
    d1, d2 = date.today() - timedelta(days=1), date.today()
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('ALAB', ?, 100, 't')",
        [d1],
    )
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('ALAB', ?, 85, 't')",
        [d2],
    )
    alerts = big_move_alerts(db)
    assert len(alerts) == 1
    assert "ALAB" in alerts[0].message
    assert "-15.0%" in alerts[0].message


def test_small_move_quiet(db) -> None:
    _seed_universe(db)
    d1, d2 = date.today() - timedelta(days=1), date.today()
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('ALAB', ?, 100, 't')",
        [d1],
    )
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('ALAB', ?, 103, 't')",
        [d2],
    )
    assert big_move_alerts(db) == []


def test_whale_filing_alert(db) -> None:
    _seed_universe(db, "COHR")
    db.execute(
        """INSERT INTO filings_13f
           (manager_cik, manager_name, period, cusip, ticker, change_status, filed_at)
           VALUES ('1', 'Berkshire', '2026-03-31', 'c1', 'COHR', 'NEW', current_date)"""
    )
    alerts = whale_filing_alerts(db)
    assert len(alerts) == 1
    assert "COHR" in alerts[0].message


def test_alerts_dedup_within_cooldown(db) -> None:
    """The same alert must not re-fire on consecutive runs."""
    from moi.orchestrator.watch import Alert, _fresh

    first = _fresh(db, [Alert("data_quality", "news_items is stale", key="news_items")])
    assert len(first) == 1
    again = _fresh(db, [Alert("data_quality", "news_items is stale", key="news_items")])
    assert again == []


def test_stuck_order_and_stale_approval_alerts(db) -> None:
    from datetime import datetime, timedelta

    from moi.orchestrator.watch import execution_alerts

    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
           est_value, status) VALUES ('o1', 's1', ?, 'ALAB', 'BUY', 1, 100, 'submitted')""",
        [datetime.now() - timedelta(hours=48)],
    )
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status, decided_at)
           VALUES ('s2', ?, '2026-07-01', 'CRDO', 'BUY', 'APPROVED', ?)""",
        [datetime.now() - timedelta(days=5), datetime.now() - timedelta(days=5)],
    )
    kinds = {a.kind for a in execution_alerts(db)}
    assert kinds == {"stuck_order", "stale_approval"}


def test_an_approval_that_can_no_longer_be_sent_is_not_reminded_about(db) -> None:
    """One from before the latest weekly run, or older than the executor accepts."""
    from datetime import datetime, timedelta

    from moi.orchestrator.watch import execution_alerts

    def approved(sid: str, ticker: str, days_ago: float) -> None:
        when = datetime.now() - timedelta(days=days_ago)
        db.execute(
            """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status,
               decided_at) VALUES (?, ?, '2026-07-01', ?, 'BUY', 'APPROVED', ?)""",
            [sid, when, ticker, when],
        )

    approved("old-run", "AAA", 6)  # a later run replaced the plan it belonged to
    approved("latest", "BBB", 4)
    assert [a.key for a in execution_alerts(db)] == ["latest"]

    db.execute("DELETE FROM suggestions")
    approved("expired", "CCC", 9)  # past the executor's limit: it would be refused
    assert execution_alerts(db) == []


def test_one_broken_check_does_not_silence_the_others(db, monkeypatch) -> None:
    """A config typo in one trigger must not cost a stop or drawdown alert."""
    from moi.orchestrator import watch
    from moi.report import notify

    sent: list[str] = []
    monkeypatch.setattr(notify, "send", lambda text, **_: sent.append(text) or True)

    def broken(con) -> list[watch.Alert]:
        raise ValueError("swan.yaml: unknown key")

    def firing(con) -> list[watch.Alert]:
        return [watch.Alert("risk", "STOP: 1 position(s) past the trailing stop", key="STOP:AAA")]

    monkeypatch.setattr(watch, "TRIGGERS", (("white swan", broken), ("risk rules", firing)))
    alerts = watch.run_watch(db)
    assert {a.kind for a in alerts} == {"risk", "watch_error"}
    assert "STOP" in sent[0] and "white swan check failed" in sent[0]


def test_white_swan_turn_is_reported_once_across_a_week_of_nightly_runs(db, monkeypatch) -> None:
    from moi.orchestrator import watch
    from moi.swan.config import Category, Driver, SwanConfig

    cfg = SwanConfig(
        persist_weeks=2,
        drivers={"orders": Driver(name="Orders", question="q", up="u", down="d")},
        categories={"hw": Category(name="Hardware", proxy="SMH", exposures={"orders": 1})},
    )
    monkeypatch.setattr("moi.swan.config.get_swan_config", lambda: cfg)
    start = date(2026, 11, 1)
    fired = 0
    # Replay three weeks of nights in order; the category turns negative on day 7.
    for day in range(21):
        state = -1 if day >= 7 else 0
        db.execute(
            "INSERT INTO swan_states (as_of, scope, key, state, score, detail, computed_at, "
            "backfilled) VALUES (?, 'category', 'hw', ?, ?, 'orders down', now(), FALSE)",
            [start + timedelta(days=day), state, -0.5 if state else 0.0],
        )
        fired += len(watch._fresh(db, watch.swan_alerts(db)))
    assert fired == 1
    (alert,) = watch.swan_alerts(db)  # the condition still holds on the last night
    assert alert.key == "hw" and alert.resend_after >= timedelta(days=14)


def test_standing_breaches_are_keyed_by_what_they_are_about() -> None:
    from datetime import datetime

    from moi.orchestrator.watch import _breach_key
    from moi.risk.engine import PositionRisk, RiskReport

    report = RiskReport(
        as_of=datetime(2026, 12, 4),
        positions=[
            PositionRisk("AAA", 0.04, True, None, 100, 70, stop_hit=True),
            PositionRisk("BBB", 0.04, True, None, 100, 95),
        ],
    )
    # Two clusters over their cap in one run are two alerts, not one.
    a = _breach_key("CONCENTRATION: ai_tech is 44% of the account look-through (cap 30%)", report)
    b = _breach_key("CONCENTRATION: energy is 35% of the account look-through (cap 30%)", report)
    assert a != b
    # The same stop tomorrow, a point lower, is the same alert; a second stop is a new one.
    today = _breach_key("STOP: 1 position(s) are past the 20% trailing stop: AAA (-30%)", report)
    tomorrow = _breach_key("STOP: 1 position(s) are past the 20% trailing stop: AAA (-31%)", report)
    assert today == tomorrow == "STOP:AAA"
