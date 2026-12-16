import asyncio
import json
import struct
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from telegram import Bot, Update

from msu_sarov.bot import Controller, Screens, revision
from msu_sarov.sheets import details, sheet_data
from msu_sarov.source import validate_day
from msu_sarov.store import Store
from msu_sarov.table_cache import RenderError, TableCache
from test_schedule import FIXTURES, MONDAY, NOW, lesson, publication
from test_telegram import FakeRequest, FIXTURE_BOT

DAY = MONDAY.isoformat()


def choose(db, uid, gid):
    db.edit(uid,None,("group",gid,None),uid,int(NOW.timestamp()))
    db.edit(uid,revision(db.profile(uid)),("format",None,"table"),100+uid,int(NOW.timestamp()))


def read(db, uid=1, course=False):
    _, cols, slots, _, _ = db.sheet(uid,DAY,DAY,False,course)
    return sheet_data(DAY,cols,slots)


def png_size(png):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II",png[16:24])


class Graphics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Store(Path(tmp.name)/"test.db")
        self.addCleanup(self.db.close)
        self.db.publish(publication(),NOW)
        gid = self.db.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
        for uid in (1,2):
            choose(self.db,uid,gid)

        async def call(op,*args):
            return getattr(self.db,op)(*args)
        self.ui = Screens(call,{},"Оператор")

    def test_persistence_filter_isolation_empty_rows_course_and_queue(self):
        db = self.db
        db.edit(1,revision(db.profile(1)),("notify",None,True),301,int(NOW.timestamp()))
        variant = db.view(1,DAY,DAY)[1][0]["variant"]
        db.edit(1,revision(db.profile(1)),("branches",[variant],False),302,int(NOW.timestamp()))
        one, two, course = read(db), read(db,2), read(db,1,True)
        self.assertNotEqual(one,two)
        self.assertEqual(course,read(db,2,True))
        self.assertEqual(len(course["headers"]),2)
        self.assertEqual(len(one["rows"]),4)
        self.assertFalse(one["rows"][2][1][0]["lines"])
        for event in db.view(2,DAY,DAY)[1]:
            if event["variant"]==variant:
                self.assertIn(event["title"],str(course))
                self.assertNotIn(event["title"],str(one))
        rev = revision(db.profile(1))
        db.close()
        db = Store(db.path)
        self.addCleanup(db.close)
        self.assertEqual(db.profile(1)["display_mode"],"table")
        self.assertEqual(db.profile(1)["notify"],1)
        self.assertEqual(rev,revision(db.profile(1)))
        self.assertEqual(one,read(db))

    def test_verified_spans_only_and_unknown_department(self):
        shared = dict(lesson("Физика"),groups=["Г","Д"],source_id=55)
        db = Store(":memory:")
        self.addCleanup(db.close)
        db.publish(publication({0:[shared,dict(shared,group="Д")]}),NOW)
        choose(db,1,db.scalar("SELECT id FROM cohorts WHERE prefix='Г'"))
        _, cols, slots, _, _ = db.sheet(1,DAY,DAY,False,True)
        def spans():
            return [c["span"] for c in sheet_data(DAY,cols,slots)["rows"][0][1]]
        self.assertEqual(spans(),[2])
        right = cols[1][1][0]
        for field in ("room","teacher_text","mode","notes","kind","subgroup","external",
                      "title","start_min","end_min","snap"):
            old = right[field]
            right[field] = None if field=="external" else old+1 if isinstance(old,int) else "другое"
            self.assertEqual(spans(),[1,1],field)
            right[field] = old
        cols[0][0]["department"] = ""
        self.assertEqual(sheet_data(DAY,cols,slots)["headers"][0][0],"")
        cols[1][1].append(right)
        self.assertEqual(spans(),[1,1])

    async def test_real_groups_and_subgroups(self):
        cache = TableCache()
        names = set()
        for filename in ("1-2026-12-11","2-2026-12-08"):
            raw = json.loads((FIXTURES/(filename+".json")).read_text())
            _,groups,slots,events = validate_day(raw,raw["course"],raw["date"])
            columns = []
            for group in groups:
                names.add(group.name)
                rows = [dict(asdict(e),source="api",snap=1) for e in events if e.prefix==group.prefix]
                columns.append((asdict(group),rows,len(rows)))
                data = sheet_data(raw["date"],columns[-1:],slots)
                for e in rows:
                    self.assertIn(e["title"],str(data))
                    self.assertIn(e["subgroup"],str(data))
                _, png, _ = await cache.get(group.name,data,0)
                self.assertGreater(png_size(png)[0],1000)
            full = sheet_data(raw["date"],columns,slots)
            _,png,_ = await cache.get("course",full,0)
            self.assertGreater(png_size(png)[0],2000)
        self.assertEqual(len(names),10)

    def test_times_and_exam_data(self):
        base = self.db.view(1,DAY,DAY)[1][0]
        event = dict(base,teacher_text="Иванов И. А., Петров П. Б.",mode="online",
                     subgroup="Подгруппа 2",notes="По записи",kind="seminar",start_min=795,end_min=845)
        lines = details(event,(750,845),False)
        self.assertEqual(lines[0],("13:15",True))
        for value in ("И.А. Иванов","П.Б. Петров","онлайн","Подгруппа 2","По записи","семинар"):
            self.assertIn(value,str(lines))
        event.update(start_min=750,end_min=830)
        self.assertEqual(details(event,(750,845),False)[0],("12:30–13:50",True))
        event.update(kind="exam",slot=None,end_min=None)
        data = sheet_data(DAY,[({"department":"","name":"Г"},[event],1)],exams=True)
        self.assertEqual(data["rows"][0][0][1],"12:30")
        self.assertIn("экзамен",str(data))

    async def test_pages_long_word_and_limits(self):
        data = read(self.db)
        data["rows"][0][1][0]["lines"] = [("Ш"*2600,True),("Финиш",False)]
        cache = TableCache()
        _, png, total = await cache.get(1,data,0)
        self.assertGreater(total,1)
        for i in range(total):
            _,png,pages = await cache.get(1,data,i)
            w,h = png_size(png)
            self.assertLessEqual(w*h,6_000_000)
            self.assertLess(w+h,10000)
            self.assertEqual(pages,total)
        data["headers"] *= 9
        with self.assertRaises(RenderError):
            await cache.get(1,data,0)

    async def test_cache_scoping_concurrency_expiry_and_budget(self):
        cache = TableCache(budget=10)
        data = read(self.db)
        active = 0
        async def fake(payload):
            nonlocal active
            active += 1
            self.assertEqual(active,1)
            await asyncio.sleep(.01)
            active -= 1
            return b"123456",1
        with patch("msu_sarov.table_cache.render",side_effect=fake) as render:
            a,b,c = await asyncio.gather(*(cache.get(k,data,0) for k in (1,1,2)))
            self.assertEqual(a,b)
            self.assertNotEqual(a[0],c[0])
            self.assertEqual(render.await_count,2)
            self.assertIsNone(cache.lookup(a[0]))
            data["label"] = "другая дата"
            d = await cache.get(2,data,0)
            self.assertNotEqual(c[0],d[0])
            with patch("msu_sarov.table_cache.time.monotonic",return_value=10**12):
                self.assertIsNone(cache.lookup(d[0]))

    async def test_session_links_missing_day_and_text_fallback(self):
        self.ui.pdf_links = {1:["https://sarov.msu.ru/media/10/exams.pdf"]}
        screen = await self.ui.table(1,MONDAY,"exams",DAY)
        self.assertIsNone(screen.photo)
        self.assertIn("exams.pdf",str(screen.buttons))
        self.assertIsNone((await self.ui.table(1,MONDAY,"day","2029-01-01")).photo)
        blank = await self.ui.table(1,MONDAY,"day","2026-12-15")
        self.assertTrue(blank.photo)
        self.assertIn("Пар нет",blank.text.html())
        with patch.object(self.ui.cache,"get",side_effect=RenderError()):
            screen = await self.ui.table(1,MONDAY,"week",DAY,True)
            self.assertIn("Не удалось",screen.text.html())
            self.assertIn("Квантовая физика",screen.text.html())
            self.assertIn("Процессы переноса",screen.text.html())
            self.assertIn("Возможны изменения",screen.text.html())

    async def test_session_real_screen_without_invented_end(self):
        self.db.db.execute("UPDATE events SET kind='credit',end_min=NULL WHERE day=?",(DAY,))
        screen = await self.ui.table(1,MONDAY,"exams",DAY,True)
        self.assertTrue(screen.photo)
        self.assertIn("Сверяйте",screen.text.html())

    async def test_poll_continues_during_render_and_cancel(self):
        request = FakeRequest()
        bot = Bot("950:example-dummy-credential",request=request,get_updates_request=request)
        await bot.initialize()
        self.addAsyncCleanup(bot.shutdown)
        controller = Controller(bot,self.ui,lambda:True,background=True)
        self.addAsyncCleanup(controller.close)
        def update(uid,command):
            user = {"id":uid,"is_bot":False,"first_name":"Mock"}
            msg = {"message_id":201,"date":int(NOW.timestamp()),"chat":{"id":uid,"type":"private"},
                   "from":user,"text":command}
            return Update.de_json({"update_id":42,"message":msg},bot)
        started = asyncio.Event()
        async def slow(*args,**kwargs):
            started.set()
            await asyncio.Event().wait()
        with patch.object(self.ui,"table",side_effect=slow):
            await asyncio.wait_for(controller.handle(update(1,"/today")),2)
            await asyncio.wait_for(started.wait(),2)
            await asyncio.wait_for(controller.handle(update(2,"/settings")),2)
            self.assertEqual(request.calls[-1][1]["chat_id"],2)
            self.assertIn(1,controller.jobs)
            await controller.handle(update(1,"/help"))
            await controller.close()
            self.assertFalse(controller.jobs)

    async def test_ptb_media_navigation_download_and_owner(self):
        class MediaRequest(FakeRequest):
            async def do_request(self,url,method,request_data=None,**kwargs):
                name = url.rsplit("/",1)[1]
                if name not in ("sendPhoto","editMessageMedia","sendDocument"):
                    return await super().do_request(url,method,request_data,**kwargs)
                params = request_data.parameters
                self.calls.append((name,params))
                self.payload = next(iter(request_data.multipart_data.values()))[1]
                result = {"message_id":200,"date":int(NOW.timestamp()),"chat":{"id":1,"type":"private"}}
                return 200,json.dumps({"ok":True,"result":result}).encode()
        request = MediaRequest()
        bot = Bot("950:example-dummy-credential",request=request,get_updates_request=request)
        await bot.initialize()
        self.addAsyncCleanup(bot.shutdown)
        controller = Controller(bot,self.ui,lambda:True,background=False)
        def query(data,uid=1):
            user = {"id":uid,"is_bot":False,"first_name":"Mock"}
            msg = {"message_id":200,"date":int(NOW.timestamp()),"chat":{"id":uid,"type":"private"},
                   "from":FIXTURE_BOT,"photo":[{"file_id":"x","file_unique_id":"y","width":1,"height":1}]}
            return Update.de_json({"update_id":42,"callback_query":{"id":"a","from":user,"data":data,
                                   "message":msg,"chat_instance":"private"}},bot)
        def button(label):
            rows = request.calls[-1][1]["reply_markup"]["inline_keyboard"]
            data = next(b["callback_data"] for row in rows for b in row if b["text"]==label)
            self.assertLessEqual(len(data.encode()),64)
            return data
        screen = await self.ui.table(1,MONDAY,"day",DAY)
        await controller.display(1,screen)
        self.assertEqual(request.calls[-1][0],"sendPhoto")
        self.assertEqual(request.payload,screen.photo)
        await controller.handle(query(button("Общее расписание курса")))
        self.assertEqual(request.calls[-1][0],"editMessageMedia")
        payload = request.payload
        self.assertNotEqual(payload,screen.photo)
        download,week = button("Скачать оригинал"),button("Неделя")
        await controller.handle(query(download))
        self.assertEqual(request.calls[-1][0],"sendDocument")
        self.assertEqual(payload,request.payload)
        self.ui.cache.entries.clear()
        await controller.handle(query(download))
        self.assertEqual(payload,request.payload)
        await controller.handle(query(week))
        self.assertIn("Сегодня",str(request.calls[-1]))
        with patch.object(controller,"display"):
            await controller.handle(query(download,2))
        self.assertEqual(sum(name=="sendDocument" for name,_ in request.calls),2)
