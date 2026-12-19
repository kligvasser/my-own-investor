"""The facts handed to the agents: insider tape and the holdings review lines."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from moi.report.digests import holdings_digest, whale_digest


def _form4(db: Any, accession: str, insider: str, code: str, lines: int, value: float) -> None:
    for seq in range(lines):
        db.execute(
            """INSERT INTO insider_form4 (accession, seq, ticker, insider, tx_date, code,
                   shares, price, value_usd) VALUES (?, ?, 'STX', ?, ?, ?, 1, 1, ?)""",
            [accession, seq, insider, date.today() - timedelta(days=5), code, value / lines],
        )


def test_insider_selling_counts_people_and_filings_not_fills(db: Any) -> None:
    """Two people, three filings, forty fills: that is two insiders selling."""
    _form4(db, "a1", "Alice", "S", 20, 2_000_000)
    _form4(db, "a2", "Alice", "S", 10, 1_000_000)
    _form4(db, "b1", "Bob", "S", 10, 500_000)
    _form4(db, "c1", "Carol", "M", 5, 0)  # option exercise: not an open-market trade
    text = whale_digest(db)
    assert "STX: none buying / 2 insiders selling (3 filings, $3.5M)" in text
    assert "40" not in text


def test_holdings_lines_carry_the_stop_distance_and_the_rule_decision(db: Any) -> None:
    _form4(db, "a1", "Alice", "S", 3, 30_000)
    text = holdings_digest(
        db,
        {"STX": 0.05, "ONTO": 0.04},
        {"STX": 0.3, "ONTO": 0.4},
        {},
        from_high={"STX": -0.46},
        rules={"STX": "SELL — RISK EXIT — trailing stop: -46% from its high since entry"},
    )
    stx = next(line for line in text.splitlines() if line.startswith("- STX"))
    assert "-46% from its high" in stx and "rules: SELL — RISK EXIT" in stx
    assert "1 insider selling (1 filing, $30k)" in stx
    onto = next(line for line in text.splitlines() if line.startswith("- ONTO"))
    assert "rules: hold" in onto and "no open-market insider trades" in onto


def test_the_news_digest_works_with_no_single_stock_in_the_book(db: Any) -> None:
    """An ETF-only book has no tickers to name: the sector feeds alone are read."""
    from datetime import datetime

    from moi.report.digests import news_digest

    now = datetime.now()
    db.execute(
        "INSERT INTO news_items (id, ticker, title, published_at) VALUES "
        "('n1', NULL, 'Chip orders rise', ?), ('n2', 'STX', 'A stock headline', ?)",
        [now, now],
    )
    assert news_digest(db, []) == "- [SECTOR] Chip orders rise"
    assert "- [STX] A stock headline" in news_digest(db, ["STX"])
