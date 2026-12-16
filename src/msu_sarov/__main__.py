from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import signal
import sys
import tomllib
from contextlib import contextmanager, closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .model import MOSCOW
from .runtime import Database,Refresh,run
from .store import Store


@dataclass(frozen=True)
class Settings:
    bot_id: int
    database: Path
    health: Path
    pdf_socket: str
    backup_dir: Path | None
    refresh_seconds: int
    contact: str
    allowed_user_ids: frozenset[int] | None = None
    telegram_proxy: str | None = None
    pilot_username: str | None = None
    pdf_mode: str = "links"
    stats_admin_id: int | None = None


def settings_from(path):
    with open(path,"rb") as stream:
        values = tomllib.load(stream)
    bot_id = values["bot_id"]
    seconds = values.get("refresh_seconds",3600)
    if type(bot_id) is not int or bot_id<=0 or type(seconds) is not int or not 1800<=seconds<=86400:
        raise ValueError("configuration")
    contact = values["contact"]
    if not isinstance(contact,str) or not contact.strip() or len(contact)>200:
        raise ValueError("operator contact")
    admin = values.get("stats_admin_id")
    if admin is not None and (type(admin) is not int or not 1 <= admin < 2**63):
        raise ValueError("stats admin")
    allowed = values.get("allowed_user_ids")
    if allowed is not None and (not isinstance(allowed,list) or
            any(type(user_id) is not int or not 1<=user_id<2**63 for user_id in allowed)):
        raise ValueError("pilot allowlist")
    pilot_username = values.get("pilot_username")
    if pilot_username is not None and (allowed is None or not isinstance(pilot_username,str)
            or not re.fullmatch(r"[A-Za-z0-9_]{5,32}",pilot_username)):
        raise ValueError("pilot username requires a closed allowlist")
    proxy = values.get("telegram_proxy")
    pdf_mode = values.get("pdf_mode", "links")
    if pdf_mode not in ("links", "guarded"):
        raise ValueError("pdf_mode")
    if proxy is not None:
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})",proxy) if isinstance(proxy,str) else None
        if not match or int(match[1])>65535:
            raise ValueError("Telegram proxy must be a loopback HTTP CONNECT endpoint")
    return Settings(bot_id,Path(values["database"]),Path(values["health"]),
                    values.get("pdf_socket","/run/msu-schedule-pdf.sock"),
                    Path(values["backup_dir"]) if values.get("backup_dir") else None,seconds,contact,
                    frozenset(allowed) if allowed is not None else None,proxy,
                    pilot_username.casefold() if pilot_username else None, pdf_mode, admin)


@contextmanager
def singleton(database):
    lock = database.with_suffix(".lock")
    fd = os.open(lock,os.O_CREAT|os.O_NOFOLLOW|os.O_WRONLY,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


async def async_main(args,settings):
    if args.command=="run":
        token = (Path(os.environ["CREDENTIALS_DIRECTORY"])/"telegram.token").read_text().strip()
        if not token or token.split(":",1)[0]!=str(settings.bot_id):
            raise ValueError("Telegram credential")
        stop = asyncio.Event()
        for sig in (signal.SIGTERM,signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig,stop.set)
        await run(settings,token,stop)
    else:
        db = Database()
        await db.open(settings.database)
        try:
            refresh = Refresh(db,settings.pdf_socket,settings.pdf_mode)
            if args.command=="accept" and args.source=="exam" and settings.pdf_mode=="links":
                raise ValueError("exam accept requires guarded PDF import")
            now = datetime.now(MOSCOW)
            if args.command=="accept" and args.source=="exam":
                results = await refresh.session(now,(args.feed,args.hash))
            else:
                results = await refresh.api(now,(args.feed,args.hash) if args.command=="accept" else None)
                if args.command=="refresh":
                    await refresh.session(now)
            if args.command=="accept" and (args.feed,"promoted") not in results:
                raise RuntimeError("candidate not accepted")
        finally:
            await db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config",default="/etc/msu-schedule/config.toml")
    commands = parser.add_subparsers(dest="command")
    for action in ("run","check","refresh","status"):
        commands.add_parser(action)
    backup = commands.add_parser("backup")
    backup.add_argument("destination",type=Path)
    restore = commands.add_parser("forget-profiles")
    restore.add_argument("--confirm-empty-profiles",action="store_true",required=True)
    accept = commands.add_parser("accept")
    accept.add_argument("feed",type=int)
    accept.add_argument("hash")
    accept.add_argument("--source",choices=("api","exam"),default="api")
    args = parser.parse_args()
    args.command = args.command or "run"
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    for logger in ("httpx","httpcore","telegram","urllib3","pdfminer"):
        logging.getLogger(logger).setLevel(logging.CRITICAL+1)
    os.umask(0o077)
    try:
        settings = settings_from(args.config)
        with singleton(settings.database):
            if args.command in ("run","refresh","accept"):
                asyncio.run(async_main(args,settings))
            else:
                with closing(Store(settings.database)) as store:
                    if args.command=="backup":
                        store.backup(args.destination)
                    elif args.command=="forget-profiles":
                        with store.transaction():
                            store.db.execute("DELETE FROM users")
                            store.db.execute("DELETE FROM applied")
                            store.retire_pilot()
                    elif args.command=="status":
                        print(json.dumps(store.rows("""SELECT id,course,source,scope,status,checked_at,
                            pending_hash,pending_since FROM feeds ORDER BY id"""),ensure_ascii=False))
                    else:
                        store.check(thorough=True)
                        print("ok")
    except (Exception,KeyboardInterrupt) as error:
        # Telegram and network exception messages can contain credentials.
        logging.error("service_error type=%s",type(error).__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
