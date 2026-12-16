"""Short-lived in-memory PNGs. One renderer, bounded backlog, no persistent files."""
import asyncio
import hashlib
import sys
import time
from collections import OrderedDict
from pathlib import Path

from .model import canonical

STYLE = "classic-1"


class RenderError(Exception):
    pass


async def render(payload):
    if len(payload) > 512*1024:
        raise RenderError()
    worker = Path(__file__).with_name("table_worker.py")
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-IB", str(worker),
        env={"LD_LIBRARY_PATH": str(Path(sys.prefix)/"table-assets")},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        data, _ = await asyncio.wait_for(process.communicate(payload), timeout=12)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if process.returncode or data[4:12] != b"\x89PNG\r\n\x1a\n":
        raise RenderError()
    return data[4:], int.from_bytes(data[:4],"big")


class TableCache:
    def __init__(self, budget=8*1024**2, ttl=900):
        self.budget = budget
        self.ttl = ttl
        self.entries = OrderedDict()
        self.lock = asyncio.Lock()
        self.pending = 0

    def lookup(self, key):
        now = time.monotonic()
        for k in list(self.entries):
            if self.entries[k][0] <= now:
                del self.entries[k]
        if key in self.entries:
            self.entries.move_to_end(key)
            return self.entries[key][1]

    async def get(self, scope, sheet, page):
        payload = canonical([sheet,page]).encode()
        key = hashlib.sha256(canonical([STYLE,scope]).encode()+payload).hexdigest()
        cached = self.lookup(key)
        if cached:
            return key, *cached
        if self.pending >= 4:
            raise RenderError()
        self.pending += 1
        try:
            async with self.lock:
                result = self.lookup(key)
                if not result:
                    result = await render(payload)
                    self.entries[key] = (time.monotonic()+self.ttl, result)
                    while sum(len(v[1][0]) for v in self.entries.values()) > self.budget or len(self.entries)>64:
                        self.entries.popitem(last=False)
                return key, *result
        finally:
            self.pending -= 1
