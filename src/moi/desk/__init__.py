"""The weekly desk: an agent that studies the week and writes the trade plan.

Each week it reads a brief (``brief.md``: the rules' plan, the hard limits, White Swan,
the scorecard of its own past calls), opens its notebook, runs whatever queries and
statistics it needs against a read-only database, and writes ``proposals.json``. That
plan becomes the approval queue after the risk rules and White Swan have cut it
(``moi.desk.plan``). The agent has no way to place an order: in the scheduled run its
shell is sandboxed with no network and writes only inside ``data/desk``.

The same instructions (``.claude/skills/weekly-desk/SKILL.md``) run interactively in
Claude Code (`/weekly-desk`) and headless in the Sunday sitting (``moi.desk.runner``).
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from moi.config import DATA_DIR

DESK_DIR = DATA_DIR / "desk"
NOTEBOOK = DESK_DIR / "notebook.md"


def week_label(week: pd.Timestamp) -> str:
    iso = week.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def week_dir(week: pd.Timestamp) -> Path:
    return DESK_DIR / week_label(week)
