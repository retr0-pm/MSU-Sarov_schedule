from __future__ import annotations

import hashlib
import json
import re
import socket
import struct
import sys
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

from .model import InvalidSource, Segment, clean, minute
from .source import EXAMS, check_url, make_draft


class ExamLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tab = None
        self.panel = None
        self.tabs = {}
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button" and attrs.get("data-exams-course") is not None:
            self.tab = attrs["data-exams-course"]
        if "data-exams-panel" in attrs:
            self.panel = attrs["data-exams-panel"]
        if tag == "a" and self.panel is not None and "exams-document" in attrs.get("class","").split():
            self.links.append((self.panel,check_url(urljoin(EXAMS,attrs.get("href","")),pdf=True)))

    def handle_endtag(self, tag):
        if tag == "button":
            self.tab = None

    def handle_data(self, data):
        if self.tab is not None:
            match = re.fullmatch(r"(\d+) курс",clean(data))
            if match:
                self.tabs[self.tab] = int(match[1])


def discover_exams(body):
    parser = ExamLinks()
    parser.feed(body.decode("utf-8"))
    return sorted({(parser.tabs[p],url) for p,url in parser.links if p in parser.tabs})


def read_exact(stream,n):
    result = bytearray()
    while len(result)<n:
        chunk = stream.read(n-len(result))
        if not chunk:
            raise EOFError("short pdf reply")
        result.extend(chunk)
    return bytes(result)


def extract(socket_path,body):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
        conn.settimeout(30)
        conn.connect(socket_path)
        conn.sendall(struct.pack("!I",len(body))+body)
        with conn.makefile("rb") as stream:
            n, = struct.unpack("!I",read_exact(stream,4))
            if not 0<n<=1024**2:
                raise InvalidSource("pdf_reply")
            output = json.loads(read_exact(stream,n))
    if not isinstance(output,list) or not output or len(output)>10:
        raise InvalidSource("pdf_extract")
    return output


def extract_tables(body):
    import io
    import pdfplumber
    pages = []
    with pdfplumber.open(io.BytesIO(body)) as pdf:
        if not 1<=len(pdf.pages)<=10:
            raise InvalidSource("pdf_page_count")
        for page in pdf.pages:
            tables = page.find_tables()
            if len(tables)!=1:
                raise InvalidSource("pdf_tables")
            table = tables[0]
            text = page.crop((0,0,page.width,table.bbox[1])).extract_text() or ""
            rows = table.extract()
            if len(rows)>150 or any(len(row)!=6 for row in rows):
                raise InvalidSource("pdf_rows")
            if any(len(cell or "")>8192 for row in rows for cell in row):
                raise InvalidSource("pdf_cell_limit")
            pages.append([text,rows])
    return pages


def worker():
    """Socket-activated worker. Input is a bounded length-prefixed document."""
    try:
        stream = sys.stdin.buffer
        count, = struct.unpack("!I",read_exact(stream,4))
        if not 0<count<=5*1024**2:
            raise InvalidSource("pdf_size")
        body = read_exact(stream,count)
        if not body.startswith(b"%PDF-"):
            raise InvalidSource("pdf_signature")
        result = json.dumps(extract_tables(body),ensure_ascii=False).encode()
        if len(result)>1024**2:
            result = b"null"
    except Exception:
        result = b"null"
    sys.stdout.buffer.write(struct.pack("!I",len(result))+result)


def parse_pages(pages, course, groups, terms, body, document_url=None):
    """Interpret observed Russian exam-table layout and validate every row."""
    if document_url is not None:
        check_url(document_url,pdf=True)
    groups = {g.name:g for g in groups}
    expected = None
    events = []
    used = set()
    for page,(header,rows) in enumerate(pages,1):
        header = clean(header).casefold()
        identity = re.search(r"\b(\d{4}/\d{4})\s+учебный год.*?для\s+(\d+)-го курса",header)
        if (not identity or int(identity[2])!=course or "экзаменационной сессии" not in header):
            raise InvalidSource("pdf_header")
        if "зимней" in header:
            season, term_name = "winter","Осенний семестр"
        elif "летней" in header:
            season, term_name = "summer","Весенний семестр"
        else:
            raise InvalidSource("pdf_season")
        program = re.search(r"(?:\d{2}\.){2}\d{2}",header)
        ident = (identity[1],term_name,season,program[0] if program else "")
        if not ident[-1] or expected is not None and expected != ident:
            raise InvalidSource("pdf_scope")
        expected = ident
        if not rows or [clean(x or "").casefold() for x in rows[0]] != [
                "дата","время","группа","дисциплина","преподаватель","аудитория"]:
            raise InvalidSource("pdf_columns")
        for index,row in enumerate(rows[1:],1):
            values = [clean(cell or "") for cell in row]
            if not any(values):
                continue
            d,t,names,title,teacher,room = values
            try:
                match = re.fullmatch(r"(\d\d)\.(\d\d)\.?",d)
                if not match:
                    raise InvalidSource("pdf_date")
                day,month = map(int,match.groups())
                if (season=="winter" and month not in (12,1,2) or
                        season=="summer" and month not in (5,6,7,8)):
                    raise InvalidSource("pdf_month")
                year = int(ident[0].split("/")[0 if month == 12 else 1])
                day = date(year,month,day).isoformat()
                clocks = [minute(token) for token in t.split()]
                selected = [groups[s.strip()] for s in names.split(",")]
                if not title or not clocks or not selected or len(set(selected))!=len(selected):
                    raise InvalidSource("pdf_row")
            except (KeyError,ValueError) as error:
                raise InvalidSource("pdf_row") from error
            for group in selected:
                used.add(group)
                notes = "" if len(clocks)==1 else f"В ведомости указано {t}. Уточните время на сайте."
                events.append(make_draft(group.prefix,day,None,clocks[0] if len(clocks)==1 else None,
                            None,title,teacher,room,notes,False,"",False,None,
                            f"pdf:{page}:{index}:{group.prefix}", {"cells":row,"document":document_url},course,"exam"))
    if not events or expected is None:
        raise InvalidSource("pdf_empty")
    year, name, season, program = expected
    term = terms.get((year,name))
    if term is None:
        raise InvalidSource("pdf_no_term")
    first = date.fromisoformat(min(e.day for e in events))
    last = date.fromisoformat(max(e.day for e in events))
    if (last-first).days>120:
        raise InvalidSource("pdf_span")
    marker = hashlib.sha256(body).hexdigest()
    coverage = {(first+timedelta(days=n)).isoformat():marker for n in range((last-first).days+1)}
    return Segment(course,term,marker,tuple(sorted(used,key=lambda g:g.prefix)),
                   coverage,tuple(events),"exam",season+":"+program,document_url)


def worker_is_limited(cgroup=Path("/proc/self/cgroup"), root=Path("/sys/fs/cgroup")):
    """Verify the worker's own effective cgroup v2 setting before reading a document."""
    try:
        group = next(line[3:] for line in cgroup.read_text().splitlines() if line.startswith("0::/"))
        member = root / group.lstrip("/")
        if member == root:
            return False
        return 0 < int((member / "memory.max").read_text()) <= 128 * 1024**2
    except (OSError, ValueError, StopIteration):
        return False


if __name__ == "__main__":
    if sys.argv[1:] == ["--require-memory-limit"] and not worker_is_limited():
        sys.exit("PDF worker refused: cgroup memory.max missing or above 128 MiB")
    worker()
