from collections import defaultdict
from itertools import combinations
import json

from .model import key


def choices(rows):
    by_day = defaultdict(list)
    by_parent = defaultdict(list)
    for row in rows:
        if row["family"] == "notice":
            continue
        by_day[row["day"]].append(row)
        by_parent[(row["snap"],row["locator"].rsplit(":",1)[0])].append(row)
    result = {}
    overlaps = defaultdict(set)
    for (_,parent), entries in by_parent.items():
        raw = json.loads(entries[0]["raw_json"])
        for a,b in combinations(entries,2):
            pair = tuple(sorted((a["variant"],b["variant"])))
            if pair[0] == pair[1]:
                continue
            if (a["subgroup"] and b["subgroup"] and a["subgroup"] != b["subgroup"]
                    and raw.get("subgroups")):
                result[pair] = ("Подгруппы по расписанию", a["day"])
            elif any(r["locator"].endswith(":companion") for r in (a,b)):
                result.setdefault(pair, ("Возможно, на выбор · примечание",a["day"]))
    for day, entries in by_day.items():
        for a,b in combinations(entries,2):
            if a["variant"] == b["variant"] or any(
                    e[f] is None for e in (a,b) for f in ("start_min","end_min")):
                continue
            if a["kind"] != b["kind"] or a["subject"] != b["subject"] and not (
                     a["family"] == b["family"] == "special_course"):
                continue
            if a["subject"] == b["subject"] and not (
                    a["teacher_text"] and b["teacher_text"] and
                    key(a["teacher_text"]) != key(b["teacher_text"])):
                continue
            short = min(e["end_min"]-e["start_min"] for e in (a,b))
            intersection = min(a["end_min"],b["end_min"])-max(a["start_min"],b["start_min"])
            if intersection*2 < short:
                continue
            pair = tuple(sorted((a["variant"],b["variant"])))
            overlaps[pair].add(day)
            if (len(overlaps[pair]) >= 2 or a["family"] == b["family"] == "special_course" or
                    key(a["title"]) in ("иностранный язык","английский язык")):
                result.setdefault(pair, ("Возможно, на выбор · пары пересекаются", min(overlaps[pair])))
    return result
