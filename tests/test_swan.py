"""White Swan: story dedup, extraction plumbing, driver/category states, the gate."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd

from moi.core.rotation import CoreConfig, CorePlan, CoreRow, core_targets
from moi.risk.engine import RiskReport
from moi.risk.policy import RiskPolicy
from moi.swan.config import Category, Driver, Sensor, SwanConfig
from moi.swan.extract import (
    Story,
    build_stories,
    extract_pending,
    parse_labels,
    pending_stories,
)
from moi.swan.state import SwanData, assess_swan, driver_states, log_states, sensor_reading
from moi.swan.study import _verdict

TODAY = date(2026, 12, 4)


def _cfg(**kw) -> SwanConfig:
    base = dict(
        min_stories=2,
        threshold=0.3,
        persist_weeks=2,
        kind_weights={"event": 1.0, "data": 1.0, "opinion": 0.0},
        drivers={
            "rates": Driver(
                name="Rates",
                question="q",
                up="u",
                down="d",
                sensor=Sensor(series="DGS10", days=91, up_at=0.4, down_at=-0.4),
            ),
            "orders": Driver(name="Orders", question="q", up="u", down="d"),
        },
        categories={
            "hw": Category(name="Hardware", proxy="SMH", tickers=["SMH"], exposures={"orders": 1}),
            "util": Category(
                name="Utilities", proxy="XLU", tickers=["XLU"], exposures={"rates": -1}
            ),
        },
    )
    base.update(kw)
    return SwanConfig(**base)


def _news(db, news_id: str, title: str, when: datetime, ticker: str | None = None) -> None:
    db.execute(
        "INSERT INTO news_items (id, ticker, title, url, published_at, feed, summary) "
        "VALUES (?, ?, ?, ?, ?, 'yahoo', NULL)",
        [news_id, ticker, title, f"http://x/{news_id}", when],
    )


def _signal(db, sid: str, driver: str, direction: int, when: datetime, kind: str = "event") -> None:
    db.execute(
        "INSERT INTO news_stories (story_id, title, published_at, norm_key, kind, lasting, "
        "extracted_at, prompt_version) VALUES (?, ?, ?, ?, ?, TRUE, ?, 1)",
        [sid, f"story {sid}", when, sid, kind, when],
    )
    db.execute("INSERT INTO news_signals VALUES (?, ?, ?)", [sid, driver, direction])


def test_stories_count_a_syndicated_headline_once(db) -> None:
    t0 = datetime(2026, 12, 1, 9)
    title = "Hyperscalers raise 2027 data center capex guidance sharply"
    _news(db, "a", title, t0, "CIEN")
    _news(db, "b", title, t0 + timedelta(hours=2), "LITE")  # same story, another ticker
    _news(db, "c", "Hyperscalers sharply raise 2027 data center capex guidance", t0, "MRVL")
    _news(db, "d", "Oil falls as OPEC adds supply for a third month", t0, None)
    assert build_stories(db) == 2
    assert db.execute("SELECT count(*) FROM news_story_items").fetchone()[0] == 4
    assert build_stories(db) == 0  # idempotent
    tickers = {t for s in pending_stories(db, _cfg(), 10) for t in s.tickers}
    assert tickers == {"CIEN", "LITE", "MRVL"}


def test_parse_labels_drops_anything_outside_the_schema() -> None:
    stories = [Story("s1", "t1", None), Story("s2", "t2", None)]
    reply = {
        "items": [
            {
                "i": 1,
                "kind": "data",
                "lasting": True,
                "signals": [
                    {"driver": "orders", "dir": "up"},
                    {"driver": "made_up", "dir": "up"},
                    {"driver": "rates", "dir": "sideways"},
                ],
            },
            {"i": 2, "kind": "prophecy", "lasting": True, "signals": []},
            {"i": 9, "kind": "data", "lasting": True, "signals": []},
        ]
    }
    labels = parse_labels(stories, reply, _cfg())
    assert labels == {"s1": ("data", True, {"orders": 1})}
    assert parse_labels(stories, None, _cfg()) == {}


def test_extract_pending_stores_labels_and_is_not_repeated(db) -> None:
    _news(db, "a", "Vendor backlog doubles on record orders this quarter", datetime(2026, 12, 1))
    calls: list[int] = []

    def fake(system: str, prompts: list[str], schema: dict) -> list[dict | None]:
        calls.append(len(prompts))
        assert "never" in system and "[1]" in prompts[0]
        item = {"i": 1, "kind": "data", "lasting": True}
        return [{"items": [{**item, "signals": [{"driver": "orders", "dir": "up"}]}]}]

    cfg = _cfg()
    assert extract_pending(db, cfg, labeller=fake) == (1, 0)
    assert db.execute("SELECT driver, direction FROM news_signals").fetchall() == [("orders", 1)]
    assert extract_pending(db, cfg, labeller=fake) == (0, 0)
    assert calls == [1]  # nothing pending → the model is not called again


def test_series_sensor_respects_thresholds_inversion_and_publication_lag() -> None:
    idx = pd.to_datetime(["2026-05-01", "2026-10-15", "2026-12-01"])
    data = SwanData(signals=pd.DataFrame(), macro={"U": pd.Series([4.0, 4.5, 5.0], index=idx)})
    when = pd.Timestamp("2026-12-04")
    up = Sensor(series="U", days=91, up_at=0.4, down_at=-0.4)
    assert sensor_reading(up, data, when)[0] == 1
    assert sensor_reading(up.model_copy(update={"invert": True}), data, when)[0] == -1
    # With a 35-day lag the December print is not public yet: 4.5 against 4.0.
    lagged = up.model_copy(update={"lag_days": 35, "up_at": 0.6})
    assert sensor_reading(lagged, data, when)[0] == 0
    assert sensor_reading(Sensor(series="missing"), data, when) == (None, None)


def test_default_sensor_fires_only_on_an_unusual_change() -> None:
    days = pd.date_range("2024-01-01", "2026-12-04", freq="D")
    calm = pd.Series([4.0 + 0.05 * ((i // 30) % 2) for i in range(len(days))], index=days)
    jump = calm.copy()
    jump.iloc[-30:] += 1.0  # a move far outside anything in its history
    sensor = Sensor(series="U", days=91)
    when = pd.Timestamp("2026-12-04")
    assert sensor_reading(sensor, SwanData(pd.DataFrame(), {"U": calm}), when)[0] == 0
    state, text = sensor_reading(sensor, SwanData(pd.DataFrame(), {"U": jump}), when)
    assert state == 1 and "sd vs its 3-year norm" in (text or "")
    short = SwanData(pd.DataFrame(), {"U": jump.iloc[-5:]})
    assert sensor_reading(sensor, short, when)[0] is None  # too little history to judge


def _baseline(db, driver: str, direction: int, count: int = 2) -> None:
    """Older stories that set the driver's normal (inside the baseline window)."""
    for i in range(count):
        _signal(db, f"base{driver}{i}", driver, direction, datetime(2026, 10, 15 + i))


def test_news_state_is_a_shift_against_the_drivers_own_baseline(db) -> None:
    cfg = _cfg()
    now = datetime(2026, 12, 3)
    _baseline(db, "orders", 1)
    _signal(db, "s1", "orders", -1, now)
    _signal(db, "o1", "orders", 1, now, kind="opinion")  # opinions carry no weight
    data = SwanData.load(db, cfg)
    assert driver_states(data, cfg, TODAY)["orders"].state == 0  # one story is not enough
    _signal(db, "s2", "orders", -1, now - timedelta(days=2))
    state = driver_states(SwanData.load(db, cfg), cfg, TODAY)["orders"]
    assert (state.state, state.news_stories, state.news_net) == (-1, 2, -1.0)
    assert state.news_shift == -2.0
    # Evidence older than the window no longer counts.
    assert (
        driver_states(SwanData.load(db, cfg), cfg, TODAY + timedelta(days=40))["orders"].state == 0
    )


def test_one_sided_news_flow_that_stays_one_sided_is_flat(db) -> None:
    cfg = _cfg()
    _baseline(db, "orders", 1)
    for i in range(3):
        _signal(db, f"s{i}", "orders", 1, datetime(2026, 12, 1 + i))
    state = driver_states(SwanData.load(db, cfg), cfg, TODAY)["orders"]
    assert (state.news_net, state.news_shift, state.state) == (1.0, 0.0, 0)


def test_no_baseline_means_no_news_state(db) -> None:
    cfg = _cfg()
    for i in range(3):
        _signal(db, f"s{i}", "orders", -1, datetime(2026, 12, 1 + i))
    state = driver_states(SwanData.load(db, cfg), cfg, TODAY)["orders"]
    assert (state.news_net, state.news_shift, state.state) == (-1.0, None, 0)


def test_category_blocks_only_after_the_state_persists(db) -> None:
    cfg = _cfg()
    _baseline(db, "orders", 1)
    for i, days_ago in enumerate((1, 2, 3)):
        _signal(db, f"s{i}", "orders", -1, datetime(2026, 12, 4) - timedelta(days=days_ago))
    fresh = assess_swan(db, cfg, as_of=TODAY)
    hw = fresh.categories["hw"]
    assert (hw.state, hw.weeks_negative, hw.blocks) == (-1, 1, False)
    assert fresh.blocks == {}
    later = assess_swan(db, cfg, as_of=TODAY + timedelta(days=8))
    assert later.categories["hw"].blocks and "SMH" in later.blocks
    assert later.categories["util"].state == 0  # no data → neutral, never blocked


def test_forward_logged_state_is_not_overwritten_by_a_backfill(db) -> None:
    cfg = _cfg()
    report = assess_swan(db, cfg, as_of=TODAY)
    log_states(db, report)
    log_states(db, report, backfilled=True)
    rows = db.execute("SELECT DISTINCT backfilled FROM swan_states").fetchall()
    assert rows == [(False,)]


def test_binding_block_holds_core_adds_but_never_sells() -> None:
    plan = CorePlan(
        as_of=date(2026, 11, 30),
        rows=[CoreRow("XLE", "Energy", 0.1, True, 1, True, True)],
        slots={"XLE": 0.14},
        roles={"XLE": "core"},
    )
    report = RiskReport(as_of=datetime(2026, 12, 4), nlv=1e5, high=1e5, blind=False)
    cfg = CoreConfig(park_cash=False)
    blocked = {"XLE": "White Swan: Energy drivers negative for 2 weeks (oil)"}
    targets, notes = core_targets(
        plan, {"XLE": 0.05}, report, policy=RiskPolicy(), cfg=cfg, blocked=blocked
    )
    assert targets == {"XLE": 0.05} and "adds blocked" in notes["XLE"]
    free, _ = core_targets(plan, {"XLE": 0.05}, report, policy=RiskPolicy(), cfg=cfg)
    assert free["XLE"] == 0.10  # without the block: one staged step up


def test_study_verdict_discounts_overlapping_weeks() -> None:
    strong = pd.Series([0.02, 0.03, 0.025, 0.035] * 20)  # 80 weeks, 10 independent
    assert _verdict(strong, 8)[3] == "supported"
    assert _verdict(-strong, 8)[3] == "contradicted"
    assert _verdict(strong.head(24), 8)[3] == "too little data"


def test_opposite_or_different_company_headlines_stay_separate_stories(db) -> None:
    """Word overlap is not sameness: these pairs share most words and report different
    things. Merging them would drop the second story and its signal."""
    t0 = datetime(2026, 12, 1, 9)
    pairs = [
        ("Micron raises Q1 revenue guidance on strong AI memory demand",
         "Micron cuts Q1 revenue guidance on weak AI memory demand"),
        ("Fed raises interest rates by 25 basis points at December meeting",
         "Fed cuts interest rates by 25 basis points at December meeting"),
        ("Ciena Q4 2026 Earnings Call Transcript", "Coherent Q4 2026 Earnings Call Transcript"),
    ]  # fmt: skip
    for n, (first, second) in enumerate(pairs):
        _news(db, f"a{n}", first, t0)
        _news(db, f"b{n}", second, t0 + timedelta(hours=3))
    # A syndicated copy only adds words (a source suffix): still one story.
    _news(db, "c", "Micron raises Q1 revenue guidance on strong AI memory demand - Reuters", t0)
    assert build_stories(db) == 6


def test_titles_without_usable_words_are_never_merged(db) -> None:
    t0 = datetime(2026, 12, 1, 9)
    for n, title in enumerate(("美光上调业绩指引", "铠侠宣布扩产计划", "What is it?")):
        _news(db, f"n{n}", title, t0 + timedelta(days=n))
    assert build_stories(db) == 3


def test_an_old_item_ingested_late_is_not_merged_into_a_newer_story(db) -> None:
    title = "Vendor backlog doubles on record orders this quarter"
    _news(db, "new", title, datetime(2026, 11, 20))
    assert build_stories(db) == 1
    _news(db, "old", title, datetime(2026, 6, 1))  # a feed returning an old entry
    _news(db, "old2", title + " again", datetime(2026, 6, 2))
    assert build_stories(db) == 1  # its own story (the two June items are one)
    dates = db.execute("SELECT published_at FROM news_stories ORDER BY 1").fetchall()
    assert [d[0].month for d in dates] == [6, 11]


def test_parse_labels_survives_replies_that_slipped_past_the_schema() -> None:
    """A malformed entry costs that story only: no crash, and the good entry is kept."""
    stories = [Story("s1", "t1", None), Story("s2", "t2", None)]
    cfg = _cfg()
    good = {
        "i": 2,
        "kind": "data",
        "lasting": False,
        "signals": [{"driver": "orders", "dir": "down"}],
    }
    kept = {"s2": ("data", False, {"orders": -1})}
    first = {"i": 1, "kind": "data", "lasting": True}
    no_signals = {**kept, "s1": ("data", True, {})}
    cases = [
        ({"items": 5}, {}),
        (["not", "a", "dict"], {}),
        ({"items": ["text", None, good]}, kept),
        ({"items": [{**first, "signals": "orders up"}, good]}, no_signals),
        ({"items": [{**first, "signals": {"driver": "orders"}}, good]}, no_signals),
        ({"items": [{**first, "signals": [{"driver": ["x"], "dir": "up"}]}, good]}, no_signals),
        ({"items": [{**first, "i": True, "signals": []}, good]}, kept),  # True is not story 1
        ({"items": [{**first, "i": 1.9, "signals": []}, good]}, kept),
        ({"items": [{**first, "lasting": "false", "signals": []}, good]}, kept),  # not a boolean
    ]  # fmt: skip
    for reply, expected in cases:
        assert parse_labels(stories, reply, cfg) == expected  # type: ignore[arg-type]


def test_config_rejects_typos_and_settings_that_would_disable_a_rule() -> None:
    import pytest
    from pydantic import ValidationError

    for bad in (
        {"persist_weeks": 0},  # would block every category, always
        {"batch_size": 0},
        {"window_days": -5},
        {"mode": "bindng"},
        {"no_such_setting": 1},
    ):
        with pytest.raises(ValidationError):
            _cfg(**bad)
    with pytest.raises(ValidationError):
        Sensor(series="CPIAUCSL", lag_day=45)  # misspelt: the lag would silently be 1 day
    with pytest.raises(ValidationError):
        Sensor(type="crowdng", proxy="SMH")
    with pytest.raises(ValidationError):
        Sensor()  # a series sensor with no series
    with pytest.raises(ValidationError):
        Sensor(series="DGS10", up_at=0.4)  # one fixed level without the other
    with pytest.raises(ValidationError):
        _cfg(categories={"x": Category(name="X", proxy="X", exposures={"nope": 1})})
    with pytest.raises(ValidationError):
        _cfg(categories={"x": Category(name="X", proxy="X", exposures={"orders": 2})})


def test_committed_swan_config_loads() -> None:
    from moi.swan.config import load_swan_config

    cfg = load_swan_config()
    assert cfg.mode == "shadow" and cfg.drivers and cfg.categories


def test_nightly_step_fails_loudly_when_labelling_returns_nothing(db, monkeypatch) -> None:
    """A dead model must not look like a quiet news day."""
    import pytest

    from moi.ingest import runner
    from moi.swan import extract

    _news(db, "a", "Vendor backlog doubles on record orders this quarter", datetime.now())
    monkeypatch.setattr(extract, "label_stories", lambda stories, cfg, labeller=None: {})
    with pytest.raises(RuntimeError, match="returned nothing"):
        runner._run_swan(db)
    # The states were still logged from what is stored.
    assert db.execute("SELECT count(*) FROM swan_states").fetchone()[0] > 0
    # And the story stays pending, to be retried.
    assert db.execute("SELECT count(*) FROM news_stories WHERE kind IS NULL").fetchone()[0] == 1
