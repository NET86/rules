#!/usr/bin/env python3
"""Fetch production inputs into a disposable stage; validate before updating artifacts."""
from __future__ import annotations

import argparse
import json
import ipaddress
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from source_http import fetch
from source_health import recent_success, transient_fetch_error
from source_snapshot import VOICE_URL, snapshot_from_repo, stabilize_lock
from automation import effective_entries, reconcile
from intake import analyze_official, analyze_selected_sources, refresh_official
from rules import (
    ROOT,
    Rule,
    attribute_quarantine,
    collect,
    compile_outputs,
    json_text,
    publish_files,
    read_json,
    reviewed_match_entries,
    sha256,
    voice_rules,
    verify_snapshot,
)

def retained_addresses(previous, current):
    """Count shared addresses in two sorted, disjoint unions of one IP family."""
    total = left = right = 0
    while left < len(previous) and right < len(current):
        old, new = previous[left], current[right]
        old_end, new_end = int(old.broadcast_address), int(new.broadcast_address)
        start = max(int(old.network_address), int(new.network_address))
        total += max(0, min(old_end, new_end) - start + 1)
        if old_end <= new_end:
            left += 1
        if new_end <= old_end:
            right += 1
    return total


def voice_change_problem(before, after):
    """Flag large semantic changes, allowing small updates and CIDR consolidation."""
    old = [ipaddress.ip_network(rule.value) for rule in voice_rules(before)]
    new = [ipaddress.ip_network(rule.value) for rule in voice_rules(after)]
    # Disjoint CIDR unions make splits/merges and overlaps representation-neutral.
    for version in (4, 6):
        old_family = list(ipaddress.collapse_addresses(net for net in old if net.version == version))
        new_family = list(ipaddress.collapse_addresses(net for net in new if net.version == version))
        if new_family and not old_family:
            return f"Voice introduced address family IPv{version}"
        old_size = sum(net.num_addresses for net in old_family)
        new_size = sum(net.num_addresses for net in new_family)
        if new_size > old_size * 4:
            return f"Voice IPv{version} address coverage expanded from {old_size} to {new_size}"
        retained_size = retained_addresses(old_family, new_family)
        if retained_size * 2 < old_size:
            return f"Voice IPv{version} retained address coverage shrank from {old_size} to {retained_size}"
    return None


def fetch_voice(root: Path, failure=None):
    try:
        payload = fetch(VOICE_URL, allowed_hosts={"openai.com"}, deadline=time.monotonic() + 75)
        voice_rules(json.loads(payload))
        snapshot = root / "sources/snapshot"
        verify_snapshot(snapshot)
        previous = (snapshot / "openai-voice.json").read_bytes()
        problem = voice_change_problem(json.loads(previous), json.loads(payload))
        if problem:
            if failure is not None:
                failure.update(transient=False, detail=problem)
            print(f"WARNING: {problem}; keeping verified last-good voice IPs pending review")
            return previous, "retained-suspicious-change"
        return payload, "fresh"
    except (OSError, ValueError) as exc:
        snapshot = root / "sources/snapshot"
        verify_snapshot(snapshot)
        payload = (snapshot / "openai-voice.json").read_bytes()
        voice_rules(json.loads(payload))
        detail = str(exc)[:200]
        if failure is not None:
            failure.update(transient=transient_fetch_error(exc), detail=detail)
        print(f"WARNING: official voice update rejected ({type(exc).__name__}: {detail!r}); "
              "keeping verified last-good voice IPs")
        return payload, "retained-last-good"


def commit_stage(root: Path, snapshot: Path, files):
    """Replace the deterministic consumed snapshot and generated rule surface."""
    destination = root / "sources/snapshot"
    staged = {p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file()}
    old = {p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file()}
    for relative in staged | old:
        if not (destination / relative).resolve().is_relative_to(destination.resolve()):
            raise ValueError("Unsafe snapshot destination path")
    publish_files(root, files)
    for relative in sorted(old - staged):
        (destination / relative).unlink()
    for relative in sorted(staged):
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((snapshot / relative).read_bytes())


def record_source_health(state, report, previous, identities, failures, now):
    observations = {}
    for source, digest in identities.items():
        observation = previous.get("source_observations", {}).get(source, {})
        if not isinstance(observation, dict) or observation.get("sha256") != digest:
            observation = {}
        if report["source_health"][source] == "fresh":
            observation = {"sha256": digest, "last_success_at": now.isoformat(timespec="seconds")}
        if observation:
            observations[source] = observation
        if source in failures:
            transient, row = failures[source]
            if transient and recent_success(observation.get("last_success_at"), now):
                report.setdefault("retry_next_sync", []).append(dict(row, source_id=source))
            else:
                report["review_required"].append(row)
    if observations:
        state["source_observations"] = observations


def affected_retirement_keys(previous_manifest, source_issues):
    """Only suspend deletion for historical routing rules related to an anomaly.

    Literal anomalies leave unrelated rules eligible for retirement. Quarantined
    regexes are never evaluated; unknown overlap freezes same-vendor core domain
    rules. A verified upstream-wide outage is still handled separately.
    """
    affected = set()
    reviewed = []
    for issue in source_issues:
        if issue.get("rule"):
            observed = Rule.from_text(issue["rule"])
        elif issue.get("value"):
            observed = Rule("DOMAIN", issue["value"])
            observed.validate()
        else:
            continue
        reviewed.append((issue["vendor"], observed))
    quarantined_regexes = {rule for _, rule in reviewed if rule.kind == "DOMAIN-REGEX"}

    def related(prior, current):
        if prior == current:
            return True
        if current.kind == "DOMAIN-REGEX" or prior in quarantined_regexes:
            # An unreviewed pattern cannot safely establish non-overlap. This
            # also prevents evaluating it through an identical historical Rule
            # when a literal issue appears earlier in the issue list.
            return prior.kind.startswith("DOMAIN") and current.kind.startswith("DOMAIN")
        return prior.matches(current.value) or current.matches(prior.value)

    for row in previous_manifest.get("provenance", []):
        if row.get("tier") != "core":
            continue
        prior = Rule.from_text(row["rule"])
        if any(row["vendor"] == vendor and related(prior, current)
               for vendor, current in reviewed):
            affected.add((row["vendor"], "core", prior))
    return affected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-repo", type=Path, help="Use an existing v2fly git repository")
    parser.add_argument("--voice-file", type=Path, help="Use a previously fetched OFFICIAL voice JSON")
    parser.add_argument("--allow-reviewed-removals", action="store_true", help="Skip time buffer after a healthy observation; semantic protection remains")
    args = parser.parse_args()
    work = ROOT / ".work"
    work.mkdir(exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="sync-", dir=work) as temporary:
            stage = Path(temporary)
            official_state, official_fetch_report = refresh_official(ROOT, fetch)
            repo = args.source_repo.resolve() if args.source_repo else stage / "v2fly-repo"
            snapshot = stage / "snapshot"
            voice_failure = {}
            voice, voice_status = (args.voice_file.read_bytes(), "reviewed-local-input") if args.voice_file else fetch_voice(ROOT, voice_failure)
            catalog = read_json(ROOT / "sources/catalog.json")
            patches = read_json(ROOT / "sources/patches.json")
            contracts = read_json(ROOT / "sources/semantic-contracts.json")
            failures = {}
            v2fly_fresh = True
            cloning = not args.source_repo
            try:
                if not args.source_repo:
                    subprocess.run(
                        ["git", "clone", "--depth", "1", "https://github.com/v2fly/domain-list-community.git", str(repo)],
                        check=True, timeout=180,
                    )
                    cloning = False
                snapshot_from_repo(repo, snapshot, catalog, voice)
                verify_snapshot(snapshot)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                if args.source_repo:
                    raise
                v2fly_fresh = False
                verify_snapshot(ROOT / "sources/snapshot")
                snapshot = stage / "snapshot-last-good"
                shutil.copytree(ROOT / "sources/snapshot", snapshot)
                (snapshot / "openai-voice.json").write_text(json_text(json.loads(voice)), encoding="utf-8", newline="\n")
                lock = read_json(snapshot / "lock.json")
                lock["sha256"]["openai-voice.json"] = sha256((snapshot / "openai-voice.json").read_bytes())
                (snapshot / "lock.json").write_text(json_text(lock), encoding="utf-8", newline="\n")
                detail = str(exc)[:200]
                if cloning and isinstance(exc, subprocess.CalledProcessError):
                    detail = f"Git clone exited with status {exc.returncode}"
                elif cloning and isinstance(exc, subprocess.TimeoutExpired):
                    detail = "Git clone timed out"
                failures["v2fly"] = (cloning, {
                    "source_id": "v2fly", "reason": "v2fly-unavailable-or-license-changed",
                    "error_type": type(exc).__name__, "error_detail": detail,
                    "action": "Retained verified snapshot; deletion observations frozen",
                })
            stabilize_lock(ROOT, snapshot)

            selection_issues, attribute_issues = [], []
            entries = collect(catalog, patches, snapshot / "v2fly", review_mode=True,
                              selection_issues=selection_issues, attribute_issues=attribute_issues)
            previous = read_json(ROOT / "rules/manifest.json") if (ROOT / "rules/manifest.json").exists() else {}
            unhealthy_keys = affected_retirement_keys(previous, selection_issues + attribute_issues)
            previous_state = read_json(ROOT / "sources/automation-state.json")
            now = datetime.now(timezone.utc)
            state, report = reconcile(
                entries, previous, catalog, patches, previous_state,
                read_json(ROOT / "sources/automation.json"),
                today=now.date(),
                allow_removals=args.allow_reviewed_removals,
                contracts=contracts,
                source_observation_healthy=v2fly_fresh,
                unhealthy_keys=unhealthy_keys,
            )
            # Excluded attributes never become candidates/pending; count their
            # individually reported quarantine decisions as well.
            report["quarantined_count"] += len(attribute_issues)
            if attribute_issues:
                state["attribute_quarantine"] = attribute_quarantine(attribute_issues)

            effective = effective_entries(entries, catalog, patches, state)
            matcher_entries = reviewed_match_entries(effective, attribute_issues)
            official_radar = analyze_official(ROOT, official_state, matcher_entries)
            report["source_health"] = {
                "v2fly": "reviewed-local-input" if args.source_repo else ("fresh" if v2fly_fresh else "retained-last-good"),
                "openai_voice": voice_status,
                "official_facts": official_fetch_report["sources"],
            }
            report["official_radar"] = official_radar
            report["selection_radar"] = analyze_selected_sources(ROOT, snapshot / "v2fly", matcher_entries)
            if voice_status not in {"fresh", "reviewed-local-input"}:
                failures["openai_voice"] = (voice_failure.get("transient", False), {
                    "reason": "official-voice-suspicious-change" if voice_status == "retained-suspicious-change" else "official-voice-fetch-unavailable",
                    "source": VOICE_URL,
                    "error_detail": voice_failure.get("detail", ""),
                    "action": "Verified last-good IPs retained; domain updates continue; clears on a normal response or a reviewed --voice-file baseline",
                })
            lock = read_json(snapshot / "lock.json")
            v2fly_files = {p: digest for p, digest in lock["sha256"].items() if p != "openai-voice.json"}
            identities = {"openai_voice": lock["sha256"]["openai-voice.json"],
                          "v2fly": sha256(json_text(v2fly_files).encode())}
            record_source_health(state, report, previous_state, identities, failures, now)
            report["review_required"].extend(
                official_fetch_report["review_required"] + selection_issues + attribute_issues
                + official_radar["review_required"] + report["selection_radar"]
            )
            (work / "sync-report.json").write_text(json_text(report), encoding="utf-8", newline="\n")

            files = compile_outputs(ROOT, snapshot, state)
            commit_stage(ROOT, snapshot, files)
            # Persist parsed official facts and separate last-success observations.
            # Observation timestamps may change this file; stable/LKG promotion
            # depends on subscription content/contracts, not radar-only state.
            (ROOT / "sources/official-state.json").write_text(json_text(official_state), encoding="utf-8", newline="\n")
            (ROOT / "sources/automation-state.json").write_text(json_text(state), encoding="utf-8", newline="\n")
            print(f"OK: synchronized {len(files)} artifacts after scope, schema and integrity checks")
            print(f"Exceptions: {len(report['review_required'])}; quarantined: {report['quarantined_count']}; retained: {report['retained_count']}")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        (work / "sync-error.txt").write_text(str(exc) + "\n", encoding="utf-8")
        print(f"SYNC BLOCKED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
