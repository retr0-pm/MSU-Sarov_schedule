"""Write local aggregate measurements for the schedule service."""

import json
import os
import re
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATE = Path("/var/lib/msu-schedule-observation")
DATABASE = Path("/var/lib/msu-schedule/schedule.sqlite3")
HEALTH = Path("/run/msu-schedule/health.json")
PROPERTIES = ("ActiveState", "SubState", "Result", "MainPID", "NRestarts", "ControlGroup")
CLOCK_TICKS = os.sysconf("SC_CLK_TCK")


def fields(path, separator):
    return dict(line.split(separator, 1) for line in path.read_text().splitlines() if separator in line)


def service_metrics():
    output = subprocess.run(
        ["systemctl", "show", "msu-schedule.service", *(f"--property={key}" for key in PROPERTIES)],
        check=True, capture_output=True, text=True, timeout=8,
    ).stdout
    properties = dict(line.split("=", 1) for line in output.splitlines())
    pid = int(properties.get("MainPID", 0))
    data = {"pid": pid, "state": properties["ActiveState"], "substate": properties["SubState"],
            "result": properties["Result"], "restarts": int(properties.get("NRestarts", 0))}
    if pid:
        proc = Path("/proc") / str(pid)
        try:
            status = fields(proc / "status", ":")
            # The executable name may contain spaces and parentheses.
            info = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            data["rss_kib"] = int(status["VmRSS"].split()[0])
            data["hwm_kib"] = int(status["VmHWM"].split()[0])
            data["start_ticks"] = int(info[19])
            data["process_cpu_usec"] = round((int(info[11]) + int(info[12])) * 1_000_000 / CLOCK_TICKS)
        except (OSError, KeyError, ValueError, IndexError):
            data["process_counters_unavailable"] = True
        try:
            io = fields(proc / "io", ":")
            data["process_write_bytes"] = int(io["write_bytes"])
        except (OSError, KeyError, ValueError):
            data["process_io_unavailable"] = True
    cgroup = properties.get("ControlGroup", "").lstrip("/")
    if cgroup.startswith("system.slice/msu-schedule.service"):
        root = Path("/sys/fs/cgroup") / cgroup
        try:
            data["unit_cpu_usec"] = int(fields(root / "cpu.stat", " ")["usage_usec"])
        except (OSError, KeyError, ValueError):
            pass
        try:
            data["unit_io"] = (root / "io.stat").read_text().splitlines()
        except OSError:
            pass
    return data


def storage_metrics():
    folder = DATABASE.parent
    device = folder.stat().st_dev
    sys_device = f"{os.major(device)}:{os.minor(device)}"
    fs = os.statvfs(folder)
    data = {"device": sys_device, "available_bytes": fs.f_bavail * fs.f_frsize}
    for path in (DATABASE, Path(f"{DATABASE}-wal"), Path(f"{DATABASE}-journal")):
        try:
            data[path.name] = path.stat().st_size
        except FileNotFoundError:
            pass
    try:
        # Linux block stat sectors are counted in 512-byte units.
        block = (Path("/sys/dev/block") / sys_device / "stat").read_text().split()
        data["device_write_bytes"] = int(block[6]) * 512
    except (OSError, ValueError, IndexError):
        data["device_counters_unavailable"] = True
    return data


def health_metrics(now):
    try:
        health = json.loads(HEALTH.read_text())
        data = {key: health.get(key) for key in (
            "api_courses", "pdf_mode", "allow_writes", "backup_failed", "exam_discovery_failed",
        )}
        for key in ("now", "poll_ok", "refresh_loop", "exam_discovery_checked_at", "backup_at"):
            value = health.get(key)
            data[f"{key}_age_s"] = round(now - value) if isinstance(value, (int, float)) else None
        data["feeds"] = [{key: row.get(key) for key in (
            "course", "source", "status", "checked_at", "attempted_at",
        )} for row in health["feeds"]]
        data["queue"] = [{key: row.get(key) for key in ("state", "n", "oldest")}
                         for row in health["queue"]]
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return {"heartbeat_unavailable": True}


def write_sample(now, sample):
    day = datetime.fromtimestamp(now, timezone.utc).date()
    filename = f"{day}.jsonl"
    fd = os.open(STATE / filename, os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as output:
        output.write(json.dumps(sample, separators=(",", ":")) + "\n")
    for path in STATE.iterdir():
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.jsonl", path.name):
            continue
        info = path.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                and path.stem < str(day - timedelta(days=7))):
            path.unlink()


if __name__ == "__main__":
    now = time.time()
    try:
        service = service_metrics()
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        service = {"status_unavailable": True}
    try:
        storage = storage_metrics()
    except OSError:
        storage = {"storage_unavailable": True}
    write_sample(
        now, {"time": round(now), "uptime_s": round(time.monotonic()), "service": service,
              "storage": storage, "health": health_metrics(now)},
    )
