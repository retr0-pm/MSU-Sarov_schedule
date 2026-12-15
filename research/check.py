"""Offline contract experiments. Not application code or a general parser."""
import csv
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).parent
DAY = "2026-12-11"
H = "0" * 64


def load_day(key):
    return json.loads((HERE / "fixtures" / (key + ".json")).read_text())


def trial(days, expected):
    # The experiment only models the rejection boundary of one published segment.
    try:
        batch = list(days())
        if [d["date"] for d in batch] != expected + expected[:1]:
            return False
        return (all(d["published_at"] and d["groups"] and d["slots"] for d in batch)
                and len({(d["course"], d["semester"]["id"], d["published_at"])
                         for d in batch}) == 1 and batch[0] == batch[-1])
    except (TimeoutError, ConnectionError, KeyError, TypeError):
        return False


def seed(db):
    db.executescript((HERE / "schema.sql").read_text())
    db.executescript("""
    BEGIN;
    INSERT INTO courses VALUES(1,1);
    INSERT INTO terms VALUES(1,'2026/2027','Осень','1');
    INSERT INTO cohorts VALUES(1,1,'2026/2027','Г-1','Г','',1,0),(2,1,'2026/2027','Д-1','Д','',1,0);
    INSERT INTO feeds(id,course,year,term,source,scope) VALUES(1,1,'2026/2027',1,'api','');
    INSERT INTO subjects VALUES(1,1,'seminar','a','A',1),(2,1,'seminar','b','B',1),
      (3,1,'regular','language','Язык',1),(4,2,'regular','math','Математика',1);
    INSERT INTO variants VALUES(1,1,'base','A',1),(2,2,'base','B',1),
      (3,3,'team:a','А',1),(4,3,'team:b','Б',1),(5,4,'base','Математика',1);
    """)
    for snap in [1, 2]:
        db.execute("INSERT INTO snapshots VALUES(?,1,?,?,NULL,1)", (snap, snap, str(snap)*64))
        db.execute("INSERT INTO coverage VALUES(?,1,1,'2026/2027',1,?,?)", (snap, DAY, H))
        for v in range(1, 5):
            room = "202" if (v == 1 and snap == 2) else "101"
            db.execute("""INSERT INTO events VALUES(?,?,1,?,?,?,1,540,635,'X','class','',?,
                        'unknown','','',NULL,?,'{}',?)""",
                       (snap, str(v), DAY, min(v, 3), v, room, str(v), H))
    db.executescript("""
    BEGIN;
    INSERT INTO heads VALUES(1,1);
    INSERT INTO users(uid,gid,notify,touched) VALUES(1,1,1,0),(2,1,1,0);
    INSERT INTO variant_rules VALUES(1,4,0),(2,3,0);
    INSERT INTO subject_rules VALUES(1,2),(2,1);
    COMMIT;
    """)


VIEW = """
SELECT e.eid,e.room FROM users u JOIN events e ON u.gid=e.gid
LEFT JOIN subject_rules s ON s.uid=u.uid AND s.subject=e.subject
LEFT JOIN variant_rules v ON v.uid=u.uid AND v.variant=e.variant
WHERE u.uid=? AND e.snap=? AND COALESCE(v.enabled,s.uid IS NULL)=1
ORDER BY e.eid
"""


class Contracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "lab.db"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        seed(self.db)

    def test_two_people(self):
        view = lambda uid, snap: self.db.execute(VIEW, (uid, snap)).fetchall()
        self.assertEqual(view(1, 1), [("1", "101"), ("3", "101")])
        self.assertEqual(view(2, 1), [("2", "101"), ("4", "101")])
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("UPDATE heads SET snap=2 WHERE feed=1 AND snap=1")
        self.db.execute("INSERT INTO changes VALUES(1,1,1,2,'[]',1)")
        for uid in (1, 2):
            if view(uid, 1) != view(uid, 2):
                for _ in range(2):
                    self.db.execute("""INSERT INTO outbox(uid,change_id,rev,due,updated)
                      VALUES(?,1,0,1,1) ON CONFLICT(uid,change_id) DO NOTHING""", (uid,))
        self.db.commit()
        self.assertEqual(self.db.execute("SELECT uid FROM outbox").fetchall(), [(1,)])
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_override_and_delete(self):
        self.db.execute("INSERT INTO variant_rules VALUES(2,1,1)")
        self.assertIn(("1", "101"), self.db.execute(VIEW, (2, 1)).fetchall())
        self.db.execute("DELETE FROM users WHERE uid=2")
        for table in ["variant_rules", "subject_rules", "outbox"]:
            self.assertFalse(self.db.execute(f"SELECT 1 FROM {table} WHERE uid=2").fetchall())

    def test_wrong_group(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE events SET subject=4,variant=5 WHERE gid=1")

    def test_wal_and_rollback(self):
        with closing(sqlite3.connect(self.path)) as reader:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("UPDATE heads SET snap=2")
            self.assertEqual(reader.execute("SELECT snap FROM heads").fetchone(), (1,))
            self.db.rollback()
            self.assertEqual(self.db.execute("SELECT snap FROM heads").fetchone(), (1,))

    def test_restart(self):
        self.db.execute("INSERT INTO changes VALUES(1,1,1,2,'[]',1)")
        self.db.executemany("""INSERT INTO outbox(uid,change_id,rev,due,updated,state,lease_until)
                              VALUES(?,1,0,1,1,?,5)""", [(1,"leased"), (2,"sending")])
        self.db.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""UPDATE outbox SET state=CASE state WHEN 'sending' THEN 'unknown'
              ELSE 'ready' END WHERE state IN ('leased','sending') AND lease_until<6""")
            self.assertEqual(db.execute("SELECT state FROM outbox ORDER BY uid").fetchall(),
                             [("ready",), ("unknown",)])
            db.commit()

    def test_shapes(self):
        a = load_day("2-2026-12-08")["lessons"][0]
        self.assertEqual((a["title"], len(a["subgroups"])), ("",2))
        b = load_day("2-2026-12-14")["lessons"]
        self.assertEqual(len({l["source_id"] for l in b}), 1)
        self.assertEqual({l["group"] for l in b}, set(b[0]["groups"]))
        self.assertEqual(len(load_day("1-2026-12-11")["lessons"]), 2)
        early = load_day("1-2026-12-18")["lessons"][0]
        self.assertEqual((early["slot"]["start"], early["public_details"]),
                         ("15:00:00", "начало в 14:10"))
        self.assertTrue(load_day("1-2026-12-15")["lessons"][0]["is_note"])
        self.assertIsNone(load_day("1-2026-08-31")["semester"])
        self.assertIsNone(load_day("1-2027-02-01")["published_at"])
        self.assertTrue(load_day("1-2026-12-13")["published_at"])

    def test_failures(self):
        a,b = load_day("1-2026-12-11"),load_day("1-2026-12-13")
        dates = [a["date"], b["date"]]
        self.assertTrue(trial(lambda: [a,b,a], dates))
        for batch in ([a,a], [a,b,dict(a, lessons=[])], [a,dict(b,published_at="next"),a],
                      [a,dict(b,published_at=None),a], [a,{},a]):
            self.assertFalse(trial(lambda: batch, dates))
        for failure in (TimeoutError, ConnectionResetError):
            def broken():
                yield a
                raise failure()
            self.assertFalse(trial(broken, dates))

    def test_sample(self):
        with (HERE/"observations.csv").open() as f:
            rows = [r for r in csv.DictReader(f) if len(r["query"]) == 12
                    and "2026-12-07" <= r["query"][2:] <= "2026-12-20" and r["status"]=="200"]
        self.assertEqual((len(rows),sum(int(r["lessons"]) for r in rows),
                          sum(int(r["bytes"]) for r in rows)), (28,372,279197))


if __name__ == "__main__":
    unittest.main()
