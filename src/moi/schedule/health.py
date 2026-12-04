"""Scheduled-job failures: say so once, and say when it is over.

Every scheduled run reports its outcome here. A job that fails every hour raises one
SOS on the first failure, stays quiet on the repeats, and sends one recovery message
on the next success. Without this a crashed collection or a trading job that cannot
start would be noticed only when its results went missing.

The state is a small file, not a database row: a job often fails *because* the
database is locked or broken, and the alert must still work then.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from moi.config import DATA_DIR
from moi.logging import get_logger
from moi.report.notify import send

log = get_logger(__name__)

STATE_FILE = DATA_DIR / "job_health.json"
MAX_DETAIL = 300


def _load() -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save(state: dict[str, dict[str, Any]]) -> None:
    try:
        STATE_FILE.parent.mkdir(exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=1))
    except OSError as exc:  # worst case is one repeated alert
        log.warning("job_health_save_failed", error=type(exc).__name__)


def failing() -> dict[str, dict[str, Any]]:
    """Jobs currently in a failed state: name -> {since, failures, detail}."""
    return _load()


def report_many(results: dict[str, tuple[bool, str]], *, group: str = "") -> None:
    """Record several outcomes at once: name -> (failed, detail). Never raises.

    New failures travel in one SOS and recoveries in one message, so a collection with
    three broken sources is one alert, not three.
    """
    try:
        state = _load()
        now = datetime.now().isoformat(timespec="minutes")
        broke: list[str] = []
        fixed: list[str] = []
        for name, (failed, detail) in results.items():
            entry = state.get(name)
            if failed:
                detail = detail.strip()[:MAX_DETAIL]
                if entry is None:
                    entry = {"since": now, "failures": 0}
                    broke.append(f"• {name}: {detail or 'no detail'}")
                entry["failures"] = int(entry.get("failures", 0)) + 1
                entry["detail"] = detail
                state[name] = entry
            elif entry is not None:
                runs = int(entry.get("failures", 1))
                fixed.append(
                    f"• {name}: working again after {runs} failed "
                    f"run{'' if runs == 1 else 's'} (since {entry.get('since', '?')})"
                )
                del state[name]
        if not broke and not fixed and all(not failed for failed, _d in results.values()):
            return
        _save(state)
        label = f" ({group})" if group else ""
        if broke:
            send(f"moi job failed{label}:\n" + "\n".join(broke), level="sos")
        if fixed:
            send(f"moi job recovered{label}:\n" + "\n".join(fixed), level="ok")
    except Exception as exc:  # reporting on a job must not become a failure of its own
        log.warning("job_health_report_failed", error=type(exc).__name__)


def report(name: str, *, failed: bool, detail: str = "") -> None:
    """Record one finished run of ``name`` and notify on a change. Never raises."""
    report_many({name: (failed, detail)})


@contextmanager
def watched(name: str, *, ignore: tuple[type[BaseException], ...] = ()) -> Iterator[None]:
    """Run a scheduled command under watch: a crash is reported, then re-raised.

    ``ignore`` lists exceptions that say nothing about the job's health (a database
    held by another job): they pass through unrecorded.
    """
    try:
        yield
    except ignore:
        raise
    except Exception as exc:
        report(name, failed=True, detail=f"{type(exc).__name__}: {exc}")
        raise
    report(name, failed=False)
