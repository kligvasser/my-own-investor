-- 014: the learning loop — a ledger of checkable predictions and the weekly target book.
--
-- Every action the system proposes is restated as a claim that can be proved wrong:
-- "X beats Y over N days". The claim is frozen when made (prices included) and scored
-- when due, so a rule or a confidence grade earns a track record instead of a story.

CREATE TABLE IF NOT EXISTS predictions (
    id             VARCHAR PRIMARY KEY,   -- sha1(source|subject|period): one per period
    made_at        TIMESTAMP NOT NULL,
    made_on        DATE NOT NULL,
    source         VARCHAR NOT NULL,      -- which rule or signal made the claim
    subject        VARCHAR NOT NULL,      -- ticker the claim is about
    benchmark      VARCHAR NOT NULL,      -- ticker it is compared with
    direction      SMALLINT NOT NULL,     -- +1 = subject beats benchmark, -1 = lags it
    horizon_days   INTEGER NOT NULL,
    due_on         DATE NOT NULL,
    confidence     VARCHAR,
    claim          VARCHAR NOT NULL,
    base_date      DATE,
    base_subject   DOUBLE,
    base_benchmark DOUBLE,
    resolved_at    TIMESTAMP,
    realized       DOUBLE,                -- subject return minus benchmark return
    outcome        VARCHAR                -- right | wrong | wash
);

-- The full book the rules asked for each week (stocks, ETFs; the rest is cash). The
-- shadow portfolio replays it, so "what if every suggestion had been followed" is a
-- number, and the gap to the real account is the cost or benefit of overriding.
CREATE TABLE IF NOT EXISTS target_books (
    week_end DATE NOT NULL,
    ticker   VARCHAR NOT NULL,
    weight   DOUBLE NOT NULL,
    PRIMARY KEY (week_end, ticker)
);
