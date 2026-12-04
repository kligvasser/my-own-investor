-- 012: role of a tradable ETF — 'core' (rotation candidate) | 'cash' (T-bill parking)
-- | 'theme' (cluster proxy held as legacy exposure). NULL for stocks and plain benchmarks.

ALTER TABLE universe ADD COLUMN IF NOT EXISTS etf_role VARCHAR;
