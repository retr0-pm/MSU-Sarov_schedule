from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import activity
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
from .sheets import sheet_data
from .table_cache import RenderError, TableCache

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
    photo: bytes | None = None
    filename: str = ""
    protected: bool = False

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
    def __init__(self,call,status,contact,pdf_links=None,stats_admin_id=None):
        self.call,self.status,self.contact = call,status,contact
        self.pdf_links = {} if pdf_links is None else pdf_links
        self.cache = TableCache()
        self.stats_admin_id = stats_admin_id

    async def open(self,uid,action,*,overload=False):
        run = self.call
        profile = await run("profile",uid)
        expected = revision(profile)
        route,*args = action
        today = datetime.now(MOSCOW).date()
        if route=="stats":
            if self.stats_admin_id is None or uid!=self.stats_admin_id:
                raise Stale()
            return await self.statistics(expected,*args)
        if route=="help":
            return self.help_screen(profile)
        if route=="privacy":
            usage = rich("За 30 дней храним число обращений по дням для каждого профиля. "
                         "Запросы по разделам считаем без привязки к профилю. "
                         "Тексты сообщений не сохраняем. Зачёт включён по умолчанию. "
                         "Баллы и ссылку на профиль видит только администратор. "
                         "Выйти можно в разделе «Учёт активности».") if self.stats_admin_id else Rich()
            text = panel("🔒 Конфиденциальность",
                         rich("Бот хранит ID личного чата, группу, фильтры, подписку и статус доставки."),
                         usage,
                         rich("Сообщения передаются через Telegram. Удалить профиль можно командой /delete."),
                         italic("Неактивные профили удаляются через год. Резервные копии хранятся до 7 дней."),
                         rich("Контакт · ",self.contact))
            rows = [[btn("Учёт активности","activity")]] if self.stats_admin_id and profile else []
            return Screen(text,rows+[[btn("‹ Назад","home")]],expected)
        if route in ("course","group","confirm_group") or not profile:
            return await self.enrollment(profile,expected,route,args,today)
        if route=="home":
            heading = join((bold("📚 Расписание МГУ в Сарове"),
                            italic(f"{profile['name']} · {profile['course']} курс")))
            alerts = "🔔 Уведомления включены" if profile["notify"] else "🔕 Уведомления выключены"
            lines = [heading,italic(alerts)]
            if self.stats_admin_id:
                if profile["activity"]=="awards":
                    lines.append(italic("Зачёт включён. Баллы и ссылку на профиль видит только администратор. "
                                        "Выйти можно в «Профиле» → «Учёт активности»."))
                else:
                    lines.append(italic("Зачёт выключен. Настройки — в «Профиле» → «Учёт активности»."))
            if profile["uncertain"]:
                lines.append(italic("Одно из уведомлений могло не дойти."))
            return Screen(join(lines,"\n\n"),
                          [[btn("Сегодня","day",0,0),btn("Завтра","day",1,0)],
                           [btn("Неделя","week",0,0),btn("🎓 Сессия","exams",0,0)],
                           [btn("Тонкая настройка","filters"),btn("Оформление","format")],
                           [btn("Уведомления","notify"),btn("Профиль","profile")],
                           [btn("❓ Помощь","help")]],expected)
        if route == "sheet":
            if overload:
                return await self.table(uid,today,*args[:3],text_page=0)
            return await self.table(uid,today,*args)
        if route in ("day","week","exams"):
            if profile["display_mode"] == "table":
                anchor = args[0]
                if isinstance(anchor,str):
                    selected = anchor
                else:
                    selected = (today+timedelta(days=anchor*(7 if route=="week" else 1))).isoformat()
                return await self.table(uid,today,route,selected,text_page=0 if overload else None)
            return await self.timetable(uid,route,args,today)
        if route in ("filters","category","subject"):
            return await self.filters(uid,route,args,today)
        if route=="activity" and self.stats_admin_id:
            return self.participation(profile)
        if route in ("profile","notify","delete","format"):
            screen = self.settings(profile,expected,route)
            if route=="profile" and self.stats_admin_id:
                screen.buttons.insert(1,[btn("Учёт активности","activity")])
            return screen
        if route=="confirm":
            description,edit,back = args
            return Screen(panel("Подтверждение",rich(description)),
                          [[btn("Подтвердить","edit",edit,back)],[("‹ Отмена",back)]],expected)
        return await self.open(uid,("home",))

    @staticmethod
    def participation(profile):
        state = profile["activity"]
        options = {"awards":"Участвовать в зачёте","summary":"Только сводка","off":"Отключить и удалить"}
        text = panel("Учёт активности",
            rich("Для улучшения бота считаем обращения за последние 30 дней. "
                 "В сводке администратор видит общие цифры без списка пользователей."),
            rich(bold("Зачёт включён по умолчанию"),"\nЗа день с запросом расписания — один балл. "
                 "Только администратор видит баллы участников и ссылки на их профили Telegram."),
            rich("«Только сводка» обнулит баллы. Отключение удалит личные счётчики. "
                 "Общие числа по разделам и уже отправленные отчёты останутся."),
            italic("Выбор не влияет на расписание и уведомления."))
        rows = [[btn(("✓ " if value==state else "")+label,"edit",("activity",state,value),("activity",))]
                for value,label in options.items()]
        return Screen(text,rows+[[btn("‹ Профиль","profile")]],revision(profile))

    async def statistics(self,expected,days=7,page=None):
        result = await self.call(activity.report,int(time.time()),days,page)
        label = activity.PERIODS[days]
        if page is not None:
            lines = [bold(f"Зачёт · {label}"),italic("Один балл за день с запросом расписания. "
                     "При равных баллах место общее. Нажмите на участника, чтобы открыть профиль.")]
            rows = []
            for index,item in enumerate(result[:activity.PAGE],page*activity.PAGE+1):
                rows.append([(f"Участник {index} · баллы {item['points']}",f"tg://user?id={item['uid']}")])
            if not rows:
                lines.append(rich("За этот период участников с баллами нет."))
            rows += [self.arrows(page,page*activity.PAGE+len(result),activity.PAGE,
                                 lambda n:("stats",days,n)),[btn("‹ К сводке","stats",days)]]
            return Screen(join(lines,"\n\n"),rows,expected,protected=True)
        lines = [bold(f"📊 Статистика · {label}"),
                 rich(bold(f"Пользовались ботом — {result['active']}"),
                      f"\nИз них запрашивали расписание — {result['readers']}")]
        if days>1:
            lines.append(rich(bold("Возвращались в другие дни"),
                              f"\nК боту — {result['returning']}"
                              f"\nК расписанию — {result['repeat_readers']}"))
        lines.append(rich(f"Обращений — {result['requests']}\nИз них к расписанию — {result['schedule']}"))
        if result["features"]:
            lines.append(rich(bold("Все обращения по разделам"),"\n",
                "\n".join(f"{activity.SECTIONS[r['feature']]} · {r['n']}" for r in result["features"])))
        if result["daily"]:
            lines.append(rich(bold("По дням · люди / расписание / запросы"),"\n",
                "\n".join(f"{date.fromisoformat(r['day']):%d.%m} · {r['active']} / {r['readers']} / {r['requests']}"
                          for r in result["daily"])))
        lines.append(rich(f"Профилей сейчас — {result['profiles']}\nПодписки — {result['subscribed']} · "
                          f"блокировки — {result['blocked']}"))
        lines.append(italic("Каждый человек учитывается один раз за период. По Москве, включая сегодня. "
                            "Регистрация, меню и /stats не считаются. "
                            "В суммах по разделам остаются обращения удалённых профилей."))
        rows = [[btn(("✓ " if n==days else "")+title,"stats",n) for n,title in activity.PERIODS.items()],
                [btn("Участники зачёта","stats",days,0)],[btn("‹ Меню","home")]]
        return Screen(join(lines,"\n\n"),rows,expected,protected=True)

    async def enrollment(self,profile,expected,route,args,today):
        groups = await self.call("available",today.isoformat())
        if route=="confirm_group":
            target = next((g for g in groups if g["id"]==args[0]),None)
            if target:
                note = italic("Фильтры прежней группы сохранятся. Уведомления для новой группы будут выключены.") if profile else Rich()
                if not profile and self.stats_admin_id:
                    note = italic("Зачёт активности включён по умолчанию. Баллы и ссылку на профиль "
                                  "видит только администратор. Отключить можно в «Профиле» → «Учёт активности».")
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
        return Screen(text, rows+[[btn("❓ Помощь","help"),btn("Конфиденциальность","privacy")]],expected)

    @staticmethod
    def help_screen(profile):
        if not profile:
            return Screen(panel("❓ Как посмотреть расписание",
                rich("Нажмите «Выбрать курс», выберите группу и подтвердите выбор."),
                rich("Сразу будут видны все пары группы. Ненужные подгруппы и спецсеминары "
                     "можно скрыть в «Тонкой настройке»."),
                rich("В «Оформлении» можно выбрать текст или таблицу. "
                     "Уведомления об изменениях включаются отдельно."),
                italic("Время московское. /start вернёт к выбору курса.")),
                [[btn("Выбрать курс","course")],[btn("Конфиденциальность","privacy")]])
        text = panel("❓ Как пользоваться ботом",
            rich(bold(profile["name"]), " · время московское\n",
                 "/today — сегодня · /tomorrow — завтра\n/week — неделя с выбором дня"),
            rich(bold("Нужна таблица?"), " Откройте «Оформление» → «Таблица». "
                 "«Скачать оригинал» выдаст PNG без сжатия. "
                 "«Общее расписание курса» покажет все группы без фильтров."),
            rich(bold("Лишняя пара?"), " В /filters нажмите ☑, чтобы скрыть вариант. "
                 "Чтобы вернуть его, откройте «Исключённые» и нажмите ☐."),
            rich(bold("Уведомления "), "включены" if profile["notify"] else "выключены",
                 ". Кнопка ниже открывает настройки оповещений о ваших парах."),
            rich("/settings — сменить курс или группу\n/start — главное меню · /help — помощь"),
            italic("Если кнопка устарела, откройте /start. Настройки сохранятся."))
        return Screen(text,[[btn("Сегодня","day",0,0),btn("🎓 Сессия","exams",0,0)],
                            [btn("Тонкая настройка","filters"),btn("Оформление","format")],
                            [btn("Уведомления","notify"),btn("Профиль","profile")],
                            [btn("Главное меню","home")]],revision(profile))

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
                         rich(bold("Подробный")," · отдельная карточка для каждой пары."),
                         rich(bold("Таблица")," · PNG вашей группы с фильтрами или всего курса без фильтров."))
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
        rows.extend(self.sources(documents,session,profile))
        rows.append([btn("‹ Меню","home")])
        return Screen(text,rows,revision(profile))

    def sources(self,documents,session,profile):
        rows = []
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
        return rows

    async def table(self,uid,today,route,day,course=False,page=0,text_page=None):
        session = route=="exams"
        selected = date.fromisoformat(day)
        hi = (selected+timedelta(days=120)).isoformat() if session else day
        profile,columns,slots,coverage,docs = await self.call("sheet",uid,day,hi,session,course)
        who = f"{profile['course']} курс · без фильтров" if course else profile["name"]
        title = "Сессия" if session else f"{WEEKDAYS[selected.weekday()]}, {selected:%d.%m.%Y}"
        heading = bold(f"{title} · {who}")
        rows = []
        def jump(label, target, mode=route):
            return btn(label,"sheet",mode,target.isoformat(),course)
        if not session:
            prev, nxt = selected-timedelta(days=1), selected+timedelta(days=1)
            nav = []
            if prev>=today-timedelta(days=14):
                nav.append(jump("‹ Предыдущий день",prev))
            if nxt<=today+timedelta(days=34):
                nav.append(jump("Следующий день ›",nxt))
            rows.append(nav)
            if route=="week":
                monday = selected-timedelta(days=selected.weekday())
                week = []
                if monday>today-timedelta(days=14):
                    week.append(jump("‹ Неделя",max(today-timedelta(days=14),monday-timedelta(days=7))))
                week.append(jump("Сегодня",today))
                if monday+timedelta(days=7)<=today+timedelta(days=34):
                    week.append(jump("Неделя ›",monday+timedelta(days=7)))
                rows.extend([week,[jump(("·" if n==selected.weekday() else "")+name,monday+timedelta(days=n))
                        for n,name in enumerate(("Пн","Вт","Ср","Чт","Пт","Сб","Вс"))
                        if -14 <= (monday-today).days+n <= 34]])
            else:
                rows.append([jump("Неделя",selected,"week")])
        rows.append([btn("Моё расписание" if course else "Общее расписание курса",
                         "sheet",route,day,not course)])
        rows.extend(self.sources(docs,session,profile))
        rows.append([btn("Главное меню","home")])
        filled = any(events for _,events,_ in columns)
        verified = any(r["source"]=="api" for r in coverage)
        expected = revision(profile)
        footer = freshness(coverage,datetime.now(MOSCOW))
        if self.status.get((profile["course"],None))=="error":
            footer = join((italic("🟠 Обновление не удалось. Возможны изменения."),footer))
        if session:
            footer = join((italic("Сверяйте даты и время с официальной ведомостью."),footer))
        if not filled:
            if any(count for _,_,count in columns):
                note = "Занятия скрыты вашими фильтрами."
            elif session:
                note = "На ближайшие даты сведений о сессии пока нет."
            elif verified:
                note = "Пар нет."
            elif self.status.get((profile["course"],day))=="unpublished":
                note = "Расписание ещё не опубликовано."
            else:
                note = "Расписание на эту дату недоступно."
            footer = join((italic(note),footer))
            if session or not verified:
                return Screen(join((heading,footer)),rows,expected)
        if text_page is None:
            try:
                data = sheet_data(day,columns,slots,session)
                scope = [profile["course"],"course"] if course else [uid,*expected,profile["course"]]
                key,png,total = await self.cache.get(scope,data,page)
            except (RenderError, OSError, TimeoutError, ValueError, KeyError, TypeError):
                LOGGER.warning("table_render_failed")
                text_page = 0
            else:
                filename = f"schedule-{route}-{day}-{'course' if course else 'group'}-{page+1}.png"
                if total>1:
                    rows.insert(0,self.arrows(page,total,1,lambda n:("sheet",route,day,course,n)))
                    heading = rich(heading, f" · {page+1}/{total}")
                rows.insert(-2,[btn("Скачать оригинал","download",key,filename,route,day,course,page)])
                return Screen(join((heading,footer)),rows,expected,png,filename)
        blocks = []
        for group,events,_ in columns:
            days = sorted({e["day"] for e in events})
            group_label = bold(shorten(group["name"],120)) if course else Rich()
            items = timetable_blocks(events,days,{},False,session,session)
            for label,block in items or [(Rich(),italic("Нет занятий"))]:
                blocks.append((join((group_label,label)),block))
        title = join((heading,italic("Не удалось создать таблицу. Показываю текст.")))
        text,index,total = timetable_page(title,blocks,footer,text_page)
        rows.insert(0,self.arrows(index,total,1,lambda n:("sheet",route,day,course,0,n)))
        return Screen(text,rows,expected)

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
    COMMANDS = {"/start":("home",),"/help":("help",),"/today":("day",0,0),
                "/tomorrow":("day",1,0),"/week":("week",0,0),"/filters":("filters",),
                "/settings":("profile",),"/privacy":("privacy",),"/delete":("delete",)}

    def __init__(self,bot,screens,can_write,allowed_user_ids=None,pilot_username=None,*,background=True):
        self.bot,self.screens,self.can_write = bot,screens,can_write
        self.allowed_user_ids = allowed_user_ids
        self.pilot_username = pilot_username
        self.buttons,self.rate = Buttons(),Rate()
        self.background = background
        self.jobs = {}

    async def close(self):
        tasks = list(self.jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)

    async def show_table(self,uid,action,query):
        from telegram.error import BadRequest, TelegramError
        try:
            if action[0]=="download":
                _,key,filename,*target = action
                cached = self.screens.cache.lookup(key)
                if not cached:
                    # Reconstruct only the requested page, never substitute newer content.
                    screen = await self.screens.open(uid,("sheet",*target))
                    current = await self.screens.call("profile",uid)
                    cached = self.screens.cache.lookup(key)
                    if not cached or revision(current)!=screen.expected:
                        raise Stale()
                await self.bot.send_document(uid,cached[0],filename=filename,
                                             disable_content_type_detection=True)
                return
            screen = await self.screens.open(uid,action)
            current = await self.screens.call("profile",uid)
            if not current or revision(current)!=screen.expected or current["display_mode"]!="table":
                raise Stale()
            try:
                await self.display(uid,screen,query)
            except BadRequest:
                if not screen.photo:
                    raise
                await self.display(uid,await self.screens.open(uid,action,overload=True),query)
        except Stale:
            await self.display(uid,await self.screens.open(uid,("home",)),query)
        except TelegramError:
            LOGGER.warning("telegram_table_error")

    def finished(self,uid,task):
        if self.jobs.get(uid) is task:
            del self.jobs[uid]
        if not task.cancelled() and task.exception() is not None:
            LOGGER.error("table_job_failed type=%s",type(task.exception()).__name__)

    async def display(self,uid,screen,query=None):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, InputMediaPhoto
        from telegram.constants import ParseMode
        from telegram.error import BadRequest
        if screen.protected and uid!=self.screens.stats_admin_id:
            raise Stale()
        actions = [action for row in screen.buttons for _,action in row if isinstance(action,tuple)]
        nonce = self.buttons.add(uid,actions,screen.expected)
        entry = self.buttons.screens[nonce]
        count = iter(range(len(actions)))
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(safe(label),
            **({"callback_data":f"v1.{nonce}.{next(count)}"} if isinstance(action,tuple) else
               {"url":action})) for label,action in row] for row in screen.buttons if row])
        if screen.photo:
            options = {"caption":screen.text.clip(1000).html(),"parse_mode":ParseMode.HTML}
            if query is not None:
                try:
                    await query.edit_message_media(
                        media=InputMediaPhoto(screen.photo,filename=screen.filename,**options),
                        reply_markup=keyboard)
                    entry.message_id = query.message.message_id
                    return
                except BadRequest:
                    pass
            message = await self.bot.send_photo(uid,screen.photo,filename=screen.filename,
                                                reply_markup=keyboard,**options)
            entry.message_id = message.message_id
            return
        kwargs = {"text":screen.text.clip(MESSAGE_BUDGET).html(),"parse_mode":ParseMode.HTML,
                  "reply_markup":keyboard,
                  "link_preview_options":LinkPreviewOptions(is_disabled=True)}
        if screen.protected and (query is None or not query.message.has_protected_content):
            entry.message_id = (await self.bot.send_message(uid,protect_content=True,**kwargs)).message_id
            return
        if query is not None and not getattr(query.message,"photo",None):
            try:
                await query.edit_message_text(**kwargs)
                ident = query.message.message_id
            except BadRequest:
                ident = (await self.bot.send_message(uid,protect_content=screen.protected,**kwargs)).message_id
        else:
            ident = (await self.bot.send_message(uid,**kwargs)).message_id
            if query is not None:
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except BadRequest:
                    pass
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
            track = True
            if query:
                await query.answer()
                _,action,expected = self.buttons.access(uid,query.message.message_id,query.data)
                if revision(await self.screens.call("profile",uid))!=expected:
                    raise Stale()
                if self.can_write():
                    await self.screens.call("touch", uid, int(time.time()))
                if uid in self.jobs:
                    self.jobs[uid].cancel()
                if action[0]=="edit":
                    if not self.can_write():
                        return await self.display(uid,Screen(panel("Настройки временно недоступны",
                           italic("Попробуйте чуть позже.")),[[btn("‹ Меню","home")]],expected),query)
                    edit,action = action[1:]
                    if edit[0]=="activity" and self.screens.stats_admin_id is None:
                        raise Stale()
                    changed = await self.screens.call("edit",uid,expected,edit,update.update_id,int(time.time()))
                    self.buttons.invalidate(uid)
                    if changed and edit[0]=="delete":
                        return await self.display(uid,Screen(panel("Профиль удалён",
                           italic("Нажмите /start, чтобы зарегистрироваться заново.")),[]),query)
                    screen = await self.screens.open(uid,action)
                    if changed and edit[0] not in ("group","format"):
                        screen.text = join((screen.text,italic("Сохранено")), "\n\n")
                    return await self.display(uid,screen,query)
                if action[0]!="download":
                    self.buttons.invalidate(uid,query.message.message_id)
            else:
                message = update.message
                if not message or not message.text or len(message.text)>256:
                    return
                parts = message.text.split()
                if not parts:
                    return
                command = parts[0].split("@")[0]
                if command=="/stats" and uid!=self.screens.stats_admin_id:
                    return
                if uid in self.jobs:
                    self.jobs[uid].cancel()
                action = ("stats",) if command=="/stats" else self.COMMANDS.get(command,("home",))
                track = command in self.COMMANDS
                if self.can_write():
                    await self.screens.call("touch",uid,int(time.time()))
                    if command=="/start":
                        profile = await self.screens.call("profile",uid)
                        if profile and profile["blocked"]:
                            await self.screens.call("edit",uid,revision(profile),("unblock",None,None),
                                                    update.update_id,int(time.time()))
            admin = self.screens.stats_admin_id
            if track and admin is not None and self.can_write():
                feature = activity.section(action)
                if feature:
                    await self.screens.call(activity.record,uid,feature,update.update_id,int(time.time()))
            if action[0] in ("sheet","day","week","exams","download"):
                profile = await self.screens.call("profile",uid)
                if profile and profile["display_mode"]=="table":
                    if self.background:
                        if len(self.jobs)>=6:
                            if action[0]=="download":
                                action = ("sheet",*action[3:])
                            return await self.display(uid,await self.screens.open(uid,action,overload=True),query)
                        task = asyncio.create_task(self.show_table(uid,action,query))
                        self.jobs[uid] = task
                        task.add_done_callback(lambda task:self.finished(uid,task))
                        return
                    return await self.show_table(uid,action,query)
            return await self.display(uid,await self.screens.open(uid,action),query)
        except (Stale,BadRequest):
            screen = await self.screens.open(uid,("home",))
            screen.text = join((italic("Эта кнопка устарела. Выберите действие в меню."),screen.text),"\n\n")
            return await self.display(uid,screen,query)
