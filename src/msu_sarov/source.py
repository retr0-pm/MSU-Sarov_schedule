from __future__ import annotations

import json
import re
import time
from threading import Event
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

import requests

from .model import (
    Draft, Group, InvalidSource, Segment, Term, canonical, clean, digest, key, minute, teachers,
)

HOST = "https://sarov.msu.ru"
SCHEDULE = HOST + "/education/schedule"
EXAMS = HOST + "/education/exams"
API = HOST + "/api/public/schedule"
KINDS = {
    "лекция": "lecture", "семинар": "seminar", "практика": "practice",
    "практическое занятие": "practice", "лабораторная": "lab", "лабораторная работа": "lab",
    "зачет": "credit", "экзамен": "exam", "консультация": "consultation", "спецсеминар": "seminar", "спецкурс": "class",
}
TIME = re.compile(r"(начало|окончание)(?:\s*:\s*|\s+в\s+)(\d{1,2}:\d\d)", re.I)
FAMILIES = {"спецсеминар": "special_seminar", "спецкурс": "special_course"}
COMBINED = {"научно-исследовательская работа внииэф", "нир: внииэф"}


class SourceUnavailable(Exception):
    pass


def check_url(url, pdf=False):
    parsed = urlsplit(url)
    if (parsed.scheme, parsed.netloc) != ("https", "sarov.msu.ru") or parsed.query or parsed.fragment:
        raise InvalidSource("url")
    if pdf:
        path = parsed.path
        for _ in range(3):
            decoded = unquote(path)
            if decoded.count("/") != 3 or "\\" in decoded or any(ord(c) < 32 for c in decoded):
                raise InvalidSource("path")
            path = decoded
        if not re.fullmatch(r"/media/\d+/[^/%]+\.pdf", path, re.I):
            raise InvalidSource("path")
    elif url not in (SCHEDULE, EXAMS, API):
        raise InvalidSource("url")
    return url


def decode_json(body):
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise InvalidSource("duplicate_json_key")
        return result

    def depth(value, level=0):
        if level > 16:
            raise InvalidSource("json_depth")
        if isinstance(value, dict):
            for item in value.values():
                depth(item, level+1)
        elif isinstance(value, list):
            for item in value:
                depth(item, level+1)
        elif isinstance(value, str) and len(value) > 8192:
            raise InvalidSource("json_string")

    def bad_constant(_):
        raise InvalidSource("json_constant")

    try:
        result = json.loads(body, object_pairs_hook=pairs, parse_constant=bad_constant)
        depth(result)
    except (ValueError, RecursionError) as error:
        raise InvalidSource("invalid_json") from error
    if not isinstance(result, dict):
        raise InvalidSource("json_object")
    return result


class Client:
    def __init__(self):
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["User-Agent"] = "MSU-Sarov-Schedule/0.1"
        self.next_request = 0.0
        self.stop_requested = Event()

    def get(self, url, kind, params=None, deadline=None):
        check_url(url, pdf=kind == "pdf")
        limit = {"json": 512 * 1024, "html": 1024**2, "pdf": 5 * 1024**2}[kind]
        types = {"json": ("application/json",), "html": ("text/html",),
                 "pdf": ("application/pdf", "application/octet-stream")}[kind]
        deadline = deadline or (time.monotonic() + 40)
        for retry in range(3):
            delay = max(0, self.next_request - time.monotonic())
            if delay + time.monotonic() >= deadline:
                raise SourceUnavailable("budget")
            if self.stop_requested.wait(delay):
                raise SourceUnavailable("shutdown")
            self.next_request = time.monotonic() + 2.2
            throttled = None
            try:
                with self.session.get(url, params=params, headers={"Accept": types[0]},
                                      allow_redirects=False, stream=True, timeout=(5, 15)) as response:
                    if response.status_code == 429:
                        header = response.headers.get("Retry-After", "60")
                        try:
                            throttled = int(header) if header.isdecimal() else int(
                                parsedate_to_datetime(header).timestamp() - time.time())
                        except (TypeError, ValueError, OverflowError):
                            throttled = 60
                    elif 500 <= response.status_code < 600:
                        pass
                    elif response.status_code != 200:
                        raise InvalidSource("http_status")
                    else:
                        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        size = response.headers.get("content-length")
                        if content_type not in types or (size is not None and
                                (not size.isdecimal() or int(size) > limit)):
                            raise InvalidSource("response_headers")
                        body = bytearray()
                        for chunk in response.iter_content(chunk_size=16384):
                            if self.stop_requested.is_set():
                                raise SourceUnavailable("shutdown")
                            if len(body) + len(chunk) > limit or time.monotonic() >= deadline:
                                raise InvalidSource("response_limit")
                            body.extend(chunk)
                        if kind == "pdf" and not body.startswith(b"%PDF-"):
                            raise InvalidSource("pdf_signature")
                        return bytes(body)
            except requests.RequestException:
                pass
            self.next_request = max(self.next_request, time.monotonic() +
                                    (max(2.2, throttled) if throttled is not None else (5, 20, 20)[retry]))
        raise SourceUnavailable("http_transient")

    def day(self, course, day, deadline):
        return decode_json(self.get(API, "json", {"course": course, "date": day}, deadline))


class CoursePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_schedule = False
        self.courses = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article" and "data-public-schedule" in attrs:
            self.in_schedule = True
        course = attrs.get("data-course", "") or ""
        if self.in_schedule and tag == "button" and re.fullmatch("[1-9][0-9]{0,2}", course):
            self.courses.add(int(course))

    def handle_endtag(self, tag):
        if tag == "article":
            self.in_schedule = False


def discover(body):
    page = CoursePage()
    page.feed(body.decode("utf-8"))
    if not page.courses or len(page.courses) > 16:
        raise InvalidSource("course_catalog")
    return tuple(sorted(page.courses))


def string(obj, name):
    value = obj[name]
    if not isinstance(value, str) or len(value) > 8192:
        raise InvalidSource("text_field")
    return clean(value)


def integer(value):
    if type(value) is int and value > 0:
        return value
    if type(value) is str and re.fullmatch(r"[1-9][0-9]{0,7}", value):
        return int(value)
    raise InvalidSource("integer")


def boolean(obj, name):
    value = obj[name]
    if type(value) is not bool:
        raise InvalidSource("boolean")
    return value


def slot(row):
    result = (integer(row["number"]), minute(string(row, "start")), minute(string(row, "end")))
    if result[1] >= result[2]:
        raise InvalidSource("slot_interval")
    return result


def subject(title, course, kind, notice=False):
    normalized = key(title)
    family = "notice" if notice else "regular"
    match = None if notice else re.match(r"^(спец\s?семинар|спец\s?курс)(?!\w)[\s:\-]*", normalized)
    if match:
        family = "special_seminar" if "семинар" in match[1] else "special_course"
        normalized = normalized[match.end():].strip(' "')
        suffix = {1: "первый", 2: "второй"}.get(course, str(course))
        normalized = re.sub(rf"\s*\((?:{course}|{suffix})\s+курс\)$", "", normalized).strip(' "')
    elif not notice and re.match(r"^(нир\b|научно[ -]исследовательская (работа|практика))", normalized):
        family = "research"
        normalized = normalized.replace("научно исследовательская", "научно-исследовательская")
        if normalized == "нир":
            normalized = "научно-исследовательская работа"
    elif not notice and ("практика" in normalized.split() or kind == "practice"):
        # A regular practical class can share its subject with the lecture.
        if "практика" in normalized.split():
            family = "practice"
    suffix = re.search(r"\(([^()]*)\)$", normalized)
    if not notice and suffix and suffix[1] in KINDS:
        kind = kind if kind != "class" else KINDS[suffix[1]]
        normalized = normalized[:suffix.start()].strip()
    return family, normalized or key(title), kind


def make_draft(prefix, day, number, start, end, title, teacher, room, note, online,
               label, is_note, external, locator, raw, course, kind="class", declared_family=None):
    family, title_key, kind = subject(title, course, kind, is_note)
    if family == "regular" and declared_family and not is_note:
        family = declared_family
    team = teachers(teacher)
    branch = [key(label)]
    if family == "regular":
        branch.append(sorted(map(key, team)) if team else ["unknown"])
    mode = "online" if online else "mixed" if re.search(r"\bонлайн\b", note, re.I) else "unspecified"
    return Draft(prefix, day, number, start, end, title, family, title_key,
                 canonical(branch), " · ".join(filter(None, (label, teacher if family == "regular" else ""))),
                 kind, label, room, mode, note, teacher, external, locator, canonical(raw))


def expand(row, day, index, course, explicit_research):
    number, start, end = slot(row["slot"])
    title = string(row, "title")
    public_details = string(row, "public_details")
    prefix = string(row, "group")
    note = boolean(row, "is_note")
    external = str(integer(row["source_id"])) if row.get("source_id") is not None else None
    segments = [part.strip() for part in public_details.split(";") if part.strip()]
    # Split a comma only between a complete time directive and a known class type.
    # Free text and comma-separated names retain their original meaning.
    fields = []
    for part in segments:
        left, comma, right = part.partition(",")
        if comma and TIME.fullmatch(left.strip()) and key(right) in KINDS:
            fields.extend((left.strip(), right.strip()))
        else:
            fields.append(part)
    overrides = {}
    kinds = set()
    families = set()
    remaining = []
    for part in fields:
        match = TIME.fullmatch(part)
        if match:
            name, value = match[1].casefold(), minute(match[2])
            if name in overrides and overrides[name] != value:
                raise InvalidSource("conflicting_times")
            overrides[name] = value
        elif key(part) in KINDS:
            tag = key(part)
            kinds.add(KINDS[tag])
            if tag in FAMILIES:
                families.add(FAMILIES[tag])
        else:
            remaining.append(part)
    if len(kinds) > 1 or len(families) > 1:
        remaining = segments[:]
    declared_family = next(iter(families)) if len(families) == 1 and len(kinds) == 1 else None
    kind = next(iter(kinds)) if len(kinds) == 1 else "class"
    start, end = overrides.get("начало", start), overrides.get("окончание", end)
    if note:
        span = re.match(r"^(\d{1,2}:\d\d)\s*[-–—]\s*(\d{1,2}:\d\d)\b", title)
        start, end = ((minute(span[1]), minute(span[2])) if span else
                      (overrides.get("начало"), overrides.get("окончание")))
        if start is None and end is not None:
            remaining.append(f"Окончание: {end//60:02}:{end%60:02}")
            end = None
    if start is not None and end is not None and start >= end:
        raise InvalidSource("interval")
    children = row["subgroups"]
    if not isinstance(children, list) or len(children) > 16:
        raise InvalidSource("subgroups")
    for item in [row, *children]:
        if item is not row and not string(item, "title"):
            raise InvalidSource("child_title")
        for field in ("title", "teacher", "room"):
            string(item, field)
        boolean(item, "online")
    labels = [string(item, "label") for item in children]
    if not children and not title:
        raise InvalidSource("empty_lesson")
    if children and (not all(labels) or len(set(map(key, labels))) != len(labels)):
        details = "; ".join(" / ".join(filter(None, (l, string(c, "title"), string(c, "teacher"),
                    string(c, "room"), "онлайн" if c["online"] else ""))) for l,c in zip(labels,children))
        yield make_draft(prefix, day, number, start, end, title or "Пара с подгруппами", "", "",
                         f"Уточните распределение: {details}; {public_details}", False, "",
                         note, external, f"{day}:{index}:uncertain", row, course, kind, declared_family)
        return
    companion = False
    if not children and not note and not overrides and not explicit_research:
        parts = [part for part in remaining if key(part) in COMBINED]
        family = subject(title, course, kind)[0]
        if family == "regular" and declared_family:
            family = declared_family
        if family == "special_course" and len(parts) == 1 and not any(
                "нир" in key(p) or "практик" in key(p) or "исследовательск" in key(p)
                for p in remaining if p != parts[0]):
            companion = True
            remaining.remove(parts[0])
        elif family == "special_course" and parts:
            remaining.append("Уточните сочетание занятий")
    for n, item in enumerate(children or [row]):
        notes = remaining[:]
        if children and title:
            notes.insert(0, title)
        if companion:
            notes.append("Возможен выбор по примечанию источника")
        if any(re.fullmatch(r"\d{1,2}:\d\d", p) for p in notes):
            notes.append("Уточните время")
        yield make_draft(prefix, day, number, start, end, string(item, "title"), string(item, "teacher"),
                         string(item, "room"), "; ".join(notes), item["online"],
                         labels[n] if labels else "", note, external, f"{day}:{index}:{n}", row, course, kind, declared_family)
    if companion:
        yield make_draft(prefix, day, number, start, end, "Научно-исследовательская работа", "",
                         "ВНИИЭФ", "По примечанию источника", False, "", False,
                         external, f"{day}:{index}:companion", row, course)


def validate_day(row, course, day):
    try:
        if row["date"] != day or type(row["course"]) is not int or row["course"] != course:
            raise InvalidSource("wrong_day")
        entries, groups, slots = (row[k] for k in ("lessons", "groups", "slots"))
        if any(not isinstance(value, list) for value in (entries, groups, slots)) or len(entries) > 500:
            raise InvalidSource("day_arrays")
        if row["semester"] is None:
            if entries or groups or slots or row["published_at"] is not None:
                raise InvalidSource("unknown_term_payload")
            return None, (), (), ()
        sem = row["semester"]
        term = Term(string(sem, "academic_year"), string(sem, "name"), str(integer(sem["id"])))
        year = re.fullmatch(r"(\d{4})/(\d{4})", term.year)
        if not year or int(year[2]) != int(year[1])+1 or not term.name:
            raise InvalidSource("term")
        catalog = tuple(sorted((Group(string(g,"prefix"),string(g,"name"),string(g,"department"))
                                for g in groups), key=lambda g:g.prefix))
        prefixes = {g.prefix for g in catalog}
        schedule = tuple(sorted(map(slot, slots)))
        if (len(prefixes) != len(catalog) or len({g.name for g in catalog}) != len(catalog)
                or any(not g.name or not g.prefix for g in catalog) or
                len({s[0] for s in schedule}) != len(schedule)):
            raise InvalidSource("duplicate_catalog")
        marker = row["published_at"]
        if marker is None:
            if entries:
                raise InvalidSource("unpublished_entries")
            return term, catalog, schedule, ()
        datetime.fromisoformat(marker)
        if not prefixes or not schedule:
            raise InvalidSource("empty_catalog")

        projections = defaultdict(Counter)
        research = set()
        for entry in entries:
            group = string(entry,"group")
            shared = entry["groups"]
            if (not isinstance(shared,list) or len(set(shared)) != len(shared) or
                    group not in shared or not set(shared) <= prefixes or slot(entry["slot"]) not in schedule):
                raise InvalidSource("projection")
            signature = canonical({**{k:v for k,v in entry.items() if k != "group"}, "groups": sorted(shared)})
            projections[signature][group] += 1
            children = entry["subgroups"]
            if not isinstance(children, list) or len(children) > 16:
                raise InvalidSource("subgroups")
            if any(subject(string(item,"title"),course,"class")[0] == "research"
                   for item in (entry, *children)):
                research.add((group,slot(entry["slot"])[0]))
        for sig, counts in projections.items():
            if set(counts) != set(json.loads(sig)["groups"]) or len(set(counts.values())) > 1:
                raise InvalidSource("missing_projection")
        events = tuple(e for i,row in enumerate(entries) for e in expand(
            row,day,i,course,(row["group"],slot(row["slot"])[0]) in research))
        return term, catalog, schedule, events
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError) as error:
        if isinstance(error, InvalidSource):
            raise
        raise InvalidSource("day_schema") from error


def day_hash(row):
    return digest({**row, **{name:sorted(map(canonical,row[name])) for name in ("groups","slots","lessons")}})


def collect(client, course: int, monday: date):
    deadline = time.monotonic() + 450
    by_term = defaultdict(list)
    status = {}
    for offset in range(28):
        day = (monday + timedelta(days=offset)).isoformat()
        raw = client.day(course, day, deadline)
        term, groups, slots, events = validate_day(raw, course, day)
        status[day] = "unknown" if not term else "unpublished" if raw["published_at"] is None else "ok"
        if term is not None:
            by_term[term].append((offset, raw, groups, slots, events))
    segments = []
    for term, rows in by_term.items():
        indexes = [row[0] for row in rows]
        markers = {row[1]["published_at"] for row in rows}
        if indexes != list(range(indexes[0], indexes[-1]+1)) or len({(r[2],r[3]) for r in rows}) != 1:
            raise InvalidSource("inconsistent_segment")
        if None in markers:
            for _, raw, *_ in rows:
                status[raw["date"]] = "unpublished"
            continue
        if len(markers) != 1:
            raise InvalidSource("changed_marker")
        sample = rows[0][1]
        control = client.day(course,sample["date"],deadline)
        validate_day(control,course,sample["date"])
        if day_hash(sample) != day_hash(control):
            raise InvalidSource("changed_control")
        segments.append(Segment(course,term,sample["published_at"],rows[0][2],
                                {r[1]["date"]:day_hash(r[1]) for r in rows},
                                tuple(e for *_, events in rows for e in events),
                                slots=rows[0][3], column_order=tuple(clean(g["prefix"]) for g in sample["groups"])))
    return segments, status
