"""Read-only queries for the desk (``moi desk sql``).

One SELECT per call, on a read-only connection with external access off (no reading
other files, no network). The database is shared with the scheduled jobs, so a busy
database is waited for briefly instead of failing at once.
"""

from __future__ import annotations

import time

import duckdb
import pandas as pd

from moi.config import get_settings

MAX_ROWS = 500
WAIT_SECONDS = 120


class QueryRefused(ValueError):
    """Not a single read-only SELECT."""


def connect_read_only(wait_seconds: float = WAIT_SECONDS) -> duckdb.DuckDBPyConnection:
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return duckdb.connect(
                str(get_settings().db_path),
                read_only=True,
                config={"enable_external_access": False},
            )
        except duckdb.IOException:
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)


def check_select(sql: str) -> None:
    try:
        statements = duckdb.extract_statements(sql)
    except duckdb.Error as exc:
        raise QueryRefused(f"cannot parse the query: {exc}") from exc
    if len(statements) != 1:
        raise QueryRefused("one statement per call")
    if statements[0].type != duckdb.StatementType.SELECT:
        raise QueryRefused(f"only SELECT is allowed, not {statements[0].type.name}")


def run_select(sql: str, *, max_rows: int = MAX_ROWS) -> pd.DataFrame:
    """Run one SELECT read-only and return at most ``max_rows`` rows."""
    check_select(sql)
    con = connect_read_only()
    try:
        return con.execute(sql).df().head(max_rows)
    finally:
        con.close()
