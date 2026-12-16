from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta

from . import exams
from .bot import Controller,Screens,revision
from .delivery import Outcome,deliver
from .model import Group,InvalidSource,MOSCOW,Term
from .source import Client,EXAMS,SCHEDULE,SourceUnavailable,collect,discover
from .store import BackupError, Store

LOG = logging.getLogger(__name__)
MIN_FREE_BYTES = 256 * 1024**2
BACKUP_RETENTION = 7 * 86400
BACKUP_NAME = re.compile(r"(?:migration-)?\d{4}-\d{2}-\d{2}(?:-[a-zA-Z0-9_-]+)?\.sqlite3")
BACKUP_TEMP = re.compile(r"\.msu-backup-[a-z0-9_]{8}\.tmp(?:-(?:journal|wal|shm))?")


class Database:
    def __init__(self):
        self.executor = ThreadPoolExecutor(1,thread_name_prefix="sqlite")
        self.store = None

    async def open(self,path):
        self.store = await self._execute(Store,path)

    async def _execute(self,fn,*args):
        return await asyncio.get_running_loop().run_in_executor(self.executor,fn,*args)

    async def __call__(self,op,*args):
        if isinstance(op,str):
            fn = getattr(self.store,op)
            return await self._execute(fn,*args)
        return await self._execute(op,self.store,*args)

    async def close(self):
        if self.store:
            await self("close")
        self.executor.shutdown(wait=True)


class Refresh:
    def __init__(self,db,pdf_socket,pdf_mode="links",heartbeat=None):
        self.db = db
        self.client = Client()
        self.status = {}
        self.courses = ()
        self.discovery_at = 0.0
        self.exam_at = 0.0
        self.pdf_socket = pdf_socket
        self.pdf_mode = pdf_mode
        self.pdf_links = {}
        self.exam_discovery_checked_at = None
        self.lock = asyncio.Lock()
        self.heartbeat = {} if heartbeat is None else heartbeat

    async def api(self,now,accept=None):
        monday = now.date()-timedelta(days=now.weekday())
        applied = []
        async with self.lock:
            if time.monotonic()>=self.discovery_at:
                try:
                    html = await asyncio.to_thread(self.client.get,SCHEDULE,"html")
                    self.courses = discover(html)
                    self.discovery_at = time.monotonic()+86400
                except (InvalidSource,SourceUnavailable,UnicodeError):
                    previous = await self.db("rows","SELECT id FROM courses ORDER BY id")
                    self.courses = self.courses or tuple(r["id"] for r in previous) or (1,2)
                    self.discovery_at = time.monotonic()+3600
                    LOG.warning("discovery_failed")
            attempts = self.heartbeat.setdefault("api_courses", {})
            for course in attempts.keys() - set(self.courses):
                del attempts[course]
            for course in self.courses:
                try:
                    segments,status = await asyncio.to_thread(collect,self.client,course,monday)
                    if accept is None:
                        results = await self.db("apply_course",course,segments,status,now)
                    else:
                        results = [await self.db("publish",s,now,accept) for s in segments]
                    for period in tuple(self.status):
                        if period[0]==course:
                            del self.status[period]
                    self.status.update({(course,day):state for day,state in status.items()})
                    applied.extend(results)
                    states = [state for _, state in results]
                    if accept is None:
                        attempts[course] = [states or ["unpublished"], int(time.time())]
                    LOG.info("course=%d states=%s",course,states)
                except (InvalidSource,SourceUnavailable,UnicodeError):
                    await self.db("state",course,"api","error",int(now.timestamp()))
                    if accept is None:
                        self.status[(course,None)] = "error"
                        attempts[course] = [["error"], int(time.time())]
                    LOG.warning("course=%d refresh_rejected",course)
        return applied

    async def session(self,now,accept=None):
        applied = []
        async with self.lock:
            seconds = int(now.timestamp())
            seen = {}
            courses = await self.db("rows","SELECT id FROM courses")
            try:
                html = await asyncio.to_thread(self.client.get,EXAMS,"html")
                links = exams.discover_exams(html)
                self.pdf_links.clear()
                for course, url in links[:20]:
                    self.pdf_links.setdefault(course, []).append(url)
                self.exam_discovery_checked_at = seconds
                self.heartbeat["exam_discovery_failed"] = False
            except (InvalidSource,SourceUnavailable,UnicodeError):
                links = []
                self.heartbeat["exam_discovery_failed"] = True
                LOG.warning("exam_discovery_failed")
            if self.pdf_mode == "links":
                for course in courses:
                    state = "error" if self.heartbeat["exam_discovery_failed"] else "links_only"
                    await self.db("state", course["id"], "exam", state, seconds)
                return applied
            feed_counts = {}
            for course,url in links[:20]:
                try:
                    body = await asyncio.to_thread(self.client.get,url,"pdf")
                    pages = await asyncio.to_thread(exams.extract,self.pdf_socket,body)
                    known = await self.db("rows","SELECT * FROM cohorts WHERE course=? ORDER BY year",(course,))
                    terms = await self.db("rows","SELECT year,name,external FROM terms")
                    terms = {(s["year"],s["name"]):Term(**s) for s in terms}
                    # Parse the declared year before mapping group names.
                    match = re.search(r"\b\d{4}/\d{4}\b",pages[0][0])
                    groups = [Group(r["prefix"],r["name"],r["department"]) for r in known
                              if match and r["year"]==match[0]]
                    segment = exams.parse_pages(pages,course,groups,terms,body,url)
                    scope = course,segment.term,segment.scope
                    feed_counts.setdefault(scope,[]).append(segment)
                except (OSError,ValueError,TypeError,EOFError,SourceUnavailable):
                    LOG.warning("course=%d exam_document_rejected",course)
            for scope,segments in feed_counts.items():
                if len(segments)!=1:
                    LOG.warning("course=%d exam_scope_collision",scope[0])
                    continue
                try:
                    feed,status = await self.db("publish",segments[0],now,accept)
                    applied.append((feed,status))
                    seen.setdefault(scope[0],[]).append(feed)
                    LOG.info("course=%d exam_state=%s",scope[0],status)
                except InvalidSource:
                    LOG.warning("course=%d exam_publication_rejected",scope[0])
            if accept is None:
                for course in courses:
                    await self.db("state",course["id"],"exam","error",seconds,seen.get(course["id"],[]))
        return applied

    async def scheduled(self,settings,write_allowed,heartbeat):
        attempted = await self.db("scalar","SELECT max(attempted_at) FROM feeds WHERE source='api'")
        remaining = max(0,settings.refresh_seconds-180-(time.time()-attempted)) if attempted else 0
        api_at = time.monotonic()+remaining
        maintenance_at = 0.0
        while True:
            if write_allowed():
                if time.monotonic()>=api_at:
                    await self.api(datetime.now(MOSCOW))
                    heartbeat["refresh_loop"] = int(time.time())
                    api_at = time.monotonic()+settings.refresh_seconds+random.uniform(0,180)
                if time.monotonic()>=self.exam_at:
                    await self.session(datetime.now(MOSCOW))
                    heartbeat["exam_discovery_checked_at"] = self.exam_discovery_checked_at
                    self.exam_at = time.monotonic()+86400
                if time.monotonic()>=maintenance_at:
                    try:
                        heartbeat["backup_at"] = await self.rotate_backup(settings)
                        heartbeat["backup_failed"] = False
                    except (BackupError, OSError):
                        heartbeat["backup_failed"] = True
                        LOG.warning("backup_failed")
                    await self.db("cleanup",int(time.time()))
                    maintenance_at = time.monotonic()+3600
                next_due = min(api_at,self.exam_at,maintenance_at)
                delay = min(60,max(1,next_due-time.monotonic()))
            else:
                if shutil.disk_usage(settings.database.parent).free >= MIN_FREE_BYTES:
                    await self.db("cleanup",int(time.time()))
                delay = 60
            heartbeat["refresh_loop"] = int(time.time())
            await asyncio.sleep(delay)

    async def rotate_backup(self,settings):
        if settings.backup_dir is None:
            return
        directory = settings.backup_dir
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        with_backup = directory / (datetime.now(MOSCOW).date().isoformat()+".sqlite3")
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            owner = os.geteuid()
            directory_stat = os.fstat(fd)
            if directory_stat.st_uid != owner or directory_stat.st_mode & 0o077:
                raise BackupError("backup directory must be private")
            try:
                entry = os.stat(with_backup.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                await self.db("backup", with_backup)
                entry = os.stat(with_backup.name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(entry.st_mode) or entry.st_uid != owner or entry.st_nlink != 1 or entry.st_mode & 0o077:
                raise BackupError("daily backup must be a private regular file")
            await self.db("verify_backup", with_backup)
            now = time.time()
            for name in os.listdir(fd):
                if not (BACKUP_NAME.fullmatch(name) or BACKUP_TEMP.fullmatch(name)):
                    continue
                old = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(old.st_mode) or old.st_uid != owner or old.st_nlink != 1:
                    continue
                ttl = 86400 if BACKUP_TEMP.fullmatch(name) else BACKUP_RETENTION
                if now - old.st_mtime >= ttl:
                    os.unlink(name, dir_fd=fd)
            return int(entry.st_mtime)
        finally:
            os.close(fd)


def write_health(path,payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload),encoding="utf-8")
    tmp.replace(path)


async def health(db,settings,heartbeat,write_allowed):
    while True:
        feeds = await db("rows","SELECT course,source,status,checked_at,attempted_at FROM feeds")
        queue = await db("rows","SELECT state,count(*) AS n,min(updated) AS oldest FROM outbox GROUP BY state")
        payload = dict(heartbeat,now=int(time.time()),feeds=feeds,queue=queue,
                       allow_writes=write_allowed(),free=shutil.disk_usage(settings.database.parent).free,
                       backup_enabled=settings.backup_dir is not None, api_interval=settings.refresh_seconds,
                       pdf_mode=settings.pdf_mode)
        write_health(settings.health,payload)
        await asyncio.sleep(60)


async def telegram_worker(db,refresh,settings,token,write_allowed,heartbeat):
    import httpx
    from telegram import Bot
    from telegram.error import BadRequest,Conflict,Forbidden,InvalidToken,NetworkError,RetryAfter,TelegramError
    from telegram.constants import ParseMode
    from telegram.request import HTTPXRequest

    def request():
        return HTTPXRequest(connect_timeout=5,read_timeout=12,write_timeout=10,
                            pool_timeout=5,proxy=settings.telegram_proxy,
                            httpx_kwargs={"trust_env":False})

    bot = Bot(token=token,request=request(),get_updates_request=request())

    async def send(uid,body):
        if (settings.allowed_user_ids is not None and uid not in settings.allowed_user_ids and
                (settings.pilot_username is None or await db("pilot_uid") != uid)):
            return Outcome("bad_request")
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
        controller = ui
        profile = await db("delivery_profile", uid)
        if profile is None or not write_allowed():
            return Outcome("obsolete")
        nonce = controller.buttons.add(uid, (("week", 0, 0),), revision(profile))
        entry = controller.buttons.screens[nonce]
        try:
            message = await bot.send_message(uid,body,parse_mode=ParseMode.HTML,reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Открыть неделю",callback_data=f"v1.{nonce}.0")]]),
                link_preview_options=LinkPreviewOptions(is_disabled=True))
        except RetryAfter as error:
            duration = error.retry_after
            return Outcome("rate_limited",int(duration.total_seconds() if isinstance(duration,timedelta) else duration))
        except Forbidden:
            return Outcome("forbidden")
        except BadRequest:
            return Outcome("bad_request")
        except (InvalidToken,Conflict):
            return Outcome("auth")
        except NetworkError as error:
            if isinstance(error.__cause__,(httpx.ConnectError,httpx.ConnectTimeout,httpx.PoolTimeout)):
                return Outcome("connect")
            return Outcome("unknown")
        except TelegramError:
            return Outcome("unknown")
        entry.message_id = message.message_id
        return Outcome("ok",message_id=message.message_id)

    ui = Controller(bot,Screens(db,refresh.status,settings.contact,getattr(refresh,"pdf_links",None),
                                getattr(settings,"stats_admin_id",None)),write_allowed,
                    settings.allowed_user_ids,settings.pilot_username)
    while True:
        try:
            await bot.initialize()
            if bot.id!=settings.bot_id or (await bot.get_webhook_info()).url:
                raise RuntimeError("Telegram bot identity or webhook mismatch")
            break
        except (InvalidToken,Conflict):
            raise RuntimeError("Telegram authorization failure") from None
        except NetworkError:
            LOG.warning("telegram_initialization_retry")
            await asyncio.sleep(30)
    worker = asyncio.create_task(deliver(db,send,write_allowed))
    try:
        offset = None
        while True:
            if worker.done():
                worker.result()
                raise RuntimeError("delivery stopped")
            try:
                updates = await bot.get_updates(offset=offset,limit=25,timeout=30,read_timeout=40,
                                                allowed_updates=["message","callback_query"])
                heartbeat["poll_ok"] = int(time.time())
            except (InvalidToken,Conflict):
                raise RuntimeError("Telegram polling conflict or invalid token") from None
            except RetryAfter as error:
                delay = error.retry_after
                await asyncio.sleep(delay.total_seconds() if isinstance(delay,timedelta) else delay)
                continue
            except NetworkError:
                LOG.warning("telegram_poll_retry")
                await asyncio.sleep(5)
                continue
            for update in updates:
                try:
                    await ui.handle(update)
                except sqlite3.OperationalError as error:
                    if getattr(error,"sqlite_errorcode",None) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                        await asyncio.sleep(1)
                        break
                    raise
                except (InvalidToken,Conflict):
                    raise RuntimeError("Telegram poll action authorization failure") from None
                except TelegramError:
                    LOG.warning("telegram_interactive_error")
                offset = update.update_id+1
    finally:
        worker.cancel()
        await asyncio.gather(worker,return_exceptions=True)
        await ui.close()
        await bot.shutdown()


async def run(settings,token,stop):
    db = Database()
    await db.open(settings.database)
    heartbeat = {"started":int(time.time())}
    refresh = Refresh(db,settings.pdf_socket,settings.pdf_mode,heartbeat)

    def write_allowed():
        return (datetime.now(MOSCOW).year>=2026 and
                shutil.disk_usage(settings.database.parent).free>=MIN_FREE_BYTES and
                (not settings.database.exists() or settings.database.stat().st_size<512*1024**2))

    tasks = [asyncio.create_task(task) for task in (
        health(db,settings,heartbeat,write_allowed),
        refresh.scheduled(settings,write_allowed,heartbeat),
        telegram_worker(db,refresh,settings,token,write_allowed,heartbeat),
        stop.wait(),
    )]
    try:
        complete,_ = await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
        for task in complete:
            task.result()
    finally:
        # Interrupt source pauses and keep SQLite alive for in-progress writes.
        refresh.client.stop_requested.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await db.close()
