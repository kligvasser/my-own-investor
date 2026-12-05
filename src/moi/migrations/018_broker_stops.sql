-- Backstop stop orders resting at the broker (execute/backstop.py): one row per order.
-- status: working | filled | cancelled | rejected | error | unknown
CREATE TABLE IF NOT EXISTS broker_stops (
    stop_id      VARCHAR NOT NULL PRIMARY KEY,
    created_at   TIMESTAMP NOT NULL,
    updated_at   TIMESTAMP NOT NULL,
    account      VARCHAR,
    ticker       VARCHAR NOT NULL,
    quantity     DOUBLE  NOT NULL,
    stop_price   DOUBLE  NOT NULL,   -- where the stop stood when it was placed
    trailing_pct DOUBLE  NOT NULL,   -- how far below the high the broker trails it
    status       VARCHAR NOT NULL,
    ib_order_id  INTEGER,
    perm_id      BIGINT,
    filled_at    TIMESTAMP,
    fill_price   DOUBLE,
    detail       VARCHAR
);
