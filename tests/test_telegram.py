from __future__ import annotations

import json
import time
from datetime import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Bot,Update
from telegram.request import BaseRequest

from msu_sarov.bot import Controller,Rate,Screens
from msu_sarov.store import Store
from msu_sarov.runtime import Refresh
from test_schedule import NOW,publication

REAL_DATETIME = datetime
FIXTURE_BOT = {"id":950,"is_bot":True,"first_name":"Mock"}


class FakeRequest(BaseRequest):
    read_timeout = 10

    def __init__(self):
        self.calls = []
        self.message_id = 200

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self,url,method,request_data=None,**kwargs):
        name = url.rsplit("/",1)[1]
        params = request_data.parameters if request_data else {}
        self.calls.append((name,params))
        if name=="getMe":
            result = FIXTURE_BOT
        elif name=="answerCallbackQuery":
            result = True
        elif name in ("sendMessage","editMessageText"):
            self.message_id += name=="sendMessage"
            result = {"message_id":params.get("message_id",self.message_id),"date":int(NOW.timestamp()),
                      "chat":{"id":params["chat_id"],"type":"private"},"text":params["text"]}
        else:
            raise AssertionError(name)
        return 200,json.dumps({"ok":True,"result":result}).encode()


class TelegramFlow(unittest.IsolatedAsyncioTestCase):
    async def test_help_before_and_after_enrollment(self):
        db = Store(":memory:")
        self.addCleanup(db.close)
        db.publish(publication(),NOW)
        request = FakeRequest()
        bot = Bot("950:example-dummy-credential",request=request,get_updates_request=request)
        await bot.initialize()
        self.addAsyncCleanup(bot.shutdown)

        async def call(op,*args):
            return getattr(db,op)(*args)

        screens = Screens(call,{},"Оператор")
        ui = Controller(bot,screens,lambda:True)
        async def command(text):
            msg = {"message_id":1,"date":int(NOW.timestamp()),"chat":{"id":123,"type":"private"},
                   "from":{"id":123,"first_name":"Student","is_bot":False},"text":text}
            await ui.handle(Update.de_json({"update_id":1,"message":msg},bot))
            return request.calls[-1][1]

        self.assertIn("❓ Помощь",str((await command("/start"))["reply_markup"]))
        guest = await command("/help")
        self.assertIn("Выбрать курс",guest["text"])
        self.assertIn("Выбрать курс",str(guest["reply_markup"]))
        self.assertIsNone(db.profile(123))
        gid = db.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
        db.edit(123,None,("group",gid,None),2,int(NOW.timestamp()))
        before = db.profile(123)
        with patch("msu_sarov.bot.time.time",return_value=NOW.timestamp()):
            help_msg = await command("/help@MSU_Sarov_schedule2_bot")
        self.assertIn(before["name"],help_msg["text"])
        self.assertIn("выключены",help_msg["text"])
        self.assertIn("Исключённые",help_msg["text"])
        self.assertIn("Скачать оригинал",help_msg["text"])
        self.assertEqual(help_msg["parse_mode"],"HTML")
        self.assertEqual(db.profile(123),before)
        home = await screens.open(123,("home",))
        help_action = next(a for row in home.buttons for label,a in row if label=="❓ Помощь")
        screen = await screens.open(123,help_action)
        self.assertEqual(screen.text.html(),help_msg["text"])
        self.assertIn(("Главное меню",("home",)),screen.buttons[-1])

    async def test_real_ptb_types_and_private_callbacks(self):
        db = Store(":memory:")
        self.addCleanup(db.close)
        db.publish(publication(),NOW)
        request = FakeRequest()
        bot = Bot("950:example-dummy-credential",request=request,get_updates_request=request)
        await bot.initialize()
        self.addAsyncCleanup(bot.shutdown)

        async def call(op,*args):
            return getattr(db,op)(*args)

        controller = Controller(bot,Screens(call,{},"Оператор"),lambda:True)
        principal = {"id":123,"is_bot":False,"first_name":"Student","username":"fixture_student"}
        chat = {"id":123,"type":"private"}
        test = self

        def update(index,callback=None,message_id=1,author=principal):
            def message(sender,text):
                return {"message_id":message_id,"date":int(NOW.timestamp()),"from":sender,
                        "chat":chat,"text":text}
            data = {"update_id":index}
            if callback:
                data["callback_query"] = {"id":str(index),"from":author,"chat_instance":"private",
                                          "data":callback,"message":message(FIXTURE_BOT,"screen")}
            else:
                data["message"] = message(principal,"/start")
            return Update.de_json(data,bot)

        def data(button):
            _,message = request.calls[-1]
            return next(btn["callback_data"] for row in message["reply_markup"]["inline_keyboard"]
                        for btn in row if btn["text"]==button)

        class Frozen(REAL_DATETIME):
            @classmethod
            def now(cls,tz=None):
                return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

        with patch("msu_sarov.bot.datetime",Frozen),patch("msu_sarov.bot.time.time",lambda:NOW.timestamp()):
            controller.allowed_user_ids = frozenset()
            calls = len(request.calls)
            await controller.handle(update(1))
            self.assertEqual(len(request.calls), calls)
            self.assertIsNone(db.profile(123))
            controller.pilot_username = "fixture_student"
            await controller.handle(update(1))
            self.assertEqual(db.pilot_uid(), 123)
            self.assertFalse(db.claim_pilot(456))
            msgid = request.message_id
            await controller.handle(update(2,data("1 курс"),msgid))
            await controller.handle(update(3,data("Г-1"),msgid))
            confirm = data("Подтвердить")
            await controller.handle(update(4,confirm,msgid,author={**principal,"id":999}))
            test.assertIsNone(db.profile(999))
            test.assertIsNone(db.profile(123))
            await controller.handle(update(5,confirm,msgid))
            test.assertEqual(db.profile(123)["name"],"Г-1")
            test.assertEqual(db.profile(123)["notify"],0)
            await controller.handle(update(6,data("Сегодня"),msgid))
            test.assertIn("Численные методы",request.calls[-1][1]["text"])
            test.assertIn("Процессы переноса",request.calls[-1][1]["text"])
            test.assertEqual(request.calls[-1][0],"editMessageText")
            test.assertEqual(request.calls[-1][1]["parse_mode"],"HTML")
            test.assertEqual(request.message_id,msgid)

            controller.rate = Rate()
            await controller.handle(update(7,data("‹ Меню"),msgid))
            await controller.handle(update(8,data("Оформление"),msgid))
            test.assertIn("✓ Компактный",str(request.calls[-1][1]["reply_markup"]))
            await controller.handle(update(9,data("Подробный текст"),msgid))
            test.assertEqual(db.profile(123)["display_mode"],"detailed")
            test.assertIn("✓ Подробный",str(request.calls[-1][1]["reply_markup"]))
            test.assertEqual(request.message_id,msgid)


    async def test_recent_api_attempt_does_not_delay_exam_or_backup(self):
        class EndIteration(Exception):
            pass

        database = AsyncMock(side_effect=[time.time(), None])
        refresh = Refresh(database,"/unused")
        refresh.api = AsyncMock()
        refresh.session = AsyncMock()
        refresh.rotate_backup = AsyncMock()
        settings = SimpleNamespace(refresh_seconds=3600,backup_dir=None)
        heartbeat = {}
        with patch("msu_sarov.runtime.asyncio.sleep",side_effect=EndIteration):
            with self.assertRaises(EndIteration):
                await refresh.scheduled(settings,lambda:True,heartbeat)
        refresh.api.assert_not_awaited()
        refresh.session.assert_awaited_once()
        refresh.rotate_backup.assert_awaited_once_with(settings)
        self.assertIn("refresh_loop",heartbeat)
