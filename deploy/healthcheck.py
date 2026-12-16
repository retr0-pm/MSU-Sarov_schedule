"""Report stale polling, imports, backups and delivery via the journal."""
import json
from pathlib import Path
import sys
import time


def issues_for(state, now):
    started = state["started"]
    feeds = state["feeds"]
    issues = []
    if now - state["now"] > 180:
        issues.append("heartbeat stale")
    if now - state.get("poll_ok", started) > 300:
        issues.append("Telegram polling stale")
    if now - state.get("refresh_loop", started) > 1200:
        issues.append("refresh loop stale")
    if not state["allow_writes"] or state.get("free", 1024**3) < 256 * 1024**2:
        issues.append("writes suspended or database disk low")
    if any(feed["status"] in ("error", "quarantine", "pending") for feed in feeds):
        issues.append("source needs attention")
    if state.get("exam_discovery_failed"):
        issues.append("exam discovery failed")
    if "pdf_mode" in state and now - (state.get("exam_discovery_checked_at") or started) > 26 * 3600:
        issues.append("exam discovery stale")
    for statuses, attempted_at in state.get("api_courses", {}).values():
        if any(value not in ("unchanged", "promoted", "unpublished") for value in statuses):
            issues.append("course API import incomplete")
        if now - attempted_at > state.get("api_interval", 3600) + 1800:
            issues.append("course API import stale")
    for source, max_age in (("api", state.get("api_interval", 3600) + 1800), ("exam", 26 * 3600)):
        records = [feed for feed in feeds if feed["source"] == source
                   and feed["status"] not in ("unpublished", "links_only")]
        if source == "api" and not records and now - started > max_age:
            issues.append("API has no verified snapshot")
        if any(now - (feed.get("checked_at") or started) > max_age for feed in records):
            issues.append(source + " checkpoint stale")
    if state.get("backup_enabled") and (state.get("backup_failed") or
            now - (state.get("backup_at") or started) > 26 * 3600):
        issues.append("backup failed or stale")
    if any(row["state"] in ("ready", "retry", "leased", "sending") and
           now - row["oldest"] > 3600 for row in state["queue"]):
        issues.append("delivery backlog")
    return issues


try:
    state = json.loads(Path("/run/msu-schedule/health.json").read_text())
    issues = issues_for(state, time.time())
except (OSError, ValueError, KeyError, TypeError):
    sys.exit("health file unavailable")
if issues:
    sys.exit(", ".join(issues))
print("ok")
