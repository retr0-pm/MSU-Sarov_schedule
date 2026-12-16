-- Architectural DDL, SQLite 3.37+ with JSON functions. Run in an empty database.
PRAGMA foreign_keys=ON;
PRAGMA synchronous=FULL;
PRAGMA busy_timeout=5000;
BEGIN IMMEDIATE;
CREATE TABLE courses(
 id INTEGER PRIMARY KEY CHECK(id>0), seen_at INTEGER NOT NULL
) STRICT;
CREATE TABLE terms(
 id INTEGER PRIMARY KEY, year TEXT NOT NULL, name TEXT NOT NULL, external TEXT,
 UNIQUE(year,name), UNIQUE(id,year)
) STRICT;
CREATE TABLE cohorts(
 id INTEGER PRIMARY KEY, course INTEGER NOT NULL REFERENCES courses, year TEXT NOT NULL,
 name TEXT NOT NULL, prefix TEXT NOT NULL, department TEXT NOT NULL, seen_at INTEGER NOT NULL,
 catalog_rev INTEGER NOT NULL DEFAULT 0 CHECK(catalog_rev>=0),
 UNIQUE(course,year,name), UNIQUE(course,year,prefix), UNIQUE(id,course,year)
) STRICT;
CREATE TABLE subjects(
 id INTEGER PRIMARY KEY, gid INTEGER NOT NULL REFERENCES cohorts,
 family TEXT NOT NULL, title_key TEXT NOT NULL, display TEXT NOT NULL, last_seen INTEGER NOT NULL,
 UNIQUE(gid,family,title_key), UNIQUE(id,gid)
) STRICT;
CREATE TABLE aliases(
 gid INTEGER NOT NULL, family TEXT NOT NULL, title_key TEXT NOT NULL, subject INTEGER NOT NULL,
 PRIMARY KEY(gid,family,title_key),
 FOREIGN KEY(subject,gid) REFERENCES subjects(id,gid)
) STRICT;
CREATE TABLE teachers(
 id INTEGER PRIMARY KEY, name_key TEXT NOT NULL UNIQUE, display TEXT NOT NULL
) STRICT;
CREATE TABLE variants(
 id INTEGER PRIMARY KEY, subject INTEGER NOT NULL REFERENCES subjects,
 branch TEXT NOT NULL, label TEXT NOT NULL, last_seen INTEGER NOT NULL,
 UNIQUE(subject,branch), UNIQUE(id,subject)
) STRICT;
CREATE TABLE feeds(
 id INTEGER PRIMARY KEY, course INTEGER NOT NULL REFERENCES courses, year TEXT NOT NULL,
 term INTEGER NOT NULL, source TEXT NOT NULL CHECK(source IN ('api','exam')),
 scope TEXT NOT NULL, checked_at INTEGER, attempted_at INTEGER, status TEXT NOT NULL DEFAULT 'new',
 pending_hash TEXT, pending_since INTEGER,
 UNIQUE(course,term,source,scope), UNIQUE(id,course,year),
 FOREIGN KEY(term,year) REFERENCES terms(id,year)
) STRICT;
CREATE TABLE snapshots(
 id INTEGER PRIMARY KEY AUTOINCREMENT, feed INTEGER NOT NULL REFERENCES feeds,
 verified_at INTEGER NOT NULL, semantic_hash TEXT NOT NULL CHECK(length(semantic_hash)=64),
 marker TEXT, parser_rev INTEGER NOT NULL, UNIQUE(id,feed)
) STRICT;
CREATE INDEX snap_history ON snapshots(feed,verified_at DESC);
CREATE TABLE heads(
 feed INTEGER PRIMARY KEY REFERENCES feeds, snap INTEGER NOT NULL UNIQUE,
 FOREIGN KEY(snap,feed) REFERENCES snapshots(id,feed)
) STRICT;
CREATE TABLE coverage(
 snap INTEGER NOT NULL, feed INTEGER NOT NULL, course INTEGER NOT NULL, year TEXT NOT NULL,
 gid INTEGER NOT NULL, day TEXT NOT NULL CHECK(length(day)=10),
 raw_hash TEXT NOT NULL CHECK(length(raw_hash)=64),
 PRIMARY KEY(snap,gid,day),
 FOREIGN KEY(snap,feed) REFERENCES snapshots(id,feed) ON DELETE CASCADE,
 FOREIGN KEY(feed,course,year) REFERENCES feeds(id,course,year),
 FOREIGN KEY(gid,course,year) REFERENCES cohorts(id,course,year)
) STRICT;
CREATE INDEX covered_days ON coverage(gid,day,snap);
CREATE TABLE events(
 snap INTEGER NOT NULL, eid TEXT NOT NULL, gid INTEGER NOT NULL, day TEXT NOT NULL,
 subject INTEGER NOT NULL, variant INTEGER NOT NULL, slot INTEGER CHECK(slot>0),
 start_min INTEGER CHECK(start_min BETWEEN 0 AND 1439),
 end_min INTEGER CHECK(end_min BETWEEN 1 AND 1440),
 title TEXT NOT NULL, kind TEXT NOT NULL, subgroup TEXT NOT NULL, room TEXT NOT NULL,
 mode TEXT NOT NULL, notes TEXT NOT NULL, teacher_text TEXT NOT NULL,
 external TEXT, locator TEXT NOT NULL, raw_json TEXT NOT NULL CHECK(json_valid(raw_json)),
 fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
 PRIMARY KEY(snap,eid), UNIQUE(snap,gid,locator),
 FOREIGN KEY(snap,gid,day) REFERENCES coverage(snap,gid,day) ON DELETE CASCADE,
 FOREIGN KEY(subject,gid) REFERENCES subjects(id,gid),
 FOREIGN KEY(variant,subject) REFERENCES variants(id,subject),
 CHECK(end_min IS NULL OR (start_min IS NOT NULL AND end_min>start_min))
) STRICT;
CREATE INDEX timetable ON events(gid,snap,day,start_min,eid);
CREATE INDEX by_variant ON events(variant,snap);
CREATE TABLE event_teachers(
 snap INTEGER NOT NULL, eid TEXT NOT NULL, teacher INTEGER NOT NULL REFERENCES teachers,
 online INTEGER CHECK(online IN (0,1)), PRIMARY KEY(snap,eid,teacher),
 FOREIGN KEY(snap,eid) REFERENCES events(snap,eid) ON DELETE CASCADE
) STRICT;
CREATE INDEX teacher_usage ON event_teachers(teacher);
CREATE TABLE users(
 uid INTEGER PRIMARY KEY CHECK(uid>0), gid INTEGER NOT NULL REFERENCES cohorts,
 rev INTEGER NOT NULL DEFAULT 0 CHECK(rev>=0), notify INTEGER NOT NULL DEFAULT 0 CHECK(notify IN (0,1)),
 blocked INTEGER NOT NULL DEFAULT 0 CHECK(blocked IN (0,1)), touched INTEGER NOT NULL,
 CHECK(blocked=0 OR notify=0)
) STRICT;
CREATE INDEX audience ON users(gid,uid) WHERE notify=1 AND blocked=0;
CREATE TABLE subject_rules(
 uid INTEGER NOT NULL REFERENCES users ON DELETE CASCADE, subject INTEGER NOT NULL REFERENCES subjects,
 PRIMARY KEY(uid,subject)
) STRICT;
CREATE TABLE variant_rules(
 uid INTEGER NOT NULL REFERENCES users ON DELETE CASCADE, variant INTEGER NOT NULL REFERENCES variants,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), PRIMARY KEY(uid,variant)
) STRICT;
CREATE TABLE changes(
 id INTEGER PRIMARY KEY, gid INTEGER NOT NULL REFERENCES cohorts, before_snap INTEGER NOT NULL REFERENCES snapshots,
 after_snap INTEGER NOT NULL REFERENCES snapshots, delta TEXT NOT NULL CHECK(json_valid(delta)),
 created INTEGER NOT NULL, UNIQUE(gid,after_snap), CHECK(before_snap<>after_snap)
) STRICT;
CREATE INDEX change_age ON changes(created);
CREATE INDEX old_version ON changes(before_snap);
CREATE TABLE outbox(
 id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
 change_id INTEGER NOT NULL REFERENCES changes ON DELETE RESTRICT, rev INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'ready' CHECK(state IN
 ('ready','leased','sending','retry','sent','unknown','dead','obsolete')),
 due INTEGER NOT NULL, lease_until INTEGER, attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt>=0),
 updated INTEGER NOT NULL, error_code TEXT, message_id INTEGER,
 UNIQUE(uid,change_id)
) STRICT;
CREATE INDEX next_job ON outbox(due,id) WHERE state IN ('ready','retry');
CREATE INDEX lease_expiry ON outbox(state,lease_until);
CREATE INDEX change_jobs ON outbox(change_id);
CREATE INDEX recent_delivery ON outbox(uid,state,updated);
CREATE TABLE service_state(
 key TEXT PRIMARY KEY, value INTEGER NOT NULL
) STRICT;
CREATE TABLE applied(
 update_id INTEGER PRIMARY KEY, expires INTEGER NOT NULL
) STRICT;
CREATE INDEX applied_expiry ON applied(expires);
PRAGMA user_version=1;
COMMIT;
