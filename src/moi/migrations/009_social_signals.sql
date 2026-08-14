-- 009: community/social sentiment via the pinned last30days research engine.
--
-- social_signals holds ranked evidence items (Reddit, HN, StockTwits, GitHub, ...)
-- per ticker from the engine's versioned agent-JSON export. social_runs records each
-- per-ticker engine run with its per-source outcome map, so digests can distinguish
-- "no discussion found" from "source failed" — a failed source is a coverage gap,
-- never evidence of silence.

CREATE TABLE IF NOT EXISTS social_signals (
    id              VARCHAR PRIMARY KEY,   -- sha1(ticker|url-or-title)[:16]
    ticker          VARCHAR NOT NULL,
    source          VARCHAR NOT NULL,      -- reddit | hackernews | stocktwits | github | ...
    title           VARCHAR NOT NULL,
    url             VARCHAR,
    published_at    TIMESTAMP,
    summary         VARCHAR,
    engagement      VARCHAR,               -- native counters as JSON text (score, likes, ...)
    relevance_score DOUBLE,                -- engine final score, normalized 0..1
    cluster_title   VARCHAR,               -- headline of the cross-source story cluster, if any
    collected_at    TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS social_runs (
    ticker        VARCHAR NOT NULL,
    run_at        TIMESTAMP NOT NULL,
    window_days   INTEGER,
    source_status VARCHAR,                 -- JSON map: source -> ok|no-results|auth-failed|...
    results       INTEGER NOT NULL,
    ok            BOOLEAN NOT NULL,
    PRIMARY KEY (ticker, run_at)
);
