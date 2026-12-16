"""Offline checks for the findings in the independent review of 96c3107."""

import asyncio
import json
import runpy
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "audit")]
import contracts as c
from msu_sarov import delivery, runtime, source
from msu_sarov.bot import Screens
from msu_sarov.store import Store


class Independent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = c.Case()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.db

    async def db(self, op, *args):
        if isinstance(op, str):
            return getattr(self.store, op)(*args)
        return op(self.store, *args)

    async def check_revoked(self, action, expect_send=False):
        self.f.enqueue()
        entered = []

        class Finish(Exception):
            pass

        async def db(op, *args):
            res = await self.db(op, *args)
            if op == delivery.claim and res:
                # The writer commits a user change before the worker gets its turn.
                self.f.edit(*action)
                entered.append("changed")
            if op == delivery.complete:
                entered.append("completed")
            return res

        async def poll(**kwargs):
            await asyncio.sleep(0.01)
            if "completed" in entered:
                raise Finish
            return []

        async def send(*args, **kwargs):
            entered.append("network")
            return NS(message_id=7)

        transport = NS(
            id=1,
            initialize=AsyncMock(),
            shutdown=AsyncMock(),
            get_updates=poll,
            get_webhook_info=AsyncMock(return_value=NS(url="")),
            send_message=send,
        )
        cfg = NS(
            bot_id=1,
            contact="test",
            telegram_proxy=None,
            allowed_user_ids=None,
            pilot_username=None,
        )

        async def worker(*args):
            await delivery.deliver(*args, now=lambda: c.T + 31)

        with (
            patch("telegram.Bot", return_value=transport),
            patch("telegram.request.HTTPXRequest"),
            patch.object(runtime, "deliver", worker),
        ):
            try:
                await asyncio.wait_for(
                    runtime.telegram_worker(
                        db, NS(status={}), cfg, "unused", lambda: True, {}
                    ),
                    0.4,
                )
            except (Finish, TimeoutError):
                pass
        self.assertIn("changed", entered)
        if expect_send:
            self.assertEqual(entered, ["changed", "network", "completed"])
        else:
            self.assertNotIn("network", entered)

    async def test_control_format_change_preserves_send(self):
        await self.check_revoked(("format", None, "detailed"), expect_send=True)

    async def test_delete_before_network(self):
        await self.check_revoked(("delete", None, None))

    async def test_opt_out_before_network(self):
        await self.check_revoked(("notify", None, False))

    def test_one_of_two_parallel_classes(self):
        def rows(room):
            return {
                0: [c.lesson("Язык", "Альфа", room), c.lesson("Язык", "Бета", "101")]
            }

        self.f.enroll(rows("101"))
        self.store.publish(c.publication(rows("202")), c.NOW)
        job = delivery.claim(self.store, c.T + 31)
        self.assertIn("Альфа", job.text)
        self.assertNotIn("Бета", job.text)

    async def test_empty_api_session_with_fresh_exam(self):
        self.f.enroll()
        self.store.publish(self.f.pdf((16, 18), month=12), c.NOW)
        self.store.state(1, "api", "error", c.T)
        self.store.db.execute(
            "UPDATE feeds SET checked_at=? WHERE source='exam'", (int(time.time()),)
        )
        screen = await Screens(self.db, {}, "test").timetable(
            1, "exams", (0, 0), c.MONDAY
        )
        self.assertIn("🟠", screen.text.html())

    async def test_zero_byte_daily_backup(self):
        self.f.enroll()
        folder = self.store.path.parent / "backups"
        folder.mkdir(mode=0o700)
        today = runtime.datetime.now(runtime.MOSCOW).date().isoformat()
        file = folder / (today + ".sqlite3")
        file.touch(mode=0o600)
        try:
            stamp = await runtime.Refresh(self.db, "").rotate_backup(
                NS(backup_dir=folder)
            )
        except runtime.BackupError:
            return
        self.assertTrue(
            not stamp or file.stat().st_size > 0, "Empty file treated as fresh backup"
        )

    async def test_control_valid_daily_backup(self):
        self.f.enroll()
        folder = self.store.path.parent / "backups"
        stamp = await runtime.Refresh(self.db, "").rotate_backup(NS(backup_dir=folder))
        self.assertTrue(stamp)
        self.assertTrue(next(folder.glob("*.sqlite3")).stat().st_size > 0)

    def test_api_unrelated_group(self):
        self.f.enqueue()
        first = c.sample()
        first[0]["room"] = "202"
        first[-1]["room"] = "999"  # only group D changes again
        self.store.publish(
            c.publication({0: first, 2: c.sample(), 7: c.sample()}), c.NOW
        )
        job = delivery.claim(self.store, c.T + 31)
        self.assertIsNotNone(job, self.store.rows("SELECT state FROM outbox"))

    def test_exact_manual_confirmation_and_verified_head(self):
        self.f.enroll()
        full = c.publication()
        draft = replace(
            full,
            groups=full.groups[:1],
            events=tuple(e for e in full.events if e.prefix == full.groups[0].prefix),
        )
        feed, status = self.store.publish(draft, c.NOW)
        self.assertEqual(status, "quarantine")
        token = self.store.scalar("SELECT pending_hash FROM feeds WHERE id=?", (feed,))
        changed = replace(draft, days={**draft.days, c.DAY: "b" * 64})
        self.assertEqual(
            self.store.publish(changed, c.NOW, (feed, token))[1], "skipped"
        )
        self.assertEqual(self.store.publish(draft, c.NOW, (feed, token))[1], "promoted")
        self.assertEqual(self.store.scalar("SELECT count(*) FROM outbox"), 0)

    def test_confirmation_does_not_depend_on_new_window_edge(self):
        self.f.enroll({2: [c.lesson("Физика", "А", slot=2)]})
        moved = c.publication({2: [c.lesson("Физика", "А", slot=1)]})
        self.assertEqual(self.store.publish(moved, c.NOW)[1], "pending")
        edge = "2027-01-11"
        next_window = replace(
            moved,
            days={day: digest for day, digest in moved.days.items() if day != c.DAY}
            | {edge: "b" * 64},
        )
        self.assertEqual(
            self.store.publish(next_window, c.NOW + timedelta(minutes=11))[1],
            "promoted",
        )
        self.assertEqual(self.store.scalar("SELECT count(*) FROM outbox"), 1)

    def test_v2_backup_can_restore_snapshot_and_pre_migration_preferences(self):
        self.f.enqueue()
        self.f.edit("format", None, "detailed")
        self.store.db.executescript("""
            UPDATE snapshots SET parser_rev=1;
            ALTER TABLE feeds DROP COLUMN pending_basis;
            ALTER TABLE feeds DROP COLUMN document_url;
            PRAGMA user_version=2;
        """)
        baseline = self.store.path.parent / "v2.sqlite3"
        self.store.backup(baseline)
        self.store.close()
        with closing(Store(self.store.path)) as upgraded:
            self.assertEqual(upgraded.scalar("PRAGMA user_version"), 4)
            self.assertEqual(upgraded.scalar("SELECT state FROM outbox"), "obsolete")
            self.assertEqual(upgraded.profile(1)["display_mode"], "detailed")
            upgraded.check(thorough=True)
        recovered = baseline.with_name("recovered.sqlite3")
        with closing(
            sqlite3.connect(baseline.as_uri() + "?mode=ro", uri=True)
        ) as source_db:
            with closing(sqlite3.connect(recovered)) as db:
                source_db.backup(db)
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
                self.assertEqual(
                    db.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(
                    db.execute("SELECT display_mode,notify FROM users").fetchone(),
                    ("detailed", 1),
                )

    def test_parser_rebaseline_preserves_explicit_exclusion_without_notification(self):
        details = {0: [c.lesson("Графы", "А")]}
        self.f.enroll(details)
        self.store.db.execute("UPDATE snapshots SET parser_rev=1")
        old = self.store.view(1, c.DAY, c.DAY)[1][0]
        self.f.edit("branches", [old["variant"]], False)
        corrected = {0: [c.lesson("Графы", "А", details="Спецкурс")]}
        candidate = c.publication(corrected)
        for minutes in (0, 11):
            self.store.publish(candidate, c.NOW + timedelta(minutes=minutes))
        corrected_event = self.store.rows(
            "SELECT * FROM events JOIN heads USING(snap) WHERE day='2026-12-14'"
        )[0]
        self.assertNotEqual(corrected_event["variant"], old["variant"])
        self.assertEqual(self.store.view(1, c.DAY, c.DAY)[1], [])
        self.assertEqual(self.store.scalar("SELECT count(*) FROM outbox"), 0)
        new_teacher = c.publication({0: [c.lesson("Графы", "Б", details="Спецкурс")]})
        self.assertEqual(
            self.store.publish(new_teacher, c.NOW + timedelta(minutes=12))[1],
            "promoted",
        )
        self.assertEqual(self.store.view(1, c.DAY, c.DAY)[1], [])
        self.assertEqual(self.store.scalar("SELECT count(*) FROM outbox"), 0)

    async def test_health_course_missing_on_first_sync(self):
        class Captured(Exception):
            pass

        now = int(time.time())
        payload = {}

        def capture(path, state):
            payload.update(state)
            raise Captured

        def fetch(client, course, monday):
            if course == 2:
                raise source.SourceUnavailable("offline")
            return [c.publication()], {}

        heartbeat = dict(
            started=now - 86400,
            poll_ok=now,
            refresh_loop=now,
            exam_discovery_checked_at=now,
        )
        refresh = runtime.Refresh(self.db, "", heartbeat=heartbeat)
        with (
            patch.object(refresh.client, "get", return_value=b""),
            patch.object(runtime, "discover", return_value=(1, 2)),
            patch.object(runtime, "collect", side_effect=fetch),
        ):
            await refresh.api(runtime.datetime.now(runtime.MOSCOW))
        self.assertEqual(refresh.courses, (1, 2))
        cfg = NS(
            database=self.store.path,
            backup_dir=None,
            refresh_seconds=3600,
            pdf_mode="links",
            health=None,
        )
        with (
            patch.object(runtime, "write_health", side_effect=capture),
            self.assertRaises(Captured),
        ):
            await runtime.health(self.db, cfg, heartbeat, lambda: True)
        with (
            patch.object(Path, "read_text", return_value=json.dumps(payload)),
            self.assertRaises(SystemExit),
        ):
            runpy.run_path(str(ROOT / "deploy/healthcheck.py"))


if __name__ == "__main__":
    unittest.main()
