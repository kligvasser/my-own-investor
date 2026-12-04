-- Shares actually filled, also for an order that ended part-filled.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS filled_qty DOUBLE;
