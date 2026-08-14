-- 010: silent tracking of trades made outside moi (IB portal / TWS by hand).
--
-- Consecutive account snapshots are diffed nightly; any position change that moi's
-- own order journal does not explain becomes an external_moves row. Matched against
-- a recent APPROVED suggestion it upgrades that suggestion to EXECUTED (the decision
-- scorecard then judges it); unmatched it is tracked as an UNADVISED move and marked
-- to market the same way. Deterministic ids make re-detection idempotent.

CREATE TABLE IF NOT EXISTS external_moves (
    id            VARCHAR PRIMARY KEY,      -- sha1(account|ticker|prev_taken|new_taken)
    detected_at   TIMESTAMP NOT NULL,       -- taken_at of the later snapshot
    account       VARCHAR,
    ticker        VARCHAR NOT NULL,
    prev_qty      DOUBLE NOT NULL,
    new_qty       DOUBLE NOT NULL,
    delta_qty     DOUBLE NOT NULL,
    est_price     DOUBLE,                   -- avg-cost math for buys, else latest close
    est_value     DOUBLE,
    prev_taken_at TIMESTAMP NOT NULL,
    suggestion_id VARCHAR                   -- matched APPROVED suggestion, if any
);
