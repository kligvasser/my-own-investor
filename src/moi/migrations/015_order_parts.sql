-- 015: orders that are one piece of a larger sell, and shares filled before a lapse.
--
-- A risk sell larger than the per-order cap goes out in cap-sized parts, one at a time;
-- a part does not settle its suggestion. `filled_qty` records what an order filled
-- before it lapsed or was cancelled, so those shares are counted as moi's own trade and
-- the rest is sent again instead of being taken for a trade made by hand.

ALTER TABLE orders ADD COLUMN IF NOT EXISTS part BOOLEAN DEFAULT FALSE;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS filled_qty DOUBLE;
