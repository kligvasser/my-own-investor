"""Shared test fixtures."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from moi.db import connect


@pytest.fixture()
def db(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    """A fresh migrated DuckDB in a temp dir."""
    con = connect(db_path=tmp_path / "test.duckdb")
    yield con
    con.close()


@pytest.fixture(autouse=True)
def _isolated_state_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Kill switch, unlock window, armed batch and standing approval live in files:
    never touch the real ones."""
    from moi.execute import arming, executor, standing

    monkeypatch.setattr(executor, "KILL_FILE", tmp_path / "KILL")
    monkeypatch.setattr(executor, "UNLOCK_FILE", tmp_path / "UNLOCK")
    monkeypatch.setattr(arming, "ARMED_FILE", tmp_path / "ARMED")
    monkeypatch.setattr(standing, "STANDING_FILE", tmp_path / "STANDING")

    from moi.report import notify, telegram
    from moi.schedule import health

    monkeypatch.setattr(notify, "OUTBOX", tmp_path / "outbox.jsonl")
    monkeypatch.setattr(notify, "ALERT_LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(health, "STATE_FILE", tmp_path / "job_health.json")

    # Tests start with no bot whatever the developer's .env holds; the ``bot`` fixture
    # configures a fake one.
    from moi.config import get_settings

    monkeypatch.setattr(get_settings(), "telegram_bot_token", None)
    monkeypatch.setattr(get_settings(), "telegram_chat_id", None)

    def no_network(url: str, **_: object) -> None:
        raise AssertionError("tests never reach Telegram")

    monkeypatch.setattr(telegram, "_transport", no_network)
    monkeypatch.setattr(notify, "BANNERS", False)

    # Orders are priced from a live quote when there is one: tests have none unless they
    # set ``quotes.latest_prices`` themselves.
    from moi.ingest import quotes

    monkeypatch.setattr(quotes, "latest_prices", lambda tickers, **_: {})


@pytest.fixture(autouse=True)
def _isolated_desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The desk's folders (briefs, plans, notebook) live in a temp dir in tests."""
    import moi.desk as desk
    from moi.desk import runner

    root = tmp_path / "desk"
    monkeypatch.setattr(desk, "DESK_DIR", root)
    monkeypatch.setattr(desk, "NOTEBOOK", root / "notebook.md")
    monkeypatch.setattr(runner, "DESK_DIR", root)
    monkeypatch.setattr(runner, "NOTEBOOK", root / "notebook.md")
    return root
