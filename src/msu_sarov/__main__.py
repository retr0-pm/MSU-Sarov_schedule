from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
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
    return Settings(bot_id,Path(values["database"]),Path(values["health"]),
                    values.get("pdf_socket","/run/msu-schedule-pdf.sock"),
                    Path(values["backup_dir"]) if values.get("backup_dir") else None,seconds,contact)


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
            refresh = Refresh(db,settings.pdf_socket)
            now = datetime.now(MOSCOW)
            if args.command=="accept" and args.source=="exam":
                await refresh.session(now,(args.feed,args.hash))
            else:
                await refresh.api(now,(args.feed,args.hash) if args.command=="accept" else None)
                if args.command=="refresh":
                    await refresh.session(now)
            if args.command=="accept" and await db("scalar","SELECT pending_hash FROM feeds WHERE id=?",
                                                  (args.feed,)) is not None:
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
