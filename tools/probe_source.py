"""Opt-in live validation. Print only counts and statuses. No Telegram requests."""
import argparse
import logging
import struct
import subprocess
import sys
import tempfile
from datetime import datetime,timedelta
from pathlib import Path

from msu_sarov import exams
from msu_sarov.model import Group, MOSCOW,Term
from msu_sarov.source import Client,EXAMS,SCHEDULE,collect,discover
from msu_sarov.store import Store

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--full",action="store_true",help="probe the 28-day window for each course")
args = parser.parse_args()
client = Client()
now = datetime.now(MOSCOW)
courses = discover(client.get(SCHEDULE,"html"))
print("courses",courses,flush=True)
if not args.full:
    raise SystemExit(0)

with tempfile.TemporaryDirectory() as work:
    db = Store(Path(work)/"probe.sqlite")
    monday = now.date()-timedelta(days=now.weekday())
    for course in courses:
        segments,status = collect(client,course,monday)
        result = db.apply_course(course,segments,status,now)
        print("api",course,len(segments),sum(len(s.days) for s in segments),
              sum(len(s.events) for s in segments),result,flush=True)
    links = exams.discover_exams(client.get(EXAMS,"html"))
    import json
    for course,url in links:
        body = client.get(url,"pdf")
        result = subprocess.run([sys.executable,"-m","msu_sarov.exams"],
                                input=struct.pack("!I",len(body))+body,capture_output=True,timeout=30,check=True)
        n, = struct.unpack("!I",result.stdout[:4])
        pages = json.loads(result.stdout[4:4+n])
        if not pages:
            raise RuntimeError("exam extraction failed")
        groups = [Group(r["prefix"],r["name"],r["department"]) for r in db.rows(
                  "SELECT * FROM cohorts WHERE course=?",(course,))]
        terms = {(r["year"],r["name"]):Term(**r) for r in db.rows("SELECT year,name,external FROM terms")}
        segment = exams.parse_pages(pages,course,groups,terms,body)
        print("exam",course,len(pages),len(segment.events),len(segment.days),db.publish(segment,now),flush=True)
    db.close()
