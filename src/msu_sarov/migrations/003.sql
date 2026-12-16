BEGIN IMMEDIATE;
ALTER TABLE feeds ADD COLUMN pending_basis TEXT;
ALTER TABLE feeds ADD COLUMN document_url TEXT;
-- Previous pending hashes were not bound to complete candidates.
UPDATE feeds SET pending_hash=NULL,pending_since=NULL;
-- Staged API notices were generated under the old normalizer.
UPDATE outbox SET state='obsolete',lease_until=NULL
WHERE state IN ('ready','retry','leased') AND change_id IN (
    SELECT c.id FROM changes c JOIN snapshots s ON s.id=c.after_snap
    JOIN feeds f ON f.id=s.feed WHERE f.source='api' AND s.parser_rev<2
);
PRAGMA user_version=3;
COMMIT;
