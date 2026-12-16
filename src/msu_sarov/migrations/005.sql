BEGIN IMMEDIATE;
-- Per-profile frequency, without a log of commands, destinations or exact times.
CREATE TABLE IF NOT EXISTS activity_days(
    uid INTEGER NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    day TEXT NOT NULL CHECK(length(day)=10),
    requests INTEGER NOT NULL CHECK(requests>0),
    schedule INTEGER NOT NULL CHECK(schedule BETWEEN 0 AND requests),
    score INTEGER NOT NULL CHECK(score IN (0,1) AND score<=schedule),
    PRIMARY KEY(day,uid)
) STRICT;
CREATE INDEX IF NOT EXISTS activity_owner ON activity_days(uid,day);
-- No uid, chat data or selected group in feature totals.
CREATE TABLE IF NOT EXISTS activity_features(
    day TEXT NOT NULL CHECK(length(day)=10),
    feature TEXT NOT NULL,
    requests INTEGER NOT NULL CHECK(requests>0),
    PRIMARY KEY(day,feature)
) STRICT;
CREATE TABLE IF NOT EXISTS activity_choices(
    uid INTEGER PRIMARY KEY REFERENCES users(uid) ON DELETE CASCADE,
    choice TEXT NOT NULL CHECK(choice IN ('off','summary','awards'))
) STRICT;
PRAGMA user_version=5;
COMMIT;
