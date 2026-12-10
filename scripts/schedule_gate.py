#!/usr/bin/env python3
"""GitHub cron backs up the latest Cloudflare dispatch when it has not succeeded."""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

PRIMARY_RUN_TITLE = "Cloudflare scheduled sync"
# Cloudflare fires at 04:01, 10:01, 16:01 and 22:01 UTC.
PRIMARY_ANCHOR = datetime(1970, 1, 1, 4, 1, tzinfo=timezone.utc)
PRIMARY_INTERVAL = timedelta(hours=6)


def backup_needed(history, now):
    runs = history["workflow_runs"]
    if not isinstance(runs, list):
        raise ValueError("Invalid workflow history")
    primary_runs = [run for run in runs if run["display_title"] == PRIMARY_RUN_TITLE]
    if not primary_runs:
        return True
    latest = primary_runs[0]
    if latest["head_branch"] != "main" or latest["event"] != "workflow_dispatch":
        raise ValueError("Unexpected workflow history")
    created = datetime.fromisoformat(latest["created_at"].replace("Z", "+00:00"))
    slot_start = now - (now - PRIMARY_ANCHOR) % PRIMARY_INTERVAL
    succeeded = latest["status"] == "completed" and latest["conclusion"] == "success"
    return not (slot_start <= created <= now and succeeded)


def main():
    if os.environ.get("GITHUB_REPOSITORY") != "NET86/rules":
        raise ValueError("Scheduler is restricted to NET86/rules")
    try:
        raw = subprocess.check_output([
            "gh", "api", "repos/NET86/rules/actions/workflows/sync.yml/runs"
            "?branch=main&event=workflow_dispatch&per_page=30"
        ], text=True, encoding="utf-8", timeout=45)
        needed = backup_needed(json.loads(raw), datetime.now(timezone.utc))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # A duplicate validated sync is preferable to suppressing the only backup.
        print("History unavailable or invalid; retaining backup sync.")
        needed = True
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"run_sync={str(needed).lower()}\n")
    message = ("需要兜底同步：最近一轮 Cloudflare 主调度没有可确认的成功记录。" if needed
               else "跳过兜底：最近一轮 Cloudflare 主调度已成功；本次没有重复执行生产校验。")
    print("Backup sync required." if needed else "Latest Cloudflare sync succeeded; skipping backup.")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as output:
                output.write("## 调度判定\n\n" + message + "\n")
        except OSError:
            print("WARNING: summary unavailable; scheduling decision is unchanged")


if __name__ == "__main__":
    main()
