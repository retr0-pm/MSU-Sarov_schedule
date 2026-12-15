from __future__ import annotations

import json
import logging
import re
import secrets
import time
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta

from .catalog import choices
from .delivery import shorten, text_length
from .diff import visible
from .model import InvalidSource, MOSCOW, clock, public_text as safe
from .source import EXAMS, SCHEDULE, check_url
from .store import Stale

LOGGER = logging.getLogger(__name__)
KINDS = {"exam":"Экзамен","credit":"Зачёт","seminar":"Семинар","lecture":"Лекция",
         "lab":"Лабораторная","practice":"Практическое занятие"}
CATEGORIES = {"special_seminar":"Спецсеминары","special_course":"Спецкурсы",
              "choices":"Альтернативные занятия","subgroups":"Подгруппы","all":"Все предметы",
              "hidden":"Исключённые"}


def revision(profile):
    return None if profile is None else tuple(profile[key] for key in ("gid","rev","catalog_rev"))


@dataclass
class Screen:
    text: str
    buttons: list
    expected: tuple | None = None


@dataclass
class Entry:
    uid: int
    expires: float
    actions: tuple
    expected: tuple | None
    message_id: int | None = None


class Buttons:
    def __init__(self):
        self.screens = OrderedDict()

    def add(self,uid,actions,expected):
        self.expire()
        while len(self.screens)>=2000:
            self.screens.popitem(last=False)
        nonce = secrets.token_urlsafe(16)
        self.screens[nonce] = Entry(uid,time.monotonic()+900,tuple(actions),expected)
        return nonce

    def expire(self):
        now = time.monotonic()
        while self.screens and next(iter(self.screens.values())).expires<=now:
            self.screens.popitem(last=False)

    def access(self,uid,message,data):
        self.expire()
        match = re.fullmatch(r"v1\.([A-Za-z0-9_-]{22})\.([0-9]{1,2})",data or "")
        if not match:
            raise Stale()
        nonce,index = match.groups()
        entry = self.screens.get(nonce)
        if entry is None or entry.uid!=uid or entry.message_id!=message or int(index)>=len(entry.actions):
            raise Stale()
        return nonce,entry.actions[int(index)],entry.expected

    def invalidate(self,uid,message=None):
        for nonce,entry in list(self.screens.items()):
            if entry.uid==uid and (message is None or message==entry.message_id):
                del self.screens[nonce]


class Rate:
    def __init__(self):
        self.users = OrderedDict()
        self.global_times = deque()

    def allow(self,uid):
        now = time.monotonic()
        while self.global_times and self.global_times[0]<=now-1:
            self.global_times.popleft()
        if len(self.global_times)>=40:
            return False
        times = self.users.get(uid,deque())
        while times and times[0]<=now-60:
            times.popleft()
        if len(times)>=30 or sum(t>now-5 for t in times)>=5:
            return False
        times.append(now)
        self.users[uid] = times
        self.users.move_to_end(uid)
        if len(self.users)>2000:
            self.users.popitem(last=False)
        self.global_times.append(now)
        return True


def btn(label,route,*args):
    return label,(route,*args)


class Screens:
    def __init__(self,call,status,contact):
        self.call,self.status,self.contact = call,status,contact

    async def open(self,uid,action):
        run = self.call
        profile = await run("profile",uid)
        expected = revision(profile)
        route,*args = action
        today = datetime.now(MOSCOW).date()
        if route=="privacy":
            return Screen("Бот хранит идентификатор личного чата, группу, фильтры, согласие и "
                          "состояние доставки. Сообщения передаются через Telegram. Профиль можно "
                          "удалить командой /delete. Неактивные профили удаляются через год. "
                          "Резервные копии хранятся до 7 дней. Контакт оператора · "+self.contact,
                          [[btn("‹ Назад","home")]],expected)
        if route in ("course","group","confirm_group") or not profile:
            groups = await run("available",today.isoformat())
            if route=="confirm_group":
                target = next((g for g in groups if g["id"]==args[0]),None)
                if target:
                    text = f"Выбрать {target['name']}?"
                    if profile:
                        text += " Настройки прежней группы сохранятся, уведомления выключатся."
                    return Screen(text,[[btn("Подтвердить","edit",("group",target["id"],target["catalog_rev"]),("home",))],
                                        [btn("‹ Назад","course")]],expected)
                route = "course"
            if route=="group":
                groups = [g for g in groups if g["course"]==args[0]]
                index = max(0,min(args[1] if len(args)>1 else 0,max(0,(len(groups)-1)//12)))
                rows = [[btn(g["name"],"confirm_group",g["id"])] for g in groups[index*12:index*12+12]]
                rows += [self.arrows(index,len(groups),12,lambda p:("group",args[0],p))]
                return Screen("Выберите группу" if rows[0] else "Нет доступных групп",
                              rows+[[btn("‹ К курсам","course")]],expected)
            courses = sorted({g["course"] for g in groups})
            rows = [[btn(f"{c} курс","group",c,0) for c in courses[i:i+4]] for i in range(0,len(courses),4)]
            if not rows:
                rows = [[btn("Обновить экран","course"),("Сайт МГУ",SCHEDULE)]]
            return Screen(("Здравствуйте! Покажу расписание МГУ в Сарове. Выберите курс." if courses
                           else "Ещё загружаем группы. Проверьте немного позже."),
                          rows+[[btn("Какие данные сохраняются","privacy")]],expected)
        if route=="home":
            return Screen(profile["name"]+" · Расписание\nУведомления "+
                          ("включены" if profile["notify"] else "выключены")+
                          ("\nОдно из уведомлений могло не дойти." if profile["uncertain"] else ""),
                          [[btn("Сегодня","day",0,0),btn("Завтра","day",1,0)],
                           [btn("Неделя","week",0,0),btn("Сессия","exams",0,0)],
                           [btn("Тонкая настройка","filters")],
                           [btn("Уведомления","notify"),btn("Профиль","profile")]],expected)
        if route in ("day","week","exams"):
            return await self.timetable(uid,route,args,today)
        if route in ("filters","category","subject"):
            return await self.filters(uid,route,args,today)
        if route in ("profile","notify","delete"):
            if route=="notify":
                desired = not profile["notify"]
                return Screen("Уведомления "+("включены" if not desired else "выключены")+
                              ". Сообщения приходят при изменении вашего расписания. "
                              "О первой публикации недели бот не рассылает сообщения.",
                              [[btn("Включить" if desired else "Выключить","edit",
                                    ("notify",None,desired),("notify",))],[btn("‹ Меню","home")]],expected)
            if route=="delete":
                return Screen("Удалить профиль, настройки и ожидающие уведомления?",
                              [[btn("Удалить профиль","edit",("delete",None,True),("home",))],
                               [btn("Отмена","profile")]],expected)
            return Screen(f"{profile['course']} курс · {profile['name']}",
                          [[btn("Изменить курс и группу","course")],[btn("Конфиденциальность","privacy")],
                           [btn("Удалить профиль","delete")],[btn("‹ Меню","home")]],expected)
        if route=="confirm":
            text,edit,back = args
            return Screen(text,[[btn("Подтвердить","edit",edit,back)],[("Отмена",back)]],expected)
        return await self.open(uid,("home",))

    @staticmethod
    def arrows(page,total,size,route):
        row = []
        if page>0:
            row.append(("‹ Предыдущая",route(page-1)))
        if (page+1)*size<total:
            row.append(("Следующая ›",route(page+1)))
        return row

    async def timetable(self,uid,route,args,today):
        offset,page = args
        monday = today-timedelta(days=today.weekday())
        if route=="week":
            lo = monday+timedelta(days=7*offset)
            hi = lo+timedelta(days=6)
        elif route=="exams":
            lo,hi = today,today+timedelta(days=120)
        else:
            lo = hi = today+timedelta(days=offset)
        profile, events, counts, coverage = await self.call("view",uid,lo.isoformat(),hi.isoformat(),route=="exams")
        by_day = defaultdict(list)
        for event in events:
            by_day[event["day"]].append(event)
        catalog = defaultdict(list)
        for row in coverage:
            catalog[row["day"]].append(row)
        descriptions = []
        title = profile["name"]+" · "+("Сессия" if route=="exams" else lo.strftime("%d.%m.%Y")+
                                      (("–"+hi.strftime("%d.%m")) if hi!=lo else ""))
        if route=="exams":
            descriptions.append("Проверяйте сведения о сессии по официальной ведомости.")
            days = sorted(by_day)
        else:
            days = [(lo+timedelta(days=i)).isoformat() for i in range((hi-lo).days+1)]
        for day in days:
            data = by_day[day]
            metadata = catalog[day]
            if not data:
                if counts[day]:
                    status = f"Скрыто фильтрами · {counts[day]}"
                elif any(c["source"]=="api" for c in metadata):
                    status = "В расписании занятий записей нет"
                elif self.status.get((profile["course"],day))=="unpublished":
                    status = "Расписание ещё не опубликовано"
                else:
                    status = "Нет проверенных данных"
                descriptions.append(day[8:]+"."+day[5:7]+" · "+status)
                continue
            descriptions.append(day[8:]+"."+day[5:7]+f" · занятий {len(data)}")
            for event in data:
                start,end = event["start_min"],event["end_min"]
                timing = "Уточните время" if start is None else clock(start)+("–"+clock(end) if end else "")
                details = " · ".join(filter(None,(KINDS.get(event["kind"],""),event["room"],
                    event["subgroup"],"Онлайн" if event["mode"]=="online" else
                    "В том числе онлайн" if event["mode"]=="mixed" else "",
                    "Ведомость" if event["source"]=="exam" else "")))
                descriptions.append(safe("\n".join(filter(None,(timing+" · "+event["title"], details,
                                                               event["teacher_text"],event["notes"])))))
        if not descriptions:
            descriptions.append("Нет проверенных записей")
        for source,label in (("api","Занятия"),("exam","Ведомость")):
            rows = [r for r in coverage if r["source"]==source]
            stamps = [r["checked_at"] for r in rows if r["checked_at"] is not None]
            if stamps:
                stamp = min(stamps)
                stale = (time.time()-stamp>7200 if source=="api" else time.time()-stamp>100800) or any(
                    r["status"]!="ok" for r in rows)
                descriptions.append(label+" · проверено "+datetime.fromtimestamp(stamp,MOSCOW).strftime(
                    "%d.%m в %H:%M МСК")+(" · данные могут устареть" if stale else ""))
        pages = paginate(descriptions)
        index = min(max(0,page),len(pages)-1)
        title += f" · {index+1}/{len(pages)}" if len(pages)>1 else ""
        rows = [self.arrows(index,len(pages),1,lambda n:(route,offset,n))]
        if route=="week":
            rows += [[button for button in (btn("‹ Неделя","week",offset-1,0) if offset>-1 else None,
                                            btn("Текущая","week",0,0),
                                            btn("Неделя ›","week",offset+1,0) if offset<4 else None) if button],
                     [btn(day,( "day"),(lo+timedelta(days=i)-today).days,0)
                      for i,day in enumerate(("Пн","Вт","Ср","Чт","Пт","Сб","Вс"))]]
        elif route=="day":
            rows.append([button for button in (btn("‹ День","day",offset-1,0) if offset>-14 else None,
                                               btn("Неделя","week",(lo-monday).days//7,0),
                                               btn("День ›","day",offset+1,0) if offset<34 else None) if button])
        links = set()
        for event in events:
            if event["source"]!="exam":
                continue
            url = json.loads(event["raw_json"]).get("document")
            if url:
                try:
                    links.add(check_url(url,pdf=True))
                except InvalidSource:
                    continue
        rows.extend([(f"Ведомость PDF · {index}",url)] for index,url in enumerate(sorted(links)[:2],1))
        rows += [[("Сайт МГУ",EXAMS if route=="exams" else SCHEDULE),btn("Исключённые","category","hidden",0)],
                 [btn("‹ Меню","home")]]
        return Screen(title+"\n\n"+pages[index],rows,revision(profile))

    async def filters(self,uid,route,args,today):
        profile,events,variants,rules = await self.call("catalog",uid,today.isoformat())
        expected = revision(profile)
        excluded,overrides = rules
        active = {e["variant"] for e in events}
        options = choices(events)
        evidence = {}
        for pair,(explanation,day) in options.items():
            for vid in pair:
                evidence.setdefault(vid,[]).append(explanation+" · "+day)
        visible_set = {v["id"] for v in variants if visible(
            {"variant":v["id"],"subject":v["subject"]},excluded,overrides)}
        if route=="filters":
            rows = [[btn(name,"category",key,0)] for key,name in CATEGORIES.items()]
            rows += [[btn("Сбросить фильтры","confirm","Сбросить все фильтры этой группы, включая архивные?",
                          ("reset",None,True),("filters",))],[btn("‹ Меню","home")]]
            return Screen("Тонкая настройка · "+profile["name"],rows,expected)
        if route=="subject":
            subject,page = args
            selected = [v for v in variants if v["subject"]==subject]
            if not selected:
                raise Stale()
            heading = selected[0]["display"]
            extra = "\nНовые варианты "+("выключены" if subject in excluded else "включены")
            back = ("category","all",0)
        else:
            cat,page = args
            subgroups = {e["variant"] for e in events if e["subgroup"]}
            selected = [v for v in variants if (
                cat=="hidden" and v["id"] not in visible_set or
                v["id"] in active and (cat=="all" or cat==v["family"] or
                    cat=="choices" and v["id"] in evidence or cat=="subgroups" and v["id"] in subgroups))]
            heading,extra,back = CATEGORIES[cat],"",("filters",)
        page = max(0,min(page,max(0,(len(selected)-1)//5)))
        rows = []
        descriptions = []
        for index,v in enumerate(selected[page*5:page*5+5],page*5+1):
            vid = v["id"]
            enabled = vid in visible_set
            label = v["display"] + (" · "+v["label"] if v["label"] else "")
            descriptions.append(f"{index}. "+shorten(safe(label),460) +
                                (" · Сейчас нет в расписании" if vid not in active else "") +
                                (" · "+evidence[vid][0] if route=="category" and args[0]=="choices" else "") +
                                (" · Исключён предмет" if not enabled and v["subject"] in excluded and
                                 vid not in overrides else ""))
            flag = "☑" if enabled else "☐"
            refresh = (route,*args[:-1],page)
            rows.append([btn(f"{flag} {index} · "+shorten(safe(label),37),"edit",
                             ("branches",(vid,),not enabled),refresh)])
            if route=="category" and args[0]=="all":
                rows[-1].append(btn("Предмет","subject",v["subject"],0))
        rows += [self.arrows(page,len(selected),5,lambda p:(route,*args[:-1],p))]
        local_back = (route,*args[:-1],page)
        if route=="subject":
            rows += [[btn(name,"confirm",name+"? Настройки отдельных вариантов сбросятся.",
                          ("subject",subject,value),local_back)] for name,value in
                      (("Включить предмет целиком",True),("Исключить предмет целиком",False))]
        elif args[0]!="hidden" and selected:
            targets = tuple(v["id"] for v in selected if v["id"] in active)
            rows += [[btn(name,"confirm",f"{name} · {len(targets)} текущих вариантов? "
                          "Новые варианты следуют правилам предметов.",
                          ("branches",targets,value),local_back) for name,value in
                      (("Включить все",True),("Исключить все",False))]]
        rows.append([("‹ Назад",back)])
        return Screen(shorten(safe(heading),140)+extra+"\n\n"+("\n".join(descriptions) or
                      "Нет вариантов в этой категории"),rows,expected)


def paginate(cards):
    pages,buffer = [],""
    for card in cards or ["Нет проверенных записей"]:
        while text_length(card)>2950:
            part = shorten(card,2950)[:-1]
            if buffer:
                pages.append(buffer)
                buffer = ""
            pages.append(part)
            card = card[len(part):]
        if text_length(buffer+"\n\n"+card)>3100:
            pages.append(buffer)
            buffer = ""
        buffer = (buffer+"\n\n"+card).strip()
    if buffer:
        pages.append(buffer)
    return pages or ["Нет проверенных записей"]


class Controller:
    COMMANDS = {"/start":("home",),"/help":("home",),"/today":("day",0,0),
                "/tomorrow":("day",1,0),"/week":("week",0,0),"/filters":("filters",),
                "/settings":("profile",),"/privacy":("privacy",),"/delete":("delete",)}

    def __init__(self,bot,screens,can_write,allowed_user_ids=None,pilot_username=None):
        self.bot,self.screens,self.can_write = bot,screens,can_write
        self.allowed_user_ids = allowed_user_ids
        self.pilot_username = pilot_username
        self.buttons,self.rate = Buttons(),Rate()

    async def display(self,uid,screen,query=None):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
        from telegram.error import BadRequest
        actions = [action for row in screen.buttons for _,action in row if isinstance(action,tuple)]
        nonce = self.buttons.add(uid,actions,screen.expected)
        count = iter(range(len(actions)))
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(safe(label),
            **({"callback_data":f"v1.{nonce}.{next(count)}"} if isinstance(action,tuple) else
               {"url":action})) for label,action in row] for row in screen.buttons if row])
        kwargs = {"text":shorten(safe(screen.text),3500),"reply_markup":keyboard,
                  "link_preview_options":LinkPreviewOptions(is_disabled=True)}
        if query is not None:
            try:
                await query.edit_message_text(**kwargs)
                ident = query.message.message_id
            except BadRequest:
                ident = (await self.bot.send_message(uid,**kwargs)).message_id
        else:
            ident = (await self.bot.send_message(uid,**kwargs)).message_id
        self.buttons.screens[nonce].message_id = ident

    async def handle(self,update):
        from telegram import Message
        from telegram.error import BadRequest
        user,chat = update.effective_user,update.effective_chat
        query = update.callback_query
        if not user or not chat or chat.type!="private" or user.id!=chat.id or user.is_bot or (
                query and not isinstance(query.message,Message)):
            if query:
                try:
                    await query.answer()
                except BadRequest:
                    pass
            return
        uid = user.id
        if self.allowed_user_ids is not None and uid not in self.allowed_user_ids:
            if self.pilot_username is None:
                return
            claimed = await self.screens.call("pilot_uid")
            if claimed != uid:
                message = update.message
                if (claimed is not None or not message or not message.text or
                        not re.fullmatch(r"/start(?: [a-f0-9]{8})?",message.text) or
                        (user.username or "").casefold()!=self.pilot_username or not self.can_write()
                        or not await self.screens.call("claim_pilot",uid)):
                    return
        if not self.rate.allow(uid):
            if query:
                try:
                    await query.answer("Слишком часто. Попробуйте чуть позже.")
                except BadRequest:
                    pass
            return
        try:
            if query:
                await query.answer()
                _,action,expected = self.buttons.access(uid,query.message.message_id,query.data)
                if revision(await self.screens.call("profile",uid))!=expected:
                    raise Stale()
                if action[0]=="edit":
                    if not self.can_write():
                        return await self.display(uid,Screen("Настройки временно недоступны. Откройте /start позже.",[]))
                    edit,action = action[1:]
                    changed = await self.screens.call("edit",uid,expected,edit,update.update_id,int(time.time()))
                    self.buttons.invalidate(uid)
                    if changed and edit[0]=="delete":
                        return await self.display(uid,Screen("Профиль удалён. /start для новой регистрации.",[]),query)
                    screen = await self.screens.open(uid,action)
                    if changed and edit[0]!="group":
                        screen.text += "\nНастройки сохранены. Ожидающие уведомления сброшены."
                    return await self.display(uid,screen,query)
                self.buttons.invalidate(uid,query.message.message_id)
            else:
                message = update.message
                if not message or not message.text or len(message.text)>256:
                    return
                command = message.text.split()[0].split("@")[0]
                action = self.COMMANDS.get(command,("home",))
                if self.can_write():
                    await self.screens.call("touch",uid,int(time.time()))
                    if command=="/start":
                        profile = await self.screens.call("profile",uid)
                        if profile and profile["blocked"]:
                            await self.screens.call("edit",uid,revision(profile),("unblock",None,None),
                                                    update.update_id,int(time.time()))
            return await self.display(uid,await self.screens.open(uid,action),query)
        except (Stale,BadRequest):
            screen = await self.screens.open(uid,("home",))
            screen.text = "Экран обновился. Проверьте выбор.\n\n"+screen.text
            return await self.display(uid,screen)
