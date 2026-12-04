"""macOS launchd jobs for the weekly routine: ``moi schedule install``.

Four user agents, all local to this machine:

- ``com.moi.collect``    daily data refresh, in the morning after the US close
- ``com.moi.weekly``     hourly through the sitting day and the next morning; builds the
  report once and then exits at once (``moi weekly --auto``)
- ``com.moi.trade``      hourly; sends armed orders during US market hours, and does
  nothing outside them (``moi execute --armed``)
- ``com.moi.dashboard``  the dashboard, kept running on 127.0.0.1

Times are local. The trading job needs no time zone: it runs every hour and asks the
New York clock whether the market is open.
"""

from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from moi.config import ROOT, get_settings
from moi.schedule.sitting import FIRST_HOUR, LAST_HOUR, weekday_index

AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
COLLECT_AT = (6, 30)  # after the US close everywhere east of New York; before the open
SITTING_HOURS = range(FIRST_HOUR, 24)  # sitting day
MORNING_AFTER_HOURS = range(FIRST_HOUR, LAST_HOUR + 1)
TRADE_MINUTE = 40
LOG_MAX_BYTES = 5_000_000
ROTATED_LOGS = ("collect.log", "weekly.log", "trade.log")  # the dashboard keeps its own open


def _job(label: str, moi_bin: Path, args: str, log: str, **extra: Any) -> dict[str, Any]:
    # A login shell, as the existing jobs use: the agents need the user's PATH.
    command = (
        f"cd {shlex.quote(str(ROOT))} && {shlex.quote(str(moi_bin))} {args} >> data/{log} 2>&1"
    )
    return {"Label": label, "ProgramArguments": ["/bin/zsh", "-lc", command], **extra}


def job_plists(
    moi_bin: Path, *, weekly_day: str, dashboard: bool = True
) -> dict[str, dict[str, Any]]:
    """Every job as a plist dictionary, keyed by label."""
    # launchd counts weekdays from Sunday = 0; Python from Monday = 0.
    day = (weekday_index(weekly_day) + 1) % 7
    sitting = [{"Weekday": day, "Hour": h, "Minute": 0} for h in SITTING_HOURS]
    sitting += [{"Weekday": (day + 1) % 7, "Hour": h, "Minute": 0} for h in MORNING_AFTER_HOURS]
    jobs = {
        "com.moi.collect": _job(
            "com.moi.collect",
            moi_bin,
            "collect all",
            "collect.log",
            StartCalendarInterval={"Hour": COLLECT_AT[0], "Minute": COLLECT_AT[1]},
        ),
        "com.moi.weekly": _job(
            "com.moi.weekly",
            moi_bin,
            "weekly --auto",
            "weekly.log",
            StartCalendarInterval=sitting,
        ),
        "com.moi.trade": _job(
            "com.moi.trade",
            moi_bin,
            "execute --armed",
            "trade.log",
            StartCalendarInterval={"Minute": TRADE_MINUTE},
        ),
    }
    if dashboard:
        jobs["com.moi.dashboard"] = _job(
            "com.moi.dashboard",
            moi_bin,
            "dashboard --headless",
            "dashboard.log",
            RunAtLoad=True,
            KeepAlive=True,
            ThrottleInterval=60,  # a dashboard that keeps crashing restarts once a minute
        )
    return jobs


def rotate_logs(data_dir: Path | None = None) -> None:
    """Keep each job log under LOG_MAX_BYTES: the full log becomes ``<name>.1``."""
    folder = data_dir or ROOT / "data"
    for name in ROTATED_LOGS:
        path = folder / name
        try:
            if path.stat().st_size > LOG_MAX_BYTES:
                path.replace(path.with_name(name + ".1"))
        except OSError:
            continue


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], check=False, capture_output=True, text=True)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _require_macos() -> None:
    if sys.platform != "darwin":
        raise RuntimeError("`moi schedule` manages launchd jobs and works on macOS only")


def install(*, dashboard: bool = True) -> list[str]:
    """Write and (re)load every job. Returns the labels installed."""
    _require_macos()
    moi_bin = Path(sys.executable).parent / "moi"
    jobs = job_plists(moi_bin, weekly_day=get_settings().weekly_day, dashboard=dashboard)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    for label, body in jobs.items():
        path = AGENTS_DIR / f"{label}.plist"
        path.write_bytes(plistlib.dumps(body))
        _reload(label, path)
    return list(jobs)


def _reload(label: str, path: Path, *, attempts: int = 20, pause: float = 0.5) -> None:
    """Unload a job if it is loaded, then load it.

    Unloading returns before the job is gone (a running dashboard takes a moment to
    stop), and loading in that gap fails. So wait for it to disappear, and retry.
    """
    target = f"{_domain()}/{label}"
    _launchctl("bootout", target)  # fails when not loaded: fine
    for _ in range(attempts):
        if _launchctl("print", target).returncode != 0:
            break
        time.sleep(pause)
    loaded = _launchctl("bootstrap", _domain(), str(path))
    for _ in range(attempts):
        if loaded.returncode == 0:
            return
        time.sleep(pause)
        loaded = _launchctl("bootstrap", _domain(), str(path))
    raise RuntimeError(f"launchctl could not load {label}: {loaded.stderr.strip()}")


def remove() -> list[str]:
    """Unload and delete every moi job. Returns the labels removed."""
    _require_macos()
    removed = []
    for path in sorted(AGENTS_DIR.glob("com.moi.*.plist")):
        _launchctl("bootout", f"{_domain()}/{path.stem}")
        path.unlink()
        removed.append(path.stem)
    return removed


def status() -> list[tuple[str, bool, str]]:
    """(label, loaded, last exit) for every job this module knows."""
    _require_macos()
    out = []
    for label in job_plists(Path("moi"), weekly_day="sunday"):
        if not (AGENTS_DIR / f"{label}.plist").exists():
            out.append((label, False, "not installed"))
            continue
        shown = _launchctl("print", f"{_domain()}/{label}")
        if shown.returncode != 0:
            out.append((label, False, "installed, not loaded"))
            continue
        fields = dict(
            line.strip().split(" = ", 1) for line in shown.stdout.splitlines() if " = " in line
        )
        detail = fields.get("state", "loaded")
        if "last exit code" in fields:
            detail += f", last exit {fields['last exit code']}"
        out.append((label, True, detail))
    return out
