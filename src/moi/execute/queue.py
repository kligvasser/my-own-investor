"""Approval-queue actions: the only way a suggestion can become executable."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import duckdb

from moi.logging import get_logger

log = get_logger(__name__)

DECISIONS = {"APPROVED", "REJECTED", "SNOOZED"}


def decide(con: duckdb.DuckDBPyConnection, suggestion_id: str, decision: str) -> bool:
    """Transition a PENDING/SNOOZED suggestion; also allows revoking an APPROVED one
    (APPROVED → REJECTED) as long as no order has been sent for it. Returns False
    when the transition is not allowed."""
    decision = decision.upper()
    if decision not in DECISIONS:
        raise ValueError(f"Invalid decision {decision!r}; must be one of {sorted(DECISIONS)}")
    row = con.execute("SELECT status FROM suggestions WHERE id = ?", [suggestion_id]).fetchone()
    if row is None:
        return False
    if row[0] == "APPROVED" and decision == "REJECTED":
        has_order = con.execute(
            "SELECT 1 FROM orders WHERE suggestion_id = ? AND status NOT IN ('error', 'expired') "
            "AND NOT coalesce(part, FALSE)",
            [suggestion_id],
        ).fetchone()
        if has_order:
            return False
    elif row[0] not in ("PENDING", "SNOOZED"):
        return False
    con.execute(
        "UPDATE suggestions SET status = ?, decided_at = ? WHERE id = ?",
        [decision, datetime.now(), suggestion_id],
    )
    log.info("suggestion_decided", id=suggestion_id, decision=decision)
    return True


def approve_all(con: duckdb.DuckDBPyConnection) -> int:
    """Approve every suggestion still PENDING; returns how many."""
    ids = [
        str(i)
        for (i,) in con.execute("SELECT id FROM suggestions WHERE status = 'PENDING'").fetchall()
    ]
    return sum(decide(con, i, "APPROVED") for i in ids)


def pending(con: duckdb.DuckDBPyConnection) -> list[tuple[Any, ...]]:
    return con.execute(
        """SELECT id, week_end, action, ticker, current_weight, target_weight,
                  score, thesis, bear_case, confidence
           FROM suggestions WHERE status = 'PENDING' ORDER BY created_at DESC"""
    ).fetchall()


def approved_unexecuted(con: duckdb.DuckDBPyConnection) -> list[tuple[Any, ...]]:
    """Approved suggestions with no live or filled order — the executor's work list.

    An order that failed before it was sent (``error``) or lapsed unfilled at the close
    (``expired``) leaves its suggestion on the list.
    """
    return con.execute(
        """SELECT s.id, s.ticker, s.action, s.current_weight, s.target_weight
           FROM suggestions s
           WHERE s.status = 'APPROVED'
             AND NOT EXISTS (
                 SELECT 1 FROM orders o
                 WHERE o.suggestion_id = s.id AND o.status NOT IN ('error', 'expired')
                                              AND NOT coalesce(o.part, FALSE)
             )
           ORDER BY s.created_at"""
    ).fetchall()
