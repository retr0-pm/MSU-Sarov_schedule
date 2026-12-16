import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from telegram import Bot, Update

from msu_sarov import activity
from msu_sarov.__main__ import settings_from
from msu_sarov.bot import Controller, Screens, revision
from msu_sarov.model import MOSCOW
from msu_sarov.store import Stale, Store
from test_schedule import NOW, publication
from test_telegram import FakeRequest, FIXTURE_BOT

T = int(NOW.timestamp())


def enroll(db):
    db.publish(publication(),NOW)
    gid = db.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
    for uid in (1,2,3):
        db.edit(uid,None,("group",gid,None),uid,T)


class Usage(unittest.TestCase):
    def setUp(self):
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)
        enroll(self.db)

    def test_calendar_boundaries_counts_replay_and_points(self):
        db = self.db
        midnight = int(datetime(2027,1,1,tzinfo=MOSCOW).timestamp())
        db.edit(1,revision(db.profile(1)),("activity","awards","summary"),29,T)
        activity.record(db,1,"day",30,midnight-5)
        db.edit(1,revision(db.profile(1)),("activity","summary","awards"),31,T)
        for uid,kind,seq,seconds in ((1,"day",32,-3),(1,"week",33,-2),(1,"day",34,1),
                                     (1,"day",34,1),(2,"help",35,2),(99,"day",36,2)):
            activity.record(db,uid,kind,seq,midnight+seconds)
        report = activity.report(db,midnight+10,7)
        self.assertEqual((report["active"],report["returning"],report["requests"],report["schedule"]),
                         (2,1,5,4))
        self.assertEqual(activity.report(db,midnight+10,1)["requests"],2)
        self.assertEqual(activity.report(db,midnight+10,30,0),[{"uid":1,"points":2}])
        self.assertEqual(len(report["daily"]),2)
        db.cleanup(midnight+29*86400)
        self.assertEqual(db.scalar("SELECT min(day) FROM activity_days"),"2027-01-01")
        db.cleanup(midnight+30*86400)
        for name in ("activity_features","activity_days"):
            self.assertEqual(db.scalar("SELECT count(*) FROM "+name),0)

    def test_distinct_people_within_each_window(self):
        events = [(30,3,"day"),(29,2,"week"),(7,1,"exams"),(6,1,"day"),
                  (5,2,"help"),(0,1,"day"),(0,1,"course_table"),(0,3,"filters")]
        for seq,(age,uid,feature) in enumerate(events,1):
            activity.record(self.db,uid,feature,seq,T-age*86400)
        for days,counts in ((1,(2,1,0,0,3)),(7,(3,1,1,1,5)),(30,(3,2,2,1,7))):
            result = activity.report(self.db,T,days)
            self.assertEqual(tuple(result[k] for k in
                ("active","readers","returning","repeat_readers","requests")),counts)
            self.assertEqual(result["daily"][0]["readers"],1)

    def test_withdrawal_and_deletion_do_not_restore_history(self):
        db = self.db
        rev = revision(db.profile(1))
        db.edit(1,rev,("activity","awards","summary"),9,T)
        activity.record(db,1,"day",1,T)
        db.edit(1,rev,("activity","summary","awards"),10,T)
        self.assertFalse(activity.report(db,T,1,0))
        activity.record(db,1,"day",11,T)
        db.edit(1,rev,("activity","awards","summary"),12,T)
        db.edit(1,rev,("activity","summary","awards"),13,T)
        self.assertFalse(activity.report(db,T,1,0))
        db.edit(1,rev,("activity","awards","off"),14,T)
        with self.assertRaises(Stale):
            db.edit(1,rev,("activity","summary","awards"),15,T)
        activity.record(db,1,"week",16,T)
        self.assertEqual(activity.report(db,T,1)["active"],0)
        self.assertEqual(activity.report(db,T,1)["features"],[{"feature":"day","n":2}])
        self.assertEqual(revision(db.profile(1)),rev)
        db.edit(1,rev,("delete",None,True),17,T)
        self.assertFalse(db.rows("SELECT * FROM activity_choices"))
        activity.record(db,2,"day",18,T)
        db.edit(2,revision(db.profile(2)),("delete",None,True),19,T)
        self.assertFalse(db.rows("SELECT * FROM activity_days"))

    def test_v4_upgrade_and_replay_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"test.db"
            with closing(Store(file)) as db:
                enroll(db)
                db.db.executescript("DROP TABLE activity_choices; DROP TABLE activity_features; "
                                    "DROP TABLE activity_days; PRAGMA user_version=4;")
            with closing(Store(file)) as db:
                self.assertEqual(db.profile(1)["activity"],"awards")
                activity.record(db,1,"week",22,T)
            with closing(Store(file)) as db:
                activity.record(db,1,"week",22,T+1)
                self.assertEqual(activity.report(db,T,7)["requests"],1)
                self.assertEqual(activity.report(db,T,7,0),[{"uid":1,"points":1}])
                db.check(thorough=True)

    def test_existing_choices_preserved_without_retroactive_points(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"test.db"
            with closing(Store(file)) as db:
                enroll(db)
                # Existing v5 profile with summary-only history and no explicit preference.
                db.db.execute("INSERT INTO activity_days VALUES(1,?,2,2,0)",(activity.window(T,1)[1],))
                for uid,choice in ((2,"summary"),(3,"off")):
                    db.db.execute("INSERT INTO activity_choices VALUES(?,?)",(uid,choice))
            with closing(Store(file)) as db:
                self.assertEqual(activity.report(db,T,7,0),[])
                for uid,choice in ((1,"awards"),(2,"summary"),(3,"off")):
                    self.assertEqual(db.profile(uid)["activity"],choice)
                    activity.record(db,uid,"week",100+uid,T+86400)
                self.assertEqual(activity.report(db,T+86400,7,0),[{"uid":1,"points":1}])
                self.assertEqual(activity.report(db,T+86400,1)["active"],2)
                self.assertEqual(db.scalar("SELECT count(*) FROM activity_choices"),2)

    def test_only_numeric_admin(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)/"settings.toml"
            sample = (Path(__file__).resolve().parents[1]/"deploy/config.example.toml").read_text()
            for value in ('"@user"','true','0','-1'):
                cfg.write_text(sample+'\nstats_admin_id = '+value+'\n')
                with self.assertRaises(ValueError):
                    settings_from(cfg)
            cfg.write_text(sample+'\nstats_admin_id = 123\n')
            self.assertEqual(settings_from(cfg).stats_admin_id,123)


class PrivateStats(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)
        enroll(self.db)
        self.request = FakeRequest()
        self.bot = Bot("950:example-dummy-credential",request=self.request,get_updates_request=self.request)
        await self.bot.initialize()
        self.addAsyncCleanup(self.bot.shutdown)
        async def call(op,*args):
            if callable(op):
                return op(self.db,*args)
            return getattr(self.db,op)(*args)
        self.screens = Screens(call,{},"Оператор",stats_admin_id=3)
        self.ui = Controller(self.bot,self.screens,lambda:True)
        self.seq = 20

    async def send(self,uid,command=None,callback=None,private=True):
        self.seq += 1
        user = {"id":uid,"is_bot":False,"first_name":"Mock","username":"SameHandle"}
        msg = {"message_id":self.request.message_id,"date":T,"from":user,"text":command or "screen",
               "chat":{"id":uid,"type":"private" if private else "group"}}
        payload = {"update_id":self.seq}
        if callback:
            msg.update({"from":FIXTURE_BOT,"has_protected_content":True})
            payload["callback_query"] = {"id":"a","from":user,"chat_instance":"private",
                                          "data":callback,"message":msg}
        else:
            payload["message"] = msg
        with patch("msu_sarov.bot.time.time",return_value=T):
            await self.ui.handle(Update.de_json(payload,self.bot))

    async def test_admin_only_protected_and_no_impersonation(self):
        n = len(self.request.calls)
        await self.send(1,"/stats")
        await self.send(3,"/stats",private=False)
        self.assertEqual(len(self.request.calls),n)
        with self.assertRaises(Stale):
            await self.screens.open(1,("stats",))
        await self.send(1,"free text")
        await self.send(2,"/week")
        await self.send(3,"/stats")
        msg = self.request.calls[-1][1]
        self.assertTrue(msg["protect_content"])
        self.assertIn("Пользовались ботом — 1",msg["text"])
        self.assertNotIn("SameHandle",str(msg))
        self.assertEqual(activity.report(self.db,T,7)["requests"],1)
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        await self.send(1,callback=data)
        self.assertNotIn("Статистика",self.request.calls[-1][1]["text"])
        await self.send(3,callback=data)
        self.assertIn("Статистика · Сегодня",self.request.calls[-1][1]["text"])
        self.assertEqual(self.request.calls[-1][0],"editMessageText")

    async def test_all_profiles_but_no_signup_menu_or_admin_reports(self):
        for route in ("course","group","confirm_group","home","stats"):
            self.assertIsNone(activity.section((route,)))
        await self.send(3,"/stats")
        self.assertIn("Пользовались ботом — 0",self.request.calls[-1][1]["text"])
        await self.send(1,"/start")
        self.assertEqual(activity.report(self.db,T,7)["active"],0)
        buttons = self.request.calls[-1][1]["reply_markup"]["inline_keyboard"]
        await self.send(1,callback=buttons[0][0]["callback_data"])
        await self.send(1,"/tomorrow")
        await self.send(2,"/help")
        await self.send(3,"/week")
        await self.send(3,"/stats")
        message = self.request.calls[-1][1]["text"]
        self.assertIn("Пользовались ботом — 3",message)
        self.assertIn("Из них запрашивали расписание — 2",message)
        self.assertIn("Обращений — 4",message)
        self.assertEqual(activity.report(self.db,T,7,0),[{"uid":1,"points":1},{"uid":3,"points":1}])

    async def test_eligible_participants_only(self):
        self.db.edit(2,revision(self.db.profile(2)),("activity","awards","summary"),50,T)
        await self.send(1,"/today")
        await self.send(2,"/today")
        await self.send(3,"/stats")
        rows = self.request.calls[-1][1]["reply_markup"]["inline_keyboard"]
        await self.send(3,callback=rows[1][0]["callback_data"])
        self.assertIn("tg://user?id=1",str(self.request.calls[-1]))
        self.assertNotIn("tg://user?id=2",str(self.request.calls[-1]))

    async def test_default_notice_and_withdrawal(self):
        await self.send(1,"/today")
        self.assertIn("Зачёт включён",(await self.screens.open(1,("home",))).text.html())
        await self.send(1,"/privacy")
        async def click(label):
            rows = self.request.calls[-1][1]["reply_markup"]["inline_keyboard"]
            await self.send(1,callback=next(b["callback_data"] for row in rows for b in row
                                            if b["text"]==label))
        await click("Учёт активности")
        self.assertIn("✓ Участвовать в зачёте",str(self.request.calls[-1]))
        await click("Только сводка")
        self.assertEqual(activity.report(self.db,T,1,0),[])
        await self.send(1,"/start")
        self.assertIn("Зачёт выключен",self.request.calls[-1][1]["text"])

    async def test_disabled_has_no_data_and_no_report(self):
        self.screens.stats_admin_id = None
        await self.send(1,"/help")
        n = len(self.request.calls)
        await self.send(3,"/stats")
        self.assertEqual(len(self.request.calls),n)
        self.assertEqual(activity.report(self.db,T,30)["features"],[])
