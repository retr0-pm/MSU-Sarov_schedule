BEGIN IMMEDIATE;
ALTER TABLE users RENAME COLUMN display_mode TO former_mode;
ALTER TABLE users ADD COLUMN display_mode TEXT NOT NULL DEFAULT 'compact'
    CHECK(display_mode IN ('compact','detailed','table'));
UPDATE users SET display_mode=former_mode;
ALTER TABLE users DROP COLUMN former_mode;
CREATE TABLE IF NOT EXISTS sheet_layout(
    snap INTEGER PRIMARY KEY REFERENCES snapshots(id) ON DELETE CASCADE,
    layout TEXT NOT NULL CHECK(json_valid(layout))
) STRICT;
PRAGMA user_version=4;
COMMIT;
