"""Migrations apply once and create the expected schema."""

from __future__ import annotations

from pathlib import Path

from moi.db import connect, migrate


def test_migrations_create_tables(db) -> None:
    tables = {r[0] for r in db.execute("SHOW TABLES").fetchall()}
    assert {"universe", "prices_daily", "run_log", "schema_version"} <= tables


def test_migrations_are_idempotent(tmp_path: Path) -> None:
    con = connect(db_path=tmp_path / "m.duckdb")
    # Already migrated on connect; a second call applies nothing.
    assert migrate(con) == 0
    versions = con.execute("SELECT count(*) FROM schema_version").fetchone()[0]
    assert versions >= 1


def test_migrations_apply_to_a_database_that_already_has_data(tmp_path, monkeypatch) -> None:
    """Fresh test databases are empty; the real one is not. DuckDB treats some changes to
    a table with rows differently (two ALTERs of one table in a transaction fail to
    commit), so each migration is also applied on top of earlier data."""
    import moi.db as dbmod

    every = dbmod._discover_migrations()
    path = tmp_path / "old.duckdb"
    for upto in range(1, len(every)):
        monkeypatch.setattr(dbmod, "_discover_migrations", lambda n=upto: every[:n])
        con = connect(db_path=path)
        tables = {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        if "orders" in tables and not con.execute("SELECT count(*) FROM orders").fetchone()[0]:
            con.execute(
                """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side,
                   quantity, status) VALUES ('o1', 's1', now(), 'X', 'BUY', 1, 'filled')"""
            )
        con.close()
    monkeypatch.setattr(dbmod, "_discover_migrations", lambda: every)
    con = connect(db_path=path)
    assert con.execute("SELECT max(version) FROM schema_version").fetchone()[0] == every[-1][0]
    con.close()
