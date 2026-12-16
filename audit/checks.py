"""Offline regression and recovery controls, all data synthetic."""

import asyncio
import html
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_schedule import NOW, MONDAY, publication, sample, lesson
from test_telegram import FakeRequest
from msu_sarov import delivery, source
from msu_sarov.bot import Controller, Screens, revision, CATEGORIES
from msu_sarov.catalog import choices
from msu_sarov.model import InvalidSource
from msu_sarov.store import Store, Stale
from telegram import Bot, Update

T = int(NOW.timestamp())
DAY = MONDAY.isoformat()


class Controls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite"
        self.db = Store(self.path)
        self.addCleanup(self.db.close)
        self.seq = 0

    def edit(self, uid, *action):
        self.seq += 1
        self.db.edit(uid, revision(self.db.profile(uid)), action, self.seq, T)

    def enroll(self, n=1):
        self.db.publish(publication(), NOW)
        gid = self.db.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
        for uid in range(1, n + 1):
            self.edit(uid, "group", gid, None)
            self.assertFalse(self.db.profile(uid)["notify"])
            self.assertEqual(len(self.visible(uid)), 4)
        self.assertEqual(self.db.scalar("SELECT count(*) FROM outbox"), 0)

    def visible(self, uid):
        return {r["teacher_text"]: r for r in self.db.view(uid, DAY, DAY)[1]}

    def change(self):
        s = sample()
        s[0]["room"] = "202"
        self.db.publish(publication({0: s, 2: sample(), 7: sample()}), NOW)

    def test_population(self):
        self.enroll(30)
        for i in range(1, 31):
            hide = ["А", "X"] if i % 2 else ["Б", "Y"]
            self.edit(
                i, "branches", [self.visible(i)[x]["variant"] for x in hide], False
            )
            self.edit(i, "notify", None, True)
        self.change()
        self.db.close()
        self.db = Store(self.path)
        self.addCleanup(self.db.close)
        sent = set()
        for i in range(1, 31):
            self.assertEqual(set(self.visible(i)), {"Б", "Y"} if i % 2 else {"А", "X"})
        while job := delivery.claim(self.db, T + 31):
            self.assertNotIn(job.uid, sent)
            self.assertNotIn("Численные", job.text)
            self.assertIn("101 → 202", job.text)
            sent.add(job.uid)
            delivery.complete(
                self.db, job, delivery.Outcome("ok", message_id=1), T + 32
            )
        self.assertEqual(sent, set(range(2, 31, 2)))
        self.change()
        self.assertIsNone(delivery.claim(self.db, T + 90))

    def test_random_permutations(self):
        rnd = random.Random(4316405)
        rows = {0: sample() + [lesson("Повтор", "П")] * 3, 1: sample()}
        self.db.publish(publication(rows), NOW)
        before = self.db.rows("SELECT eid FROM events ORDER BY eid")
        for _ in range(100):
            for day in rows.values():
                rnd.shuffle(day)
                for r in day:
                    r["source_id"] = rnd.randint(1, 100000)
            self.assertEqual(self.db.publish(publication(rows), NOW)[1], "unchanged")
            self.assertEqual(
                before, self.db.rows("SELECT eid FROM events ORDER BY eid")
            )
        self.assertEqual(self.db.scalar("SELECT count(*) FROM changes"), 0)

    def test_alternatives_and_teams(self):
        a, b, joint = (lesson("Физика", x) for x in ("А", "Б", "А, Б"))
        b["slot"] = sample()[2]["slot"]
        a["slot"] = sample()[0]["slot"]
        rows = {0: [a, b], 1: [joint]}
        self.db.publish(publication(rows), NOW)
        self.edit(1, "group", self.db.scalar("SELECT gid FROM events LIMIT 1"), None)
        self.assertEqual(choices(self.db.catalog(1, DAY)[1]), {})
        self.edit(1, "branches", [self.visible(1)["А"]["variant"]], False)
        self.assertEqual(
            {e["teacher_text"] for e in self.db.view(1, DAY, "2026-12-15")[1]},
            {"Б", "А, Б"},
        )

    def test_dormant_filter_and_new_branch(self):
        self.enroll()
        x = self.visible(1)["X"]
        self.edit(1, "branches", [x["variant"]], False)
        for offset in (35, 70):
            day = MONDAY + timedelta(days=offset)
            rows = (
                {0: [lesson("Алгебра")]}
                if offset == 35
                else {0: sample() + [lesson("Иностранный язык", "Z")]}
            )
            self.db.publish(publication(rows, start=day), NOW + timedelta(days=offset))
        view = self.db.view(1, day.isoformat(), day.isoformat())[1]
        self.assertEqual({e["teacher_text"] for e in view}, {"А", "Б", "Y", "Z"})

    def test_changed_revision_and_delete(self):
        self.enroll(2)
        for i in (1, 2):
            self.edit(i, "notify", None, True)
        rev = revision(self.db.profile(1))
        self.change()
        with self.assertRaises(Stale):
            self.db.edit(1, rev, ("reset", None, True), 301, T)
        self.edit(1, "notify", None, False)
        job = delivery.claim(self.db, T + 31)
        self.assertEqual(job.uid, 2)
        self.edit(2, "delete", None, None)
        delivery.complete(self.db, job, delivery.Outcome("forbidden"), T + 32)
        self.assertIsNone(self.db.profile(2))
        self.assertIsNone(delivery.claim(self.db, T + 999))

    def test_transport(self):
        self.enroll(3)
        for uid in (1, 2, 3):
            self.edit(uid, "notify", None, True)
        self.change()
        job = delivery.claim(self.db, T + 31)
        delivery.complete(self.db, job, delivery.Outcome("rate_limited", 30), T + 32)
        self.assertIsNone(delivery.claim(self.db, T + 61))
        for now, outcome in enumerate(
            ("unknown", "forbidden", "connect"), start=T + 70
        ):
            job = delivery.claim(self.db, now)
            delivery.complete(self.db, job, delivery.Outcome(outcome), now)
            if outcome == "unknown":
                self.assertTrue(self.db.profile(job.uid)["uncertain"])
            if outcome == "forbidden":
                self.assertFalse(self.db.profile(job.uid)["notify"])
        retry = delivery.claim(self.db, T + 200)
        self.assertEqual(retry.uid, job.uid)
        delivery.complete(self.db, retry, delivery.Outcome("bad_request"), T + 201)
        self.assertIsNone(delivery.claim(self.db, T + 301))

    def test_backup_restore_and_invalid_copy(self):
        self.enroll()
        self.edit(1, "notify", None, True)
        self.change()
        target = self.path.parent / "copy.db"
        self.db.backup(target)
        cfg = self.path.parent / "config.toml"
        cfg.write_text(
            f'bot_id=1\ncontact="test"\ndatabase="{target}"\nhealth="unused"\n'
        )
        subprocess.run(
            [
                sys.executable,
                "-Bm",
                "msu_sarov",
                "--config",
                str(cfg),
                "forget-profiles",
                "--confirm-empty-profiles",
            ],
            check=True,
        )
        with closing(Store(target)) as other:
            other.check(True)
            for table in ("users", "applied", "outbox"):
                self.assertEqual(other.scalar(f"SELECT count(*) FROM {table}"), 0)
            self.assertEqual(other.scalar("SELECT count(*) FROM heads"), 1)
        self.assertIsNotNone(self.db.profile(1))
        target.write_bytes(b"broken" * 300)
        with self.assertRaises(sqlite3.DatabaseError):
            Store(target)

    def test_migration_rollback(self):
        path = self.path.parent / "v1.sqlite"
        with closing(sqlite3.connect(path)) as db:
            import msu_sarov.store as module

            sql = (Path(module.__file__).parent / "migrations/001.sql").read_text()
            db.executescript(sql)
        with patch.object(
            Path, "read_text", return_value="BEGIN; CREATE TABLE transient(a); INVALID;"
        ):
            with self.assertRaises(sqlite3.DatabaseError):
                Store(path)
        import gc

        gc.collect()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertFalse(
                db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='transient'"
                ).fetchall()
            )
        with closing(Store(path)) as db:
            db.check(True)

    def test_http_boundaries(self):
        client = source.Client()
        self.addCleanup(client.session.close)
        for code, mime, body, exc in [
            (429, "application/json", [], source.SourceUnavailable),
            (503, "application/json", [], source.SourceUnavailable),
            (200, "text/html", [], InvalidSource),
            (200, "application/json", [b"a" * 524289], InvalidSource),
            (422, "application/json", [], InvalidSource),
        ]:
            response = MagicMock(status_code=code, headers={"content-type": mime})
            response.__enter__.return_value = response
            response.iter_content.return_value = body
            client.next_request = 0
            with (
                patch.object(client.session, "get", return_value=response),
                self.assertRaises(exc),
            ):
                client.get(source.API, "json", deadline=source.time.monotonic() + 3)

    def test_all_screens(self):
        self.enroll()
        self.edit(1, "branches", [self.visible(1)["А"]["variant"]], False)

        async def call(op, *args):
            return getattr(self.db, op)(*args)

        screens = Screens(call, {}, "Оператор")

        async def render():
            routes = [
                (r,)
                for r in (
                    "home",
                    "course",
                    "privacy",
                    "notify",
                    "filters",
                    "profile",
                    "format",
                    "delete",
                )
            ]
            routes += [
                ("day", 0, 0),
                ("day", 1, 0),
                ("week", 0, 0),
                ("exams", 0, 0),
                ("group", 1, 0),
            ]
            routes += [("category", c, 0) for c in CATEGORIES]
            routes += [("subject", self.visible(1)["X"]["subject"], 0)]
            from datetime import datetime

            class Frozen(datetime):
                @classmethod
                def now(cls, tz=None):
                    return NOW

            with patch("msu_sarov.bot.datetime", Frozen):
                for route in routes:
                    result = await screens.open(1, route)
                    raw = result.text.html()
                    self.assertLessEqual(result.text.size, 3600)
                    self.assertEqual(
                        len(
                            html.unescape(re.sub("</?[bi]>", "", raw)).encode(
                                "utf-16-le"
                            )
                        )
                        // 2,
                        result.text.size,
                    )
                    self.assertLess(sum(map(len, result.buttons)), 100)
                    if route[:2] == ("category", "hidden"):
                        self.assertIn("Процессы", raw)

        asyncio.run(render())

    def test_public_start(self):
        self.enroll()

        async def call(op, *args):
            return getattr(self.db, op)(*args)

        async def verify():
            transport = FakeRequest()
            async with Bot(
                "950:synthetic", request=transport, get_updates_request=transport
            ) as bot:
                ui = Controller(bot, Screens(call, {}, "Оператор"), lambda: True)
                for i in (1, 2, 3):
                    payload = dict(
                        update_id=i,
                        message={
                            "message_id": i,
                            "date": T,
                            "text": "/start",
                            "from": dict(id=i, first_name="Test", is_bot=False),
                            "chat": dict(id=i, type="private"),
                        },
                    )
                    await ui.handle(Update.de_json(payload, bot))
                    name, params = transport.calls[-1]
                    self.assertEqual((name, params["chat_id"]), ("sendMessage", i))
                    self.assertEqual("Выберите курс" in params["text"], i != 1)
                    self.assertNotIn("Г-1", params["text"] if i != 1 else "")

        asyncio.run(verify())

    def test_worker_outcomes(self):
        import httpx
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from msu_sarov import runtime
        from telegram.error import (
            BadRequest,
            Forbidden,
            InvalidToken,
            RetryAfter,
            NetworkError,
        )

        self.enroll()
        self.edit(1, "notify", None, True)
        self.change()
        self.assertIsNotNone(delivery.claim(self.db, T+31))
        settings = SimpleNamespace(
            allowed_user_ids=None,
            pilot_username=None,
            telegram_proxy=None,
            contact="test",
            bot_id=1,
        )
        connect = NetworkError("offline")
        connect.__cause__ = httpx.ConnectError("offline")
        errors = [
            (BadRequest("invalid"), "bad_request"),
            (Forbidden("blocked"), "forbidden"),
            (RetryAfter(20), "rate_limited"),
            (NetworkError("lost reply"), "unknown"),
            (InvalidToken(), "auth"),
            (connect, "connect"),
        ]

        class Done(Exception):
            pass

        async def db(method, *args):
            return getattr(self.db, method)(*args)

        async def poll(**kwargs):
            await asyncio.sleep(0.01)
            return []

        transport = SimpleNamespace(
            id=1,
            initialize=AsyncMock(),
            shutdown=AsyncMock(),
            get_updates=poll,
            get_webhook_info=AsyncMock(return_value=SimpleNamespace(url="")),
        )

        async def test_send(call, send, write_allowed):
            for error, code in errors:
                transport.send_message = AsyncMock(side_effect=error)
                result = await send(1, "<b>Тест</b>")
                self.assertEqual(result.code, code)
                transport.send_message.assert_awaited_once()
                if code == "rate_limited":
                    self.assertEqual(result.retry_after, 20)
            raise Done

        with (
            patch("telegram.Bot", return_value=transport),
            patch("telegram.request.HTTPXRequest"),
            patch.object(runtime, "deliver", test_send),
        ):
            with self.assertRaises(Done):
                asyncio.run(
                    asyncio.wait_for(
                        runtime.telegram_worker(
                            db,
                            SimpleNamespace(status={}),
                            settings,
                            "unused",
                            lambda: True,
                            {},
                        ),
                        2,
                    )
                )

    def test_rate_and_owner(self):
        from msu_sarov.bot import Rate, Buttons

        rate = Rate()
        with patch("msu_sarov.bot.time.monotonic", return_value=10):
            for uid in range(1, 9):
                self.assertEqual(
                    [rate.allow(uid) for _ in range(6)], [True] * 5 + [False]
                )
            self.assertFalse(rate.allow(9))
            buttons = Buttons()
            token = buttons.add(1, (("home",),), None)
            buttons.screens[token].message_id = 5
            data = f"v1.{token}.0"
            self.assertLessEqual(len(data.encode()), 64)
            for u, msg in ((2, 5), (1, 6)):
                with self.assertRaises(Stale):
                    buttons.access(u, msg, data)
        with (
            patch("msu_sarov.bot.time.monotonic", return_value=911),
            self.assertRaises(Stale),
        ):
            buttons.access(1, 5, data)

    def test_year_boundary(self):
        self.enroll()
        previous = self.db.profile(1)["gid"]
        self.edit(1, "subject", self.visible(1)["X"]["subject"], False)

        def new_year(raw, _):
            raw["semester"].update(academic_year="2027/2028", id=3)
            return raw

        start = MONDAY + timedelta(days=364)
        self.db.publish(
            publication(start=start, failure=new_year), NOW + timedelta(days=364)
        )
        self.assertEqual(self.db.profile(1)["gid"], previous)
        new = self.db.scalar(
            "SELECT id FROM cohorts WHERE year='2027/2028' AND prefix='Г'"
        )
        self.assertNotEqual(new, previous)
        self.assertEqual(self.db.scalar("SELECT count(*) FROM outbox"), 0)


if __name__ == "__main__":
    unittest.main()
