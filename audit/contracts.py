"""Desired behavior. Deliberately red on eb8a1bb. Offline, synthetic profiles only."""

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_schedule import NOW, MONDAY, lesson, publication, sample
from msu_sarov import delivery, exams, runtime
from msu_sarov.bot import Screens, revision
from msu_sarov.store import Store

T = int(NOW.timestamp())
DAY = MONDAY.isoformat()


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Store(Path(self.tmp.name) / "synthetic.sqlite")
        self.addCleanup(self.db.close)
        self.seq = 0

    def edit(self, *action, uid=1):
        self.seq += 1
        self.db.edit(uid, revision(self.db.profile(uid)), action, self.seq, T)

    def enroll(self, rows=None):
        self.db.publish(publication(rows), NOW)
        gid = self.db.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
        self.edit("group", gid, None)
        self.edit("notify", None, True)

    def enqueue(self):
        self.enroll()
        data = sample()
        data[0]["room"] = "202"
        self.db.publish(publication({0: data, 2: sample(), 7: sample()}), NOW)

    def pdf(self, days=(5, 9), url="one", month=1):
        s = publication()
        rows = [["Дата", "Время", "Группа", "Дисциплина", "Преподаватель", "Аудитория"]]
        rows.extend(
            [[f"{d:02}.{month:02}", "10:00", "Г-1", "Физика", "А", "101"] for d in days]
        )
        pages = [
            [
                "Зимней экзаменационной сессии 2026/2027 учебный год для 1-го курса 01.04.02",
                rows,
            ]
        ]
        return exams.parse_pages(
            pages,
            1,
            s.groups,
            {(s.term.year, s.term.name): s.term},
            url.encode(),
            f"https://sarov.msu.ru/media/10/{url}.pdf",
        )

    def test_A01_consultation(self):
        self.enroll({0: [lesson("Физика", details="Начало в 10:00, консультация")]})
        event = self.db.view(1, DAY, DAY)[1][0]
        self.assertEqual(
            (
                event["start_min"],
                event["kind"],
                len(self.db.view(1, DAY, DAY, True)[1]),
            ),
            (600, "consultation", 1),
        )

    def test_A02_pdf_shrink(self):
        self.enroll()
        self.db.publish(self.pdf(), NOW)
        self.db.publish(self.pdf((9,), "two"), NOW)
        self.assertEqual(len(self.db.view(1, "2027-01-05", "2027-01-09", True)[1]), 2)

    def test_A03_cutoff(self):
        self.enroll({0: [lesson("Физика", "А", slot=2)]})
        earlier = publication({0: [lesson("Физика", "А", slot=1)]})
        self.assertEqual(self.db.publish(earlier, NOW)[1], "pending")
        self.assertEqual(
            self.db.publish(earlier, NOW + timedelta(minutes=11))[1], "promoted"
        )
        job = delivery.claim(
            self.db, T + 4200
        )  # 09:10 after the new start, before the old one
        self.assertNotIn("Убрано", job.text if job else "")

    def test_A04_quarantine_binding(self):
        self.enroll()

        def single(prefix):
            def filtered(raw, _):
                raw["groups"] = [g for g in raw["groups"] if g["prefix"] == prefix]
                raw["lessons"] = [r for r in raw["lessons"] if r["group"] == prefix]
                return raw

            return publication(failure=filtered)

        a, b = single("Г"), single("Д")
        feed, status = self.db.publish(a, NOW)
        self.assertEqual(status, "quarantine")
        token = self.db.scalar("SELECT pending_hash FROM feeds WHERE id=?", (feed,))
        self.assertNotEqual(self.db.publish(b, NOW, (feed, token))[1], "promoted")

    def test_A05_interleaved_send(self):
        self.enqueue()
        job = delivery.claim(self.db, T + 31)

        class Done(Exception):
            pass

        class Transport:
            id = 1

            def __init__(self, **kwargs):
                pass

            async def initialize(self):
                pass

            async def get_webhook_info(self):
                return type("Info", (), {"url": ""})

            async def send_message(inner, *args, **kwargs):
                # Same user's format click completed while Telegram was processing the send.
                self.edit("format", None, "detailed")
                controller[0].buttons.invalidate(1)
                return type("Receipt", (), {"message_id": 777})

            async def get_updates(self, **kwargs):
                await asyncio.sleep(0.01)
                return []

            async def shutdown(self):
                pass

        controller = []

        def capture(*args):
            controller.append(real(*args))
            return controller[-1]

        real = runtime.Controller

        async def db(method, *args):
            return getattr(self.db, method)(*args)

        async def fake_delivery(call, send, write_allowed):
            outcome = await send(job.uid, job.text)
            delivery.complete(self.db, job, outcome, T + 32)
            raise Done

        settings = type(
            "Config",
            (),
            dict(
                bot_id=1,
                contact="test",
                telegram_proxy=None,
                allowed_user_ids=None,
                pilot_username=None,
            ),
        )
        with (
            patch("telegram.Bot", Transport),
            patch("telegram.request.HTTPXRequest"),
            patch.object(runtime, "Controller", capture),
            patch.object(runtime, "deliver", fake_delivery),
        ):
            with self.assertRaises(Done):
                asyncio.run(
                    asyncio.wait_for(
                        runtime.telegram_worker(
                            db,
                            type("Refresh", (), {"status": {}}),
                            settings,
                            "unused",
                            lambda: True,
                            {},
                        ),
                        1,
                    )
                )
        self.assertEqual(self.db.scalar("SELECT state FROM outbox"), "sent")

    def test_A06_abandoned_backup(self):
        self.enroll()
        target = self.db.path.parent / "2026-12-14.sqlite3"
        target.with_suffix(".temporary").touch()
        self.db.backup(target)
        with closing(sqlite3.connect(target)) as restored:
            self.assertEqual(
                restored.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_A07_detail_family(self):
        self.enroll(
            {
                0: [
                    lesson("Методы", "А", details="Спецсеминар"),
                    lesson("Графы", "Б", details="Спецкурс"),
                ]
            }
        )
        self.assertEqual(
            {e["family"] for e in self.db.view(1, DAY, DAY)[1]},
            {"special_seminar", "special_course"},
        )

    def test_A08_relocated_document(self):
        self.enroll()
        self.db.publish(self.pdf(), NOW)
        self.db.publish(self.pdf(url="two"), NOW)
        docs = self.db.exam_documents(
            self.db.profile(1)["gid"], "2027-01-01", "2027-01-31"
        )
        self.assertTrue(docs[0]["url"].endswith("two.pdf"))
        self.assertEqual(self.db.scalar("SELECT count(*) FROM outbox"), 0)

    def test_A09_stale_api_session(self):
        self.enroll({0: [lesson("Механика", details="Зачёт")]})
        self.db.state(1, "api", "error", T)

        async def call(op, *args):
            return getattr(self.db, op)(*args)

        screen = asyncio.run(
            Screens(call, {}, "Оператор").timetable(1, "exams", (0, 0), MONDAY)
        )
        self.assertIn("🟠", screen.text.html())

    def test_A10_diagnostic(self):
        import runpy
        import time

        now = int(time.time())
        payload = dict(
            now=now,
            started=now - 86400,
            poll_ok=now,
            allow_writes=True,
            queue=[],
            refresh_loop=now - 86400,
            feeds=[dict(status="ok", source="api", checked_at=now - 86400)],
        )
        with (
            patch.object(Path, "read_text", return_value=json.dumps(payload)),
            self.assertRaises(SystemExit),
        ):
            runpy.run_path(
                str(Path(__file__).resolve().parents[1] / "deploy/healthcheck.py")
            )

    def test_A11_subgroup_research(self):
        sub = lesson("")
        sub["subgroups"] = [
            dict(title=title, label=label, teacher="", room="", online=False)
            for title, label in [("НИР", "1"), ("Графы", "2")]
        ]
        special = lesson("Спецкурс Модели", details="НИР: ВНИИЭФ")
        events = publication({0: [sub, special]}).events
        self.assertEqual(sum(e.family == "research" for e in events), 1)

    def test_A12_callback_only_activity(self):
        self.enroll()

        async def call(op, *args):
            return getattr(self.db, op)(*args)

        # Fresh buttons from notifications, no text commands.
        import msu_sarov.bot as bot
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock
        from telegram import Message, Chat

        ui = bot.Controller(None, Screens(call, {}, "test"), lambda: True)
        msg = Message(10, NOW, Chat(1, "private"))
        for offset in (100, 200, 300, 366):
            nonce = ui.buttons.add(1, (("week", 0, 0),), revision(self.db.profile(1)))
            ui.buttons.screens[nonce].message_id = msg.message_id
            q = NS(
                message=msg,
                data=f"v1.{nonce}.0",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            update = NS(
                effective_user=NS(id=1, is_bot=False),
                effective_chat=msg.chat,
                callback_query=q,
            )
            with patch("msu_sarov.bot.time.time", return_value=T + offset * 86400):
                asyncio.run(ui.handle(update))
            q.edit_message_text.assert_awaited_once()
        self.db.cleanup(T + 366 * 86400)
        self.assertIsNotNone(self.db.profile(1))

    def test_A13_parallel_notice(self):
        def rows(a, b):
            return {0: [lesson("Язык", "Альфа", a), lesson("Язык", "Бета", b)]}

        self.enroll(rows("101", "102"))
        replacement = publication(rows("102", "101"))
        self.db.publish(replacement, NOW)
        self.db.publish(replacement, NOW + timedelta(minutes=11))
        body = delivery.claim(self.db, T + 700).text
        self.assertIn("Было", body)
        self.assertIn("Стало", body)
        self.assertTrue(all(name in body for name in ("Альфа", "Бета")))

    def test_A14_week_continuation(self):
        self.enroll({0: [lesson("Математика " + str(i) + "а" * 950) for i in range(5)]})

        async def call(op, *args):
            return getattr(self.db, op)(*args)

        screen = asyncio.run(
            Screens(call, {}, "Оператор").timetable(1, "week", (0, 1), MONDAY)
        )
        self.assertIn("Страница 2", screen.text.html())
        self.assertIn("Понедельник", screen.text.html())

    def test_A15_omitted_coverage(self):
        # Competing source is recent but has no events relevant to the room change.
        self.enqueue()
        pdf = self.pdf((14,), month=12)
        self.db.publish(pdf, NOW + timedelta(seconds=5))
        self.assertIn("101 → 202", getattr(delivery.claim(self.db, T + 31), "text", ""))

    def test_A20_pilot_expiry(self):
        self.assertTrue(self.db.claim_pilot(1))
        self.enroll()
        self.db.cleanup(T + 366 * 86400)
        self.assertIsNone(self.db.profile(1))
        self.assertIsNone(self.db.pilot_uid())


if __name__ == "__main__":
    unittest.main()
