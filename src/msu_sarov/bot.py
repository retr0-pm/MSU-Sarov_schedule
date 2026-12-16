from __future__ import annotations

import logging
import re
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .catalog import choices
from .diff import visible
from .model import InvalidSource, MOSCOW, public_text as safe
from .presentation import (
    MESSAGE_BUDGET, RULE_LABELS, SEASONS, WEEKDAYS, Rich, bold, date_label,
    freshness, italic, join, month_label, pair_count, panel, range_label, rich,
    shorten, timetable_blocks, timetable_page,
)
from .source import EXAMS, SCHEDULE, check_url
from .store import Stale

LOGGER = logging.getLogger(__name__)
CATEGORIES = {"special_seminar":"Спецсеминары","special_course":"Спецкурсы",
              "choices":"Альтернативные занятия","subgroups":"Подгруппы","all":"Все предметы",
              "hidden":"Исключённые"}


def revision(profile):
    return None if profile is None else tuple(profile[key] for key in ("gid","rev","catalog_rev"))


@dataclass
class Screen:
    text: Rich | str
    buttons: list
    expected: tuple | None = None

    def __post_init__(self):
        if isinstance(self.text,str):
            self.text = rich(self.text)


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
    def __init__(self,call,status,contact,pdf_links=None):
        self.call,self.status,self.contact = call,status,contact
        self.pdf_links = {} if pdf_links is None else pdf_links

    async def open(self,uid,action):
        run = self.call
        profile = await run("profile",uid)
        expected = revision(profile)
        route,*args = action
        today = datetime.now(MOSCOW).date()
        if route=="privacy":
            text = panel("🔒 Конфиденциальность",
                         rich("Бот хранит ID личного чата, группу, фильтры, подписку и статус доставки."),
                         rich("Сообщения передаются через Telegram. Удалить профиль можно командой /delete."),
                         italic("Неактивные профили удаляются через год. Резервные копии хранятся до 7 дней."),
                         rich("Контакт · ",self.contact))
            return Screen(text,[[btn("‹ Назад","home")]],expected)
        if route in ("course","group","confirm_group") or not profile:
            return await self.enrollment(profile,expected,route,args,today)
        if route=="home":
            heading = join((bold("📚 Расписание МГУ в Сарове"),
                            italic(f"{profile['name']} · {profile['course']} курс")))
            alerts = "🔔 Уведомления включены" if profile["notify"] else "🔕 Уведомления выключены"
            lines = [heading,italic(alerts)]
            if profile["uncertain"]:
                lines.append(italic("Одно из уведомлений могло не дойти."))
            return Screen(join(lines,"\n\n"),
                          [[btn("Сегодня","day",0,0),btn("Завтра","day",1,0)],
                           [btn("Неделя","week",0,0),btn("🎓 Сессия","exams",0,0)],
                           [btn("Тонкая настройка","filters"),btn("Оформление","format")],
                           [btn("Уведомления","notify"),btn("Профиль","profile")]],expected)
        if route in ("day","week","exams"):
            return await self.timetable(uid,route,args,today)
        if route in ("filters","category","subject"):
            return await self.filters(uid,route,args,today)
        if route in ("profile","notify","delete","format"):
            return self.settings(profile,expected,route)
        if route=="confirm":
            description,edit,back = args
            return Screen(panel("Подтверждение",rich(description)),
                          [[btn("Подтвердить","edit",edit,back)],[("‹ Отмена",back)]],expected)
        return await self.open(uid,("home",))

    async def enrollment(self,profile,expected,route,args,today):
        groups = await self.call("available",today.isoformat())
        if route=="confirm_group":
            target = next((g for g in groups if g["id"]==args[0]),None)
            if target:
                note = italic("Фильтры прежней группы сохранятся. Уведомления для новой группы будут выключены.") if profile else Rich()
                return Screen(panel(f"🎓 Выбрать {target['name']}?",note),
                              [[btn("Подтвердить","edit",("group",target["id"],target["catalog_rev"]),("home",))],
                               [btn("‹ Назад","group",target["course"],0)]],expected)
        if route=="group":
            course = args[0]
            options = [g for g in groups if g["course"]==course]
            index = max(0,min(args[1] if len(args)>1 else 0,max(0,(len(options)-1)//12)))
            options_page = options[index*12:index*12+12]
            buttons = [btn(g["name"],"confirm_group",g["id"]) for g in options_page]
            rows = [buttons[i:i+2] for i in range(0,len(buttons),2)]
            rows.extend([self.arrows(index,len(options),12,lambda p:("group",course,p)),
                         [btn("‹ К курсам","course")]])
            description = "Выберите учебную группу" if options else "Список групп пока недоступен."
            return Screen(panel(f"🎓 {course} курс",italic(description)),rows,expected)
        courses = sorted({g["course"] for g in groups})
        rows = [[btn(f"{c} курс","group",c,0) for c in courses[i:i+4]] for i in range(0,len(courses),4)]
        if courses:
            text = panel("📚 Расписание МГУ в Сарове",rich("Выберите курс, затем учебную группу."))
        else:
            text = panel("📚 Расписание МГУ в Сарове",italic("Расписание ещё загружается. Загляните чуть позже."))
            rows = [[btn("Проверить снова","course"),("Сайт МГУ",SCHEDULE)]]
        return Screen(text, rows+[[btn("Конфиденциальность","privacy")]],expected)

    @staticmethod
    def settings(profile,expected,route):
        if route=="notify":
            enabled = bool(profile["notify"])
            text = panel("🔔 Уведомления",italic("Включены" if enabled else "Выключены"),
                         rich("Сообщу об изменениях, которые затронули ваши занятия."))
            return Screen(text,[[btn("Выключить" if enabled else "Включить","edit",
                                     ("notify",None,not enabled),("notify",))],
                                [btn("‹ Меню","home")]],expected)
        if route=="format":
            current = profile["display_mode"]
            rows = [[btn(("✓ " if mode==current else "")+label,"edit",("format",None,mode),("format",))]
                    for mode,label in RULE_LABELS.items()]
            rows.append([btn("‹ Меню","home")])
            text = panel("🎛 Оформление",
                         rich(bold("Компактный")," · соседние пары одной дисциплины собраны в карточку."),
                         rich(bold("Подробный")," · отдельная карточка для каждой пары."))
            return Screen(text,rows,expected)
        if route=="delete":
            return Screen(panel("Удалить профиль?",rich("Группа, фильтры и настройки будут удалены.")),
                          [[btn("Удалить профиль","edit",("delete",None,True),("home",))],
                           [btn("‹ Отмена","profile")]],expected)
        return Screen(panel("👤 Профиль",bold(profile["name"]),italic(f"{profile['course']} курс")),
                      [[btn("Изменить курс и группу","course")],[btn("Оформление","format")],
                       [btn("Конфиденциальность","privacy")],[btn("Удалить профиль","delete")],
                       [btn("‹ Меню","home")]],expected)

    @staticmethod
    def arrows(page,total,size,route):
        row = []
        if page>0:
            row.append(("‹ Страница",route(page-1)))
        if (page+1)*size<total:
            row.append(("Страница ›",route(page+1)))
        return row

    async def timetable(self,uid,route,args,today):
        anchor,page = args
        monday = today-timedelta(days=today.weekday())
        session = route=="exams"
        if session:
            lo,hi = today,today+timedelta(days=120)
        elif route=="week":
            lo = date.fromisoformat(anchor) if isinstance(anchor,str) else monday+timedelta(weeks=anchor)
            hi = lo+timedelta(days=6)
        else:
            lo = hi = date.fromisoformat(anchor) if isinstance(anchor,str) else today+timedelta(days=anchor)
        profile,events,counts,coverage = await self.call("view",uid,lo.isoformat(),hi.isoformat(),session)
        visible_days = {e["day"] for e in events}
        api_days = {r["day"] for r in coverage if r["source"]=="api"}
        days = sorted(visible_days|set(counts)) if session else [
            (lo+timedelta(days=n)).isoformat() for n in range((hi-lo).days+1)]
        states = {}
        for day in days:
            if day in visible_days:
                continue
            if counts[day]:
                states[day] = "Занятия скрыты вашими фильтрами."
            elif day in api_days:
                states[day] = "Пар нет."
            elif self.status.get((profile["course"],day))=="unpublished":
                states[day] = "Расписание ещё не опубликовано."
            else:
                states[day] = "Расписание на эту дату недоступно."

        documents = await self.call("exam_documents",profile["gid"],lo.isoformat(),hi.isoformat()) if session else []
        if session:
            seasons = {d["scope"].split(":",1)[0] for d in documents}
            title = SEASONS.get(next(iter(seasons)),"Сессия") if len(seasons)==1 else "Сессия"
            months = sorted({date.fromisoformat(day).replace(day=1) for day in days})
            term = month_label(months[0]) if months else ""
            if len(months)>1:
                term += " — "+month_label(months[-1])
            heading = bold("🎓 "+title)
            subtitle = " · ".join(filter(None,(profile["name"],term)))
        else:
            heading = bold(f"📅 {range_label(lo,hi)}" if route=="week" else
                           f"📅 {WEEKDAYS[lo.weekday()]}, {date_label(lo)}")
            pairs = len({(e["day"],e["slot"]) for e in events if
                         e["slot"] is not None and e["family"]!="notice"})
            subtitle = profile["name"] + (f" · {pair_count(pairs)}" if pairs else "")
        blocks = timetable_blocks(events,days,states,profile["display_mode"]=="compact",
                                  route!="day",session)
        if session and not blocks:
            blocks.append(italic("На ближайшие даты сведений о сессии пока нет."))
        now = datetime.now(MOSCOW)
        if session:
            rendered = {(e["day"], e["source"]) for e in events}
            coverage = [row for row in coverage if row["source"] == "exam" or row["status"] in ("error", "pending", "quarantine")
                        or (row["day"], row["source"]) in rendered]
        footer = freshness(coverage, now)
        if session:
            api_warning = Rich()
            if self.status.get((profile["course"], None)) == "error" and not any(
                    row["source"] == "api" and row["status"] == "error" for row in coverage):
                api_warning = italic("🟠 Зачёты и консультации из расписания МГУ могут быть неполными.")
            footer = join((italic("ℹ️ Сверяйте даты и время с официальной ведомостью."),api_warning,footer))
        text,index,total = timetable_page(join((heading,italic(subtitle))),blocks,footer,page)
        selected = lo.isoformat() if not session else 0
        rows = [self.arrows(index,total,1,lambda n:(route,selected,n))]
        if route=="week":
            nav = []
            if lo>monday-timedelta(days=7):
                nav.append(btn("‹ Неделя","week",(lo-timedelta(days=7)).isoformat(),0))
            if lo!=monday:
                nav.append(btn("Текущая","week",0,0))
            if lo<monday+timedelta(weeks=4):
                nav.append(btn("Неделя ›","week",(lo+timedelta(days=7)).isoformat(),0))
            rows += [nav,[btn(day,"day",days[n],0) for n,day in enumerate(("Пн","Вт","Ср","Чт","Пт","Сб","Вс"))]]
        elif route=="day":
            nav = []
            if lo>today-timedelta(days=14):
                nav.append(btn("‹ День","day",(lo-timedelta(days=1)).isoformat(),0))
            nav.append(btn("Неделя","week",(lo-timedelta(days=lo.weekday())).isoformat(),0))
            if lo<today+timedelta(days=34):
                nav.append(btn("День ›","day",(lo+timedelta(days=1)).isoformat(),0))
            rows.append(nav)
        links = []
        for record in documents:
            if record["url"]:
                try:
                    url = check_url(record["url"],pdf=True)
                except InvalidSource:
                    continue
                if url not in links:
                    links.append(url)
        for i,url in enumerate(links[:4],1):
            rows.append([("📄 Открыть PDF" if len(links)==1 else f"📄 Ведомость {i} (PDF)",url)])
        if session and self.pdf_links:
            listed = [url for url in self.pdf_links.get(profile["course"], ()) if url not in links]
            for i, url in enumerate(listed[:4], 1):
                try:
                    url = check_url(url, pdf=True)
                except InvalidSource:
                    continue
                rows.append([(f"📄 PDF курса {i}" if len(listed)>1 else "📄 PDF курса", url)])
        rows.append([("Сайт МГУ",EXAMS if session else SCHEDULE),btn("Исключённые","category","hidden",0)])
        rows.append([btn("‹ Меню","home")])
        return Screen(text,rows,revision(profile))

    async def filters(self,uid,route,args,today):
        profile,events,variants,rules = await self.call("catalog",uid,today.isoformat())
        expected = revision(profile)
        excluded,overrides = rules
        active = {e["variant"] for e in events}
        options = choices(events)
        evidence = {}
        for pair,(explanation,day) in options.items():
            for vid in pair:
                evidence.setdefault(vid,[]).append(explanation+" · "+date_label(date.fromisoformat(day)))
        visible_set = {v["id"] for v in variants if visible(
            {"variant":v["id"],"subject":v["subject"]},excluded,overrides)}
        if route=="filters":
            rows = [[btn(name,"category",key,0)] for key,name in CATEGORIES.items()]
            rows += [[btn("Сбросить фильтры","confirm","Показать все занятия и удалить исключения этой группы?",
                          ("reset",None,True),("filters",))],[btn("‹ Меню","home")]]
            text = panel("🎛 Тонкая настройка",italic(profile["name"]),
                         rich("☑ В расписании   ☐ Скрыто"))
            return Screen(text,rows,expected)
        if route=="subject":
            subject,page = args
            selected = [v for v in variants if v["subject"]==subject]
            if not selected:
                raise Stale()
            heading = selected[0]["display"]
            extra = italic("Новые варианты скрываются." if subject in excluded else "Новые варианты видны.")
            back = ("category","all",0)
        else:
            cat,page = args
            subgroups = {e["variant"] for e in events if e["subgroup"]}
            selected = [v for v in variants if (
                cat=="hidden" and v["id"] not in visible_set or
                v["id"] in active and (cat=="all" or cat==v["family"] or
                    cat=="choices" and v["id"] in evidence or cat=="subgroups" and v["id"] in subgroups))]
            heading,extra,back = CATEGORIES[cat],italic(profile["name"]),("filters",)
        page = max(0,min(page,max(0,(len(selected)-1)//5)))
        rows = []
        descriptions = []
        for index,v in enumerate(selected[page*5:page*5+5],page*5+1):
            vid = v["id"]
            enabled = vid in visible_set
            label = v["display"] + (" · "+v["label"] if v["label"] else "")
            flag = "☑" if enabled else "☐"
            details = []
            if vid not in active:
                details.append("Сейчас нет в расписании")
            if route=="category" and args[0]=="choices":
                details.append(evidence[vid][0])
            if not enabled and v["subject"] in excluded and vid not in overrides:
                details.append("Весь предмет скрыт")
            descriptions.append(join((rich(f"{flag} {index} · ",bold(shorten(label,480))),
                                      italic(" · ".join(details)))))
            refresh = (route,*args[:-1],page)
            rows.append([btn(f"{flag} {index} · "+shorten(safe(label),37),"edit",
                             ("branches",(vid,),not enabled),refresh)])
            if route=="category" and args[0]=="all":
                rows[-1].append(btn("Предмет","subject",v["subject"],0))
        rows += [self.arrows(page,len(selected),5,lambda p:(route,*args[:-1],p))]
        local_back = (route,*args[:-1],page)
        if route=="subject":
            rows += [[btn(name,"confirm",question,("subject",subject,value),local_back)]
                     for name,question,value in (("Показать предмет","Показать все варианты предмета?",True),
                                                 ("Скрыть предмет","Скрыть все варианты предмета?",False))]
        elif args[0]!="hidden" and selected:
            targets = tuple(v["id"] for v in selected if v["id"] in active)
            if targets:
                rows += [[btn(name,"confirm",f"{name} · {len(targets)} текущих вариантов? "
                              "Новые варианты следуют правилам предметов.",
                              ("branches",targets,value),local_back) for name,value in
                          (("Показать все",True),("Скрыть все",False))]]
        rows.append([("‹ Назад",back)])
        page_count = (len(selected)+4)//5
        paging = italic(f"Страница {page+1} из {page_count}") if page_count>1 else Rich()
        text = panel(shorten(heading,140),extra,paging,
                     join(descriptions,"\n\n") if descriptions else italic("В этой категории пока ничего нет."))
        return Screen(text,rows,expected)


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
        from telegram.constants import ParseMode
        from telegram.error import BadRequest
        actions = [action for row in screen.buttons for _,action in row if isinstance(action,tuple)]
        nonce = self.buttons.add(uid,actions,screen.expected)
        entry = self.buttons.screens[nonce]
        count = iter(range(len(actions)))
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(safe(label),
            **({"callback_data":f"v1.{nonce}.{next(count)}"} if isinstance(action,tuple) else
               {"url":action})) for label,action in row] for row in screen.buttons if row])
        kwargs = {"text":screen.text.clip(MESSAGE_BUDGET).html(),"parse_mode":ParseMode.HTML,
                  "reply_markup":keyboard,
                  "link_preview_options":LinkPreviewOptions(is_disabled=True)}
        if query is not None:
            try:
                await query.edit_message_text(**kwargs)
                ident = query.message.message_id
            except BadRequest:
                ident = (await self.bot.send_message(uid,**kwargs)).message_id
        else:
            ident = (await self.bot.send_message(uid,**kwargs)).message_id
        entry.message_id = ident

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
                if self.can_write():
                    await self.screens.call("touch", uid, int(time.time()))
                if action[0]=="edit":
                    if not self.can_write():
                        return await self.display(uid,Screen(panel("Настройки временно недоступны",
                           italic("Попробуйте чуть позже.")),[[btn("‹ Меню","home")]],expected),query)
                    edit,action = action[1:]
                    changed = await self.screens.call("edit",uid,expected,edit,update.update_id,int(time.time()))
                    self.buttons.invalidate(uid)
                    if changed and edit[0]=="delete":
                        return await self.display(uid,Screen(panel("Профиль удалён",
                           italic("Нажмите /start, чтобы зарегистрироваться заново.")),[]),query)
                    screen = await self.screens.open(uid,action)
                    if changed and edit[0] not in ("group","format"):
                        screen.text = join((screen.text,italic("Сохранено")), "\n\n")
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
            screen.text = join((italic("Эта кнопка устарела. Выберите действие в меню."),screen.text),"\n\n")
            return await self.display(uid,screen,query)
