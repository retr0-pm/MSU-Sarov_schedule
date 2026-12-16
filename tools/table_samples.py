"""Reproduce the PNG examples from public day JSONs without touching a bot or database."""
import asyncio
import sys
from dataclasses import asdict
from pathlib import Path

from msu_sarov.sheets import sheet_data
from msu_sarov.source import decode_json, validate_day
from msu_sarov.table_cache import TableCache


def sample(path, prefix=None):
    raw = decode_json(path.read_bytes())
    day = raw["date"]
    _, groups, slots, events = validate_day(raw,raw["course"],day)
    lookup = {group.prefix:asdict(group) for group in groups}
    columns = []
    for group in raw["groups"]:
        name = group["prefix"]
        if prefix and name != prefix:
            continue
        rows = [dict(asdict(event),source="api",snap=1) for event in events if event.prefix == name]
        columns.append((lookup[name],rows,len(rows)))
    return sheet_data(day,columns,slots)


async def main(folder, output):
    output.mkdir(parents=True,exist_ok=True)
    for name,prefix in (("2-2026-12-09",None),("2-2026-12-09","СКТ"),("1-2026-12-11","СКТ"),
                        ("1-2026-12-16",None)):
        data = sample(folder / (name+".json"),prefix)
        _,png,pages = await TableCache().get("sample",data,0)
        path = output / (name+("-skt" if prefix else "-course")+".png")
        print(path,pages,len(png))
        path.write_bytes(png)


if __name__ == "__main__":
    asyncio.run(main(*map(Path,sys.argv[1:])))
