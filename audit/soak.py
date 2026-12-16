"""Five minutes of 10 offered reads/s, including simulated refreshes and rate limiting."""

import asyncio
import resource
import tempfile
from pathlib import Path
from time import perf_counter as clock, process_time

from load import Fixture, prepare, NOW, T, stats
from msu_sarov.bot import Screens
from msu_sarov.delivery import deliver, Outcome
from msu_sarov.runtime import Database
from msu_sarov.source import collect


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        db = Database()
        await db.open(Path(tmp) / "synthetic.sqlite")
        await db(prepare, 1000, 10)
        ui = Screens(db, {}, "Оператор")
        t, cpu = clock(), process_time()
        samples, attempts, accepted = [], [], set()

        async def send(uid, body):
            assert await db("delivery_profile", uid)
            attempts.append(clock())
            if len(attempts) == 1:
                return Outcome("rate_limited", 3)
            assert uid not in accepted
            await asyncio.sleep(0.1)
            accepted.add(uid)
            return Outcome("ok", message_id=1)

        async def read(i):
            due = t + i / 10
            await asyncio.sleep(max(0, due - clock()))
            screen = await ui.timetable(1 + i % 1000, "day", (0, 0), NOW.date())
            assert "202" in screen.text.html()
            samples.append(1000 * (clock() - due))

        async def update():
            fixture = Fixture(10)
            fixture.room = "202"
            for offset in (30, 150, 270):
                await asyncio.sleep(max(0, t + offset - clock()))
                start = clock()
                segments, status = await asyncio.to_thread(
                    collect, fixture, 1, NOW.date()
                )
                result = await db("apply_course", 1, segments, status, NOW)
                print("replay", result, round(clock() - start, 3), flush=True)

        worker = asyncio.create_task(
            deliver(db, send, lambda: True, lambda: T + 31 + clock() - t)
        )
        refresh = asyncio.create_task(update())
        try:
            for batch in range(30):
                await asyncio.gather(
                    *(read(i) for i in range(batch * 100, batch * 100 + 100))
                )
                if worker.done():
                    worker.result()
            await refresh
            print(
                "reads",
                len(samples),
                stats(samples),
                "over300ms",
                sum(x >= 300 for x in samples),
                "attempts/unique",
                len(attempts),
                len(accepted),
                "first gap",
                round(attempts[1] - attempts[0], 2),
                "wall/cpu",
                round(clock() - t, 2),
                round(process_time() - cpu, 2),
                "HWM_KiB",
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "sent",
                await db("scalar", "SELECT count(*) FROM outbox WHERE state='sent'"),
            )
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await db.close()


if __name__ == "__main__":
    asyncio.run(main())
