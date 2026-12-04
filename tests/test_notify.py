"""Notifications: local log always, the banner text never becomes script."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from moi.report import notify


def test_send_logs_locally_and_passes_text_as_argument(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(notify, "ALERT_LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.subprocess, "run", fake_run)
    monkeypatch.setenv("MOI_TELEGRAM_BOT_TOKEN", "")
    notify.get_settings.cache_clear()

    hostile = 'x" & do shell script "id" & "'
    assert notify.send(f"moi alert\n• {hostile}") is False  # no Telegram configured
    assert hostile in (tmp_path / "alerts.log").read_text()
    (cmd,) = calls
    assert cmd[0] == "osascript" and cmd[-2] == "--" and cmd[-1] == hostile
    assert hostile not in cmd[2]  # the script itself is constant
    notify.get_settings.cache_clear()
