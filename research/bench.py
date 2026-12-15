"""Synthetic SQLite microbenchmark. Run from repository root with python3 -B."""
import platform
import resource
import sqlite3
import tempfile
from pathlib import Path
from statistics import median
from time import perf_counter, process_time

from check import seed, VIEW, H

print(platform.machine(), platform.python_version(), sqlite3.sqlite_version)


def size(db):
    return db.execute("SELECT page_count*page_size FROM pragma_page_count,pragma_page_size").fetchone()[0]


def run(n, root):
    db = sqlite3.connect(root / f"{n}.sqlite", isolation_level=None)
    seed(db)
    db.execute("BEGIN")
    db.execute("DELETE FROM users")
    db.execute("DELETE FROM events")
    db.execute("DELETE FROM coverage")
    for snap in (1, 2):
        for day in range(1, 29):
            date = f"2026-12-{day:02d}"
            db.execute("INSERT INTO coverage VALUES(?,1,1,'2026/2027',1,?,?)", (snap,date,H))
            for v in range(1, 5):
                key = f"{day}-{v}"
                db.execute("""INSERT INTO events VALUES(?,?,1,?,?,?,?,540,635,'Предмет','class','',?,
                           'unknown','','',NULL,?,json_object('sample',?),?)""",
                           (snap,key,date,min(v,3),v,v,"202" if snap==2 and day==1 and v==1 else "101",
                            key,"я"*220,H))
    db.execute("INSERT INTO changes VALUES(1,1,1,2,'[]',1)")
    db.commit()
    base = size(db)
    people = range(1, n+1)
    db.execute("BEGIN")
    db.executemany("INSERT INTO users(uid,gid,notify,touched) VALUES(?,1,1,1)", ((u,) for u in people))
    db.executemany("INSERT INTO variant_rules VALUES(?,?,0)", ((u,3+u%2) for u in people))
    db.executemany("INSERT INTO subject_rules VALUES(?,2)", ((u,) for u in people))
    db.commit()
    wall, cpu = [], []
    for _ in range(7):
        db.execute("DELETE FROM outbox")
        start, clock = perf_counter(), process_time()
        db.execute("BEGIN IMMEDIATE")
        for u in people:
            if db.execute(VIEW,(u,1)).fetchall() != db.execute(VIEW,(u,2)).fetchall():
                db.execute("INSERT INTO outbox(uid,change_id,rev,due,updated) VALUES(?,1,0,1,1)", (u,))
        db.commit()
        wall.append(1000*(perf_counter()-start))
        cpu.append(1000*(process_time()-clock))
        assert db.execute("SELECT count(*) FROM outbox").fetchone()[0] == n
    print(n, "base KiB",base//1024,"extra KiB",(size(db)-base)//1024,
          "wall ms",round(median(wall),2),"cpu ms",round(median(cpu),2),
          "maxrss KiB",resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    db.close()


with tempfile.TemporaryDirectory() as temp:
    for count in (10,100,500,1000):
        run(count, Path(temp))
