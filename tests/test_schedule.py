from __future__ import annotations

import copy
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from msu_sarov import diff, exams
from msu_sarov.bot import Buttons, revision
from msu_sarov.catalog import choices
from msu_sarov.delivery import Outcome, claim, complete, recover
from msu_sarov.presentation import bold, paginate_blocks
from msu_sarov.model import Group, InvalidSource, MOSCOW, Term
from msu_sarov.source import collect, decode_json, discover, validate_day
from msu_sarov.store import Stale, Store

MONDAY = date(2026,12,14)
NOW = datetime(2026,12,14,8,tzinfo=MOSCOW)
MARKER = "2026-12-14 08:00:00"
SLOTS = [{"number":str(i+1),"start":f"{9+i*2:02}:00","end":f"{10+i*2:02}:35"} for i in range(4)]
GROUPS = [{"prefix":"Г","name":"Г-1","department":"Математика"},
          {"prefix":"Д","name":"Д-1","department":"Физика"}]
FIXTURES = Path(__file__).resolve().parents[1]/"research"/"fixtures"


def lesson(title,teacher="",room="101",slot=1,details="",group="Г"):
    return {"title":title,"teacher":teacher,"room":room,"slot":SLOTS[slot-1],
            "public_details":details,"group":group,"groups":[group],"online":False,
            "is_note":False,"subgroups":[]}


def sample():
    return [lesson("Спецсеминар Процессы переноса","А",slot=1),
            lesson("Спецсеминар «Численные методы»","Б",slot=1),
            lesson("Иностранный язык","X",slot=2),lesson("Иностранный язык","Y",slot=2),
            lesson("Квантовая физика",slot=2,group="Д")]


class FakeSource:
    def __init__(self, rows=None, failure=None, start=MONDAY):
        self.rows = {0:sample(),2:sample(),7:sample()} if rows is None else rows
        self.calls = []
        self.failure = failure
        self.start = start

    def day(self,course,day,deadline):
        self.calls.append((course,day))
        offset = (date.fromisoformat(day)-self.start).days
        raw = dict(course=course,date=day,semester={"id":1,"academic_year":"2026/2027",
                   "name":"Осенний семестр"},published_at=MARKER,groups=GROUPS,slots=SLOTS,
                   lessons=self.rows.get(offset,[]))
        raw = copy.deepcopy(raw)
        return self.failure(raw,len(self.calls)) if self.failure else raw


def publication(rows=None,**kwargs):
    return collect(FakeSource(rows,**kwargs),1,kwargs.get("start",MONDAY))[0][0]


class SourceTests(unittest.TestCase):
    def test_t1_discover_and_fixtures(self):
        html = b'<button data-course="9"></button><article data-public-schedule><button data-course="4"></button></article>'
        self.assertEqual(discover(html),(4,))
        for path in FIXTURES.glob("*.json"):
            with self.subTest(path=path.name):
                raw = decode_json(path.read_bytes())
                term,groups,slots,entries = validate_day(raw,raw["course"],raw["date"])
                if path.name.startswith("1-2026-08"):
                    self.assertIsNone(term)
                if path.name.startswith("2-2026-12-08"):
                    self.assertEqual({e.subgroup for e in entries},{"1 подгруппа","2 подгруппа"})
                if path.name.startswith("2-2026-12-14"):
                    self.assertEqual(len(entries),4)
                if path.name.startswith("1-2026-12-18"):
                    self.assertEqual(entries[0].start_min,14*60+10)

    def test_t2_duplicate_and_invalid(self):
        for body in (b'{"x":0,"x":1}',b'{"x":NaN}',b'<h1>200</h1>',b'{"x":'+b'['*20+b'0'+b']'*20+b'}'):
            with self.assertRaises(InvalidSource):
                decode_json(body)
        for details in ("окончание: 08:00","начало: 13:15; начало в 13:16","Окончание: 25:00"):
            with self.assertRaises(InvalidSource):
                publication({0:[lesson("Математика",details=details)]})
        segment = publication({0:[lesson("Математика",details="Лабораторная работа; окончание в 10:11")]*2})
        self.assertEqual([e.kind for e in segment.events],["lab","lab"])
        self.assertEqual(segment.events[0].end_min,611)

    def test_t2_projection_full(self):
        a,b = lesson("Общая пара"),lesson("Общая пара",group="Д")
        a["groups"] = b["groups"] = ["Г","Д"]
        self.assertEqual(len(publication({0:[a,b]}).events),2)
        with self.assertRaises(InvalidSource):
            publication({0:[a]})

    def test_t3_exam_parser(self):
        page = ["РАСПИСАНИЕ ЗИМНЕЙ ЭКЗАМЕНАЦИОННОЙ СЕССИИ на 2026/2027 учебный год для 1-го курса (01.04.02)",
                [["Дата","Время","Группа","Дисциплина","Преподаватель","Аудитория"],
                 ["13.01","09:00\n11:00","Г-1, Д-1","Методы","А",""],
                 ["05.01","10:00","Г-1","Математика","Б","101"]]]
        term = Term("2026/2027","Осенний семестр","1")
        result = exams.parse_pages([page],1,[Group(**g) for g in GROUPS],
                                   {(term.year,term.name):term},b"synthetic")
        self.assertEqual(len(result.events),3)
        self.assertEqual(len(result.days),9)
        self.assertIsNone(result.events[0].start_min)
        self.assertIsNone(result.events[-1].end_min)
        self.assertEqual(result.events[-1].day,"2027-01-05")
        page[1][1][2] = "Чужая группа"
        with self.assertRaises(InvalidSource):
            exams.parse_pages([page],1,[Group(**g) for g in GROUPS],{(term.year,term.name):term},b"x")

    def test_t9_fail_every_request(self):
        for index in range(1,30):
            def stop(raw,i):
                if i==index:
                    raise TimeoutError("synthetic transport failure")
                return raw
            with self.subTest(request=index),self.assertRaises(TimeoutError):
                collect(FakeSource(failure=stop),1,MONDAY)

    def test_t9_midload_and_control(self):
        for index in (2,29):
            def changed(raw,i):
                if i==index:
                    raw["published_at"]="2026-12-14 08:30:00"
                return raw
            with self.assertRaises(InvalidSource):
                collect(FakeSource(failure=changed),1,MONDAY)
        def reorder(raw,_):
            raw["lessons"].reverse()
            return raw
        self.assertEqual(len(collect(FakeSource(failure=reorder),1,MONDAY)[0]),1)

    def test_t10_term_boundary(self):
        def semester(raw,i):
            if raw["date"]>="2027-02-01":
                raw["semester"] = {"id":2,"name":"Весенний семестр","academic_year":"2026/2027"}
                raw["published_at"] = None
                raw["lessons"] = []
            return raw
        monday = date(2027,1,18)
        feeds,status = collect(FakeSource(rows={},failure=semester,start=monday),1,monday)
        self.assertEqual(len(feeds[0].days),14)
        self.assertEqual(status["2027-02-01"],"unpublished")
        self.assertEqual(status["2027-01-31"],"ok")


class Integration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"test.sqlite"
        self.store = Store(self.path,wal=True)
        self.addCleanup(self.store.close)
        self.feed,s = self.store.publish(publication(),NOW)
        self.assertEqual(s,"promoted")
        self.gid = next(g["id"] for g in self.store.available(MONDAY.isoformat()) if g["prefix"]=="Г")
        self.now = int(NOW.timestamp())
        self.update = 0

    def edit(self,uid,*action):
        self.update+=1
        return self.store.edit(uid,revision(self.store.profile(uid)),action,self.update,self.now)

    def start(self,*uids):
        for uid in uids:
            self.edit(uid,"group",self.gid,True)

    def day(self,uid):
        day = MONDAY.isoformat()
        return self.store.view(uid,day,day)[1]

    def test_t4_classification(self):
        self.start(1)
        _,events,_,_ = self.store.catalog(1,MONDAY.isoformat())
        classified = choices(events)
        self.assertEqual(len(classified),1)
        self.assertIn("Возможно",next(iter(classified.values()))[0])
        self.assertEqual(len(self.day(1)),4)

    def test_t5_two_profiles_and_restart(self):
        self.start(1,2)
        self.assertEqual([len(self.day(uid)) for uid in (1,2)],[4,4])
        entries = {e["teacher_text"]:e for e in self.day(1)}
        self.edit(1,"branches",[entries[k]["variant"] for k in ("Б","Y")],False)
        self.edit(2,"branches",[entries[k]["variant"] for k in ("А","X")],False)
        for uid,team in ((1,{"А","X"}),(2,{"Б","Y"})):
            self.assertEqual({e["teacher_text"] for e in self.day(uid)},team)
            self.edit(uid,"notify",None,True)
        rows = sample()
        rows[0]["room"] = "202"
        after = publication({0:rows,2:sample(),7:sample()})
        self.assertEqual(self.store.publish(after,NOW)[1],"promoted")
        job = claim(self.store,self.now+31)
        self.assertEqual(job.uid,1)
        self.assertIn("101 → 202",job.text)
        self.assertNotIn("Численные",job.text)
        complete(self.store,job,Outcome("ok",message_id=42),self.now+31)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/"backup.sqlite"
            self.store.backup(target)
            recovered = Store(target)
            try:
                self.assertIsNone(claim(recovered,self.now+70))
                self.assertEqual(recovered.publish(after,NOW)[1],"unchanged")
            finally:
                recovered.close()
        self.assertEqual(self.store.rows("SELECT uid,state FROM outbox"),[dict(uid=1,state="sent")])

    def test_t6_priorities_and_group_roundtrip(self):
        self.start(1)
        event = next(e for e in self.day(1) if e["teacher_text"]=="X")
        self.edit(1,"subject",event["subject"],False)
        self.edit(1,"branches",[event["variant"]],True)
        self.assertEqual({e["teacher_text"] for e in self.day(1)},{"А","Б","X"})
        other = next(g["id"] for g in self.store.available(MONDAY.isoformat()) if g["prefix"]=="Д")
        self.edit(1,"notify",None,True)
        self.edit(1,"group",other,True)
        self.assertFalse(self.store.profile(1)["notify"])
        self.edit(1,"group",self.gid,True)
        self.assertEqual(len(self.day(1)),3)
        self.edit(1,"reset",None,True)
        self.assertEqual(len(self.day(1)),4)

    def test_t8_identifiers_and_order(self):
        self.start(1)
        prev = sorted((e["eid"],e["variant"]) for e in self.day(1))
        rows = {0:list(reversed(sample())),2:sample(),7:list(reversed(sample()))}
        self.assertEqual(self.store.publish(publication(rows),NOW)[1],"unchanged")
        self.assertEqual(sorted((e["eid"],e["variant"]) for e in self.day(1)),prev)
        rows[0][3]["room"]="202"
        self.assertEqual(self.store.publish(publication(rows),NOW)[1],"promoted")
        self.assertEqual(sorted((e["eid"],e["variant"]) for e in self.day(1)),prev)

    def test_t8_changed_fields_and_ambiguous_match(self):
        old = publication().events[0]
        record = dict(day=old.day,start_min=old.start_min,end_min=old.end_min,slot=1,
                      title=old.title,kind=old.kind,subgroup="",room="101",mode="unspecified",
                      notes="",teacher_text="X",eid="previous",subject=1,variant=1,
                      locator="0",external=None)
        record["fingerprint"] = diff.fingerprint(record)
        for field,value in (("subgroup","2"),("mode","online"),("notes","Уточнение"),
                            ("kind","exam"),("room","202"),("teacher_text","Y"),
                            ("start_min",545),("end_min",620),("day","2026-12-15")):
            with self.subTest(field=field):
                changed = dict(record,**{field:value})
                changed["fingerprint"] = diff.fingerprint(changed)
                self.assertNotEqual(record["fingerprint"],changed["fingerprint"])
                self.assertEqual(len(diff.match([record],[changed])[0]),1)
        other = dict(record,day="2026-12-15")
        other["fingerprint"] = diff.fingerprint(other)
        moved = dict(record,day="2026-12-16")
        moved["fingerprint"] = diff.fingerprint(moved)
        self.assertEqual(diff.match([record,other],[moved]),([], [([0,1],[0])]))

    def test_t8_parallel_teacher_room_swap_is_uncertain(self):
        def row(team,room,variant):
            data = dict(day=MONDAY.isoformat(),start_min=540,end_min=635,slot=1,
                        title="Язык",kind="class",subgroup="",room=room,mode="unspecified",
                        notes="",teacher_text=team,eid="",subject=1,variant=variant,external=None)
            data["fingerprint"] = diff.fingerprint(data)
            return data
        original = [row("X","101",1),row("Y","202",2)]
        fresh = [row("X","202",1),row("Y","101",2)]
        self.assertEqual(diff.match(original,fresh),([], [([0,1],[0,1])]))

    def test_t8_confirm_variant_change_and_filter_both_sides(self):
        self.start(1,2)
        entries = {e["teacher_text"]:e for e in self.day(1)}
        self.edit(1,"branches",[entries["Y"]["variant"]],False)
        self.edit(2,"branches",[entries["X"]["variant"]],False)
        for uid in (1,2):
            self.edit(uid,"notify",None,True)
        rows = sample()
        rows[3]["slot"] = SLOTS[2]
        baseline = publication({0:rows,2:sample(),7:sample()})
        self.assertEqual(self.store.publish(baseline,NOW)[1],"pending")
        modified_at = NOW+timedelta(minutes=11)
        self.assertEqual(self.store.publish(baseline,modified_at)[1],"promoted")
        self.store.db.execute("DELETE FROM outbox")
        rows[2]["teacher"]="Y"
        replacement = publication({0:rows,2:sample(),7:sample()})
        self.assertEqual(self.store.publish(replacement,modified_at)[1],"pending")
        self.assertEqual(self.store.publish(replacement,NOW+timedelta(minutes=22))[1],"promoted")
        before = claim(self.store,self.now+22*60+32)
        after = claim(self.store,self.now+22*60+32)
        self.assertEqual((before.uid,after.uid),(1,2))
        self.assertIn("Убрано из вашего расписания",before.text)
        self.assertNotIn("Стало",before.text)
        self.assertIn("Добавлено в ваше расписание",after.text)
        self.assertNotIn("Было",after.text)

    def test_t9_small_loss_large_loss_and_coverage(self):
        self.start(1)
        self.edit(1,"notify",None,True)
        rows = {0:sample()[1:],2:sample(),7:sample()}
        missing = publication(rows)
        self.assertEqual(self.store.publish(missing,NOW)[1],"pending")
        self.assertEqual(len(self.day(1)),4)
        self.assertEqual(self.store.scalar("SELECT count(*) FROM outbox"),0)
        self.assertEqual(self.store.publish(missing,NOW+timedelta(minutes=9))[1],"pending")
        self.assertEqual(self.store.publish(missing,NOW+timedelta(minutes=10))[1],"promoted")
        self.assertEqual(len(self.day(1)),3)
        self.assertEqual(self.store.publish(publication({}),NOW+timedelta(minutes=10))[1],"quarantine")
        with self.assertRaises(InvalidSource):
            self.store.apply_course(1,[],{MONDAY.isoformat():"unpublished"},NOW)
        self.assertEqual(len(self.day(1)),3)

    def test_t10_new_window(self):
        self.start(1)
        self.edit(1,"notify",None,True)
        segment = publication({0:sample(),21:sample()},start=MONDAY+timedelta(days=7))
        self.assertEqual(self.store.publish(segment,NOW+timedelta(days=7))[1],"promoted")
        self.assertEqual(self.store.scalar("SELECT count(*) FROM outbox"),0)

    def enqueue(self):
        self.start(1)
        self.edit(1,"notify",None,True)
        rows = sample()
        rows[0]["room"]="202"
        self.store.publish(publication({0:rows,2:sample(),7:sample()}),NOW)

    def test_t11_rev_cas_and_edit_obsoletes(self):
        self.enqueue()
        expected = revision(self.store.profile(1))
        self.edit(1,"notify",None,False)
        with self.assertRaises(Stale):
            self.store.edit(1,expected,("notify",None,True),987,self.now)
        self.assertIsNone(claim(self.store,self.now+31))
        self.assertEqual(self.store.scalar("SELECT state FROM outbox"),"obsolete")

    def test_t12_uncertain_and_recovery(self):
        self.enqueue()
        self.assertIsNotNone(claim(self.store,self.now+31))
        recover(self.store,self.now+95)
        self.assertIsNone(claim(self.store,self.now+95))
        self.assertEqual(self.store.scalar("SELECT state FROM outbox"),"unknown")

    def test_t12_retry_and_block(self):
        self.enqueue()
        job = claim(self.store,self.now+31)
        complete(self.store,job,Outcome("rate_limited",30),self.now+31)
        self.assertIsNone(claim(self.store,self.now+59))
        job = claim(self.store,self.now+65)
        complete(self.store,job,Outcome("forbidden"),self.now+66)
        self.assertEqual((self.store.profile(1)["notify"],self.store.profile(1)["blocked"]),(0,1))
        self.assertEqual(self.store.scalar("SELECT state FROM outbox"),"dead")

    def test_t12_coalesce_back_to_start(self):
        self.enqueue()
        self.store.publish(publication(),NOW+timedelta(seconds=10))
        self.assertIsNone(claim(self.store,self.now+50))
        self.assertEqual(self.store.rows("SELECT DISTINCT state FROM outbox"),[{"state":"obsolete"}])

    def test_t13_stale_action_and_cascade(self):
        self.enqueue()
        self.start(2)
        other = self.store.scalar("SELECT v.id FROM variants v JOIN subjects s ON v.subject=s.id WHERE s.gid<>?",
                                  (self.gid,))
        with self.assertRaises(Stale):
            self.edit(1,"branches",[other],False)
        self.edit(1,"delete",None,True)
        self.assertIsNone(self.store.profile(1))
        self.assertEqual(self.store.scalar("SELECT count(*) FROM outbox"),0)
        self.assertIsNotNone(self.store.profile(2))

    def test_t14_atomic_write_failure(self):
        old = self.store.scalar("SELECT snap FROM heads")
        self.store.db.execute("""CREATE TRIGGER stop BEFORE INSERT ON events
            BEGIN SELECT RAISE(ABORT,'simulated write failure'); END""")
        rows = sample()
        rows[0]["room"]="202"
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.publish(publication({0:rows,2:sample(),7:sample()}),NOW)
        self.assertEqual(self.store.scalar("SELECT snap FROM heads"),old)
        self.assertEqual(self.store.scalar("SELECT count(*) FROM snapshots"),1)
        self.store.check()


    def test_t14_sqlite_full_keeps_verified_version(self):
        old = self.store.scalar("SELECT snap FROM heads")
        max_pages = self.store.scalar("PRAGMA page_count")
        self.store.db.execute(f"PRAGMA max_page_count={max_pages}")
        huge = {day:[{**e,"public_details":"Уточнение "*600} for e in sample()] for day in range(28)}
        with self.assertRaises(sqlite3.OperationalError) as error:
            self.store.publish(publication(huge),NOW)
        self.assertEqual(error.exception.sqlite_errorcode,sqlite3.SQLITE_FULL)
        self.assertEqual(self.store.scalar("SELECT snap FROM heads"),old)
        self.store.check()

    def test_t14_sigkill_leaves_no_partial_snapshot(self):
        old = self.store.scalar("SELECT snap FROM heads")
        child = """
import os, signal, sqlite3, sys
conn=sqlite3.connect(sys.argv[1])
conn.execute("BEGIN IMMEDIATE")
snap=conn.execute("INSERT INTO snapshots(feed,verified_at,semantic_hash,parser_rev) VALUES(1,1,?,1)",
                  ("0"*64,)).lastrowid
conn.execute("UPDATE heads SET snap=? WHERE feed=1",(snap,))
os.kill(os.getpid(),signal.SIGKILL)
"""
        result = subprocess.run([sys.executable,"-B","-c",child,str(self.path)],timeout=10)
        self.assertEqual(result.returncode,-9)
        reopened = Store(self.path,wal=True)
        try:
            self.assertEqual(reopened.scalar("SELECT snap FROM heads"),old)
            self.assertEqual(reopened.scalar("SELECT count(*) FROM snapshots"),1)
            reopened.check(thorough=True)
        finally:
            reopened.close()


class Interface(unittest.TestCase):
    def test_t7_t13_buttons(self):
        buttons = Buttons()
        nonce = buttons.add(123,[("edit",)],(1,2,3))
        buttons.screens[nonce].message_id = 18
        data = f"v1.{nonce}.0"
        self.assertLessEqual(len(data.encode()),64)
        self.assertEqual(buttons.access(123,18,data)[1],("edit",))
        for uid,mid in ((1,18),(123,99)):
            with self.assertRaises(Stale):
                buttons.access(uid,mid,data)
        buttons.invalidate(123)
        with self.assertRaises(Stale):
            buttons.access(123,18,data)
        pages = paginate_blocks([bold("😀"*7000)],3100)
        self.assertEqual("".join(p.html()[3:-4] for p in pages),"😀"*7000)
        self.assertLessEqual(max(p.size for p in pages),3100)
