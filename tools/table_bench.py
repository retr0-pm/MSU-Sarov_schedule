"""On-device cold render and cache benchmark. No live DB or Telegram network calls."""
import asyncio
import resource
import statistics
import sys
import time
from pathlib import Path

from table_samples import sample
from msu_sarov.table_cache import TableCache


async def bench(folder):
    files = [folder / f"2-2026-12-{n:02}.json" for n in range(7,14)]
    lag = []
    async def pulse():
        while True:
            start = time.perf_counter()
            await asyncio.sleep(.02)
            lag.append((time.perf_counter()-start)*1000-20)
    task = asyncio.create_task(pulse())
    for prefix in ("СКТ", None):
        cache = TableCache()
        sheets = [sample(path,prefix) for path in files]
        cold, hits, sizes = [], [], []
        for sheet in sheets:
            start = time.perf_counter()
            key,png,total = await cache.get(prefix,sheet,0)
            assert total == 1
            cold.append(round(1000*(time.perf_counter()-start),2))
            sizes.append(len(png))
            for _ in range(10):
                start = time.perf_counter()
                same = await cache.get(prefix,sheet,0)
                hits.append(1000*(time.perf_counter()-start))
                assert same == (key,png,total)
        print(prefix or "course","cold ms",cold,"median",statistics.median(cold),"week ms",round(sum(cold),2),
              "bytes",sizes,"cache ms",round(statistics.median(hits),3),flush=True)
    task.cancel()
    await asyncio.gather(task,return_exceptions=True)
    print("loop lag ms p95/max",round(sorted(lag)[int(len(lag)*.95)],2),round(max(lag),2))
    print("max RSS KiB parent/worker",resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
          resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)


if __name__ == "__main__":
    asyncio.run(bench(Path(sys.argv[1])))
