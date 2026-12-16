from __future__ import annotations

import asyncio
import json
import random
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from . import diff
from .model import MOSCOW, key
from .presentation import changes_message

JOIN = """SELECT o.*,c.gid,c.delta,c.created,c.before_snap,c.after_snap,s.feed,
        h.snap AS head,u.rev AS actual_rev,u.gid AS actual_gid,u.notify,u.blocked
        FROM outbox o JOIN changes c ON c.id=o.change_id JOIN users u ON u.uid=o.uid
        JOIN snapshots s ON s.id=c.after_snap JOIN heads h ON h.feed=s.feed"""


@dataclass(frozen=True)
class Job:
    uid: int
    attempts: tuple[tuple[int,int], ...]
    text: str


@dataclass(frozen=True)
class Outcome:
    code: str
    retry_after: int = 0
    message_id: int | None = None


def recover(store, now):
    store.db.execute("""UPDATE outbox SET state=CASE state WHEN 'leased' THEN 'ready' ELSE 'unknown' END,
                       lease_until=NULL,updated=? WHERE state IN ('sending','leased') AND lease_until<=?""",
                     (now,now))


def net_changes(projected):
    if len(projected)==1:
        return projected[0]
    a,b = {},{}
    balance = Counter()
    for parts in projected:
        for left,right,_ in parts:
            for side,sign,dest in ((left,-1,a),(right,1,b)):
                for row in side:
                    print_key = row["fingerprint"]
                    dest[print_key] = row
                    balance[print_key] += sign
    left = [a[k] for k,v in sorted(balance.items()) for _ in range(-v)]
    right = [b[k] for k,v in sorted(balance.items()) for _ in range(v)]
    return [(left,right,"ambiguous")] if left or right else []


def other_source_changed(store, row, parts, excluded, overrides):
    """Compare the visible, potentially related cards in other feeds."""
    events = [event for left, right, _ in parts for event in (*left, *right)]
    if not events:
        return False
    days = json.dumps(sorted({event["day"] for event in events}))
    # Snapshot order is exact even when several feeds publish in the same second.
    versions = store.rows("""
        SELECT h.snap AS current, (SELECT max(s.id) FROM snapshots s
            WHERE s.feed=h.feed AND s.id<?) AS previous
        FROM heads h JOIN snapshots s ON s.id=h.snap
        WHERE h.feed<>? AND h.snap>? AND EXISTS (
            SELECT 1 FROM coverage c WHERE c.feed=h.feed AND c.gid=?
            AND c.day IN (SELECT value FROM json_each(?))
        )
    """, (row["after_snap"], row["feed"], row["after_snap"], row["gid"], days))
    session = {"exam", "credit", "consultation"}

    def related(candidate):
        return any(candidate["subject"] == event["subject"] or
                   key(candidate["title"]) == key(event["title"]) or
                   (candidate["kind"] in session and event["kind"] in session
                    and candidate["day"] == event["day"]
                    and (candidate["start_min"] is None or event["start_min"] is None
                         or candidate["start_min"] == event["start_min"]))
                   for event in events)

    for version in versions:
        cards = store.rows("""
            SELECT snap, day, title, kind, start_min, subject, variant, fingerprint
            FROM events WHERE gid=? AND snap IN (?, ?)
            AND day IN (SELECT value FROM json_each(?))
        """, (row["gid"], version["previous"], version["current"], days))
        counts = {version["previous"]: Counter(), version["current"]: Counter()}
        for card in cards:
            if diff.visible(card, excluded, overrides) and related(card):
                counts[card["snap"]][card["fingerprint"]] += 1
        if counts[version["previous"]] != counts[version["current"]]:
            return True
    return False


def same_projection(store, gid, older, newer, excluded, overrides, today):
    """Prove that a gap in the user's outbox did not affect their future view."""
    coverage = {older: set(), newer: set()}
    counts = {older: Counter(), newer: Counter()}
    for row in store.rows("SELECT snap,day FROM coverage WHERE gid=? AND snap IN (?,?) AND day>=?",
                          (gid,older,newer,today)):
        coverage[row["snap"]].add(row["day"])
    if not coverage[older] or coverage[older] != coverage[newer]:
        return False
    for row in store.rows("""SELECT snap,subject,variant,fingerprint FROM events
                            WHERE gid=? AND snap IN (?,?) AND day>=?""", (gid,older,newer,today)):
        if diff.visible(row, excluded, overrides):
            counts[row["snap"]][row["fingerprint"]] += 1
    return counts[older] == counts[newer]


def claim(store,now,inflight=()):
    with store.transaction():
        if (store.scalar("SELECT value FROM service_state WHERE key='pause_until'") or 0)>now:
            return None
        sql = JOIN + """ WHERE o.state IN ('ready','retry') AND o.due<=?
                    AND NOT EXISTS(SELECT 1 FROM outbox a WHERE a.uid=o.uid AND a.state='sending')"""
        params = [now]
        if inflight:
            sql += " AND o.uid NOT IN ("+",".join("?" for _ in inflight)+")"
            params.extend(inflight)
        rows = store.rows(sql+" ORDER BY o.due,o.id LIMIT 1",params)
        if not rows:
            return None
        first = rows[0]

        def mark(rows,state):
            store.db.executemany("UPDATE outbox SET state=?,updated=?,lease_until=NULL WHERE id=?",
                                 ((state,now,row["id"]) for row in rows))

        uid = first["uid"]
        if (first["rev"]!=first["actual_rev"] or first["gid"]!=first["actual_gid"] or
                not first["notify"] or first["blocked"] or first["created"]<now-86400):
            mark([first],"obsolete")
            return None
        chain = store.rows(JOIN+""" WHERE o.uid=? AND o.rev=? AND s.feed=? AND c.before_snap>=?
                         AND o.state IN ('ready','retry') ORDER BY c.after_snap""",
                           (uid,first["rev"],first["feed"],first["before_snap"]))
        excluded, overrides = store.rules(uid)
        cutoff = datetime.fromtimestamp(now, MOSCOW)
        today = cutoff.date().isoformat()
        # A gap is safe only when that group's effective projection is unchanged.
        tail = []
        expected = first["head"]
        for row in reversed(chain):
            if row["created"] < now - 86400:
                break
            if row["after_snap"] != expected and not same_projection(
                    store, row["gid"], row["after_snap"], expected, excluded, overrides, today):
                break
            tail.append(row)
            expected = row["before_snap"]
        tail.reverse()
        if not tail or not any(row["id"]==first["id"] for row in tail):
            mark([first],"obsolete")
            return None
        # Whole-second persistence uses a conservative two-second per-chat gap.
        last = store.scalar("SELECT max(updated) FROM outbox WHERE uid=? AND state='sent'",(uid,))
        if last is not None and last+2>now:
            store.db.execute("UPDATE outbox SET due=? WHERE id=?",(last+2,first["id"]))
            return None
        if any(row["due"]>now for row in tail):
            store.db.execute("UPDATE outbox SET due=? WHERE id=?",
                             (max(row["due"] for row in tail),first["id"]))
            return None
        if any(row["attempt"]>=8 for row in tail):
            mark(tail,"dead")
            return None
        projected = []
        for row in tail:
            delta, duplicates = json.loads(row["delta"])
            parts = diff.personal(delta, excluded, overrides, duplicates)
            if other_source_changed(store, row, parts, excluded, overrides):
                mark(tail,"obsolete")
                return None
            projected.append(parts)
        parts = list(diff.future_parts(net_changes(projected), cutoff))
        if not parts:
            mark(tail,"obsolete")
            return None
        attempts = tuple((row["id"],row["attempt"]+1) for row in tail)
        # One serialized writer prepares and starts the attempt in this transaction.
        store.db.executemany("""UPDATE outbox SET state='sending',lease_until=?,attempt=?,updated=?
                                WHERE id=?""",((now+60,n,now,i) for i,n in attempts))
        return Job(uid,attempts,changes_message(parts).html())


def complete(store,job,outcome,now):
    with store.transaction():
        code = outcome.code
        states = {"ok":"sent","connect":"retry","rate_limited":"retry","forbidden":"dead",
                  "bad_request":"dead","auth":"dead","unknown":"unknown","obsolete":"obsolete"}
        delay = 0
        if code=="rate_limited":
            delay = max(1,outcome.retry_after)+random.randint(0,2)
            store.db.execute("""INSERT INTO service_state VALUES('pause_until',?)
                ON CONFLICT(key) DO UPDATE SET value=max(service_state.value,excluded.value)""",
                             (now+delay,))
        if code=="connect":
            delay = min(900,5*2**(max(n for _,n in job.attempts)-1))
            delay += random.randint(0,delay//5)
        completed = 0
        for i,n in job.attempts:
            state = "dead" if code=="connect" and n>=8 else states[code]
            completed += store.db.execute("""UPDATE outbox SET state=?,lease_until=NULL,updated=?,due=?,error_code=?,
                message_id=? WHERE id=? AND state='sending' AND attempt=?""",
                (state,now,now+delay,None if code=="ok" else code,outcome.message_id,i,n)).rowcount
        if code=="forbidden" and completed:
            store.db.execute("UPDATE users SET blocked=1,notify=0,rev=rev+1 WHERE uid=?",(job.uid,))
            store._obsolete(job.uid,now)


async def deliver(call,send,write_allowed,now=time.time):
    async def perform(job):
        try:
            outcome = await asyncio.wait_for(send(job.uid,job.text),timeout=20)
        except (OSError,TimeoutError):
            outcome = Outcome("unknown")
        await call(complete,job,outcome,int(now()))
        return outcome.code

    active = {}
    next_send = 0.0
    try:
        while True:
            for uid,task in list(active.items()):
                if task.done():
                    del active[uid]
                    if task.result()=="auth":
                        raise RuntimeError("Telegram authorization failure")
            await call(recover,int(now()))
            loop_time = asyncio.get_running_loop().time()
            if len(active)<4 and loop_time>=next_send and write_allowed():
                job = await call(claim,int(now()),tuple(active))
                if job:
                    next_send = loop_time+1/15
                    active[job.uid] = asyncio.create_task(perform(job))
                    await asyncio.sleep(1/15)
                    continue
            await asyncio.sleep(.2 if active else .5)
    finally:
        if active:
            await asyncio.gather(*active.values(),return_exceptions=True)
