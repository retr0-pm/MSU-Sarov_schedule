"""Opt-in, one paced pass. Keep original data in a private temporary directory only."""

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
import tempfile, subprocess, sys, struct, json, time, hashlib
from msu_sarov import source, exams
from msu_sarov.model import MOSCOW
from msu_sarov.store import Store


class Client(source.Client):
    def __init__(self):
        super().__init__()
        self.raw = {}
        self.volume = Counter()

    def get(self, url, kind, *args, **kwargs):
        data = super().get(url, kind, *args, **kwargs)
        self.volume[kind] += len(data)
        self.next_request += 2.3
        return data

    def day(self, course, day, deadline):
        doc = super().day(course, day, deadline)
        self.raw[course, day] = doc
        return doc


def main():
    c = Client()
    now = datetime.now(MOSCOW)
    monday = now.date() - timedelta(days=now.weekday())
    start = time.monotonic()
    courses = source.discover(c.get(source.SCHEDULE, "html"))
    print(now.isoformat(), courses, monday)
    catalog, terms = {}, {}
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "audit.db")
        for course in courses:
            segments, status = source.collect(c, course, monday)
            print(
                course,
                Counter(status.values()),
                store.apply_course(course, segments, status, now),
            )
            for s in segments:
                terms[s.term.year, s.term.name] = s.term
                catalog[course] = s.groups
                print(s.term, s.marker, [(g.prefix, g.name) for g in s.groups])
                raw = [r for d in s.days for r in c.raw[course, d]["lessons"]]
                expected = Counter()
                extras = Counter()
                for d in s.days:
                    doc = c.raw[course, d]
                    for r in doc["lessons"]:
                        for child in r["subgroups"] or [r]:
                            expected[
                                r["group"],
                                d,
                                int(r["slot"]["number"]),
                                source.clean(child["title"]),
                                source.clean(child["teacher"]),
                                source.clean(child["room"]),
                            ] += 1
                        if r["subgroups"]:
                            extras["parents"] += 1
                        if r["is_note"]:
                            extras["notes"] += 1
                observed = Counter(
                    (e.prefix, e.day, e.slot, e.title, e.teacher_text, e.room)
                    for e in s.events
                    if not e.locator.endswith(":companion")
                )
                print(
                    len(raw),
                    sum(expected.values()),
                    len(s.events),
                    extras,
                    "missing",
                    sum((expected - observed).values()),
                    "extra",
                    sum((observed - expected).values()),
                    "repeat",
                    sum(n - 1 for n in expected.values()),
                    "empty",
                    [d for d in s.days if not c.raw[course, d]["lessons"]],
                )
                print(
                    Counter(e.prefix for e in s.events),
                    Counter(e.family for e in s.events),
                    Counter(e.kind for e in s.events),
                    Counter(e.mode for e in s.events),
                )
                print("times", Counter((e.start_min, e.end_min) for e in s.events))
                print(
                    "consultations",
                    [
                        (e.prefix, e.day, e.start_min, e.end_min, e.kind)
                        for e in s.events
                        if "консультац" in (e.title + e.notes).lower()
                    ],
                )
                print(
                    "language teams",
                    len({e.teacher_text for e in s.events if "язык" in e.title_key}),
                )
                print(
                    "examples",
                    [
                        (
                            e.prefix,
                            e.day,
                            e.title[:40],
                            e.start_min,
                            e.end_min,
                            e.kind,
                            e.subgroup,
                            e.mode,
                        )
                        for e in s.events
                        if e.family != "regular"
                        or e.subgroup
                        or e.mode != "unspecified"
                    ][:12],
                )
        print("api_seconds", round(time.monotonic() - start, 2), c.volume)
        links = exams.discover_exams(c.get(source.EXAMS, "html"))
        print("links", len(links))
        for course, url in links[:6]:
            body = c.get(url, "pdf")
            data = subprocess.run(
                [sys.executable, "-m", "msu_sarov.exams"],
                input=struct.pack("!I", len(body)) + body,
                capture_output=True,
                timeout=25,
                check=True,
            )
            pages = json.loads(data.stdout[4:])
            s = exams.parse_pages(pages, course, catalog[course], terms, body, url)
            print(
                course,
                url.split("/")[4],
                hashlib.sha256(body).hexdigest()[:12],
                len(pages),
                sum(len(p[1]) - 1 for p in pages),
                len(s.events),
                min(s.days),
                max(s.days),
                Counter(e.prefix for e in s.events),
                "multi",
                sum(e.start_min is None for e in s.events),
            )
            print(
                "rows",
                [
                    (r[0], r[1], r[2], (r[3] or "")[:26])
                    for _, rs in pages
                    for r in rs[1:]
                    if any(r)
                ],
            )
        print(c.volume)
        store.close()


if __name__ == "__main__":
    main()
