#!/usr/bin/env python3
"""Validated, fast-forward-only stable publication with an automatic forward rollback."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
from pathlib import Path

from rules import ROOT, json_text, sha256
from source_http import fetch
from verify_rules import artifact_specs, verify
from runtime_cache import RuntimeGateSession

AUTO_PATHS = ["sources/snapshot", "sources/official-state.json", "sources/automation-state.json", "rules"]
SUMMARY_LIMIT = 10
TRANSIENT_PUSH_MESSAGES = {"remote: fatal error in commit_refs", "remote: Internal Server Error"}
REVIEW_REASON_LABELS = {
    "source-not-authorized-by-catalog": "来源未被 catalog 授权，已隔离",
    "unsupported-tier": "规则层级不受当前生产模型支持，已隔离",
    "unsupported-or-broad-matching": "不支持或过宽的匹配，已隔离",
    "shared-platform-forbidden-in-core": "共享基础设施不允许进入 core，已隔离",
    "unreviewed-surge-regex-adapter": "新正则 / Surge 适配尚未审核，已隔离",
    "protected-upstream-removal": "关键规则疑似被上游删除，当前继续保留",
    "selected-upstream-domain-disappeared-or-moved": "选定上游目标消失或结构漂移，需要复核",
    "unreviewed-upstream-attribute": "上游出现未经审核的属性标签，相关新规则隔离并冻结对应规则的退役观察",
    "official-uncovered-domain": "官方资料发现未覆盖域名，需要复核",
    "official-patch-evidence-missing": "最近有效官方资料不再覆盖人工补丁，保留授权并等待复核",
    "official-source-unavailable-or-parser-drift": "官方来源不可用或解析结构变化",
    "official-voice-fetch-unavailable": "OpenAI 语音官方源不可用，沿用上一有效版本",
    "official-voice-suspicious-change": "OpenAI 语音范围大幅变化，沿用上一有效版本等待核验",
    "selected-product-uncovered-domain": "已维护产品所在的混合来源发现未覆盖规则，需要核验",
    "selected-product-section-drift": "混合来源产品区段变化，需要检查发现范围",
    "v2fly-unavailable-or-license-changed": "V2Fly 不可用或许可证变化，沿用上一有效快照",
    "workflow-failed": "工作流失败",
}


def manifest_changes(before, after):
    def rows(manifest):
        return {
            (row["vendor"], row["rule"]): {
                "tier": row["tier"],
                "sources": tuple(row.get("sources", [])),
            }
            for row in manifest.get("provenance", [])
        }

    old, new = rows(before), rows(after)
    added = [
        {"vendor": vendor, "rule": rule, **new[(vendor, rule)]}
        for vendor, rule in sorted(new.keys() - old.keys())
    ]
    removed = [
        {"vendor": vendor, "rule": rule, **old[(vendor, rule)]}
        for vendor, rule in sorted(old.keys() - new.keys())
    ]
    changed = []
    for vendor, rule in sorted(old.keys() & new.keys()):
        if old[(vendor, rule)] != new[(vendor, rule)]:
            changed.append({
                "vendor": vendor,
                "rule": rule,
                "before": old[(vendor, rule)],
                "after": new[(vendor, rule)],
            })
    return added, changed, removed


def format_review_item(row):
    subject = row.get("vendor") or row.get("source_id") or "system"
    parts = [f"`{subject}`"]
    rule = row.get("rule") or row.get("value")
    if rule:
        parts.append(f"`{rule}`")
    if row.get("tier"):
        parts.append(str(row["tier"]))
    reason = row.get("reason", "unknown")
    text = " · ".join(parts) + " — " + REVIEW_REASON_LABELS.get(reason, reason)
    if row.get("attributes"):
        text += "（标签：" + ", ".join(row["attributes"]) + "）"
    if row.get("error_type"):
        text += f"（{row['error_type']}）"
    return text


def render_actions_summary(before, after, sync_report, release_report, limit=SUMMARY_LIMIT):
    comparable = before is not None and after is not None
    before, after = before or {}, after or {}
    added, changed, removed = manifest_changes(before, after)
    old_bundles, new_bundles = before.get("bundles", {}), after.get("bundles", {})
    bundle_changes = [name for name in sorted(old_bundles.keys() | new_bundles.keys())
                      if old_bundles.get(name) != new_bundles.get(name)] if comparable else []
    lines = ["## 规则同步摘要", "", "### 发布结果",
             f"- 结果：**{release_report.get('result', '未开始或未生成报告')}**"]
    if release_report.get("stable_noop") == "UNCHANGED_RELEASE_CONTENT":
        lines.append("- stable：订阅产物和产品契约无变化，未轮换（`UNCHANGED_RELEASE_CONTENT`）")
    elif release_report.get("result") == "PASS" and release_report.get("stable_remote_validation") == "PASS":
        lines.append("- stable：已更新并通过远端验证")
    else:
        lines.append("- 未确认新的稳定版本发布成功；以回读和恢复结果为准。")
    if release_report.get("main_advanced_after_publication"):
        lines.append("- main 已有后续开发提交；本次只确认上述候选的稳定发布，不声称包含最新 main。")
    if release_report.get("main_observation_error"):
        lines.append("- 发布后 main 状态暂不可读；稳定版结果仅以独立内容及 stable/LKG 回读为准。")
    runtime = release_report.get("runtime_validation", {})
    if runtime:
        lines.append(f"- 本进程原生验证：执行 {runtime.get('native_executions', 0)} 组，复用 {runtime.get('reused_checks', 0)} 组；每次远端内容及引用仍独立回读。")
    stable_label = "稳定提交" if release_report.get("result") == "PASS" else "本次目标 stable"
    for key, label in (("candidate", "候选提交"), ("stable_revision", stable_label),
                       ("stable_after_failure", "失败后 stable（观测值）"),
                       ("rollback", "失败恢复"), ("rollback_remote_validation", "恢复回读")):
        if release_report.get(key):
            lines.append(f"- {label}：`{release_report[key]}`")
    for key, label in (("error", "原因"), ("rollback_error", "恢复异常")):
        if release_report.get(key):
            detail = " ".join(str(release_report[key]).split())[:300].replace("`", "'")
            lines.append(f"- {label}：`{detail}`")
    lines.extend(["", "变化口径：候选相对上次 stable；未通过发布的候选变化不代表已生效。", "", "### 规则变化"])
    if not comparable:
        lines.append("- 对比数据不可用，未判断规则变化。")
    elif not (added or changed or removed or bundle_changes):
        lines.append("- 无变化")
    else:
        def append_group(title, rows, formatter):
            if not rows:
                return
            lines.extend(["", f"#### {title}（{len(rows)}）"])
            for row in rows[:limit]:
                lines.append("- " + formatter(row))
            extra = len(rows) - limit
            if extra > 0:
                lines.append(f"- 另有 **{extra}** 条，详见完整提交差异。")

        append_group(
            "新增", added,
            lambda row: f"`{row['vendor']}` · `{row['rule']}` · {row['tier']}",
        )

        def changed_text(row):
            details = []
            if row["before"]["tier"] != row["after"]["tier"]:
                details.append(f"层级 {row['before']['tier']} → {row['after']['tier']}")
            if row["before"]["sources"] != row["after"]["sources"]:
                details.append("来源变化")
            return f"`{row['vendor']}` · `{row['rule']}` · " + "；".join(details)

        append_group("变化", changed, changed_text)
        append_group(
            "删除", removed,
            lambda row: f"`{row['vendor']}` · `{row['rule']}` · {row['tier']}",
        )

    if bundle_changes:
        lines.extend(["", f"#### 订阅文件变化（{len(bundle_changes)}）"])
        for name in bundle_changes[:limit]:
            old_count = old_bundles.get(name, {}).get("mihomo", {}).get("count", "无")
            new_count = new_bundles.get(name, {}).get("mihomo", {}).get("count", "无")
            lines.append(f"- `{name}`：{old_count} → {new_count} 条；订阅文件记录变化")
        if len(bundle_changes) > limit:
            lines.append(f"- 另有 **{len(bundle_changes) - limit}** 个规则集，详见完整提交差异。")

    review_required = sync_report.get("review_required", [])
    lines.extend([
        "",
        "### 同步状态",
        f"- 待审核 / 异常：**{len(review_required) if 'review_required' in sync_report else '未知（未生成报告）'}**",
        f"- 隔离：**{sync_report.get('quarantined_count', '未知')}**",
        f"- 保留观察：**{sync_report.get('retained_count', '未知')}**",
    ])
    health = sync_report.get("source_health", {})
    labels = {
        "fresh": "抓取成功",
        "reviewed-local-input": "采用维护者指定的本地输入",
        "retained-last-good": "沿用最近有效版本（本次来源更新未通过）",
        "retained-suspicious-change": "沿用旧版（变化异常）",
        "unavailable-no-baseline": "不可用（无有效基线）",
    }
    lines.extend(["", "### 来源状态"])
    retry_sources = {row["source_id"] for row in sync_report.get("retry_next_sync", [])}
    for source, label in (("v2fly", "V2Fly"), ("openai_voice", "OpenAI 语音")):
        retry = "，下次同步自动重试" if source in retry_sources else ""
        lines.append(f"- {label}：{labels.get(health.get(source), '未知（未提供状态）')}{retry}")
    facts = health.get("official_facts", {})
    if facts:
        fresh = sum(status.get("status") == "fresh" for status in facts.values())
        lines.append(f"- 官方资料：{fresh} / {len(facts)} 份抓取成功；完整明细见 sync-report.json。")
        for source, status in sorted(facts.items()):
            if status.get("status") != "fresh":
                retry = "，下次同步自动重试" if status.get("action") == "retry-next-sync" else ""
                lines.append(f"- 官方资料 `{source}`：{labels.get(status.get('status'), '未知（未提供状态）')}{retry}")
    else:
        lines.append("- 官方资料：未知（未提供状态）")
    if review_required:
        lines.extend(["", f"### 待审核 / 异常明细（{len(review_required)}）"])
        for row in review_required[:limit]:
            lines.append("- " + format_review_item(row))
        extra = len(review_required) - limit
        if extra > 0:
            lines.append(f"- 另有 **{extra}** 条，详见异常 Issue 或 sync-report.json。")

    return "\n".join(lines) + "\n"


def render_workflow_summary(root, channel, job_status):
    """Read this job's evidence only; never publish, recover or fetch remote data."""
    notes = []

    def load(relative):
        path = root / relative
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected report object")
            return data
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            notes.append(f"- `{relative}`：报告无效，未将其判为成功。")
            return None

    titles = {"sync": "规则同步", "ci": "规则校验", "sources": "来源补缺", "dependencies": "依赖升级"}
    lines = [f"## {titles[channel]} · 作业结果：{job_status}", "",
             "状态截至摘要步骤，最终状态以 Actions 为准；发布和合并结果单独报告。", ""]
    if channel == "sync":
        report = load(".work/release-report.json") or {}
        source = load(".work/sync-report.json") or {}
        after = load("rules/manifest.json")
        before = None
        revision = report.get("previous_stable", "")
        if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{40}", revision):
            try:
                before = json.loads(Publisher(root).git("show", f"{revision}:rules/manifest.json"))
                if not isinstance(before, dict):
                    raise ValueError("Invalid previous manifest")
            except (OSError, ValueError, subprocess.SubprocessError):
                before = None
                notes.append("- 上次 stable 的对比数据不可用；未用 main 冒充发布基线。")
        lines.append(render_actions_summary(before, after, source, report))
        recovery = load(".work/recovery-report.json") or {}
        lines.append(f"恢复预检：`{recovery.get('stable_preflight', recovery.get('result', '未生成报告'))}`。")
    elif channel == "ci":
        portable = load(".work/portable-validation.json") or {}
        lines += ["本作业只校验，未执行生产发布。", "",
                  f"可移植校验：`{portable.get('result', '未完成或未生成报告')}`；"
                  f"产物 {portable.get('artifact_count', '未知')}，语义用例 {portable.get('semantic_case_count', '未知')}。", "",
                  "| 内核 / 配置 | 报告 | 路由用例 |", "| --- | --- | --- |"]
        engines = ("mihomo",) if os.environ.get("RUNNER_OS") == "Windows" else ("mihomo", "flclash-core")
        for engine in engines:
            for profile in ("ai-daily", "split", "ai-cn"):
                report = load(f".work/{engine}-validation-{profile}.json") or {}
                lines.append(f"| {engine} / {profile} | {report.get('result', '未完成')} | {report.get('routing_case_count', '未知')} |")
        lines += ["", "未执行的检查不计为通过；原生 Surge、客户端界面和真实 AI 账号连接不在此验收范围。"]
    elif channel == "sources":
        from audit_sources import render_actions_summary as audit_summary
        report = load(".work/source-audit.json")
        lines.append(audit_summary(report) if report and isinstance(report.get("review_required"), list)
                     else "补缺扫描未完成或未生成有效报告，不能判断为零缺口。")
        lines.append("本作业只读，不修改生产规则。")
    else:
        report = load(".work/dependency-report.json")
        lines.append("只允许精确测试提交快进 main，未执行 stable 发布。")
        if report is None:
            lines.append("未生成完整合并报告；发生失败时以日志和远端引用为准。")
        else:
            lines.extend(report.get("decisions", []) or ["没有符合条件的打开 PR，未执行合并。"])
    if notes:
        lines += ["", "### 证据限制", *notes]
    lines += ["", "完整证据见本次运行的日志和 artifact；缺失报告不等于检查通过。"]
    return "\n".join(lines) + "\n"


def write_workflow_summary(channel, job_status):
    try:
        text = render_workflow_summary(ROOT, channel, job_status)
    except Exception as exc:
        text = f"## 作业结果：{job_status}\n\n摘要生成失败：`{type(exc).__name__}`；未据此判断发布结果，请查看原始日志。\n"
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "backslashreplace").decode("ascii"))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        except OSError as exc:
            print(f"WARNING: summary write failed ({type(exc).__name__}); original job outcome is unchanged", file=sys.stderr)


class Publisher:
    def __init__(self, root, remote="origin"):
        self.root, self.remote = Path(root), remote

    def git(self, *args, input=None, env=None, stderr=None):
        return subprocess.check_output(["git", "-C", str(self.root), *args], input=input,
                                       text=True, encoding="utf-8", timeout=120, env=env, stderr=stderr).strip()

    def remote_ref(self, branch):
        rows = self.git("ls-remote", "--heads", self.remote, f"refs/heads/{branch}")
        return rows.split()[0] if rows else None

    def obtain(self, revision):
        self.git("fetch", "--no-tags", self.remote, revision)

    def tree(self, revision):
        return self.git("rev-parse", f"{revision}^{{tree}}")

    def commit_tree(self, tree, parents, message):
        args = ["commit-tree", tree]
        for parent in dict.fromkeys(parents):
            args += ["-p", parent]
        return self.git(*args, input=message + "\n")

    def same_release(self, candidate, stable):
        """Keep evidence-only snapshot/observation changes on main."""
        fields = ("schema", "bundles", "profiles", "profile_features", "semantic_contract",
                  "conversion_warnings", "license", "formats")
        def surface(revision):
            manifest = json.loads(self.git("show", f"{revision}:rules/manifest.json"))
            return {field: manifest[field] for field in fields}
        return surface(candidate) == surface(stable)

    def require_refs(self, expected):
        for branch, revision in expected.items():
            if self.remote_ref(branch) != revision:
                raise RuntimeError(f"Concurrent {branch} update; refusing to overwrite it")

    def advance_release_refs(self, changes):
        leases, refs = [], []
        for branch, (previous, target) in changes.items():
            self.git("merge-base", "--is-ancestor", previous, target)
            leases.append(f"--force-with-lease=refs/heads/{branch}:{previous}")
            refs.append(f"{target}:refs/heads/{branch}")
        atomic = ["--atomic"] if len(changes) > 1 else []
        self.git("push", *atomic, *leases, self.remote, *refs)

    def push_main(self, candidate, old_main, verified_refs):
        if not old_main:
            raise RuntimeError("Missing main branch")
        # The lease pins the exact old ref across the read/push race. Only
        # allow it after independently proving the update is a fast-forward.
        self.git("merge-base", "--is-ancestor", old_main, candidate)
        for delay in (5, 15, None):
            try:
                self.git("push", f"--force-with-lease=refs/heads/main:{old_main}", self.remote,
                         f"{candidate}:refs/heads/main", stderr=subprocess.PIPE)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, subprocess.CalledProcessError):
                    stderr = exc.stderr or ""
                    if stderr:
                        print(stderr.rstrip(), file=sys.stderr)
                    server_error = not TRANSIENT_PUSH_MESSAGES.isdisjoint(
                        line.rstrip() for line in stderr.splitlines()
                    )
                    if not server_error:
                        raise
                if delay is not None:
                    print(f"Checking main again in {delay}s before retrying the candidate push", file=sys.stderr)
                    time.sleep(delay)
                current_main = self.remote_ref("main")
                if current_main == candidate:
                    print("Candidate push reported an error, but main already points to the candidate")
                    return
                if current_main != old_main:
                    raise RuntimeError("Concurrent main update; refusing to overwrite it") from exc
                if delay is None:
                    raise
                self.require_refs(verified_refs)

    def recover_stable(self, validate, report):
        """Next-run repair if a runner/network died before completing rollback."""
        stable = self.remote_ref("stable")
        lkg = self.remote_ref("last-known-good")
        if not stable or not lkg:
            raise RuntimeError("Missing verified release branches")
        self.obtain(stable)
        self.obtain(lkg)
        verified_refs = {"stable": stable, "last-known-good": lkg}
        try:
            validate("stable", stable)
        except (OSError, subprocess.TimeoutExpired) as exc:
            report.update(stable_preflight="READBACK_UNAVAILABLE", stable_preflight_error=str(exc))
            raise
        except (ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as exc:
            report["stable_preflight_error"] = str(exc)
            self.require_refs(verified_refs)
            try:
                validate(stable, stable)
            except (OSError, subprocess.TimeoutExpired) as immutable_error:
                report.update(stable_preflight="READBACK_UNAVAILABLE", stable_immutable_error=str(immutable_error))
                raise
            except (ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as immutable_error:
                report["stable_immutable_error"] = str(immutable_error)
            else:
                # A healthy immutable revision must not be replaced because an alias is stale.
                report["stable_preflight"] = "AWAITING_ALIAS_READBACK"
                validate("stable", stable)
                self.require_refs(verified_refs)
                report["stable_preflight"] = "PASS"
                return verified_refs
        else:
            self.require_refs(verified_refs)
            report["stable_preflight"] = "PASS"
            return verified_refs
        # Never replace one unverified version with another. A widespread raw
        # service outage will fail here and leave the branch untouched.
        validate(lkg, lkg)
        self.require_refs({"stable": stable, "last-known-good": lkg})
        recovered = self.commit_tree(self.tree(lkg), [stable], f"recover: last verified release {lkg}")
        self.advance_release_refs({"stable": (stable, recovered)})
        validate("stable", lkg)
        verified_refs = {"stable": recovered, "last-known-good": lkg}
        self.require_refs(verified_refs)
        report["stable_preflight"] = "AUTOMATICALLY_RECOVERED"
        return verified_refs

    def run(self, candidate, validate_published, report, verified_refs):
        """Publish main as candidate; only stable is rolled back if promotion fails."""
        if (not isinstance(verified_refs, dict) or set(verified_refs) != {"stable", "last-known-good"}
                or any(not isinstance(ref, str) or not re.fullmatch(r"[a-f0-9]{40}", ref)
                       for ref in verified_refs.values())):
            raise RuntimeError("Verified stable/LKG preflight is required before publication")
        verified_refs = dict(verified_refs)
        old_main = self.remote_ref("main")
        old_stable = verified_refs["stable"]
        old_lkg = verified_refs["last-known-good"]
        # Bind the long runtime gate to the exact preflight identities. Never
        # substitute whatever versions happen to be current after validation.
        self.require_refs(verified_refs)
        self.obtain(old_stable)
        self.obtain(old_lkg)
        report.update(candidate=candidate, previous_stable=old_stable, previous_main=old_main)
        promoted = old_stable
        active_lkg = old_lkg
        checking_promoted = False
        try:
            self.require_refs({"main": old_main, **verified_refs})
            # Main is intentionally the development/candidate branch. It remains
            # diagnostic state even if stable promotion later fails.
            if old_main != candidate:
                self.push_main(candidate, old_main, verified_refs)
            validate_published(candidate, "candidate", candidate)
            report["candidate_remote_validation"] = "PASS"
            self.require_refs({"main": candidate, "stable": old_stable, "last-known-good": old_lkg})
            if not self.same_release(candidate, old_stable):
                promoted = self.commit_tree(
                    self.tree(candidate), [old_stable, candidate],
                    f"release: verified candidate {candidate}",
                )
                self.advance_release_refs({"last-known-good": (old_lkg, old_stable), "stable": (old_stable, promoted)})
                active_lkg = old_stable
            else:
                report["stable_noop"] = "UNCHANGED_RELEASE_CONTENT"
            report["stable_revision"] = promoted
            checking_promoted = promoted != old_stable
            try:
                validate_published("stable", "stable", promoted)
            except PublishedArtifactMismatch as mismatch:
                if not checking_promoted:
                    raise
                self.require_refs({"stable": promoted, "last-known-good": active_lkg})
                validate_published(promoted, "stable_immutable", promoted)
                report["stable_immutable_validation"] = "PASS"
                raise AliasReadbackPending("Stable URL still differs from the verified revision") from mismatch
            checking_promoted = False
            # Once published, a newer development commit does not invalidate the
            # exact stable content just verified. Never roll back a good release
            # merely because an unrelated main update finished in the meantime.
            try:
                main_after = self.remote_ref("main")
                report["main_after_publication"] = main_after
                report["main_advanced_after_publication"] = bool(main_after and main_after != candidate)
            except (OSError, subprocess.SubprocessError) as observation_error:
                report["main_observation_error"] = type(observation_error).__name__
            self.require_refs({"stable": promoted, "last-known-good": active_lkg})
            report.update(result="PASS", stable_remote_validation="PASS")
            return promoted
        except Exception as exc:
            report.update(result="FAILED", error=str(exc))
            if checking_promoted and isinstance(exc, (OSError, subprocess.TimeoutExpired)):
                report["rollback"] = "DEFERRED_READBACK_UNAVAILABLE"
                self.require_refs({"stable": promoted, "last-known-good": active_lkg})
                raise
            if isinstance(exc, AliasReadbackPending):
                report["rollback"] = "DEFERRED_ALIAS_READBACK"
                self.require_refs({"stable": promoted, "last-known-good": active_lkg})
                raise
            if promoted != old_stable:
                try:
                    current = self.remote_ref("stable")
                    if current == promoted:
                        # The atomic push may have succeeded before its acknowledgement was lost.
                        active_lkg = old_stable
                        self.require_refs({"stable": promoted, "last-known-good": active_lkg})
                        rollback = self.commit_tree(
                            self.tree(old_stable), [promoted],
                            f"rollback: restore verified {old_stable}",
                        )
                        self.advance_release_refs({"stable": (promoted, rollback)})
                        report["rollback_refs_restored"] = True
                        report["rollback"] = "RESTORED_VERIFICATION_PENDING"
                        restored = rollback
                    elif current == old_stable:
                        report["rollback"] = "NOT_NEEDED_STABLE_UNCHANGED"
                        restored = old_stable
                    else:
                        report["rollback"] = "SKIPPED_CONCURRENT_STABLE_UPDATE"
                        report["rollback_conflicts"] = ["stable"]
                    report["stable_after_failure"] = self.remote_ref("stable")
                    if report["rollback"] != "SKIPPED_CONCURRENT_STABLE_UPDATE":
                        validate_published("stable", "rollback", old_stable)
                        self.require_refs({"stable": restored, "last-known-good": active_lkg})
                        if report.get("rollback_refs_restored"):
                            report["rollback"] = "RESTORED_STABLE"
                        report["rollback_remote_validation"] = "PASS"
                except Exception as rollback_error:
                    report["rollback"] = "RESTORED_VERIFICATION_PENDING" if report.get("rollback_refs_restored") else "FAILED_REMOTE_UNAVAILABLE"
                    report["rollback_error"] = str(rollback_error)
            else:
                report["rollback"] = "NOT_NEEDED_STABLE_UNCHANGED"
            raise


class PublishedArtifactMismatch(ValueError):
    """The published file was absent or its bytes differ from the validated digest."""


class AliasReadbackPending(RuntimeError):
    """The immutable release passed validation while its branch URL still differs."""


def downloaded_rules(root, revision, expected, get=fetch, max_wait=420, pause=time.sleep):
    """Verify actual published content against locally validated immutable hashes."""
    if revision != "stable" and not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Unsafe release ref")
    prefix = f"https://raw.githubusercontent.com/NET86/rules/{revision}/"
    deadline = time.monotonic() + max_wait
    paths = {"rules/manifest.json": sha256(json_text(expected).encode())}
    contract = expected.get("semantic_contract")
    if contract:
        if contract.get("path") != "sources/semantic-contracts.json" or not re.fullmatch(r"[a-f0-9]{64}", contract.get("sha256", "")):
            raise ValueError("Unsafe semantic contract reference")
        paths[contract["path"]] = contract["sha256"]
    for name, targets in expected["bundles"].items():
        for _, spec in artifact_specs(name, targets):
            paths[spec["path"]] = spec["sha256"]
    def one(item):
        path, digest = item
        # GitHub's ref-resolution/CDN cache can outlive a branch update even
        # with query strings. Allow bounded convergence, never accept old/mixed
        # bytes as the new release and never weaken the expected digest.
        waiting = False
        last_mismatch = None
        while True:
            if time.monotonic() >= deadline:
                if last_mismatch is not None:
                    raise last_mismatch
                raise TimeoutError(f'Published artifact readback deadline exhausted: {path}')
            try:
                url = prefix + path + '?verified=' + digest[:16]
                data = get(url, deadline=deadline) if get is fetch else get(url)
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'Published artifact readback deadline exhausted: {path}')
                if sha256(data) != digest:
                    raise PublishedArtifactMismatch(f"Published artifact mismatch: {path}")
                break
            except (OSError, ValueError) as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code in {404, 410}:
                    exc = PublishedArtifactMismatch(f"Published artifact missing (HTTP {exc.code}): {path}")
                elif isinstance(exc, ValueError) and not isinstance(exc, PublishedArtifactMismatch):
                    exc = PublishedArtifactMismatch(f"Published content rejected for {path}: {exc}")
                last_mismatch = exc if isinstance(exc, PublishedArtifactMismatch) else None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if last_mismatch is not None:
                        raise last_mismatch
                    raise
                if not waiting:
                    print(f"Waiting for raw/CDN convergence: {path}", flush=True)
                    waiting = True
                pause(min(10, remaining))
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(one, paths.items()))
    return len(paths)


def runtime_gate(root, binaries, profile="ai-daily"):
    verify(root)
    for label, binary in binaries:
        subprocess.run([sys.executable, str(ROOT / "scripts/verify_mihomo.py"),
                        "--root", str(root), "--binary", str(binary),
                        "--engine-label", label, "--profile", profile], check=True, timeout=180)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mihomo", type=Path, default=ROOT / ".work/bin/mihomo")
    parser.add_argument("--flclash-core", type=Path)
    parser.add_argument("--recover-only", action="store_true", help="Portable stable/LKG repair before any new downloads, builds or source sync")
    parser.add_argument("--summary-only", choices=["sync", "ci", "sources", "dependencies"], help="Read-only final Actions summary; never publishes")
    parser.add_argument("--job-status", choices=["success", "failure", "cancelled", "unknown"], default="unknown")
    args = parser.parse_args()
    if args.summary_only:
        write_workflow_summary(args.summary_only, args.job_status)
        return
    if os.environ.get("GITHUB_REPOSITORY") != "NET86/rules":
        raise ValueError("Live publication is restricted to NET86/rules CI")
    work = ROOT / ".work"
    work.mkdir(exist_ok=True)
    report = {"result": "RECOVERY_PREFLIGHT" if args.recover_only else "PREVALIDATING"}
    publisher = Publisher(ROOT)
    gate_session = None
    try:
        publisher.git("config", "user.name", "github-actions[bot]")
        publisher.git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")

        def portable_healthcheck(ref, expected_revision):
            expected = json.loads(publisher.git("show", f"{expected_revision}:rules/manifest.json"))
            with tempfile.TemporaryDirectory(prefix="release-portable-health-", dir=work) as td:
                target = Path(td)
                downloaded_rules(target, ref, expected)
                verify(target)

        if args.recover_only:
            publisher.recover_stable(portable_healthcheck, report)
            report["result"] = "PASS"
            return

        if args.flclash_core is None:
            raise ValueError("--flclash-core is required for full publication validation")
        binaries = [("mihomo", args.mihomo.resolve()), ("flclash-core", args.flclash_core.resolve())]
        gate_session = RuntimeGateSession(runtime_gate, ROOT)

        def healthcheck(ref, expected_revision):
            expected = json.loads(publisher.git("show", f"{expected_revision}:rules/manifest.json"))
            with tempfile.TemporaryDirectory(prefix="release-health-", dir=work) as td:
                target = Path(td)
                downloaded_rules(target, ref, expected)
                gate_session(target, binaries)

        verified_refs = publisher.recover_stable(healthcheck, report)
        subprocess.run([sys.executable, "scripts/rules.py", "--check"], cwd=ROOT, check=True)
        for profile in ("ai-daily", "split", "ai-cn"):
            gate_session(ROOT, binaries, profile)
        publisher.git("add", "--", *AUTO_PATHS)
        if publisher.git("diff", "--cached", "--name-only"):
            publisher.git("commit", "-m", "chore: sync verified production rules")
        if publisher.git("status", "--porcelain"):
            raise ValueError("Unexpected uncommitted changes outside automatic publication scope")
        candidate = publisher.git("rev-parse", "HEAD")
        def postvalidate(revision, label, expected_revision):
            with tempfile.TemporaryDirectory(prefix="published-", dir=work) as td:
                target = Path(td)
                manifest = json.loads(publisher.git("show", f"{expected_revision}:rules/manifest.json"))
                count = downloaded_rules(target, revision, manifest)
                gate_session(target, binaries)
                report[label + "_artifact_count"] = count
                for path in (target / ".work").glob("*validation*.json"):
                    (work / f"published-{label}-{path.name}").write_bytes(path.read_bytes())

        publisher.run(candidate, postvalidate, report, verified_refs)
    except Exception as exc:
        report.setdefault("error", str(exc))
        if report["result"] in {"PREVALIDATING", "RECOVERY_PREFLIGHT"}:
            report.update(result="PREVALIDATION_FAILED", rollback="NOT_NEEDED_NO_PUBLICATION")
        raise
    finally:
        if gate_session is not None:
            report["runtime_validation"] = dict(gate_session.stats)
        name = "recovery-report.json" if args.recover_only else "release-report.json"
        (work / name).write_text(json_text(report), encoding="utf-8")
        print(json_text(report))


if __name__ == "__main__":
    main()
