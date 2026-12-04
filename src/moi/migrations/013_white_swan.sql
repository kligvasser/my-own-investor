-- 013: White Swan — news stories, the driver signals extracted from them, and the
-- weekly log of driver / category states.
--
-- A story is one piece of news counted once, however many tickers or feeds carried it.
-- Signals are extracted facts ("this story reports AI spending plans going down"), never
-- price forecasts. `extracted_at` is the forward-logging timestamp: a signal extracted
-- after the fact (a backfill) can be told apart from one logged as the news arrived.

CREATE TABLE IF NOT EXISTS news_stories (
    story_id       VARCHAR PRIMARY KEY,   -- id of the first news item carrying the story
    title          VARCHAR NOT NULL,
    summary        VARCHAR,
    published_at   TIMESTAMP,
    norm_key       VARCHAR NOT NULL,      -- normalized title, for exact-duplicate lookup
    kind           VARCHAR,               -- event | data | guidance | policy | deal | flow
                                          -- | opinion | price_move | promo | other
    lasting        BOOLEAN,               -- effect plausibly lasts months, not days
    extracted_at   TIMESTAMP,
    model          VARCHAR,
    prompt_version INTEGER
);

CREATE TABLE IF NOT EXISTS news_story_items (
    news_id  VARCHAR PRIMARY KEY,
    story_id VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS news_signals (
    story_id  VARCHAR NOT NULL,
    driver    VARCHAR NOT NULL,
    direction SMALLINT NOT NULL,          -- +1 = the driver goes up, -1 = down
    PRIMARY KEY (story_id, driver)
);

-- One row per (run date, driver or category): the state the system held that day.
CREATE TABLE IF NOT EXISTS swan_states (
    as_of       DATE NOT NULL,
    scope       VARCHAR NOT NULL,         -- 'driver' | 'category'
    key         VARCHAR NOT NULL,
    state       SMALLINT NOT NULL,        -- -1 | 0 | +1
    score       DOUBLE,
    detail      VARCHAR,
    computed_at TIMESTAMP NOT NULL,
    backfilled  BOOLEAN NOT NULL DEFAULT FALSE,  -- computed after the fact, not on the day
    PRIMARY KEY (as_of, scope, key)
);
