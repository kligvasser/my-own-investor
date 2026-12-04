"""Scheduled-job failures: say so once, and say when it is over.

Every scheduled run reports its outcome here. A job that fails every hour raises one
SOS (on the first failure, or after ``threshold`` in a row for flaky sources), stays
quiet on the repeats, and sends one recovery message on the next success. Without this
a crashed collection or a trading job that cannot start would be noticed only when its
results went missing.

Two failures do not raise an exception, so they are tracked separately:

- **Busy.** A job that finds the database held by another job steps aside. Once is
  normal; ``busy_threshold`` runs in a row means something is holding it for good.
- **Overdue.** A job that never starts (the Mac was off, launchd dropped it) reports
  nothing at all. Jobs leave a heartbeat, and the hourly trading job checks them.

The state is a small file, not a database row: a job often fails *because* the
database is locked or broken, and the alert must still work then.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from moi.config import DATA_DIR
from moi.logging import get_logger
from moi.report.notify import send

log = get_logger(__name__)

STATE_FILE = DATA_DIR / "job_health.json"
MAX_DETAIL = 300
_META = "_"  # state keys starting with this are bookkeeping, not jobs
BUSY = "_busy"
BEATS = "_beats"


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
    """Jobs currently failing and already reported: name -> {since, failures, detail}."""
    return {
        name: entry
        for name, entry in _load().items()
        if not name.startswith(_META) and entry.get("alerted", True)
    }


def report_many(
    results: dict[str, tuple[bool, str]], *, group: str = "", threshold: int = 1
) -> None:
    """Record several outcomes at once: name -> (failed, detail). Never raises.

    A failure is announced once it happened ``threshold`` runs in a row. New failures
    travel in one SOS and recoveries in one message, so a collection with three broken
    sources is one alert, not three. A failure never announced recovers silently.
    """
    try:
        state = _load()
        now = datetime.now().isoformat(timespec="minutes")
        broke: list[str] = []
        fixed: list[str] = []
        changed = False
        for name, (failed, detail) in results.items():
            entry = state.get(name)
            if failed:
                detail = detail.strip()[:MAX_DETAIL]
                if entry is None:
                    entry = {"since": now, "failures": 0, "alerted": False}
                entry["failures"] = int(entry.get("failures", 0)) + 1
                entry["detail"] = detail
                if not entry.get("alerted", True) and entry["failures"] >= threshold:
                    entry["alerted"] = True
                    runs = entry["failures"]
                    again = f" ({runs} runs in a row)" if runs > 1 else ""
                    broke.append(f"• {name}: {detail or 'no detail'}{again}")
                state[name] = entry
                changed = True
            elif entry is not None:
                if entry.get("alerted", True):
                    runs = int(entry.get("failures", 1))
                    fixed.append(
                        f"• {name}: working again after {runs} failed "
                        f"run{'' if runs == 1 else 's'} (since {entry.get('since', '?')})"
                    )
                del state[name]
                changed = True
        if not changed:
            return
        _save(state)
        label = f" ({group})" if group else ""
        if broke:
            send(f"moi job failed{label}:\n" + "\n".join(broke), level="sos")
        if fixed:
            send(f"moi job recovered{label}:\n" + "\n".join(fixed), level="ok")
    except Exception as exc:  # reporting on a job must not become a failure of its own
        log.warning("job_health_report_failed", error=type(exc).__name__)


def report(name: str, *, failed: bool, detail: str = "", threshold: int = 1) -> None:
    """Record one finished run of ``name`` and notify on a change. Never raises."""
    report_many({name: (failed, detail)}, threshold=threshold)


def _busy(name: str, *, busy: bool, threshold: int) -> None:
    """Count runs in a row that found the database held; report when it persists."""
    try:
        state = _load()
        counts = state.get(BUSY, {})
        runs = int(counts.get(name, 0)) + 1 if busy else 0
        if runs:
            counts[name] = runs
        else:
            counts.pop(name, None)
        state[BUSY] = counts
        _save(state)
    except Exception as exc:
        log.warning("job_health_busy_failed", error=type(exc).__name__)
        return
    if busy and runs >= threshold:
        report(
            f"{name} (database busy)",
            failed=True,
            detail=f"the database was held by something else {runs} runs in a row; "
            "is a `moi` command or the dashboard stuck?",
        )
    elif not busy:
        report(f"{name} (database busy)", failed=False)


@contextmanager
def watched(
    name: str,
    *,
    ignore: tuple[type[BaseException], ...] = (),
    busy_threshold: int = 3,
) -> Iterator[None]:
    """Run a scheduled command under watch: a crash is reported, then re-raised.

    ``ignore`` lists exceptions that mean the database was held by another job: they
    pass through, and only ``busy_threshold`` of them in a row count as a failure.
    """
    try:
        yield
    except ignore:
        _busy(name, busy=True, threshold=busy_threshold)
        raise
    except Exception as exc:
        report(name, failed=True, detail=f"{type(exc).__name__}: {exc}")
        raise
    _busy(name, busy=False, threshold=busy_threshold)
    report(name, failed=False)


def beat(name: str, at: datetime | None = None) -> None:
    """Record that ``name`` just finished a run. Never raises."""
    try:
        state = _load()
        beats = state.get(BEATS, {})
        beats[name] = (at or datetime.now()).isoformat(timespec="minutes")
        state[BEATS] = beats
        _save(state)
    except Exception as exc:
        log.warning("job_health_beat_failed", error=type(exc).__name__)


def check_overdue(limits: dict[str, timedelta], now: datetime | None = None) -> None:
    """Raise an SOS for a job whose last run is older than its limit, and an all-clear
    once it runs again. A job that never left a heartbeat is not judged. Never raises."""
    now = now or datetime.now()
    beats = _load().get(BEATS, {})
    results: dict[str, tuple[bool, str]] = {}
    for name, limit in limits.items():
        raw = beats.get(name)
        try:
            last = datetime.fromisoformat(str(raw)) if raw else None
        except ValueError:
            last = None
        if last is None:
            continue
        late = now - last > limit
        results[f"{name} (not running)"] = (
            late,
            f"last finished {last:%a %-d %b %H:%M}; is the Mac asleep or the job unloaded?"
            " `moi schedule status` shows the jobs",
        )
    if results:
        report_many(results)
