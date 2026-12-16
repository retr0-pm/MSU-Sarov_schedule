from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import contextmanager, closing
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import activity, diff
from .model import MOSCOW, InvalidSource, canonical, digest, key, teachers
from .source import subject


EVENT_COLS = ("snap","eid","gid","day","subject","variant","slot","start_min","end_min","title",
              "kind","subgroup","room","mode","notes","teacher_text","external","locator","raw_json",
              "fingerprint")
EVENT_INSERT = ("INSERT INTO events("+",".join(EVENT_COLS)+") VALUES(" +
                ",".join("?" for _ in EVENT_COLS)+")")
VE = """SELECT e.*, s.family, f.source, f.scope, f.checked_at, f.status
        FROM events e JOIN heads h ON e.snap=h.snap JOIN feeds f ON f.id=h.feed
        JOIN subjects s ON s.id=e.subject"""


class Stale(Exception):
    pass


class BackupError(Exception):
    """The backup target failed while the source database remained readable."""


class Store:
    """One connection. Run all methods on the same executor thread."""
    def __init__(self, path, *, wal=None):
        self.path = Path(path)
        # One serialized connection also covers SQLite builds before WAL-reset fixes.
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self._initialize(wal)
        except BaseException:
            self.db.close()
            raise

    def _initialize(self, wal):
        if wal is None:
            v = sqlite3.sqlite_version_info
            wal = v >= (3,51,3) or (3,50,7) <= v < (3,51,0) or (3,44,6) <= v < (3,45,0)
        self.db.execute("PRAGMA journal_mode=" + ("WAL" if wal else "DELETE"))
        self.db.executescript("PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON; "
                              "PRAGMA busy_timeout=5000; PRAGMA cache_size=-4096;")
        version = self.scalar("PRAGMA user_version")
        migrations = ("001.sql","002.sql","003.sql","004.sql","005.sql")
        if version > len(migrations):
            raise RuntimeError("unsupported schema version")
        directory = Path(__file__).with_name("migrations")
        for filename in migrations[version:]:
            self.db.executescript((directory/filename).read_text(encoding="utf-8"))
        self.check()

    def close(self):
        self.db.close()

    def check(self, thorough=False):
        pragma = "integrity_check" if thorough else "quick_check"
        if self.scalar("PRAGMA "+pragma) != "ok" or self.rows("PRAGMA foreign_key_check"):
            raise sqlite3.DatabaseError("integrity check failed")

    def scalar(self, sql, args=()):
        row = self.db.execute(sql,args).fetchone()
        return row[0] if row is not None else None

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql,args)]

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def state(self, course, source, status, now, except_feeds=()):
        for row in self.rows("SELECT id FROM feeds WHERE course=? AND source=?",(course,source)):
            if row["id"] not in except_feeds:
                self.db.execute("UPDATE feeds SET status=?,attempted_at=? WHERE id=?",
                                (status,now,row["id"]))

    def status(self, feed, value, now, token=None, since=None, basis=None):
        self.db.execute("""UPDATE feeds SET status=?,attempted_at=?,pending_hash=?,pending_since=?,pending_basis=?,
                           checked_at=CASE WHEN ?='ok' THEN ? ELSE checked_at END WHERE id=?""",
                        (value,now,token,since,basis,value,now,feed))

    def group_ids(self, segment, seconds):
        self.db.execute("""INSERT INTO courses VALUES (?,?) ON CONFLICT(id)
                         DO UPDATE SET seen_at=excluded.seen_at""",(segment.course,seconds))
        groups = {}
        for group in segment.groups:
            old = self.rows("""SELECT id,name,prefix FROM cohorts WHERE course=? AND year=?
                             AND (name=? OR prefix=?)""",
                            (segment.course,segment.term.year,group.name,group.prefix))
            if old and (len(old)!=1 or (old[0]["name"],old[0]["prefix"]) != (group.name,group.prefix)):
                raise InvalidSource("cohort_collision")
            if old:
                gid = old[0]["id"]
                if segment.source == "api":
                    self.db.execute("UPDATE cohorts SET department=?,seen_at=? WHERE id=?",
                                    (group.department,seconds,gid))
            elif segment.source != "api":
                raise InvalidSource("unknown_exam_group")
            else:
                gid = self.db.execute("""INSERT INTO cohorts(course,year,name,prefix,department,seen_at)
                    VALUES(?,?,?,?,?,?)""",
                    (segment.course,segment.term.year,group.name,group.prefix,group.department,seconds)).lastrowid
            groups[group.prefix] = gid
        return groups

    def feed_id(self, segment):
        term = segment.term
        self.db.execute("INSERT OR IGNORE INTO terms(year,name,external) VALUES(?,?,?)",
                        (term.year,term.name,term.external))
        tid = self.scalar("SELECT id FROM terms WHERE year=? AND name=?", (term.year,term.name))
        if self.scalar("SELECT external FROM terms WHERE id=?",(tid,)) != term.external:
            raise InvalidSource("term_collision")
        self.db.execute("""INSERT OR IGNORE INTO feeds(course,year,term,source,scope)
                           VALUES(?,?,?,?,?)""",(segment.course,term.year,tid,segment.source,segment.scope))
        return self.scalar("SELECT id FROM feeds WHERE course=? AND term=? AND source=? AND scope=?",
                           (segment.course,tid,segment.source,segment.scope))

    def guard_window(self, course, segments, status, now):
        today = now.astimezone(MOSCOW).date().isoformat()
        known = {(day,s.term.year,s.term.name) for s in segments for day in s.days}
        for row in self.rows("""SELECT DISTINCT c.day,t.year,t.name FROM coverage c
                 JOIN heads h ON c.snap=h.snap JOIN feeds f ON f.id=h.feed JOIN terms t ON t.id=f.term
                 WHERE f.course=? AND f.source='api' AND c.day>=?""",(course,today)):
            if row["day"] in status and (row["day"],row["year"],row["name"]) not in known:
                raise InvalidSource("lost_future_coverage")

    def apply_course(self, course, segments, status, now):
        seconds = int(now.timestamp())
        with self.transaction():
            self.guard_window(course,segments,status,now)
            results = [self._publish(s,now) for s in segments]
            self.state(course,"api","unpublished",seconds,[feed for feed,_ in results])
            return results

    def publish(self, segment, now, accept=None):
        with self.transaction():
            return self._publish(segment,now,accept)

    def _catalog(self, gid, draft, now):
        tail = (gid,draft.family,draft.title_key)
        sid = self.scalar("SELECT subject FROM aliases WHERE gid=? AND family=? AND title_key=?",tail)
        if sid is None:
            sid = self.db.execute("""INSERT INTO subjects(gid,family,title_key,display,last_seen)
                VALUES(?,?,?,?,?) ON CONFLICT(gid,family,title_key) DO UPDATE SET
                display=excluded.display,last_seen=excluded.last_seen RETURNING id""",
                (*tail,draft.title,now)).fetchall()[0][0]
        vid = self.db.execute("""INSERT INTO variants(subject,branch,label,last_seen)
            VALUES(?,?,?,?) ON CONFLICT(subject,branch) DO UPDATE SET label=excluded.label,
            last_seen=excluded.last_seen RETURNING id""",
            (sid,draft.branch,draft.label,now)).fetchall()[0][0]
        row = dict(asdict(draft), gid=gid, subject=sid, variant=vid, eid="")
        row["fingerprint"] = diff.fingerprint(row)
        return row

    def _layout(self, snap, segment):
        if segment.source == "api" and segment.slots:
            layout = canonical({"slots": segment.slots, "order": segment.column_order,
                                "departments": {g.prefix: g.department for g in segment.groups}})
            self.db.execute("""INSERT INTO sheet_layout VALUES(?,?) ON CONFLICT(snap)
                DO UPDATE SET layout=excluded.layout WHERE layout<>excluded.layout""", (snap, layout))

    def _publish(self, segment, now, accept=None):
        seconds = int(now.timestamp())
        self.db.execute("INSERT OR IGNORE INTO courses VALUES(?,?)",(segment.course,seconds))
        feed = self.feed_id(segment)
        head = self.rows("""SELECT s.id,s.parser_rev,s.semantic_hash FROM snapshots s
                           JOIN heads h ON h.snap=s.id WHERE h.feed=?""",(feed,))
        old_id = head[0]["id"] if head else None
        parser_rev = 2 if segment.source == "api" else 1
        parser_changed = bool(head and head[0]["parser_rev"] != parser_rev)
        if accept is not None and accept[0] != feed:
            return feed,"skipped"
        old_coverage = defaultdict(set)
        for row in self.rows("SELECT gid,day FROM coverage WHERE snap=?",(old_id,)):
            old_coverage[row["gid"]].add(row["day"])
        self.db.execute("SAVEPOINT candidate")
        groups = self.group_ids(segment,seconds)
        missing_group = bool(old_coverage.keys()-groups.values())
        new = defaultdict(list)
        calibration = []
        for draft in sorted(segment.events,key=lambda e:(e.prefix,e.day,e.title_key,e.branch,e.locator)):
            row = self._catalog(groups[draft.prefix],draft,seconds)
            new[row["gid"]].append(row)
            if parser_changed:
                calibration.append((draft, row))
        old = defaultdict(list)
        for row in self.rows("SELECT * FROM events WHERE snap=? ORDER BY fingerprint,eid",(old_id,)):
            old[row["gid"]].append(row)
        for entries in new.values():
            entries.sort(key=lambda e:(e["fingerprint"],e["external"] or "",e["locator"]))
        value = digest([sorted(groups.values()),sorted(segment.days),
                        sorted((e["gid"],e["fingerprint"]) for rows in new.values() for e in rows)])
        candidate_hash = digest([feed, old_id, parser_rev, value, segment.marker,
                                 sorted(segment.days.items()), sorted((g.prefix,g.name,g.department) for g in segment.groups),
                                 segment.document_url])
        current = self.rows("SELECT pending_hash,pending_since,pending_basis FROM feeds WHERE id=?",(feed,))[0]
        accepted = accept == (feed,candidate_hash) and current["pending_hash"] == candidate_hash
        if accept is not None and not accepted:
            self.db.execute("ROLLBACK TO candidate")
            self.db.execute("RELEASE candidate")
            return feed,"skipped"
        if head and not parser_changed and value == head[0]["semantic_hash"]:
            self.db.execute("ROLLBACK TO candidate")
            self.db.execute("RELEASE candidate")
            self._layout(old_id, segment)
            if segment.document_url is not None:
                self.db.execute("UPDATE feeds SET document_url=? WHERE id=?",(segment.document_url,feed))
            self.status(feed,"ok",seconds)
            return feed,"unchanged"
        # PDF coverage is inferred from extrema. An omitted future edge is not a cancellation.
        today = now.astimezone(MOSCOW).date().isoformat()
        lost_pdf_day = segment.source == "exam" and any(
            day >= today and day not in segment.days for days in old_coverage.values() for day in days
        )
        quarantine, confirmation = missing_group or lost_pdf_day, False
        plans = {}
        token_data = []
        for gid in groups.values():
            shared = old_coverage[gid] & segment.days.keys()
            outside = [e for e in new[gid] if e["day"] not in shared]
            others = self.rows(VE + " WHERE e.gid=? AND f.id<>?",(gid,feed))
            delta, confirm, large, duplicates = diff.plan(old[gid],new[gid],shared,now,others,outside)
            if delta:
                # Confirmation uses canonical content; provisional rows have no eid yet.
                token_data.append([gid,[[[e["fingerprint"] for e in change[side]]
                                         for side in ("before","after")] for change in delta]])
                plans[gid] = (delta,duplicates)
            confirmation |= confirm
            quarantine |= large
        basis = digest([feed,old_id,sorted(token_data)])
        repeated = current["pending_basis"] == basis and current["pending_since"] is not None
        if not accepted and (quarantine or confirmation and (
                not repeated or seconds-current["pending_since"] < 600)):
            self.db.execute("ROLLBACK TO candidate")
            self.db.execute("RELEASE candidate")
            status = "quarantine" if quarantine else "pending"
            self.status(feed,status,seconds,candidate_hash,
                        current["pending_since"] if repeated and not quarantine else seconds,
                        basis if not quarantine else None)
            return feed,status
        self.db.execute("RELEASE candidate")
        snap = self.db.execute("""INSERT INTO snapshots(feed,verified_at,semantic_hash,marker,parser_rev)
          VALUES(?,?,?,?,?)""",(feed,seconds,value,segment.marker,parser_rev)).lastrowid
        self._layout(snap, segment)
        self.db.executemany("INSERT INTO coverage VALUES(?,?,?,?,?,?,?)",
                            ((snap,feed,segment.course,segment.term.year,gid,day,h)
                             for gid in groups.values() for day,h in segment.days.items()))
        for gid,entries in new.items():
            ranks = Counter()
            for row in entries:
                fingerprint = row["fingerprint"]
                ranks[fingerprint] += 1
                row["snap"] = snap
                if not row["eid"]:
                    row["eid"] = digest([feed,snap,gid,fingerprint,ranks[fingerprint]])
                self.db.execute(EVENT_INSERT,tuple(row[k] for k in EVENT_COLS))
                for teacher in teachers(row["teacher_text"]):
                    tid = self.db.execute("""INSERT INTO teachers(name_key,display) VALUES(?,?)
                      ON CONFLICT(name_key) DO UPDATE SET display=excluded.display RETURNING id""",
                                          (key(teacher),teacher)).fetchall()[0][0]
                    self.db.execute("INSERT OR IGNORE INTO event_teachers VALUES(?,?,?,?)",
                                    (snap,row["eid"],tid,1 if row["mode"]=="online" else None))
        self.db.execute("""INSERT INTO heads VALUES(?,?) ON CONFLICT(feed)
                        DO UPDATE SET snap=excluded.snap""",(feed,snap))
        if segment.document_url is not None:
            self.db.execute("UPDATE feeds SET document_url=? WHERE id=?",(segment.document_url,feed))
        self.status(feed,"ok",seconds)
        self.db.executemany("UPDATE cohorts SET catalog_rev=catalog_rev+1 WHERE id=?",
                            ((gid,) for gid in groups.values()))
        if parser_changed:
            self._carry_reclassified_rules(segment.course, calibration)
            self.db.execute("""UPDATE outbox SET state='obsolete',updated=?
                WHERE state IN ('ready','retry','leased') AND change_id IN (
                    SELECT c.id FROM changes c JOIN snapshots s ON s.id=c.after_snap WHERE s.feed=?
                )""",(seconds,feed))
        if not accepted and not parser_changed:
            for gid,(delta,duplicates) in plans.items():
                identities = {e["locator"]:e["eid"] for e in new[gid]}
                for change in delta:
                    for side in change["after"]:
                        side["eid"] = identities[side["locator"]]
                self._enqueue(gid,old_id,snap,delta,duplicates,seconds)
        return feed,"promoted"

    def _carry_reclassified_rules(self, course, calibration):
        """Carry exact one-to-one keys when an explicit family marker changes identity."""
        old_to_new, new_to_old = defaultdict(set), defaultdict(set)
        variants = defaultdict(set)
        for draft, row in calibration:
            family, title_key, _ = subject(draft.title, course, draft.kind)
            old_id = self.scalar("SELECT id FROM subjects WHERE gid=? AND family=? AND title_key=?",
                                 (row["gid"],family,title_key))
            if old_id is None:
                continue
            old_to_new[old_id].add(row["subject"])
            new_to_old[row["subject"]].add(old_id)
            if old_id != row["subject"] and family == "regular":
                branch = canonical([key(draft.subgroup),sorted(map(key,teachers(draft.teacher_text))) or ["unknown"]])
                old_variant = self.scalar("SELECT id FROM variants WHERE subject=? AND branch=?", (old_id,branch))
                if old_variant is not None:
                    for prior in self.rows(
                            "SELECT id FROM variants WHERE subject=? AND json_extract(branch,'$[0]')=?",
                            (old_id,key(draft.subgroup))):
                        variants[row["variant"]].add(prior["id"])
        for old_id, targets in old_to_new.items():
            if len(targets) != 1:
                continue
            target = next(iter(targets))
            if old_id == target or len(new_to_old[target]) != 1:
                continue
            self.db.execute("""INSERT OR IGNORE INTO subject_rules
                SELECT uid,? FROM subject_rules WHERE subject=?""",(target,old_id))
            for variant in self.rows("SELECT id FROM variants WHERE subject=?",(target,)):
                ids = variants[variant["id"]]
                if len(ids) == 1:
                    self.db.execute("""INSERT OR IGNORE INTO variant_rules
                        SELECT uid,?,enabled FROM variant_rules WHERE variant=?""",
                        (variant["id"],next(iter(ids))))

    def _enqueue(self,gid,old_id,snap,delta,duplicates,now):
        change = self.db.execute("INSERT INTO changes(gid,before_snap,after_snap,delta,created) VALUES(?,?,?,?,?)",
                                 (gid,old_id,snap,json.dumps([delta,sorted(duplicates)],ensure_ascii=False),now)).lastrowid
        audience = self.rows("SELECT uid,rev FROM users WHERE gid=? AND notify=1 AND blocked=0",(gid,))
        excluded, overrides = defaultdict(set),defaultdict(dict)
        for row in self.rows("""SELECT r.* FROM subject_rules r JOIN users u USING(uid)
               JOIN subjects s ON s.id=r.subject WHERE u.gid=? AND u.notify=1 AND s.gid=u.gid""",(gid,)):
            excluded[row["uid"]].add(row["subject"])
        for row in self.rows("""SELECT r.* FROM variant_rules r JOIN users u USING(uid)
               JOIN variants v ON v.id=r.variant JOIN subjects s ON s.id=v.subject
               WHERE u.gid=? AND u.notify=1 AND s.gid=u.gid""",(gid,)):
            overrides[row["uid"]][row["variant"]] = bool(row["enabled"])
        self.db.executemany("INSERT INTO outbox(uid,change_id,rev,due,updated) VALUES(?,?,?,?,?)",
                            ((p["uid"],change,p["rev"],now+30,now) for p in audience if
                             diff.personal(delta,excluded[p["uid"]],overrides[p["uid"]],duplicates)))

    def pilot_uid(self, now=None):
        now = int(time.time()) if now is None else now
        return self.scalar("""SELECT s.value FROM service_state s LEFT JOIN users u ON u.uid=s.value
            WHERE s.key='pilot_uid' AND s.value>0 AND coalesce(u.touched+31536000,
              (SELECT value FROM service_state WHERE key='pilot_enroll_until'),0)>?""", (now,))

    def claim_pilot(self, uid, now=None):
        now = int(time.time()) if now is None else now
        with self.transaction():
            if self.db.execute("INSERT OR IGNORE INTO service_state VALUES('pilot_uid',?)", (uid,)).rowcount:
                self.db.execute("INSERT INTO service_state VALUES('pilot_enroll_until',?)", (now+604800,))
            return self.pilot_uid(now) == uid

    def retire_pilot(self):
        # A retired binding carries no Telegram ID and cannot be reclaimed by username.
        self.db.execute("INSERT OR REPLACE INTO service_state VALUES('pilot_uid',0)")
        self.db.execute("DELETE FROM service_state WHERE key='pilot_enroll_until'")

    def delivery_profile(self, uid):
        """Read the authorization boundary immediately before the Telegram request."""
        profile = self.profile(uid)
        if profile and profile["notify"] and not profile["blocked"] and self.scalar("""
            SELECT 1 FROM outbox o JOIN changes c ON c.id=o.change_id
            WHERE o.uid=? AND o.state='sending' AND o.rev=? AND c.gid=? LIMIT 1
        """, (uid,profile["rev"],profile["gid"])):
            return profile
        return None

    def profile(self,uid):
        rows = self.rows("""SELECT u.*,c.name,c.course,c.catalog_rev,c.year,
            coalesce((SELECT choice FROM activity_choices WHERE uid=u.uid),?) AS activity,
            EXISTS(SELECT 1 FROM outbox o WHERE o.uid=u.uid AND o.state='unknown') as uncertain
            FROM users u JOIN cohorts c ON c.id=u.gid WHERE uid=?""",(activity.DEFAULT_CHOICE,uid))
        return rows[0] if rows else None

    def available(self, today):
        return self.rows("""SELECT DISTINCT c.* FROM cohorts c JOIN coverage d ON d.gid=c.id
         JOIN heads h ON h.snap=d.snap JOIN feeds f ON f.id=h.feed WHERE d.day>=?
         AND f.source='api' AND c.year=(SELECT max(c2.year) FROM cohorts c2
         JOIN coverage d2 ON d2.gid=c2.id JOIN heads h2 ON h2.snap=d2.snap
         WHERE c2.course=c.course AND d2.day>=?) ORDER BY c.course,c.name""",(today,today))

    def rules(self,uid):
        return ({row["subject"] for row in self.rows("SELECT subject FROM subject_rules WHERE uid=?",(uid,))},
                {row["variant"]:bool(row["enabled"]) for row in self.rows(
                 "SELECT variant,enabled FROM variant_rules WHERE uid=?",(uid,))})

    def view(self,uid,lo,hi,exams=False):
        profile = self.profile(uid)
        if profile is None:
            raise Stale()
        return profile, *self._events(profile["gid"], lo, hi, exams, self.rules(uid))

    def _events(self, gid, lo, hi, exams, rules):
        excluded,overrides = rules
        sql = " WHERE e.gid=? AND e.day BETWEEN ? AND ?"
        if exams:
            sql += " AND (f.source='exam' OR e.kind IN ('exam','credit','consultation'))"
        rows = self.rows(VE+sql+" ORDER BY e.day,e.start_min IS NULL,e.start_min,e.eid",
                         (gid,lo,hi))
        visible,counts = [],Counter()
        for row in rows:
            counts[row["day"]] += 1
            if diff.visible(row,excluded,overrides):
                visible.append(row)
        # Deduplicate across sources but retain multiplicity within one source.
        result = []
        seen = defaultdict(set)
        for row in visible:
            sources = seen[row["fingerprint"]]
            if sources and row["source"] not in sources:
                continue
            sources.add(row["source"])
            result.append(row)
        coverage = self.rows("""SELECT c.day,f.source,f.status,f.checked_at FROM coverage c JOIN heads h
            ON h.snap=c.snap JOIN feeds f ON f.id=h.feed WHERE c.gid=? AND c.day BETWEEN ? AND ?""",
                             (gid,lo,hi))
        return result,counts,coverage

    def sheet(self, uid, lo, hi, exams, course):
        """One serialized read. Only use peers from the selected course and academic year."""
        profile = self.profile(uid)
        if not profile or profile["display_mode"] != "table":
            raise Stale()
        groups = self.rows("""SELECT DISTINCT g.id,g.prefix,g.name,g.department FROM cohorts g
            JOIN coverage c ON c.gid=g.id JOIN heads h USING(snap) JOIN feeds f ON f.id=h.feed
            WHERE g.course=? AND g.year=? AND (g.id=? OR (? AND f.source='api'))
            AND (g.id=? OR ? OR c.day BETWEEN ? AND ?) ORDER BY g.id""",
            (profile["course"],profile["year"],profile["gid"],course,profile["gid"],exams,lo,hi))
        if not groups or not any(g["id"] == profile["gid"] for g in groups):
            raise Stale()
        raw = self.scalar("""SELECT layout FROM sheet_layout l JOIN heads h USING(snap)
            JOIN coverage c USING(snap) WHERE c.gid=? ORDER BY c.day=? DESC,c.day DESC LIMIT 1""",
            (profile["gid"],lo))
        layout = json.loads(raw) if raw else {}
        order = layout.get("order", ["ВМ","СКТ","ТФ","ЯФФ","ЛНОФ","ЭЭП"])
        for g in groups:
            g["department"] = layout.get("departments",{}).get(g["prefix"],g["department"])
        groups.sort(key=lambda g: order.index(g["prefix"]) if g["prefix"] in order else len(order))
        columns, coverage, documents = [], [], []
        rules = (set(), {}) if course else self.rules(uid)
        for g in groups:
            events, counts, checks = self._events(g["id"],lo,hi,exams,rules)
            columns.append((g,events,sum(counts.values())))
            coverage.extend(checks)
            if exams:
                documents.extend(self.exam_documents(g["id"],lo,hi))
        return profile,columns,layout.get("slots"),coverage,documents

    def exam_documents(self,gid,lo,hi):
        return self.rows("""SELECT DISTINCT f.scope, coalesce(f.document_url,json_extract(e.raw_json,'$.document')) AS url
            FROM events e JOIN heads h USING(snap) JOIN feeds f ON f.id=h.feed
            WHERE e.gid=? AND f.source='exam' AND e.day BETWEEN ? AND ?
            ORDER BY f.scope,url LIMIT 20""",(gid,lo,hi))

    def catalog(self,uid,today):
        user = self.profile(uid)
        if not user:
            raise Stale()
        rows = self.rows(VE+" WHERE e.gid=? AND e.day>=? ORDER BY e.day,e.eid",(user["gid"],today))
        variants = self.rows("""SELECT v.id,s.id as subject,s.display,s.family,v.label,v.branch
                        FROM subjects s JOIN variants v ON v.subject=s.id WHERE gid=?
                        ORDER BY s.display,v.label,v.id""",(user["gid"],))
        return user,rows,variants,self.rules(uid)

    def _obsolete(self,uid,now):
        self.db.execute("""UPDATE outbox SET state='obsolete',updated=? WHERE uid=?
         AND state IN ('ready','retry','leased')""",(now,uid))

    def edit(self,uid,expected,action,update,now):
        operation,target,value = action
        with self.transaction():
            if self.scalar("SELECT 1 FROM applied WHERE update_id=?",(update,)):
                return False
            user = self.profile(uid)
            actual = None if user is None else (user["gid"],user["rev"],user["catalog_rev"])
            if actual != expected:
                raise Stale()
            self.db.execute("INSERT INTO applied VALUES(?,?)",(update,now+172800))
            if operation == "group":
                today = datetime.fromtimestamp(now,MOSCOW).date().isoformat()
                candidates = {g["id"]:g["catalog_rev"] for g in self.available(today)}
                if target not in candidates or (type(value) is int and value != candidates[target]):
                    raise Stale()
                if user is None:
                    self.db.execute("INSERT INTO users(uid,gid,touched) VALUES(?,?,?)",(uid,target,now))
                    return True
                self.db.execute("UPDATE users SET gid=?,notify=0 WHERE uid=?",(target,uid))
            elif user is None:
                raise Stale()
            elif operation == "activity":
                if value not in ("summary","awards","off") or user["activity"] != target:
                    raise Stale()
                self.db.execute("""INSERT INTO activity_choices VALUES(?,?) ON CONFLICT(uid)
                    DO UPDATE SET choice=excluded.choice""",(uid,value))
                if value == "off":
                    self.db.execute("DELETE FROM activity_days WHERE uid=?",(uid,))
                elif value == "summary":
                    self.db.execute("UPDATE activity_days SET score=0 WHERE uid=?",(uid,))
                return True
            elif operation == "delete":
                self.db.execute("DELETE FROM users WHERE uid=?",(uid,))
                if self.scalar("SELECT value FROM service_state WHERE key='pilot_uid'") == uid:
                    self.retire_pilot()
                return True
            elif operation == "format":
                if value not in ("compact","detailed","table"):
                    raise Stale()
                self.db.execute("UPDATE users SET display_mode=?,touched=? WHERE uid=?",(value,now,uid))
                # Presentation preferences do not invalidate subscription revisions.
                return True
            elif operation == "notify":
                if user["blocked"] and value:
                    raise Stale()
                self.db.execute("UPDATE users SET notify=? WHERE uid=?",(int(bool(value)),uid))
            elif operation == "unblock":
                self.db.execute("UPDATE users SET blocked=0 WHERE uid=?",(uid,))
            elif operation in ("subject","reset"):
                subjects = ("SELECT id FROM subjects WHERE gid=?" if operation=="reset" else
                            "SELECT id FROM subjects WHERE gid=? AND id=?")
                args = (user["gid"],) if operation=="reset" else (user["gid"],target)
                if operation=="subject" and self.scalar(subjects,args) is None:
                    raise Stale()
                self.db.execute("DELETE FROM variant_rules WHERE uid=? AND variant IN "
                                "(SELECT id FROM variants WHERE subject IN ("+subjects+"))",(uid,*args))
                self.db.execute("DELETE FROM subject_rules WHERE uid=? AND subject IN ("+subjects+")",(uid,*args))
                if operation=="subject" and not value:
                    self.db.execute("INSERT INTO subject_rules VALUES(?,?)",(uid,target))
            elif operation == "branches":
                for vid in set(target):
                    sid = self.scalar("""SELECT s.id FROM variants v JOIN subjects s ON s.id=v.subject
                                         WHERE v.id=? AND s.gid=?""",(vid,user["gid"]))
                    if sid is None:
                        raise Stale()
                    inherited = self.scalar("SELECT 1 FROM subject_rules WHERE uid=? AND subject=?",
                                            (uid,sid)) is None
                    if inherited == value:
                        self.db.execute("DELETE FROM variant_rules WHERE uid=? AND variant=?",(uid,vid))
                    else:
                        self.db.execute("""INSERT INTO variant_rules VALUES(?,?,?) ON CONFLICT(uid,variant)
                                        DO UPDATE SET enabled=excluded.enabled""",(uid,vid,int(value)))
            else:
                raise ValueError("invalid action")
            self.db.execute("UPDATE users SET rev=rev+1,touched=? WHERE uid=?",(now,uid))
            self._obsolete(uid,now)
            return True

    def touch(self,uid,now):
        self.db.execute("UPDATE users SET touched=? WHERE uid=? AND touched<?",(now,uid,now-86400))

    def verify_backup(self, path):
        # The backup is a standalone SQLite file written by the backup API.
        if path.stat().st_size == 0:
            raise BackupError("daily backup is empty")
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != self.scalar("PRAGMA user_version"):
                    raise BackupError("daily backup has unexpected schema version")
                db.execute("SELECT rev FROM users LIMIT 0")
                db.execute("SELECT state FROM outbox LIMIT 0")
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise BackupError("daily backup verification failed")
        except sqlite3.Error as error:
            self.check()
            raise BackupError("daily backup cannot be read") from error

    def backup(self,path):
        target = Path(path)
        if target.resolve() == self.path.resolve():
            raise BackupError("backup destination matches the source")
        fd, scratch = tempfile.mkstemp(prefix=".msu-backup-", suffix=".tmp", dir=target.parent)
        os.close(fd)
        scratch = Path(scratch)
        try:
            try:
                with closing(sqlite3.connect(scratch)) as db:
                    self.db.backup(db)
                    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute(
                            "PRAGMA foreign_key_check").fetchone():
                        raise sqlite3.DatabaseError("backup verification failed")
            except sqlite3.Error as error:
                self.check()
                raise BackupError("backup database failed") from error
            with scratch.open("rb") as stream:
                os.fsync(stream.fileno())
            os.replace(scratch,target)
            fd = os.open(target.parent,os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            scratch.unlink(missing_ok=True)

    def cleanup(self,now):
        with self.transaction():
            if self.scalar("SELECT value FROM service_state WHERE key='pilot_uid'") and self.pilot_uid(now) is None:
                self.retire_pilot()
            self._cleanup(now)

    def _cleanup(self, now):
        activity.expire(self,now)
        earliest = self.scalar("""SELECT min(c.after_snap) FROM changes c
            JOIN outbox o ON o.change_id=c.id
            WHERE o.state IN ('ready','retry','leased','sending') AND c.created>=?""", (now-86400,))
        # Delivery may need the other feed as it stood before a queued transition.
        retain_context = ""
        context_args = ()
        if earliest is not None:
            retain_context = """ AND id<? AND id NOT IN
                    (SELECT max(id) FROM snapshots WHERE id<? GROUP BY feed)"""
            context_args = (earliest, earliest)
        conditions = [
            ("applied","update_id","expires<?",(now,)),
            ("users","uid","touched<?",(now-365*86400,)),
            ("outbox","id","(state IN ('sent','obsolete') AND updated<?) OR "
                          "(state IN ('dead','unknown') AND updated<?)",(now-172800,now-604800)),
            ("changes","id","created<? AND id NOT IN (SELECT change_id FROM outbox)",(now-604800,)),
            ("snapshots","id","verified_at<? AND id NOT IN (SELECT snap FROM heads) "
             "AND id NOT IN (SELECT before_snap FROM changes UNION SELECT after_snap FROM changes) "
             "AND id NOT IN (SELECT max(s.id) FROM snapshots s JOIN heads h ON s.feed=h.feed "
             "WHERE s.id<h.snap GROUP BY s.feed)" + retain_context,(now-172800,*context_args)),
            ("teachers","id","id NOT IN (SELECT teacher FROM event_teachers)",()),
        ]
        for table,column,where,args in conditions:
            limit = 1 if table=="snapshots" else 100
            self.db.execute(f"DELETE FROM {table} WHERE {column} IN "
                            f"(SELECT {column} FROM {table} WHERE {where} LIMIT {limit})",args)
