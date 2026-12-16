"""Build plain table cells from a single verified read. No Telegram or graphics dependencies."""
import json
import re
from collections import defaultdict
from datetime import date

from .model import canonical, clock, public_text
from .presentation import WEEKDAYS, kind_label, teacher_label, timing

# The six published periods for snapshots saved before v4 (see API_RESEARCH).
LEGACY_SLOTS = ((1,540,635),(2,645,740),(3,750,845),(4,900,995),(5,1005,1100),(6,1110,1205))


def date_text(day):
    d = date.fromisoformat(day)
    return f"{WEEKDAYS[d.weekday()].lower()} {d:%d.%m}"


def details(event, standard, exams):
    lines = []
    if not exams and (event["start_min"], event["end_min"]) != standard:
        start, end = event["start_min"], event["end_min"]
        label = timing(event) or "Время уточняется"
        if end == standard[1] and start is not None:
            label = clock(start)
        lines.append((label, True))
    kind = kind_label(event).lower()
    title = event["title"]
    if kind and not title.casefold().endswith(f"({kind})"):
        title += f" ({kind})"
    lines.append((title, True))
    names = teacher_label(event["teacher_text"])
    names = re.sub(r"([А-ЯЁ][а-яё-]+) ([А-ЯЁ])\. ([А-ЯЁ])\.", r"\2.\3. \1", names)
    mode = {"online":"онлайн", "mixed":"частично онлайн"}.get(event["mode"])
    if mode:
        names = f"{names} ({mode})" if names else mode
    room = event["room"]
    if room and re.fullmatch(r"[А-Яа-яA-Za-z]?\d{2,4}[а-яА-Я]?", room):
        room = "аудитория " + room
    for value in (names, room, event["subgroup"], event["notes"]):
        if value:
            lines.append((value, False))
    return [(public_text(s), weight) for s, weight in lines]


def signature(event, prefix):
    """Only explicit multi-group projections of the same upstream record may span columns."""
    if event["source"] != "api" or not event["external"]:
        return None
    raw = json.loads(event["raw_json"])
    shared = raw.get("groups", [])
    if len(shared) < 2 or raw.pop("group", None) != prefix or prefix not in shared:
        return None
    raw["groups"] = sorted(shared)
    fields = ("snap","external","day","slot","start_min","end_min","title","family","teacher_text",
              "room","kind","subgroup","mode","notes")
    return canonical(raw), tuple(event[k] for k in fields)


def cells(columns, buckets, standard, exams):
    result = []
    last = None
    for (group, _, _), bucket in zip(columns, buckets):
        parts = []
        for e in bucket:
            if parts:
                parts.append(("", False))
            parts.extend(details(e, standard, exams))
        keys = [signature(e, group["prefix"]) for e in bucket] if len(columns)>1 else []
        identity = keys if keys and all(keys) and len(set(keys)) == len(keys) else None
        if identity and identity == last:
            result[-1]["span"] += 1
        else:
            result.append({"span":1, "lines":parts})
        last = identity
    return result


def sheet_data(day, columns, slots=None, exams=False):
    headers = [[g["department"], g["name"]] for g, _, _ in columns]
    periods = {n:(a,b) for n,a,b in (LEGACY_SLOTS if slots is None else slots)}
    buckets = defaultdict(lambda: [[] for _ in columns])
    for i, (_, events, _) in enumerate(columns):
        for e in events:
            if exams or e["slot"] is None:
                key = (1, e["day"], e["start_min"] if e["start_min"] is not None else 1441,
                       timing(e) or "Уточняется")
            else:
                key = (0, e["slot"])
            buckets[key][i].append(e)
    if not exams:
        for n in periods:
            buckets[(0,n)]
    rows = []
    for key in sorted(buckets):
        if key[0]:
            left = [date_text(key[1]) if exams else "—", key[3]]
            standard = (None, None)
        else:
            standard = periods.get(key[1], (None, None))
            time = " – ".join(clock(t).replace(":",".") for t in standard if t is not None)
            left = [str(key[1]), time]
        rows.append([left, cells(columns, buckets[key], standard, exams or key[0] == 1)])
    return {"day": day, "label": date_text(day), "exams":exams, "headers":headers, "rows":rows}
