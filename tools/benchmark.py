"""Measure publication, views and fake dispatch with the production store."""
import json
import platform
import resource
import sqlite3
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from statistics import median,quantiles
from time import perf_counter,process_time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tests"))
from test_schedule import NOW,MONDAY,publication,sample
from msu_sarov.delivery import Outcome,claim,complete
from msu_sarov.store import Store

print(platform.machine(),platform.python_version(),sqlite3.sqlite_version)
for population in (10,100,500,1000):
    metrics = []
    with tempfile.TemporaryDirectory() as directory:
        for iteration in range(5):
            path = Path(directory)/f"bench-{iteration}.sqlite"
            store = Store(path)
            when = int(NOW.timestamp())
            days = range(28)
            rows = {day:sample() for day in days}
            store.publish(publication(rows),NOW)
            group = store.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
            with store.transaction():
                store.db.executemany("INSERT INTO users(uid,gid,notify,touched) VALUES(?,?,1,?)",
                                     ((uid,group,when) for uid in range(1,population+1)))
            weekly = ((MONDAY+timedelta(days=n)).isoformat() for n in (0,6))
            start,end = weekly
            views = []
            for index in range(200):
                t = perf_counter()
                store.view(1+index%population,start,end)
                views.append(1000*(perf_counter()-t))
            rows[0][0]["room"] = "202"
            candidate = publication(rows)
            t,cpu = perf_counter(),process_time()
            assert store.publish(candidate,NOW)[1] == "promoted"
            publish_ms = 1000*(perf_counter()-t)
            cpu_ms = 1000*(process_time()-cpu)
            assert store.scalar("SELECT count(*) FROM outbox")==population
            t = perf_counter()
            for _ in range(population):
                job = claim(store,when+31)
                complete(store,job,Outcome("ok",message_id=1),when+31)
            dispatch = perf_counter()-t
            store.check()
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            metrics.append((publish_ms,cpu_ms,quantiles(views,n=20)[18],1000*dispatch/population,path.stat().st_size/1024))
            store.close()
        values = [round(median(series),3) for series in zip(*metrics)]
        print(json.dumps(dict(users=population,publish_ms=values[0],cpu_ms=values[1],
                              week_read_p95_ms=values[2],fake_dispatch_ms_per_job=values[3],
                              db_KiB=values[4],maxrss_KiB=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)))
