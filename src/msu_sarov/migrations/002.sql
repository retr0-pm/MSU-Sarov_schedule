BEGIN IMMEDIATE;
ALTER TABLE users ADD COLUMN display_mode TEXT NOT NULL DEFAULT 'compact'
    CHECK(display_mode IN ('compact','detailed'));
PRAGMA user_version=2;
COMMIT;
