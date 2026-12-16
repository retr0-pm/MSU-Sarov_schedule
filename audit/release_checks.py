"""Regression cases for the release fixes. All services are simulated."""

import os
import json
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import contracts
from msu_sarov import delivery, exams, runtime
from msu_sarov.bot import Screens
from msu_sarov.store import BackupError, Store

NOW = contracts.NOW
T = contracts.T
ROOT = Path(__file__).resolve().parents[1]
FIXED = ("A03", "A05", "A06", "A09", "A10", "A12", "A13", "A14", "A15", "A20")


class ReleaseChecks(unittest.IsolatedAsyncioTestCase):
    async def test_A06_only_backup_errors_are_recoverable(self):
        class IterationEnded(Exception):
            pass

        for error in (
            OSError("test"),
            BackupError("test"),
            sqlite3.DatabaseError("test"),
        ):
            refresh = runtime.Refresh(AsyncMock(side_effect=[time.time(), None]), "")
            refresh.session = AsyncMock()
            refresh.rotate_backup = AsyncMock(side_effect=error)
            settings = SimpleNamespace(refresh_seconds=3600)
            heartbeat = {}
            with patch.object(runtime.asyncio, "sleep", side_effect=IterationEnded):
                expected = (
                    sqlite3.DatabaseError
                    if isinstance(error, sqlite3.Error)
                    else IterationEnded
                )
                with self.assertRaises(expected):
                    await refresh.scheduled(settings, lambda: True, heartbeat)
            if expected is IterationEnded:
                self.assertTrue(heartbeat["backup_failed"])
                self.assertIsNotNone(heartbeat.get("refresh_loop"))

    def test_A10_checks_independent_failures(self):
        now = int(time.time())
        payload = {
            "started": now - 100000,
            "now": now,
            "poll_ok": now,
            "refresh_loop": now,
            "pdf_mode": "guarded",
            "exam_discovery_checked_at": now,
            "allow_writes": False,
            "free": 15,
            "backup_enabled": True,
            "backup_at": now - 100000,
            "feeds": [{"source": "exam", "status": "ok", "checked_at": now - 100000}],
            "queue": [{"state": "retry", "oldest": now - 4000}],
        }
        with (
            patch.object(Path, "read_text", return_value=json.dumps(payload)),
            self.assertRaises(SystemExit) as result,
        ):
            runpy.run_path(str(ROOT / "deploy/healthcheck.py"))
        for text in (
            "exam checkpoint stale",
            "API has no verified snapshot",
            "backup failed or stale",
            "writes suspended or database disk low",
            "delivery backlog",
        ):
            self.assertIn(text, str(result.exception))

    async def test_A18_rotation_and_private_target(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "backups"
            folder.mkdir(mode=0o700)
            paths = [
                folder / f
                for f in (
                    "2026-12-01.sqlite3",
                    "migration-2026-12-01-eb8a.sqlite3",
                    ".msu-backup-01234567.tmp",
                    "unmanaged.sqlite3",
                )
            ]
            old = time.time() - 8 * 86400
            for path in paths:
                path.touch(mode=0o600)
                os.utime(path, (old, old))
            link = folder / "2026-12-02.sqlite3"
            link.symlink_to(paths[-1])
            db = Store(Path(work) / "source.sqlite")
            self.addCleanup(db.close)

            async def call(op, *args):
                return getattr(db, op)(*args)

            settings = type("Settings", (), {"backup_dir": folder})
            await runtime.Refresh(call, "").rotate_backup(settings)
            for path in paths[:3]:
                self.assertFalse(path.exists(), path.name)
            self.assertTrue(paths[-1].exists())
            self.assertTrue(link.is_symlink())
            self.assertEqual(len([p for p in folder.iterdir() if p.is_file()]), 3)
            with self.assertRaises(BackupError):
                db.backup(db.path)

    async def test_A16_link_only_does_not_download_pdf(self):
        url = "https://sarov.msu.ru/media/10/official.pdf"
        fake = AsyncMock(side_effect=[[{"id": 1}], None])
        refresh = runtime.Refresh(fake, "/does-not-exist", "links")
        with (
            patch.object(refresh.client, "get", return_value=b"html") as get,
            patch.object(exams, "discover_exams", return_value=[(1, url)]),
            patch.object(exams, "extract") as extract,
        ):
            await refresh.session(NOW)
        get.assert_called_once_with(runtime.EXAMS, "html")
        extract.assert_not_called()
        self.assertEqual(refresh.pdf_links, {1: [url]})

        async def call(op, *args):
            if op == "view":
                return (
                    {
                        "gid": 1,
                        "course": 1,
                        "name": "Г",
                        "rev": 0,
                        "catalog_rev": 0,
                        "display_mode": "compact",
                    },
                    [],
                    {},
                    [],
                )
            return []

        screen = await Screens(call, {}, "Оператор", refresh.pdf_links).timetable(
            1, "exams", (0, 0), NOW.date()
        )
        self.assertIn(("📄 PDF курса", url), [b for row in screen.buttons for b in row])

    def test_A16_reject_unlimited_worker(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            member = root / "system.slice" / "worker.service"
            member.mkdir(parents=True)
            data = root / "proc"
            data.write_text("0::/system.slice/worker.service\n")
            self.assertFalse(exams.worker_is_limited(data, root))
            limit = member / "memory.max"
            for value, expected in (
                ("max", False),
                ("268435456", False),
                ("134217728", True),
            ):
                limit.write_text(value)
                self.assertEqual(exams.worker_is_limited(data, root), expected)

    @unittest.skipUnless(shutil.which("git"), "requires Git, used by the CI checkout")
    def test_secret_report_redacts_details(self):
        with tempfile.TemporaryDirectory() as work:

            def git(*args):
                subprocess.run(
                    ["git", "-C", work, *args], check=True, capture_output=True
                )

            git("init")
            probe = "999999999:" + "f" * 35
            (Path(work) / "sample").write_text(probe)
            git("add", "sample")
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "fixture",
            )
            result = subprocess.run(
                [sys.executable, "-B", ROOT / "audit/scan_secrets.py"],
                cwd=work,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(probe, result.stdout + result.stderr)
            self.assertNotIn("sample", result.stdout + result.stderr)
            self.assertIn("redacted", result.stderr)


class DeliveryAndPilot(unittest.TestCase):
    def setUp(self):
        self.fixture = contracts.Case()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db = self.fixture.db

    def test_A05_revision_before_and_after_claim(self):
        self.fixture.enqueue()
        self.fixture.edit("notify", None, False)
        self.assertIsNone(delivery.claim(self.db, T + 31))
        self.fixture.edit("notify", None, True)
        rows = contracts.sample()
        rows[0]["room"] = "303"
        self.db.publish(
            contracts.publication(
                {0: rows, 2: contracts.sample(), 7: contracts.sample()}
            ),
            NOW,
        )
        job = delivery.claim(self.db, T + 31)
        self.assertIsNotNone(job)
        self.fixture.edit("notify", None, False)
        delivery.complete(self.db, job, delivery.Outcome("unknown"), T + 32)
        delivery.recover(self.db, T + 100)
        self.assertEqual(
            self.db.scalar("SELECT count(*) FROM outbox WHERE state='unknown'"), 1
        )
        self.assertIsNone(delivery.claim(self.db, T + 100))

    def test_A15_relevant_same_second_competing_source(self):
        self.fixture.enqueue()
        pdf = self.fixture.pdf((14,), month=12)
        api = self.db.view(1, contracts.DAY, contracts.DAY)[1]
        event = next(e for e in api if e["room"] == "202")
        pdf = replace(
            pdf,
            events=(
                replace(
                    pdf.events[0],
                    family=event["family"],
                    title=event["title"],
                    title_key=contracts.publication().events[0].title_key,
                ),
            ),
        )
        self.db.publish(pdf, NOW)
        self.assertIsNone(delivery.claim(self.db, T + 31))
        self.assertEqual(self.db.scalar("SELECT state FROM outbox"), "obsolete")

    def test_A20_never_reenroll_after_expiry_or_delete(self):
        self.assertTrue(self.db.claim_pilot(1, T))
        self.db.cleanup(T + 8 * 86400)
        self.assertIsNone(self.db.pilot_uid(T + 8 * 86400))
        self.assertFalse(self.db.claim_pilot(2, T + 8 * 86400))
        self.assertEqual(
            self.db.scalar("SELECT value FROM service_state WHERE key='pilot_uid'"), 0
        )

    def test_A20_delete_keeps_only_retired_marker(self):
        self.assertTrue(self.db.claim_pilot(1, T))
        self.fixture.enroll()
        self.fixture.edit("delete", None, None)
        self.assertIsNone(self.db.profile(1))
        self.assertIsNone(self.db.pilot_uid(T))
        self.assertFalse(self.db.claim_pilot(2, T))

    def test_A03_merge_before_applying_cutoff(self):
        def timetable(slot):
            return contracts.publication(
                {0: [contracts.lesson("Физика", "А", slot=slot)]}
            )

        self.fixture.enroll({0: [contracts.lesson("Физика", "А", slot=2)]})
        self.db.publish(timetable(1), NOW)
        self.assertEqual(
            self.db.publish(timetable(1), NOW + timedelta(minutes=11))[1], "promoted"
        )
        self.db.publish(timetable(2), NOW + timedelta(minutes=12))
        self.assertEqual(
            self.db.publish(timetable(2), NOW + timedelta(minutes=23))[1], "promoted"
        )
        self.assertIsNone(delivery.claim(self.db, T + 4200))


if __name__ == "__main__":
    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    suite.addTests(
        contracts.Case(name)
        for name in loader.getTestCaseNames(contracts.Case)
        if name.split("_")[1] in FIXED
    )
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
