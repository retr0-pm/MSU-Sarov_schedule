"""Telegram presentation. Every span starts as plain text and is escaped at the boundary."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from html import escape

from .model import MOSCOW, clock, public_text, teachers

WEEKDAYS = ("Понедельник","Вторник","Среда","Четверг","Пятница","Суббота","Воскресенье")
MONTHS = ("января","февраля","марта","апреля","мая","июня","июля","августа","сентября",
          "октября","ноября","декабря")
MONTH_TITLES = ("Январь","Февраль","Март","Апрель","Май","Июнь","Июль","Август","Сентябрь",
                "Октябрь","Ноябрь","Декабрь")
KINDS = {"exam":"Экзамен","credit":"Зачёт","consultation":"Консультация",
         "seminar":"Семинар","lecture":"Лекция","lab":"Лабораторная","practice":"Практика"}
SEASONS = {"winter":"Зимняя сессия","summer":"Летняя сессия"}
RULE_LABELS = {"compact":"Компактный текст","detailed":"Подробный текст","table":"Таблица"}
MESSAGE_BUDGET = 3600


def text_length(text):
    return sum(1 + (ord(c)>0xffff) for c in text)


def cut(text,units):
    return text.encode("utf-16-le")[:units*2].decode("utf-16-le","ignore")


def shorten(text,limit):
    return text if text_length(text)<=limit else cut(text,limit-1)+"…"


@dataclass(frozen=True, slots=True)
class Rich:
    spans: tuple[tuple[str,str], ...] = ()

    @property
    def size(self):
        return sum(text_length(text) for text,_ in self.spans)

    def html(self):
        return "".join(f"<{tag}>{escape(s,quote=False)}</{tag}>" if tag else escape(s,quote=False)
                       for s,tag in self.spans)

    def split(self,limit):
        head,tail = [],[]
        for s,tag in self.spans:
            if tail or not limit:
                tail.append((s,tag))
                continue
            part = cut(s,limit)
            if part:
                head.append((part,tag))
                limit -= text_length(part)
            if len(part)<len(s):
                tail.append((s[len(part):],tag))
        return Rich(tuple(head)),Rich(tuple(tail))

    def clip(self,limit):
        if self.size<=limit:
            return self
        return rich(self.split(limit-1)[0],"…")


def rich(*parts):
    spans = []
    for part in parts:
        if isinstance(part,Rich):
            spans.extend(part.spans)
        elif part:
            spans.append((public_text(part),""))
    return Rich(tuple(spans))


def bold(text):
    return Rich(((public_text(text),"b"),)) if text else Rich()


def italic(text):
    return Rich(((public_text(text),"i"),)) if text else Rich()


def join(parts,separator="\n"):
    spans = []
    for part in parts:
        if not part.spans:
            continue
        if spans and separator:
            spans.append((separator,""))
        spans.extend(part.spans)
    return Rich(tuple(spans))


def panel(title,*rows):
    return join((bold(title),*rows),"\n\n")


def paginate_blocks(blocks,limit):
    """Keep blocks intact when they fit and split oversized ones in plain text."""
    if limit<2:
        raise ValueError("pagination budget")
    pages,buffer = [],Rich()
    active_label = Rich()
    for block in blocks:
        label, block = block if isinstance(block, tuple) else (Rich(), block)
        if not block.spans:
            continue
        prefix = label if label != active_label else Rich()
        if buffer.spans and join((buffer,prefix,block),"\n\n").size>limit:
            pages.append(buffer)
            buffer = Rich()
        if not buffer.spans:
            prefix = label
        payload_limit = limit - (label.size + 2 if label.spans else 0)
        if payload_limit < 2:
            raise ValueError("pagination label")
        while block.size>payload_limit:
            piece,block = block.split(payload_limit)
            pages.append(join((prefix,piece),"\n\n"))
            prefix = label
        buffer = join((buffer,prefix,block),"\n\n")
        active_label = label
    if buffer.spans:
        pages.append(buffer)
    return pages or [italic("Расписание пока недоступно.")]


def date_label(day):
    return f"{day.day} {MONTHS[day.month-1]}"


def month_label(day):
    return f"{MONTH_TITLES[day.month-1]} {day.year}"


def range_label(lo,hi):
    if lo==hi:
        return date_label(lo)
    start = str(lo.day) if (lo.year,lo.month)==(hi.year,hi.month) else date_label(lo)
    if lo.year!=hi.year:
        start += f" {lo.year}"
    return f"{start}–{date_label(hi)}"


def pair_count(count):
    tail = count%100
    word = "пара" if tail%10==1 and tail!=11 else "пары" if 2<=tail%10<=4 and not 12<=tail<=14 else "пар"
    return f"{count} {word}"


NAME = r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)*"
INITIAL = r"([А-ЯЁ])\.\s*([А-ЯЁ])\."
PATRONYMIC = re.compile(r"(?:ович|евич|ич|овна|евна|ична|инична)$",re.I)


def short_teacher(person):
    match = re.fullmatch(rf"({NAME})\s+{INITIAL}",person)
    if match:
        surname,first,middle = match.groups()
        return f"{surname} {first}. {middle}."
    match = re.fullmatch(rf"{INITIAL}\s*({NAME})",person)
    if match:
        first,middle,surname = match.groups()
        return f"{surname} {first}. {middle}."
    match = re.fullmatch(rf"({NAME})\s+({NAME})\s+({NAME})",person)
    if match:
        first,second,third = match.groups()
        if PATRONYMIC.search(third) and not PATRONYMIC.search(second):
            return f"{first} {second[0]}. {third[0]}."
        if PATRONYMIC.search(second) and not PATRONYMIC.search(third):
            return f"{third} {first[0]}. {second[0]}."
    return None


def teacher_label(value):
    people = [short_teacher(part.strip()) for part in re.split("[,;]",value)]
    return ", ".join(people) if all(people) else value


def kind_label(event):
    kind = event["kind"]
    if kind in ("class","exam"):
        # A PDF row can name its type in the title; keep that nuance even in old snapshots.
        for value in (event["title"],event.get("notes","")):
            match = re.search(r"^(консультация|зач[её]т)(?=$|\s|[:(])|\((консультация|зач[её]т)\)\s*$",
                              value,re.I)
            if match:
                return "Консультация" if "консультация" in match[0].casefold() else "Зачёт"
    return KINDS.get(kind,"")


def consecutive(a,b):
    if (a["slot"] is None or b["slot"]!=a["slot"]+1 or a["end_min"] is None or
            b["start_min"] is None or a["end_min"]>b["start_min"]):
        return False
    if a["family"]=="notice" or kind_label(a) in ("Экзамен","Зачёт","Консультация") or (
            kind_label(b) in ("Экзамен","Зачёт","Консультация")):
        return False
    fields = ("day","source","subject","title","room","subgroup","mode","notes")
    return (all(a[f]==b[f] for f in fields)
            and teachers(a["teacher_text"])==teachers(b["teacher_text"]))


def lesson_cards(events,compact):
    cards = []
    for event in events:
        if compact and cards and consecutive(cards[-1][-1],event):
            cards[-1].append(event)
        else:
            cards.append([event])
    return cards


def timing(event):
    start,end = event["start_min"],event["end_min"]
    if start is None:
        return ""
    return clock(start) + ("–"+clock(end) if end is not None else "")


def lesson_card(group,session=False):
    first = group[0]
    notice = first["family"]=="notice"
    lines = [bold(("📌 " if notice else "")+first["title"])]
    for event in group:
        label = kind_label(event)
        time = timing(event)
        slot = "" if notice else f"{event['slot']}-я пара" if event["slot"] is not None else ""
        if session:
            lines = [join((bold(f"🕒 {time}") if time else italic("Время уточняется"),italic(label))," · "),
                     bold(event["title"])]
        else:
            detail = join((rich(slot),bold(time),italic(label))," · ")
            if detail.spans:
                lines.append(detail)
            elif not notice:
                lines.append(italic("Время уточняется"))
    if first["teacher_text"]:
        lines.append(italic("👤 "+teacher_label(first["teacher_text"])))
    if first["room"]:
        lines.append(italic("📍 "+first["room"]))
    qualifiers = [first["subgroup"],{"online":"Онлайн","mixed":"Часть занятия онлайн"}.get(first["mode"],"")]
    if any(qualifiers):
        lines.append(italic(" · ".join(filter(None,qualifiers))))
    if first["notes"]:
        lines.append(italic(first["notes"]))
    return join(lines)


def freshness(coverage,now):
    stamp_values = [(line["source"],line["checked_at"],line["status"]) for line in coverage
                    if line["checked_at"] is not None]
    if not stamp_values:
        if coverage:
            return italic("🟠 Свежесть расписания не подтверждена.")
        return Rich()
    stamp = min(old for _,old,_ in stamp_values)
    checked = datetime.fromtimestamp(stamp,MOSCOW)
    if len(stamp_values) != len(coverage) or any(status!="ok" or now.timestamp()-old>(7200 if source=="api" else 100800)
           for source,old,status in stamp_values):
        return italic(f"🟠 Возможны изменения · последняя проверка {checked:%d.%m, %H:%M} МСК")
    if checked.date()==now.date():
        return italic(f"🟢 Проверено в {checked:%H:%M} МСК")
    return italic(f"🟢 Проверено {checked:%d.%m} в {checked:%H:%M} МСК")


def timetable_blocks(events,days,states,compact,show_days,session):
    grouped = defaultdict(list)
    for event in events:
        grouped[event["day"]].append(event)
    blocks = []
    for day in days:
        items = grouped[day]
        label = rich()
        if show_days:
            local = date.fromisoformat(day)
            label = bold(f"{date_label(local)} · {WEEKDAYS[local.weekday()]}")
        if not items:
            blocks.append((label, italic(states.get(day,"Расписание пока недоступно"))))
            continue
        cards = lesson_cards(items,compact and not session)
        blocks.extend((label, lesson_card(card,session)) for card in cards)
    return blocks


def timetable_page(header,blocks,footer,page):
    budget = MESSAGE_BUDGET-header.size-footer.size-35
    pages = paginate_blocks(blocks,budget)
    index = min(max(0,page),len(pages)-1)
    if len(pages)>1:
        header = join((header,italic(f"Страница {index+1} из {len(pages)}")))
    return join((header,pages[index],footer),"\n\n"),index,len(pages)


def event_time(event):
    return date_label(date.fromisoformat(event["day"])) + (" · "+timing(event) if timing(event) else "")


CHANGE_FIELDS = {"room":"📍 Аудитория","teacher_text":"👤 Преподаватель","kind":"Тип занятия",
                 "subgroup":"Подгруппа","mode":"Формат","notes":"Примечание","day":"Дата",
                 "start_min":"Начало","end_min":"Окончание","slot":"Пара"}


def change_value(field,event):
    value = event[field]
    if value in ("",None):
        return "—"
    if field in ("start_min","end_min"):
        return clock(value)
    if field=="day":
        return date_label(date.fromisoformat(value))
    if field=="kind":
        return kind_label(event) or "Занятие"
    if field=="mode":
        return {"online":"Онлайн","mixed":"Часть занятия онлайн"}.get(value,"Формат не указан")
    if field=="teacher_text":
        return teacher_label(value)
    return str(value)


def changes_message(parts):
    header = bold("🔔 Изменения в расписании")
    cards = []
    for left,right,confidence in parts:
        if confidence in ("probable","matched") and len(left)==len(right)==1:
            before,after = left[0],right[0]
            moved = before["day"]!=after["day"] or timing(before)!=timing(after)
            if moved:
                caption = "Возможный перенос" if confidence=="probable" else "Изменилось время"
                times = []
                for item in (before,after):
                    day = date_label(date.fromisoformat(item["day"]))
                    times.append(bold(f"{day} · {timing(item)}" if timing(item) else day))
                instant = join((italic(caption),rich(times[0]," → ",times[1])))
            else:
                instant = bold(event_time(after))
            lines = [bold(after["title"]),instant]
            for field in ("teacher_text", "subgroup"):
                if before[field] == after[field] and after[field]:
                    lines.append(rich(CHANGE_FIELDS[field], " · ", shorten(change_value(field, after), 120)))
            for field,label in CHANGE_FIELDS.items():
                if before[field]==after[field] or moved and field in ("day","start_min","end_min"):
                    continue
                lines.append(rich(label," · ",change_value(field,before)," → ",change_value(field,after)))
            cards.append(join(lines).clip(1000))
        else:
            ambiguous = bool(left and right)
            for title,items in (("Было" if ambiguous else "Убрано из вашего расписания",left),
                                ("Стало" if ambiguous else "Добавлено в ваше расписание",right)):
                for event in items:
                    lines = [italic(title), bold(shorten(event["title"], 290)), bold(event_time(event))]
                    for field in ("teacher_text", "room", "subgroup", "kind", "mode", "notes"):
                        if event[field] and not (field == "mode" and event[field] == "unspecified"):
                            lines.append(rich(CHANGE_FIELDS[field], " · ",
                                              shorten(change_value(field, event), 75)))
                    cards.append(join(lines).clip(900))
    result = header
    for i,card in enumerate(cards):
        if result.size+card.size+85>MESSAGE_BUDGET:
            return join((result,italic(f"Ещё изменений · {len(cards)-i}")),"\n\n")
        result = join((result,card),"\n\n")
    return result
