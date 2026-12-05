"""last30days agent-JSON parsing, upsert dedup, cadence, and the social digest."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from moi.ingest.social import (
    SocialItem,
    parse_export,
    record_run,
    social_topic,
    stale_tickers,
    upsert_items,
)
from moi.report.digests import social_digest

EXPORT = {
    "schema_version": "1.2",
    "query": "Vertiv VRT stock",
    "generated_at": "2026-08-10T12:00:00Z",
    "window_days": 30,
    "source_status": {
        "reddit": "ok",
        "hackernews": "no-results",
        "stocktwits": "ok",
        "x": "auth-failed",
    },
    "clusters": [
        {
            "title": "Hyperscaler cooling demand",
            "summary": "Vertiv order momentum",
            "sources": ["reddit", "stocktwits"],
            "engagement_total": 1650,
        }
    ],
    "results": [
        {
            "candidate_id": "c1",
            "title": "VRT crushing it on liquid cooling",
            "source": "reddit",
            "url": "https://reddit.com/r/stocks/abc",
            "published_at": "2026-08-08T09:30:00Z",
            "summary": "Thread on data-center cooling wins.",
            "engagement": {"score": 1432, "num_comments": 218},
            "relevance_score": 0.91,
            "cluster": 0,
        },
        {
            "candidate_id": "c2",
            "title": "Bearish on VRT valuation",
            "source": "stocktwits",
            "url": "",
            "summary": "",
            "engagement": {"likes": 12},
            "relevance_score": 0.55,
        },
        {"candidate_id": "c3", "title": "", "source": "reddit"},  # empty title → dropped
    ],
}


def test_parse_export() -> None:
    items, status, window = parse_export(EXPORT, ticker="VRT")
    assert window == 30
    assert status["x"] == "auth-failed"
    assert len(items) == 2  # empty-title result dropped
    top = items[0]
    assert top.ticker == "VRT"
    assert top.cluster_title == "Hyperscaler cooling demand"
    assert top.published_at is not None and top.published_at.year == 2026
    assert json.loads(top.engagement)["score"] == 1432
    # Empty url falls back to title for identity and stores NULL url.
    assert items[1].url is None


def test_parse_export_rejects_unknown_schema() -> None:
    with pytest.raises(ValueError, match="schema_version"):
        parse_export({"schema_version": "2.0", "results": []}, ticker="VRT")


def test_upsert_dedup_and_refresh(db) -> None:
    items, _, _ = parse_export(EXPORT, ticker="VRT")
    upsert_items(db, items)
    # Same items again with a moved engagement counter → same rows, updated counters.
    bumped = json.loads(json.dumps(EXPORT))
    bumped["results"][0]["engagement"]["score"] = 2000
    items2, _, _ = parse_export(bumped, ticker="VRT")
    upsert_items(db, items2)
    rows = db.execute(
        "SELECT count(*), max(json_extract(engagement, '$.score')::INT) FROM social_signals"
    ).fetchone()
    assert rows == (2, 2000)


def test_same_title_different_ticker_gets_distinct_id() -> None:
    a, _, _ = parse_export(EXPORT, ticker="VRT")
    b, _, _ = parse_export(EXPORT, ticker="SMCI")
    assert a[0].id != b[0].id


def test_stale_tickers_cadence(db) -> None:
    record_run(db, "VRT", window_days=30, source_status={}, results=2, ok=True)
    db.execute(
        "UPDATE social_runs SET run_at = ? WHERE ticker = 'VRT'",
        [datetime.now() - timedelta(days=2)],
    )
    record_run(db, "ANET", window_days=30, source_status={}, results=0, ok=False)  # failed
    assert stale_tickers(db, ["VRT", "ANET", "SMCI"], cadence_days=6) == ["ANET", "SMCI"]
    assert stale_tickers(db, ["VRT"], cadence_days=1) == ["VRT"]


def test_social_topic() -> None:
    assert social_topic("VRT", "Vertiv Holdings") == "Vertiv Holdings VRT stock"
    assert social_topic("VRT", None) == "VRT stock"


def test_social_digest(db, monkeypatch) -> None:
    from moi.report import digests

    monkeypatch.setattr(digests, "configured_social_sources", lambda: set())  # all sources
    items, status, window = parse_export(EXPORT, ticker="VRT")
    # The digest shows the last 30 days of wall-clock time; the fixture's fixed dates
    # would age out of it, so restamp them as recent.
    recent = datetime.now() - timedelta(days=2)
    items = [replace(i, published_at=recent) if i.published_at else i for i in items]
    upsert_items(db, items)
    record_run(db, "VRT", window_days=window, source_status=status, results=len(items), ok=True)
    # SMCI ran cleanly but found nothing; ANET was never collected.
    record_run(db, "SMCI", window_days=30, source_status={"reddit": "ok"}, results=0, ok=True)

    digest = social_digest(db, ["ANET", "SMCI", "VRT"])
    assert "VRT" in digest
    assert "liquid cooling" in digest
    assert "score 1,432" in digest
    assert "coverage gaps: x" in digest  # failed source is a gap, not silence
    assert "SMCI: no community discussion found" in digest
    assert "ANET: not yet collected" in digest


def test_social_digest_empty(db) -> None:
    assert "moi collect social" in social_digest(db, ["VRT"])
    assert "No tickers" in social_digest(db, [])


def test_social_digest_shows_only_the_sources_asked_for(db, monkeypatch) -> None:
    """Job-board pages and sources since dropped are not community discussion, and a
    dropped source is not a coverage gap."""
    from moi.report import digests

    monkeypatch.setattr(digests, "configured_social_sources", lambda: {"hackernews"})
    recent = datetime.now() - timedelta(days=2)
    rows = [
        ("hackernews", "VRT liquid cooling thread on HN"),
        ("reddit", "Vertiv VRT stock discussion on reddit"),
        ("jobs", "Careers at Vertiv VRT"),
    ]
    upsert_items(
        db,
        [
            SocialItem(
                id=f"i{n}",
                ticker="VRT",
                source=source,
                title=title,
                url=None,
                published_at=recent,
                summary=None,
                engagement="{}",
                relevance_score=1.0,
                cluster_title=None,
            )
            for n, (source, title) in enumerate(rows)
        ],
    )
    record_run(
        db,
        "VRT",
        window_days=30,
        results=3,
        ok=True,
        source_status={"hackernews": "ok", "reddit": "error", "jobs": "unreachable"},
    )
    digest = social_digest(db, ["VRT"])
    assert "HN" in digest
    assert "reddit" not in digest and "Careers" not in digest
    assert "coverage gaps" not in digest


def test_a_source_down_for_every_ticker_is_reported(monkeypatch) -> None:
    from moi.ingest import social
    from moi.schedule import health

    sent: list[tuple[dict, int]] = []
    monkeypatch.setattr(
        health,
        "report_many",
        lambda results, group="", threshold=1: sent.append((results, threshold)),
    )
    social.report_source_health(
        [{"hackernews": "ok", "github": "error"}, {"hackernews": "no-results", "github": "error"}]
    )
    ((results, threshold),) = sent
    assert results["social source github"][0] is True
    assert results["social source hackernews"][0] is False
    assert threshold == 2
    social.report_source_health([])
    assert len(sent) == 1  # nothing ran, nothing to judge
