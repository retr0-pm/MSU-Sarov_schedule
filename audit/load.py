"""Offline Pi audit. Run unprivileged with TMPDIR on tmpfs, no credentials required."""

import asyncio
import platform
import resource
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter as clock, process_time

from msu_sarov.bot import Screens
from msu_sarov.delivery import deliver, Outcome
from msu_sarov.model import MOSCOW
from msu_sarov.runtime import Database
from msu_sarov.source import collect

NOW = datetime(2026, 12, 14, 8, tzinfo=MOSCOW)
T = int(NOW.timestamp())
DAY = NOW.date().isoformat()


class Fixture:
    def __init__(self, n):
        self.groups = [
            dict(prefix=str(i), name=f"Г-{i}", department="Наука") for i in range(n)
        ]
        self.room = "101"
        self.calls = 0

    def day(self, course, day, deadline):
        self.calls += 1
        slots = [
            dict(number=i + 1, start=f"{9 + i * 2:02}:00", end=f"{10 + i * 2:02}:35")
            for i in range(4)
        ]
        rows = (
            [
                dict(
                    title="Математика",
                    teacher="А",
                    room=self.room if day == DAY and s == slots[0] else "101",
                    slot=s,
                    group=g["prefix"],
                    groups=[g["prefix"]],
                    online=False,
                    public_details="Семинар",
                    subgroups=[],
                    is_note=False,
                )
                for g in self.groups
                for s in slots
            ]
            if day <= "2026-12-23"
            else []
        )
        return dict(
            date=day,
            course=course,
            semester=dict(academic_year="2026/2027", name="Осень", id=1),
            groups=self.groups,
            lessons=rows,
            published_at=NOW.isoformat(),
            slots=slots,
        )


def prepare(store, n, groups):
    source = Fixture(groups)
    store.publish(collect(source, 1, NOW.date())[0][0], NOW)
    with store.transaction():
        store.db.executemany(
            "INSERT INTO users(uid,gid,notify,touched) VALUES(?,?,1,?)",
            ((i + 1, 1 + i % groups, T) for i in range(n)),
        )
    source.room = "202"
    t = clock()
    candidate = collect(source, 1, NOW.date())[0][0]
    parse = clock() - t
    assert source.calls == 58
    t, cpu = clock(), process_time()
    assert store.publish(candidate, NOW)[1] == "promoted"
    pub, cpu = clock() - t, process_time() - cpu
    assert store.scalar("SELECT count(*) FROM outbox") == n
    print(
        "ng",
        n,
        groups,
        "parse/pub/cpu_ms",
        *(round(x * 1000, 2) for x in (parse, pub, cpu)),
        "KiB",
        store.path.stat().st_size // 1024,
        flush=True,
    )


def stats(samples):
    return [
        round(x, 3)
        for x in (median(samples), quantiles(samples, n=20)[18], max(samples))
    ]


async def bench(n, groups):
    with tempfile.TemporaryDirectory() as tmp:
        db = Database()
        await db.open(Path(tmp) / "fake.sqlite")
        await db(prepare, n, groups)
        ui = Screens(db, {}, "Оператор")
        reads, render, edits = [], [], []
        for i in range(60):
            uid = 1 + i % n
            t = clock()
            result = await db("view", uid, DAY, DAY)
            reads.append((clock() - t) * 1000)
            assert len(result[1]) == 4
            t = clock()
            screen = await ui.timetable(uid, "day", (0, 0), NOW.date())
            assert "202" in screen.text.html()
            render.append((clock() - t) * 1000)
            t = clock()
            await db(
                "edit",
                uid,
                screen.expected,
                ("format", None, "compact" if i % 2 else "detailed"),
                i + 1,
                T,
            )
            edits.append((clock() - t) * 1000)
        print("view/day/edit_ms", stats(reads), stats(render), stats(edits), flush=True)
        if groups == 1:
            sent, times, under_load = set(), [], []

            async def fake(uid, body):
                assert await db("delivery_profile", uid)
                assert uid not in sent and "101 → 202" in body
                sent.add(uid)
                times.append(clock())
                await asyncio.sleep(0.1)
                return Outcome("ok", message_id=1)

            t, cpu = clock(), process_time()
            task = asyncio.create_task(
                deliver(db, fake, lambda: True, lambda: T + 31 + clock() - t)
            )
            try:
                async with asyncio.timeout(165):
                    while True:
                        if task.done():
                            task.result()
                        x = clock()
                        screen = await ui.timetable(1, "day", (0, 0), NOW.date())
                        screen.text.html()
                        under_load.append(1000 * (clock() - x))
                        if (
                            len(sent) == n
                            and await db(
                                "scalar",
                                "SELECT count(*) FROM outbox WHERE state='sent'",
                            )
                            == n
                        ):
                            break
                        await asyncio.sleep(max(0, 0.1 - clock() + x))
                print(
                    "fake",
                    len(sent),
                    "wall/cpu",
                    round(clock() - t, 2),
                    round(process_time() - cpu, 2),
                    "day_ms",
                    stats(under_load),
                    "peak/s",
                    max(sum(a <= b < a + 1 for b in times) for a in times),
                    "HWM_KiB",
                    resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    flush=True,
                )
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await db("check", True)
        await db.close()


async def main():
    print(platform.machine(), platform.python_version(), sqlite3.sqlite_version)
    for n in (10, 100, 500, 1000):
        for groups in (10, 1):
            await bench(n, groups)


if __name__ == "__main__":
    asyncio.run(main())
