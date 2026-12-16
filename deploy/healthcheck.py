"""Report stale polling, storage and delivery via the local journal."""
import json
from pathlib import Path
import sys
import time

try:
    state = json.loads(Path("/run/msu-schedule/health.json").read_text())
    age = time.time()-state["now"]
except (OSError,ValueError,KeyError):
    sys.exit("health file unavailable")
issues = []
if age>180:
    issues.append("heartbeat stale")
if time.time()-state.get("poll_ok",state["started"])>300:
    issues.append("Telegram polling stale")
if not state["allow_writes"]:
    issues.append("writes suspended")
if any(r["status"] in ("error","quarantine","pending") for r in state["feeds"]):
    issues.append("source needs attention")
if any(r["state"] in ("ready","retry") and time.time()-r["oldest"]>3600 for r in state["queue"]):
    issues.append("delivery backlog")
if issues:
    sys.exit(", ".join(issues))
print("ok")
