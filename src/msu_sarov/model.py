from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")


class InvalidSource(ValueError):
    """The upstream data cannot replace a verified publication."""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def public_text(value: str) -> str:
    return "".join(c for c in value if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf", "Cs"))


def clean(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


# Normalization principles adapted from sarov-schedule-skt225, MIT, retr0-pm,
# 1be1712205b84f8886139f60a9bdb1795301454d. See repository LICENSE.
def key(value: str) -> str:
    value = clean(value).casefold().replace("ё", "е")
    value = value.translate(str.maketrans("«»„“”–—", '"""""--'))
    return re.sub(r"\s*-\s*", "-", value).strip(' "')


def minute(value: str) -> int:
    match = re.fullmatch(r"(\d{1,2}):(\d\d)(?::00)?", value)
    if not match:
        raise InvalidSource("clock")
    hour, mins = map(int, match.groups())
    if hour > 23 or mins > 59:
        raise InvalidSource("clock")
    return hour * 60 + mins


def clock(value: int) -> str:
    return f"{value // 60:02}:{value % 60:02}"


def teachers(value: str) -> tuple[str, ...]:
    if not value:
        return ()
    names = tuple(clean(part) for part in re.split(r"[,;]", value))
    if any(not name or not re.fullmatch(r"[\w. -]+", name) for name in names):
        return (value,)
    return tuple(sorted(set(names), key=key))


@dataclass(frozen=True, slots=True)
class Group:
    prefix: str
    name: str
    department: str


@dataclass(frozen=True, slots=True)
class Term:
    year: str
    name: str
    external: str


@dataclass(frozen=True, slots=True)
class Draft:
    prefix: str
    day: str
    slot: int | None
    start_min: int | None
    end_min: int | None
    title: str
    family: str
    title_key: str
    branch: str
    label: str
    kind: str
    subgroup: str
    room: str
    mode: str
    notes: str
    teacher_text: str
    external: str | None
    locator: str
    raw_json: str


@dataclass(frozen=True, slots=True)
class Segment:
    course: int
    term: Term
    marker: str
    groups: tuple[Group, ...]
    days: dict[str, str]
    events: tuple[Draft, ...]
    source: str = "api"
    scope: str = ""
    document_url: str | None = None
    slots: tuple[tuple[int, int, int], ...] = ()
    column_order: tuple[str, ...] = ()


def future(event, now: datetime) -> bool:
    today = now.astimezone(MOSCOW)
    return event["day"] > today.date().isoformat() or (
        event["day"] == today.date().isoformat()
        and event["start_min"] is not None
        and event["start_min"] * 60 > today.hour * 3600 + today.minute * 60 + today.second
    )
