-- Only on a verified offline copy of v4. Keep current consents and all edits.
.bail on
PRAGMA foreign_keys=ON;
BEGIN IMMEDIATE;
CREATE TEMP TABLE guard(v INTEGER CHECK(v=4));
INSERT INTO guard SELECT user_version FROM pragma_user_version;
ALTER TABLE users RENAME COLUMN display_mode TO former_mode;
ALTER TABLE users ADD COLUMN display_mode TEXT NOT NULL DEFAULT 'compact'
    CHECK(display_mode IN ('compact','detailed'));
UPDATE users SET display_mode=CASE former_mode WHEN 'table' THEN 'compact' ELSE former_mode END;
ALTER TABLE users DROP COLUMN former_mode;
DROP TABLE sheet_layout;
PRAGMA user_version=3;
COMMIT;
PRAGMA integrity_check;
PRAGMA foreign_key_check;
