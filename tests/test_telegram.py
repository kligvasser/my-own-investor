"""Telegram: delivery, the outbox, job-failure alerts and the digests.

The network is blocked for every test (see conftest); these tests swap in a fake Bot API.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from moi.config import get_settings
from moi.report import digest, notify, telegram
from moi.schedule import health, sitting


class _Bot:
    """A stand-in for the Bot API: records calls, fails on demand."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.down = False
        self.reject_html = False  # refuse HTML markup, as Telegram does for a bad tag
        self.reject_all = False

    def __call__(self, method: str, *, data: dict[str, Any], files: Any = None) -> None:
        if self.down:
            raise RuntimeError(f"Telegram {method} failed: ConnectError")
        if self.reject_all or (self.reject_html and data.get("parse_mode") == "HTML"):
            raise telegram.Rejected(f"Telegram {method} failed: HTTP 400 can't parse entities")
        self.calls.append((method, dict(data)))

    @property
    def texts(self) -> list[str]:
        return [str(data.get("text", "")) for _m, data in self.calls]


@pytest.fixture()
def bot(monkeypatch: pytest.MonkeyPatch) -> _Bot:
    fake = _Bot()
    s = get_settings()
    monkeypatch.setattr(s, "telegram_bot_token", "123456:SECRET-token")
    monkeypatch.setattr(s, "telegram_chat_id", "42")
    monkeypatch.setattr(telegram, "_post", fake)
    return fake


# --------------------------------------------------------------------------- #
# Transport
# --------------------------------------------------------------------------- #
def test_errors_never_carry_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "telegram_bot_token", "123456:SECRET-token")
    monkeypatch.setattr(s, "telegram_chat_id", "42")

    def refuse(url: str, **_: Any) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {url}")

    def unauthorized(url: str, **_: Any) -> httpx.Response:
        return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})

    monkeypatch.setattr(telegram, "_transport", refuse)
    with pytest.raises(RuntimeError) as err:
        telegram.send_message("hello")
    assert "SECRET" not in str(err.value) and "ConnectError" in str(err.value)
    assert err.value.__cause__ is None and err.value.__suppress_context__

    monkeypatch.setattr(telegram, "_transport", unauthorized)
    with pytest.raises(RuntimeError, match="HTTP 401 Unauthorized") as err:
        telegram.send_message("hello")
    assert "SECRET" not in str(err.value)


def test_long_messages_are_cut_at_a_line_end(bot: _Bot) -> None:
    text = "\n".join(f"<b>line {i}</b> &amp; more" for i in range(400))
    telegram.send_message(text, html=True)
    sent = bot.texts[0]
    assert len(sent) <= telegram.MAX_TEXT and sent.endswith("…")
    assert all(line.endswith("more") for line in sent.splitlines()[:-1])  # no line cut in half
    assert bot.calls[0][1]["parse_mode"] == "HTML"


def test_levels_set_the_icon_and_sos_always_rings(bot: _Bot) -> None:
    assert notify.send("stop hit", level="sos", silent=True) is True
    assert notify.send("digest", silent=True) is True
    (_, sos), (_, routine) = bot.calls
    assert sos["text"] == "🆘 stop hit" and "disable_notification" not in sos
    assert routine["text"] == "digest" and routine["disable_notification"] is True


def test_api_keys_in_error_text_do_not_leave_the_machine(bot: _Bot) -> None:
    notify.send(
        "collect failed: 403 for url 'https://api.example.org/series?id=CPI&api_key=abc123' "
        "and https://api.telegram.org/bot99999:AAAA-bbbb/sendMessage"
    )
    sent = bot.texts[0]
    assert "abc123" not in sent and "AAAA-bbbb" not in sent
    assert "https://api.example.org/series?[redacted]" in sent
    assert "abc123" not in notify.ALERT_LOG.read_text()


def test_redaction_keeps_html_valid_and_covers_relative_urls(bot: _Bot) -> None:
    notify.send("<b>macro</b>: GET /v1/series?id=CPI&amp;token=s3cret failed", html=True)
    sent = bot.texts[0]
    assert "s3cret" not in sent and "token=[redacted]" in sent
    assert "<redacted>" not in sent  # an unknown tag would make Telegram refuse the message


def test_account_numbers_and_amounts_stay_off_the_phone(bot: _Bot) -> None:
    notify.send("order on U1234567 for $12,345.67 placed")
    assert bot.texts[0] == "order on [account] for $… placed"
    assert "U1234567" in notify.ALERT_LOG.read_text()  # the local log keeps the detail


def test_amounts_reach_the_phone_when_asked(bot: _Bot, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "notify_amounts", True)
    notify.send("filled for $1,250")
    assert bot.texts[0] == "filled for $1,250"


def test_rejected_html_goes_again_as_plain_text(bot: _Bot) -> None:
    bot.reject_html = True
    assert notify.send("<b>Risk</b>: 2% &amp; rising", html=True) is True
    assert bot.texts == ["Risk: 2% & rising"]
    assert "parse_mode" not in bot.calls[0][1]


def test_a_message_telegram_refuses_is_dropped_not_queued(bot: _Bot) -> None:
    bot.reject_all = True
    assert notify.send("unsendable") is False
    assert not notify.OUTBOX.exists()


def test_a_refused_message_does_not_block_the_outbox(bot: _Bot) -> None:
    bot.down = True
    notify.send("first")
    notify.send("second")
    bot.down = False
    bot.reject_all = True
    assert notify.flush_outbox() == 0
    assert not notify.OUTBOX.exists()  # dropped, instead of retried forever


def test_html_messages_are_logged_as_plain_text(bot: _Bot) -> None:
    notify.send(f"<b>Movers</b>: {notify.esc('A&B <x>')} +2%", html=True)
    assert "<b>Movers</b>: A&amp;B &lt;x&gt; +2%" in bot.texts[0]
    assert "Movers: A&B <x> +2%" in notify.ALERT_LOG.read_text()


# --------------------------------------------------------------------------- #
# Outbox
# --------------------------------------------------------------------------- #
def test_an_undelivered_message_is_kept_and_sent_later_in_order(bot: _Bot) -> None:
    bot.down = True
    assert notify.send("first", level="sos") is False
    assert notify.send("second") is False
    assert bot.calls == []

    bot.down = False
    assert notify.flush_outbox() == 2
    assert [t.splitlines()[1] for t in bot.texts] == ["🆘 first", "second"]
    assert all(t.startswith("(delayed, from ") for t in bot.texts)
    assert not notify.OUTBOX.exists()
    assert notify.flush_outbox() == 0


def test_the_next_send_delivers_the_backlog_first(bot: _Bot) -> None:
    bot.down = True
    notify.send("missed")
    bot.down = False
    notify.send("fresh")
    assert [t.splitlines()[-1] for t in bot.texts] == ["missed", "fresh"]


def test_old_undelivered_messages_are_dropped(bot: _Bot) -> None:
    bot.down = True
    notify.send("stale news")
    stale = (datetime.now() - notify.OUTBOX_KEEP - timedelta(hours=1)).isoformat()
    notify.OUTBOX.write_text(
        notify.OUTBOX.read_text().replace(datetime.now().isoformat(timespec="minutes"), stale)
    )
    bot.down = False
    assert notify.flush_outbox() == 0 and bot.calls == []
    assert not notify.OUTBOX.exists()


def test_without_telegram_nothing_is_queued() -> None:
    assert notify.send("local only") is False
    assert not notify.OUTBOX.exists()
    assert "local only" in notify.ALERT_LOG.read_text()


# --------------------------------------------------------------------------- #
# Job health
# --------------------------------------------------------------------------- #
def test_a_failing_job_alerts_once_and_recovers_once(bot: _Bot) -> None:
    for _ in range(3):
        health.report("trading job", failed=True, detail="ConnectionError: TWS down")
    assert len(bot.texts) == 1
    assert bot.texts[0].startswith("🆘 moi job failed") and "TWS down" in bot.texts[0]
    assert health.failing()["trading job"]["failures"] == 3

    health.report("trading job", failed=False)
    health.report("trading job", failed=False)
    assert len(bot.texts) == 2
    assert bot.texts[1].startswith("✅ moi job recovered") and "after 3 failed runs" in bot.texts[1]
    assert health.failing() == {}


def test_several_broken_sources_are_one_alert(bot: _Bot) -> None:
    outcomes = {
        "collect.prices": (False, "ok (120 rows)"),
        "collect.macro": (True, "ERROR: 403"),
        "collect.news": (True, "ERROR: timeout"),
    }
    health.report_many(outcomes, group="daily collection")
    health.report_many(outcomes, group="daily collection")  # next day, still broken: quiet
    assert len(bot.texts) == 1
    assert "collect.macro" in bot.texts[0] and "collect.news" in bot.texts[0]

    health.report_many({**outcomes, "collect.macro": (False, "ok (3 rows)")})
    assert len(bot.texts) == 2 and "collect.macro" in bot.texts[1]
    assert set(health.failing()) == {"collect.news"}


def test_watched_reports_a_crash_and_lets_a_busy_database_pass(bot: _Bot) -> None:
    import duckdb

    with pytest.raises(ValueError), health.watched("weekly report"):
        raise ValueError("bad config")
    assert "weekly report" in bot.texts[0] and "ValueError: bad config" in bot.texts[0]

    with (
        pytest.raises(duckdb.IOException),
        health.watched("weekly report", ignore=(duckdb.IOException,)),
    ):
        raise duckdb.IOException("locked")
    assert len(bot.texts) == 1  # neither a failure nor a recovery

    with health.watched("weekly report"):
        pass
    assert bot.texts[1].startswith("✅ moi job recovered")


def test_a_flaky_source_alerts_only_when_it_fails_twice_in_a_row(bot: _Bot) -> None:
    broken = {"collect.news": (True, "timeout")}
    healthy = {"collect.news": (False, "ok")}
    health.report_many(broken, threshold=2)
    assert bot.calls == [] and health.failing() == {}
    health.report_many(healthy, threshold=2)  # a one-day blip recovers silently
    assert bot.calls == []
    health.report_many(broken, threshold=2)
    health.report_many(broken, threshold=2)
    assert len(bot.texts) == 1 and "2 runs in a row" in bot.texts[0]
    assert set(health.failing()) == {"collect.news"}


def test_a_database_held_for_runs_in_a_row_is_reported(bot: _Bot) -> None:
    import duckdb

    def busy_run() -> None:
        with (
            pytest.raises(duckdb.IOException),
            health.watched("trading job", ignore=(duckdb.IOException,), busy_threshold=3),
        ):
            raise duckdb.IOException("locked")

    busy_run()
    busy_run()
    assert bot.calls == []
    busy_run()
    assert len(bot.texts) == 1 and "database busy" in bot.texts[0]
    with health.watched("trading job", ignore=(duckdb.IOException,), busy_threshold=3):
        pass
    assert len(bot.texts) == 2 and bot.texts[1].startswith("✅ moi job recovered")


def test_a_job_that_stops_running_is_noticed(bot: _Bot) -> None:
    now = datetime(2026, 12, 4, 12, 0)
    limits = {"collect": timedelta(hours=30)}
    health.check_overdue(limits, now)  # never ran here: not judged
    assert bot.calls == []
    health.beat("collect", now - timedelta(hours=10))
    health.check_overdue(limits, now)
    assert bot.calls == []
    health.check_overdue(limits, now + timedelta(days=1))
    health.check_overdue(limits, now + timedelta(days=1, hours=1))
    assert len(bot.texts) == 1 and "collect (not running)" in bot.texts[0]
    health.beat("collect", now + timedelta(days=1, hours=2))
    health.check_overdue(limits, now + timedelta(days=1, hours=2))
    assert len(bot.texts) == 2 and bot.texts[1].startswith("✅ moi job recovered")


def test_a_healthy_job_says_nothing(bot: _Bot) -> None:
    health.report("collect", failed=False)
    assert bot.calls == [] and not health.STATE_FILE.exists()


# --------------------------------------------------------------------------- #
# Daily digest
# --------------------------------------------------------------------------- #
def _snapshot(db: Any, at: datetime, nlv: float, holdings: dict[str, float]) -> None:
    for ticker, value in holdings.items():
        db.execute(
            """INSERT INTO portfolio_snapshots
               (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
               VALUES (?, 'DU1', ?, 10, 1, ?, ?)""",
            [at, ticker, value, nlv],
        )


def _closes(db: Any, ticker: str, closes: list[float], end: datetime) -> None:
    for i, close in enumerate(reversed(closes)):
        db.execute(
            "INSERT OR REPLACE INTO prices_daily (ticker, date, close, source) "
            "VALUES (?, ?, ?, 't')",
            [ticker, (end - timedelta(days=i)).date(), close],
        )


@pytest.fixture()
def account(db: Any) -> datetime:
    """Two daily readings: the account rose 1% while SPY rose 0.5%; XLE jumped 3%.

    Pinned to a Wednesday evening: on a real Saturday the readings and the week-in-review
    snapshots collide, and the closes land on a weekend.
    """
    now = datetime(2026, 12, 2, 18, 0)
    _snapshot(db, now - timedelta(days=1), 100_000, {"XLE": 30_000, "BIL": 20_000})
    _snapshot(db, now - timedelta(minutes=5), 101_000, {"XLE": 30_900, "BIL": 20_000})
    _closes(db, "SPY", [400.0, 400.0, 400.0, 402.0], now)
    _closes(db, "XLE", [100.0, 100.0, 100.0, 103.0], now)
    _closes(db, "BIL", [91.0, 91.0, 91.0, 91.0], now)
    return now


def test_daily_digest_reports_the_account_against_the_market(db: Any, account: datetime) -> None:
    text = digest.compose_daily(db, account)
    assert "<b>Account</b>: +1.0% (SPY +0.5%) · day" in text
    assert "<b>Risk</b>: 0.0% below the high · ladder off" in text
    assert "<b>Movers</b>: XLE +3.0%" in text and "BIL" not in text
    assert "<b>Needs you</b>: nothing" in text
    assert "$" not in text  # amounts stay out unless asked for


def test_daily_digest_shows_amounts_only_when_asked(
    db: Any, account: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "notify_amounts", True)
    assert "$101,000" in digest.compose_daily(db, account)


def test_daily_digest_says_when_the_account_was_not_read(db: Any, account: datetime) -> None:
    text = digest.compose_daily(db, account + timedelta(days=4))
    assert "<b>Account</b>: not read since" in text and "Is TWS logged in?" in text


def test_daily_digest_lists_what_needs_the_owner(db: Any, account: datetime) -> None:
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status) VALUES ('s1', now(), '2026-12-04', 'XLE', 'BUY', 0, 0.05,
           'PENDING')"""
    )
    assert "<b>Needs you</b>: nothing" in digest.compose_daily(db, account)  # no report this week
    sitting.mark(db, sitting.READY_KEY)
    health.report("trading job", failed=True, detail="boom")
    text = digest.compose_daily(db, account)
    assert "1 suggestion(s) waiting for your decision" in text
    assert "job trading job failing since" in text


def test_daily_digest_escapes_what_comes_from_data(db: Any, account: datetime) -> None:
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, account, ticker, side,
           quantity, limit_price, est_value, status)
           VALUES ('o1', 's1', now(), 'DU1', 'XLE', 'BUY', 5, 100, 500, '<b>odd</b>')"""
    )
    text = digest.compose_daily(db, account)
    assert "1 &lt;b&gt;odd&lt;/b&gt;" in text


def test_the_day_before_the_sitting_carries_the_week_in_review(db: Any, account: datetime) -> None:
    saturday = account + timedelta(days=(5 - account.weekday()) % 7)
    _snapshot(db, saturday - timedelta(days=7), 99_000, {"XLE": 29_000})
    _snapshot(db, saturday - timedelta(minutes=5), 101_970, {"XLE": 30_900})
    text = digest.compose_daily(db, saturday)
    assert "<b>The week</b>" in text and "• Account +3.0%" in text
    assert (
        f"{saturday - timedelta(days=7):%-d %b} to {saturday:%-d %b}" in text
    )  # the days it spans
    assert "Sunday: log in to TWS" in text
    assert "<b>The week</b>" not in digest.compose_daily(db, saturday + timedelta(days=2))


def test_the_week_in_review_gives_no_figure_from_an_old_reading(db: Any, account: datetime) -> None:
    # The account was last read on the Wednesday; ten days on, a "week" built on that
    # reading would describe an earlier week.
    saturday = account + timedelta(days=(5 - account.weekday()) % 7 + 7)
    text = digest.compose_daily(db, saturday)
    assert "<b>The week</b>" in text
    assert "• Account: not read since Wed 2 Dec, so no figure" in text
    assert "• Account +" not in text


def test_one_digest_a_day(db: Any, account: datetime, bot: _Bot) -> None:
    morning = account.replace(hour=7, minute=0)  # the same day for the next few hours
    assert digest.send_daily(db, morning) is True
    assert digest.send_daily(db, morning + timedelta(hours=3)) is False
    assert len(bot.calls) == 1
    assert bot.calls[0][1]["disable_notification"] is True  # a morning digest does not ring
    assert digest.send_daily(db, morning + timedelta(days=1)) is True
    assert digest.send_daily(db, morning + timedelta(days=1), force=True) is True
    assert len(bot.calls) == 3


def test_a_digest_lost_to_an_outage_arrives_late_not_twice(
    db: Any, account: datetime, bot: _Bot
) -> None:
    bot.down = True
    assert digest.send_daily(db, account) is True  # the day is spent either way
    bot.down = False
    assert digest.send_daily(db, account) is False
    assert notify.flush_outbox() == 1 and "moi daily" in bot.texts[0]


def test_digest_can_be_switched_off(
    db: Any, account: datetime, bot: _Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "daily_digest", False)
    assert digest.send_daily(db, account) is False and bot.calls == []


# --------------------------------------------------------------------------- #
# Report ready
# --------------------------------------------------------------------------- #
def test_report_ready_message_carries_the_summary_and_the_actions(
    db: Any, account: datetime, bot: _Bot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from moi.db import set_control

    for i, (ticker, thesis) in enumerate((("XLE", "[RISK EXIT: stop] sold"), ("GLD", "momentum"))):
        db.execute(
            """INSERT INTO suggestions (id, created_at, week_end, ticker, action,
               current_weight, target_weight, thesis, status)
               VALUES (?, now(), '2026-12-04', ?, ?, 0.05, ?, ?, 'PENDING')""",
            [f"s{i}", ticker, "SELL" if i == 0 else "BUY", 0.0 if i == 0 else 0.10, thesis],
        )
    set_control(db, digest.SUMMARY_KEY, "Rotate out of <energy> & into gold.")
    assert digest.send_ready(db) == 2
    text = bot.texts[0]
    assert "Weekly report ready" in text and "week ending 4 Dec" in text
    assert "Rotate out of &lt;energy&gt; &amp; into gold." in text
    assert "• SELL XLE 5.0% → 0.0% ⚠️ risk rule" in text
    assert "• BUY GLD 5.0% → 10.0%" in text
    assert [m for m, _d in bot.calls] == ["sendMessage"]  # the report file stays home

    import moi.report.weekly as weekly

    report = tmp_path / "2026-W49.html"
    report.write_text("<html></html>")
    monkeypatch.setattr(weekly, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(get_settings(), "notify_attach_report", True)
    digest.send_ready(db)
    assert [m for m, _d in bot.calls][-1] == "sendDocument"


def _desk_claim(db: Any, i: int, outcome: str | None, source: str = "desk") -> None:
    db.execute(
        """INSERT INTO predictions (id, made_at, made_on, source, subject, benchmark,
           direction, horizon_days, due_on, claim, resolved_at, outcome)
           VALUES (?, now(), '2026-10-01', ?, 'XLE', 'SPY', 1, 30, '2026-10-31', 'c', ?, ?)""",
        [f"p{source}{i}", source, datetime(2026, 11, 30) if outcome else None, outcome],
    )


def test_report_ready_names_the_desk_its_cuts_and_its_record(db: Any, bot: _Bot) -> None:
    from moi.db import set_control

    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, thesis, confidence, status)
           VALUES ('s1', now(), '2026-12-04', 'SMH', 'TRIM', 0.38, 0.30,
                   '[RISK — cap; the desk asked for 33.0%; the rules allow 30.0%] keep', 'moderate',
                   'PENDING')"""
    )
    set_control(db, digest.DESK_KEY, "desk|claude-fable-5-2")
    text = digest.compose_ready(db) or ""
    assert "Plan by the desk (claude-fable-5-2)" in text
    assert "• TRIM SMH 38.0% → 30.0% ⚠️ risk rule ✂️ desk asked 33.0% · moderate" in text
    assert "<b>Desk record</b>: no calls scored yet (0 running)" in text
    for i, outcome in enumerate(("right", "right", "wrong")):
        _desk_claim(db, i, outcome)
    for i, outcome in enumerate(("right", "wrong")):
        _desk_claim(db, i, outcome, source="rules")
    text = digest.compose_ready(db) or ""
    assert "<b>Desk record</b>: 2 of 3 right (67%) · rules 50% of 2" in text

    set_control(db, digest.DESK_KEY, "fallback|the desk did not finish: <timeout>")
    text = digest.compose_ready(db) or ""
    assert "The rules' plan: the desk did not produce one" in text and "&lt;timeout&gt;" in text
    assert "Desk record" not in text and "✂️" not in text


def test_the_summary_keeps_its_bold_and_fits(db: Any) -> None:
    text = digest._summary_html("**Risk <state>.** Fine & calm.")
    assert text == "<b>Risk &lt;state&gt;.</b> Fine &amp; calm."
    long = "**Lesson.** " + "word " * 400 + "**never closed"
    out = digest._summary_html(long)
    assert len(out) < digest.MAX_SUMMARY + 20 and "**" not in out and out.endswith("…")
    assert out.count("<b>") == out.count("</b>") == 1


def test_a_drawdown_reads_as_a_distance_below_the_high(
    db: Any, account: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from moi.risk import engine

    real = engine.assess

    def lower(con: Any, *a: Any, **k: Any) -> Any:
        report = real(con, *a, **k)
        report.drawdown = -0.025
        return report

    monkeypatch.setattr(engine, "assess", lower)
    assert "<b>Risk</b>: 2.5% below the high" in digest.compose_daily(db, account)


def test_the_week_in_review_counts_the_desks_calls(db: Any, account: datetime) -> None:
    saturday = account + timedelta(days=(5 - account.weekday()) % 7)
    _snapshot(db, saturday - timedelta(minutes=5), 100_000, {"XLE": 30_000})
    for i, outcome in enumerate(("right", "wrong")):
        db.execute(
            """INSERT INTO predictions (id, made_at, made_on, source, subject, benchmark,
               direction, horizon_days, due_on, claim, resolved_at, outcome)
               VALUES (?, now(), '2026-10-01', 'desk', 'XLE', 'SPY', 1, 30, '2026-10-31', 'c',
                       ?, ?)""",
            [f"d{i}", saturday - timedelta(days=1), outcome],
        )
    text = digest.compose_daily(db, saturday)
    assert "• Claims scored: 1 right, 1 wrong" in text
    assert "• The desk's calls among them: 1 right, 1 wrong" in text


def test_a_long_gap_between_readings_is_named_by_its_date(db: Any) -> None:
    now = datetime(2026, 12, 4, 7, 0)
    _snapshot(db, now - timedelta(days=35), 100_000, {"XLE": 30_000})
    _snapshot(db, now - timedelta(minutes=5), 90_000, {"XLE": 27_000})
    _closes(db, "SPY", [400.0, 400.0], now)
    text = digest.compose_daily(db, now)
    assert "<b>Account</b>: -10.0%" in text and "· since 30 Oct" in text


def test_standing_rule_breaches_count_as_needing_the_owner(
    db: Any, account: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from moi.risk import engine
    from moi.risk.engine import RiskReport

    breached = RiskReport(as_of=account, blind=False, breaches=["STOP: AAA is past its stop"])
    monkeypatch.setattr(engine, "assess", lambda con, policy=None, now=None: breached)
    text = digest.compose_daily(db, account)
    assert "🆘 STOP: AAA is past its stop" in text
    assert "<b>Needs you</b>: 1 risk rule breach(es), listed above" in text
