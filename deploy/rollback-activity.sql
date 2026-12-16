-- Run only against an offline copy. Preserve the v5 original, including opt-outs.
.bail on
PRAGMA foreign_keys=ON;
BEGIN IMMEDIATE;
CREATE TEMP TABLE guard(v INTEGER CHECK(v=5));
INSERT INTO guard SELECT user_version FROM pragma_user_version;
DROP TABLE activity_days;
DROP TABLE activity_features;
DROP TABLE activity_choices;
DELETE FROM service_state WHERE key IN ('activity_update','activity_stamp');
PRAGMA user_version=4;
COMMIT;
PRAGMA integrity_check;
PRAGMA foreign_key_check;
