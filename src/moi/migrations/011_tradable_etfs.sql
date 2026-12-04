-- 011: ETFs the system may trade (the diversified core + cluster proxies).
--
-- They stay `is_benchmark = TRUE` so every stock-only query (ranking, insider digests,
-- stock stops) keeps excluding them; `tradable_etf` is what admits them to the
-- executor whitelist and the core rotation.
--
-- One ALTER per migration: DuckDB refuses to commit two ALTERs of the same populated
-- table in a single transaction ("another transaction has altered this table").

ALTER TABLE universe ADD COLUMN IF NOT EXISTS tradable_etf BOOLEAN DEFAULT FALSE;
