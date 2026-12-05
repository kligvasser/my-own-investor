-- Where a suggestion came from: 'weekly' (the report's queue) or 'stop' (a stop exit
-- queued under the owner's standing approval, between weekly reports).
ALTER TABLE suggestions ADD COLUMN IF NOT EXISTS origin VARCHAR DEFAULT 'weekly';
