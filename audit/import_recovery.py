"""Recover from a simulated offline start using the official API and a private test database."""

import asyncio
import platform
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from msu_sarov.model import MOSCOW
from msu_sarov.runtime import Database, Refresh
from msu_sarov.source import SourceUnavailable


async def run():
    with tempfile.TemporaryDirectory(prefix="msu-import-check-") as directory:
        path = Path(directory) / "schedule.sqlite3"
        db = Database()
        await db.open(path)
        refresh = Refresh(db, "", "links")
        now = datetime.now(MOSCOW)
        try:
            with patch.object(
                refresh.client, "get", side_effect=SourceUnavailable("offline")
            ):
                assert not await refresh.api(now)
            assert all(
                states == ["error"]
                for states, _ in refresh.heartbeat["api_courses"].values()
            )
            assert await db("scalar", "SELECT count(*) FROM heads") == 0
            refresh.discovery_at = 0
            started = time.monotonic()
            await refresh.api(datetime.now(MOSCOW))
            await refresh.session(datetime.now(MOSCOW))
            elapsed = time.monotonic() - started
            courses = refresh.heartbeat["api_courses"]
            print("platform", platform.machine(), platform.python_version())
            print(
                "courses", {course: states for course, (states, _) in courses.items()}
            )
            print(
                "groups",
                await db(
                    "rows",
                    "SELECT course,count(*) AS groups FROM cohorts GROUP BY course",
                ),
            )
            print(
                "PDF links",
                {course: len(links) for course, links in refresh.pdf_links.items()},
            )
            print("refresh_seconds", round(elapsed, 2))
            assert set(courses) == set(refresh.courses) and courses
            assert all(states == ["promoted"] for states, _ in courses.values())
            assert sum(map(len, refresh.pdf_links.values())) > 0
            assert not await db("scalar", "SELECT count(*) FROM outbox")
            # Verify incomplete responses cannot replace a known head.
            heads = await db("rows", "SELECT * FROM heads ORDER BY feed")
            with patch.object(
                refresh.client, "get", side_effect=SourceUnavailable("offline")
            ):
                assert not await refresh.api(now)
            assert await db("rows", "SELECT * FROM heads ORDER BY feed") == heads
        finally:
            await db.close()

        reopened = Database()
        await reopened.open(path)
        try:
            await reopened("check", True)
            assert await reopened("rows", "SELECT * FROM heads ORDER BY feed") == heads
        finally:
            await reopened.close()
        print("reopen_and_integrity ok")


if __name__ == "__main__":
    if sys.argv[1:] != ["--live"]:
        sys.exit("Use --live to allow rate-limited reads from the university API.")
    asyncio.run(run())
