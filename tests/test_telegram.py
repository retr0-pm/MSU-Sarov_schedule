from __future__ import annotations

import json
from datetime import datetime
import unittest
from unittest.mock import patch

from telegram import Bot,Update
from telegram.request import BaseRequest

from msu_sarov.bot import Controller,Screens
from msu_sarov.store import Store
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
        principal = {"id":123,"is_bot":False,"first_name":"Student"}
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
            await controller.handle(update(1))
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
