-- How long an order lives at the broker (DAY, GTC). A one-day order from a session that
-- has ended cannot still be live, so one the broker no longer lists can be closed.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS tif VARCHAR;
