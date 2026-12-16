"""Exercise the actual delivery loop with 1000 synthetic users, no network."""
import argparse
import asyncio
import platform
import sys
import tempfile
from pathlib import Path
from statistics import quantiles
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tests"))
from test_schedule import NOW,MONDAY,publication,sample
from msu_sarov.delivery import Outcome,deliver
from msu_sarov.runtime import Database

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--count",type=int,default=1000)
COUNT = parser.parse_args().count


def peak_rss():
    return next(row.split()[1] for row in Path("/proc/self/status").read_text().splitlines()
                if row.startswith("VmHWM:"))


def prepare(store):
    rows = {day:sample() for day in range(28)}
    store.publish(publication(rows),NOW)
    gid = store.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
    with store.transaction():
        store.db.executemany("INSERT INTO users(uid,gid,notify,touched) VALUES(?,?,1,?)",
                             ((i,gid,int(NOW.timestamp())) for i in range(1,COUNT+1)))
    rows[0][0]["room"] = "202"
    store.publish(publication(rows),NOW)


async def main():
    with tempfile.TemporaryDirectory() as work:
        db = Database()
        await db.open(Path(work)/"dispatch.sqlite")
        await db(prepare)
        started = perf_counter()
        stamp = NOW.timestamp()+31
        sent = set()
        reads = []
        calls = 0
        peak = 0

        async def send(uid,text):
            nonlocal calls,peak
            assert uid not in sent and "101 → 202" in text
            sent.add(uid)
            if len(sent)%250==0:
                print(f"{len(sent)} attempts",flush=True)
            calls += 1
            peak = max(peak,calls)
            await asyncio.sleep(.1)
            calls -= 1
            return Outcome("ok",message_id=uid)

        async def read():
            day = MONDAY.isoformat()
            while True:
                begin = perf_counter()
                await db("view",1,day,day)
                reads.append(1000*(perf_counter()-begin))
                await asyncio.sleep(.1)

        worker = asyncio.create_task(deliver(db,send,lambda:True,lambda:stamp+perf_counter()-started))
        reader = asyncio.create_task(read())
        try:
            async with asyncio.timeout(120):
                while len(sent)<COUNT or await db("scalar","SELECT count(*) FROM outbox WHERE state='sent'")<COUNT:
                    if worker.done():
                        worker.result()
                    await asyncio.sleep(.1)
            elapsed = perf_counter()-started
            print(f"{platform.machine()} {COUNT} jobs in {elapsed:.2f} s, peak {peak} simultaneous sends, "
                  f"{len(reads)} concurrent reads, read p95 {quantiles(reads,n=20)[18]:.3f} ms, "
                  f"max RSS {peak_rss()} KiB (VmHWM)")
        finally:
            reader.cancel()
            worker.cancel()
            await asyncio.gather(reader,worker,return_exceptions=True)
            await db.close()


asyncio.run(main())
