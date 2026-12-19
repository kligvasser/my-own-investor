-- Lessons: what went wrong, what it cost, what was changed because of it, and which
-- automatic check would catch it again (learn/mistakes.py). Kept by the weekly desk.
CREATE TABLE IF NOT EXISTS lessons (
    id          VARCHAR   NOT NULL PRIMARY KEY,  -- a short slug, stable across weeks
    opened_on   DATE      NOT NULL,
    kind        VARCHAR   NOT NULL,   -- decision | execution | operations | process
    title       VARCHAR   NOT NULL,
    what        VARCHAR   NOT NULL,   -- what happened, with the numbers
    cost_usd    DOUBLE,               -- measured cost in dollars; NULL when it cannot be measured
    cause       VARCHAR   NOT NULL,
    change      VARCHAR   NOT NULL,   -- what was changed because of it
    watch       VARCHAR,              -- shortfall | lapsed | outage: the check that sees it again
    status      VARCHAR   NOT NULL,   -- open | fixed
    fixed_on    DATE,
    updated_at  TIMESTAMP NOT NULL
);
