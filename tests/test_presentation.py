from __future__ import annotations

import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from msu_sarov.bot import Screens, revision
from msu_sarov.presentation import (
    bold, changes_message, italic, lesson_card, lesson_cards, paginate_blocks,
    rich, teacher_label, text_length,
)
from msu_sarov.store import Store
from test_schedule import MONDAY, NOW, publication, sample


class TelegramHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.text = []

    def handle_starttag(self,tag,attrs):
        assert tag in ("b","i") and not attrs
        self.stack.append(tag)

    def handle_endtag(self,tag):
        assert self.stack.pop()==tag

    def handle_data(self,data):
        self.text.append(data)


def decoded(html):
    parser = TelegramHTML()
    parser.feed(html)
    parser.close()
    assert not parser.stack
    return "".join(parser.text)


def lesson(**overrides):
    values = {"eid":"fake","day":"2026-12-15","slot":1,"start_min":540,"end_min":635,
              "family":"regular","source":"api","subject":1,"title":"Методы <численные> & приложения",
              "teacher_text":"Иванов Никита Михайлович","room":"Б202","subgroup":"","notes":"",
              "kind":"lecture","mode":"unspecified"}
    return {**values,**overrides}


class Presentation(unittest.TestCase):
    def test_compact_keeps_slots_and_types_without_changing_records(self):
        lectures = [lesson(),lesson(slot=2,start_min=645,end_min=740,kind="seminar")]
        original = [row.copy() for row in lectures]
        compact = lesson_cards(lectures,True)
        self.assertEqual(len(compact),1)
        self.assertEqual(len(lesson_cards(lectures,False)),2)
        html = lesson_card(compact[0]).html()
        self.assertIn("<b>09:00–10:35</b>",html)
        self.assertIn("<b>10:45–12:20</b>",html)
        self.assertIn("<i>Семинар</i>",html)
        self.assertIn("👤 Иванов Н. М.",decoded(html))
        self.assertEqual(decoded(html).count(lectures[0]["title"]),1)
        self.assertEqual(lectures,original)

    def test_different_teacher_room_subgroup_notes_format_or_gap_split(self):
        for field,value in (("subgroup","2"),("teacher_text","Петров П. А."),("room","101"),
                            ("notes","Другой корпус"),("mode","online"),("subject",2),
                            ("slot",3),("day","2026-12-16"),("kind","exam"),("end_min",None)):
            with self.subTest(field=field):
                first = lesson(end_min=None) if field=="end_min" else lesson()
                second = lesson(slot=2,start_min=645,end_min=740) | {field:value}
                self.assertEqual(len(lesson_cards([first,second],True)),2)

    def test_fio_full_initials_multiple_and_fallback(self):
        examples = {"Иванов Никита Михайлович":"Иванов Н. М.",
                    "Н. М. Иванов":"Иванов Н. М.",
                    "Никита Михайлович Иванов":"Иванов Н. М.",
                    "Н.М. Иванов, Иванова Анна Петровна":"Иванов Н. М., Иванова А. П.",
                    "А. Чан":"А. Чан","Преподаватель кафедры":"Преподаватель кафедры",
                    "Смирнов Алексей Юн":"Смирнов Алексей Юн",
                    "Петрова Анна Ильинична, по согласованию":"Петрова Анна Ильинична, по согласованию"}
        for incoming,expected in examples.items():
            self.assertEqual(teacher_label(incoming),expected)

    def test_long_escaped_pages_preserve_input_and_balanced_tags(self):
        teacher = "😀 <&> "
        original = teacher*750
        block = rich(bold(original),italic("страница > подпись")," & финал")
        pages = paginate_blocks([block],3100)
        self.assertGreater(len(pages),1)
        self.assertTrue(all(text_length(decoded(page.html()))<=3100 for page in pages))
        self.assertEqual("".join(decoded(page.html()) for page in pages),
                         original+"страница > подпись & финал")

    def test_exam_credit_and_consultation_from_legacy_rows(self):
        for example,expected in ((lesson(kind="exam"),"Экзамен"),(lesson(kind="credit"),"Зачёт"),
                                 (lesson(kind="exam",title="Консультация по физике"),"Консультация")):
            rendered = lesson_card([example],session=True).html()
            self.assertIn(f"<i>{expected}</i>",rendered)
            self.assertNotIn("Ведомость",decoded(rendered))
        self.assertIn("Время уточняется",decoded(lesson_card([lesson(start_min=None)],True).html()))

    def test_notifications_semantic_and_html(self):
        before = lesson()
        after = lesson(end_min=620,room="<А&Б>")
        html = changes_message([([before],[after],"matched")]).html()
        self.assertIn("09:00–10:35 → 15 декабря · 09:00–10:20",decoded(html))
        self.assertIn("Б202 → <А&Б>",decoded(html))
        self.assertIn("&lt;А&amp;Б&gt;",html)
        text = decoded(changes_message([([before],[],"single"),([],[after],"single")]).html())
        self.assertIn("Убрано из вашего расписания",text)
        self.assertIn("Добавлено в ваше расписание",text)
        self.assertNotIn("перенос",text)


class DisplayMigration(unittest.TestCase):
    def test_upgrade_v1_and_persist_without_invalidating_queue(self):
        with tempfile.TemporaryDirectory() as work:
            database=Path(work)/"v1.sqlite3"
            store=Store(database)
            store.publish(publication(),NOW)
            group=store.scalar("SELECT id FROM cohorts WHERE prefix='Г'")
            now=int(NOW.timestamp())
            before = sample()
            for uid in (12,13):
                store.edit(uid,None,("group",group,True),uid,now)
                store.edit(uid,revision(store.profile(uid)),("notify",None,True),uid+20,now)
            sid=store.scalar("SELECT id FROM subjects WHERE gid=? ORDER BY id DESC",(group,))
            store.edit(12,revision(store.profile(12)),("subject",sid,False),98,now)
            before[0]["room"]="202"
            store.publish(publication({0:before,2:sample(),7:sample()}),NOW)
            queue=store.rows("SELECT uid,rev,state FROM outbox ORDER BY id")
            self.assertTrue(queue)
            store.db.execute("ALTER TABLE users DROP COLUMN display_mode")
            store.db.execute("ALTER TABLE feeds DROP COLUMN pending_basis")
            store.db.execute("ALTER TABLE feeds DROP COLUMN document_url")
            store.db.execute("PRAGMA user_version=1")
            store.close()
            store=Store(database)
            self.assertEqual(store.scalar("PRAGMA user_version"),4)
            profile=store.profile(12)
            self.assertEqual(profile["display_mode"],"compact")
            self.assertEqual(profile["notify"],1)
            self.assertIn(sid,store.rules(12)[0])
            self.assertEqual(store.rows("SELECT uid,rev,state FROM outbox ORDER BY id"),queue)
            store.edit(12,revision(profile),("format",None,"detailed"),300,now)
            store.close()
            store=Store(database)
            try:
                self.assertEqual(store.profile(12)["display_mode"],"detailed")
                self.assertEqual(store.profile(13)["display_mode"],"compact")
                self.assertEqual(store.profile(12)["rev"],profile["rev"])
                self.assertEqual(store.rows("SELECT uid,rev,state FROM outbox ORDER BY id"),queue)
                store.check(thorough=True)
            finally:
                store.close()


class ScreenPresentation(unittest.IsolatedAsyncioTestCase):
    async def test_session_has_safe_pdf_link_and_no_repeat_labels(self):
        rows = [lesson(day="2027-01-05",kind="exam",slot=None,end_min=None,source="exam"),
                lesson(day="2027-01-09",kind="credit",slot=None,end_min=None,source="exam")]
        async def call(op,*args):
            if op=="view":
                profile={"gid":1,"course":1,"name":"Группа <1>","rev":0,"catalog_rev":0,"display_mode":"compact"}
                return profile,rows,{r["day"]:1 for r in rows},[]
            self.assertEqual(op,"exam_documents")
            return [{"scope":"winter:01","url":"https://sarov.msu.ru/media/10/exams.pdf"},
                    {"scope":"winter:01","url":"https://example.org/media/10/other.pdf"}]
        screen = await Screens(call,{},"Оператор").timetable(1,"exams",(0,0),MONDAY)
        text = decoded(screen.text.html())
        self.assertIn("Зимняя сессия",text)
        self.assertIn("Январь 2027",text)
        self.assertIn("5 января · Вторник",text)
        self.assertIn("9 января · Суббота",text)
        self.assertIn("Зачёт",text)
        links = [target for row in screen.buttons for _,target in row if isinstance(target,str)]
        self.assertIn("https://sarov.msu.ru/media/10/exams.pdf",links)
        self.assertNotIn("https://example.org/media/10/other.pdf",links)
