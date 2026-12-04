-- One part of a sell larger than the per-order cap: the suggestion stays open for the
-- rest. (One ALTER per migration: DuckDB refuses to commit two on a table with rows.)
ALTER TABLE orders ADD COLUMN IF NOT EXISTS part BOOLEAN DEFAULT FALSE;
