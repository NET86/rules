#!/usr/bin/env python3
"""Read-only secondary radar: report uncovered narrow domains, never mutate production."""

from automation import scope_problem, vendor_spec
from rules import (ROOT, Rule, forbidden_core, json_text, load_explicit_source, load_source, read_json,
                   excluded_by_source_metadata, unreviewed_source_attributes, selection_authorized,
                   selection_files, selection_key)
from source_http import fetch


SUMMARY_LIMIT = 10
REVIEW_REASON_LABELS = {
    "uncovered-secondary-domain": "Sukka 中的未覆盖规则；仅供复核，不自动加入订阅",
    "secondary-radar-unavailable": "补缺来源不可用或结构变化",
}
SECTION_VENDOR = {
    "OpenAI / ChatGPT": "openai",
    "Perplexity": "perplexity",
    "Claude": "claude",  # Historical fixture compatibility
    "Anthropic / Claude": "claude",  # Current Sukka heading
    "Google": "google-ai",
    "POE": "poe",
    "GitHub Copilot": "github-copilot",
    "Grok": "grok",
    "Cursor": "cursor",
}
BLOCK_REASON_LABELS = {
    "outside-explicit-product-select": "上游有该规则，但不在当前显式产品范围",
    "primary-source-absent": "当前 V2Fly 快照未收录；官方证据另列，仍需审核生产授权",
    "primary-source-scope-mismatch": "主上游只有相关规则，匹配范围并不等价",
    "evidence-unavailable": "本地主上游证据暂不可用，需要复核",
    "source-not-authorized-by-catalog": "来源没有被当前 catalog 授权",
    "locally-dropped-rule": "本地策略已明确排除该规则",
    "shared-platform-forbidden-in-core": "整个共享基础设施根域不能进入 core",
    "unreviewed-surge-regex-adapter": "新正则缺少已审核的 Surge 适配",
    "unsupported-or-broad-matching": "匹配类型不支持自动进入生产",
    "unsupported-tier": "规则层级不受当前生产模型支持",
    "radar-read-only": "主来源已收录，等待规则同步",
    "upstream-nonproduction-excluded": "上游条目标记为广告或遥测，不会自动进入生产",
    "unreviewed-upstream-attribute": "上游属性标签未经审核，不能成为生产授权",
    "unmapped-sukka-section": "Sukka 区段尚未对应到本地厂商",
}


def covered(candidate, existing):
    return any(
        candidate == rule or
        (rule.kind == "DOMAIN-SUFFIX" and candidate.kind in {"DOMAIN", "DOMAIN-SUFFIX"} and rule.matches(candidate.value)) or
        (candidate.kind == "DOMAIN" and rule.kind == "DOMAIN-REGEX" and rule.matches(candidate.value))
        for rule in existing
    )


def analyze(source, content, existing, dropped=None):
    """Compare each product section with its own vendor's core rules."""
    dropped = dropped or {}
    ignored = set(source.get("ignore_rules", []))
    ignored_by_section = source.get("ignore_rules_by_section", {})
    wanted_sections = set(source.get("sections", []))
    seen_sections = set()
    active = []
    section = None
    for raw in content.splitlines():
        line = raw.strip()
        if line.startswith("# >> "):
            section = line.removeprefix("# >> ").strip()
            if section in wanted_sections:
                seen_sections.add(section)
            continue
        if wanted_sections and section not in wanted_sections:
            continue
        if not line or line.startswith(("#", "//", ";", "[")) or "," not in line:
            continue
        active.append((section, line))
    if wanted_sections and seen_sections != wanted_sections:
        raise ValueError(f"Secondary radar sections changed: {sorted(wanted_sections - seen_sections)}")
    if not active:
        raise ValueError(f"Unexpected empty rule response: {source['id']}")
    gaps, excluded, already_covered = set(), 0, 0
    for section, line in sorted(set(active), key=lambda row: ((row[0] or ""), row[1])):
        if line in ignored or line in ignored_by_section.get(section, ()):
            excluded += 1
            continue
        fields = line.split(",")
        if len(fields) < 2 or fields[0] not in {"DOMAIN", "DOMAIN-SUFFIX"}:
            excluded += 1
            continue
        candidate = Rule.from_text(fields[0] + "," + fields[1].lower())
        vendor = SECTION_VENDOR.get(section, source.get("vendor"))
        if candidate.text in dropped.get(vendor, {}):
            excluded += 1
        elif covered(candidate, existing.get(vendor, ())):
            already_covered += 1
        elif forbidden_core(candidate.value):
            excluded += 1
        else:
            gaps.add((section, candidate.text))
    pending = [
        {"source_id": source["id"], "source": source["url"], "section": section, "rule": rule,
         "vendor": SECTION_VENDOR.get(section, source.get("vendor")),
         "reason": "uncovered-secondary-domain",
         "action": "Radar only: require v2fly, official evidence or an explicit reviewed patch before production"}
        for section, rule in sorted(gaps, key=lambda row: ((row[0] or ""), row[1]))
    ]
    summary = {
        "active_line_count": len(set(active)), "covered_count": already_covered,
        "excluded_by_policy_count": excluded, "gap_count": len(pending), "role": source["role"],
        "sections": sorted(seen_sections),
    }
    return pending, summary


def rule_relation(candidate, evidence):
    """Describe whether one evidence rule supports the same candidate scope."""
    if candidate == evidence:
        return "exact"
    if evidence.kind == "DOMAIN-SUFFIX" and candidate.kind in {"DOMAIN", "DOMAIN-SUFFIX"} and evidence.matches(candidate.value):
        return "evidence-covers-candidate"
    if candidate.value == evidence.value:
        return "same-domain-different-scope"
    if candidate.kind == "DOMAIN-SUFFIX" and evidence.kind in {"DOMAIN", "DOMAIN-SUFFIX"} and candidate.matches(evidence.value):
        return "candidate-wider-than-evidence"
    return None


def impact_outputs(catalog, vendor):
    if vendor is None:
        return []
    return [vendor] + [
        name for name, spec in catalog.get("profiles", {}).items()
        if vendor in spec.get("members", [])
    ]


def v2fly_evidence(candidate, vendor, catalog, data):
    spec = vendor_spec(catalog, vendor)
    if spec is None:
        return {"status": "unavailable", "present": False, "level": "unknown", "matches": [], "error_type": "UnknownVendor"}
    matches = []
    try:
        for entrypoint in sorted(spec.get("sources", [])):
            for rule, _attrs, origin in load_source(data, entrypoint):
                relation = rule_relation(candidate, rule)
                if relation:
                    matches.append({"entrypoint": entrypoint, "source": origin, "rule": rule.text, "relation": relation,
                                    **({"attributes": sorted(_attrs)} if _attrs else {})})
        files = {path for name in spec.get("select", {}) for path in selection_files(catalog, name)}
        for entrypoint in sorted(files):
            for rule, _attrs, origin in load_explicit_source(data, entrypoint):
                relation = rule_relation(candidate, rule)
                if relation:
                    matches.append({"entrypoint": entrypoint, "source": origin, "rule": rule.text, "relation": relation,
                                    **({"attributes": sorted(_attrs)} if _attrs else {})})
    except (OSError, ValueError) as exc:
        return {"status": "unavailable", "present": False, "level": "unknown", "matches": [], "error_type": type(exc).__name__}
    unique = {json_text(row).strip(): row for row in matches}
    matches = [unique[key] for key in sorted(unique)]
    strong = {"exact", "evidence-covers-candidate"}
    level = "confirmed" if any(row["relation"] in strong for row in matches) else ("related" if matches else "none")
    return {"status": "available", "present": bool(matches), "level": level, "matches": matches}


def official_evidence(candidate, vendor, state):
    matches = []
    for source_id, doc in state.get("documents", {}).items():
        if doc.get("vendor") != vendor:
            continue
        for text in doc.get("rules", []):
            rule = Rule.from_text(text)
            relation = rule_relation(candidate, rule)
            if relation:
                matches.append({
                    "source_id": source_id, "source": doc.get("url"),
                    "rule": rule.text, "relation": relation,
                })
    strong = {"exact", "evidence-covers-candidate"}
    level = "confirmed" if any(row["relation"] in strong for row in matches) else ("related" if matches else "none")
    return {"level": level, "matches": matches}


def product_scope(candidate, vendor, catalog, v2fly):
    spec = vendor_spec(catalog, vendor)
    if spec is None:
        return {"status": "unmapped", "basis": None}
    if spec.get("select"):
        selected = {value for values in spec["select"].values() for value in values}
        if selection_key(catalog, candidate) in selected:
            return {"status": "in-scope", "basis": "explicit-select"}
        if v2fly.get("present"):
            return {"status": "outside-explicit-select", "basis": "upstream-category-only"}
        return {"status": "unconfirmed", "basis": "explicit-select"}
    if spec.get("sources") and v2fly.get("present"):
        return {"status": "in-scope", "basis": "vendor-dedicated-v2fly-source"}
    return {"status": "unconfirmed", "basis": "vendor-section"}


def evidence_origins(candidate, vendor, catalog, v2fly):
    """Translate exact V2Fly evidence into the same provenance strings used by production."""
    spec = vendor_spec(catalog, vendor)
    if spec is None:
        return set()
    origins = set()
    for match in v2fly.get("matches", []):
        if match.get("relation") != "exact" or excluded_by_source_metadata(match.get("attributes", [])):
            continue
        entrypoint, origin = match["entrypoint"], match["source"]
        if entrypoint in spec.get("sources", []) and origin == entrypoint:
            origins.add(f"v2fly:data/{origin}")
        elif origin == entrypoint and selection_authorized(catalog, spec, origin, candidate):
            origins.add(f"v2fly:data/{origin} (selected explicit rule)")
    return origins


def enrich_pending(pending, catalog, patches, official_state, data):
    """Add read-only evidence; never changes which Sukka findings require review."""
    enriched = []
    for original in pending:
        row = dict(original)
        candidate = Rule.from_text(row["rule"])
        vendor = row.get("vendor") or SECTION_VENDOR.get(row.get("section"))
        row["vendor"] = vendor
        row["impact"] = impact_outputs(catalog, vendor)
        if vendor is None:
            row["evidence"] = {
                "v2fly": {"status": "unavailable", "present": False, "level": "unknown", "matches": []},
                "official": {"level": "none", "matches": []},
                "product_scope": {"status": "unmapped", "basis": None},
            }
            row["block_reason"] = "unmapped-sukka-section"
        else:
            upstream = v2fly_evidence(candidate, vendor, catalog, data)
            scope = product_scope(candidate, vendor, catalog, upstream)
            official = official_evidence(candidate, vendor, official_state)
            row["evidence"] = {"v2fly": upstream, "official": official, "product_scope": scope}
            if upstream.get("status") != "available":
                block = "evidence-unavailable"
            elif not upstream.get("present"):
                block = "primary-source-absent"
            elif scope["status"] == "outside-explicit-select":
                block = "outside-explicit-product-select"
            elif not any(match.get("relation") == "exact" for match in upstream.get("matches", [])):
                block = "primary-source-scope-mismatch"
            else:
                origins = evidence_origins(candidate, vendor, catalog, upstream)
                block = scope_problem((vendor, "core", candidate), origins, catalog, patches) or "radar-read-only"
                exact = [match for match in upstream["matches"] if match["relation"] == "exact"]
                if block == "source-not-authorized-by-catalog" and exact and all(
                    excluded_by_source_metadata(match.get("attributes", [])) for match in exact
                ):
                    block = ("unreviewed-upstream-attribute" if any(
                        unreviewed_source_attributes(match.get("attributes", [])) for match in exact
                    ) else "upstream-nonproduction-excluded")
            row["block_reason"] = block
        row["block_reason_label"] = BLOCK_REASON_LABELS.get(row["block_reason"], row["block_reason"])
        enriched.append(row)
    return enriched


def format_review_item(row):
    subject = row.get("section") or row.get("source_id") or "secondary-radar"
    parts = [f"`{subject}`"]
    if row.get("rule"):
        parts.append(f"`{row['rule']}`")
    reason = row.get("reason", "unknown")
    text = " · ".join(parts) + " — " + REVIEW_REASON_LABELS.get(reason, reason)
    if row.get("error_type"):
        text += f"（{row['error_type']}）"
    if row.get("vendor"):
        impact = " / ".join(row.get("impact", [])) or "-"
        text += f"\n  - 厂商：`{row['vendor']}` · 若批准影响：{impact}"
        evidence = row.get("evidence", {})
        v2fly = evidence.get("v2fly", {})
        if v2fly.get("status") == "unavailable":
            v2fly_text = f"不可用（{v2fly.get('error_type', 'unknown')}）"
        elif v2fly.get("present"):
            sources = sorted({item["entrypoint"] for item in v2fly.get("matches", [])})
            v2fly_text = f"✓ {v2fly.get('level', 'unknown')} · " + ", ".join(sources)
        else:
            v2fly_text = "未命中"
        official = evidence.get("official", {})
        official_ids = sorted({item["source_id"] for item in official.get("matches", [])})
        official_text = official.get("level", "none") + ((" · " + ", ".join(official_ids)) if official_ids else "")
        scope = evidence.get("product_scope", {}).get("status", "unknown")
        text += f"\n  - 快照证据：V2Fly {v2fly_text} · 官方 {official_text} · 产品范围 {scope}"
        text += f"\n  - 拦截：{row.get('block_reason_label', row.get('block_reason', 'unknown'))}"
    return text


def render_actions_summary(report, limit=SUMMARY_LIMIT):
    summaries = list(report.get("sources", {}).values())
    active = sum(row.get("active_line_count", 0) for row in summaries)
    covered_count = sum(row.get("covered_count", 0) for row in summaries)
    excluded = sum(row.get("excluded_by_policy_count", 0) for row in summaries)
    gaps = sum(row.get("gap_count", 0) for row in summaries)
    review_required = report.get("review_required", [])

    lines = [
        "## Sukka 补缺检查",
        "",
        "### 扫描结果",
        f"- 成功解析来源：**{len(summaries)}**；以下数量仅统计成功来源，失败来源的缺口未知。",
        f"- 有效规则：**{active}**",
        f"- 已覆盖：**{covered_count}**",
        f"- 策略排除：**{excluded}**",
        f"- 待核验缺口：**{gaps}**",
        f"- 待审核 / 异常：**{len(review_required)}**",
    ]
    if review_required:
        lines.extend(["", f"### 待审核 / 异常明细（{len(review_required)}）"])
        for row in review_required[:limit]:
            lines.append("- " + format_review_item(row))
        extra = len(review_required) - limit
        if extra > 0:
            lines.append(f"- 另有 **{extra}** 条，详见异常 Issue 或 source-audit.json。")
    return "\n".join(lines) + "\n"


def main():
    config = read_json(ROOT / "sources/watch.json")
    manifest = read_json(ROOT / "rules/manifest.json")
    catalog = read_json(ROOT / "sources/catalog.json")
    patches = read_json(ROOT / "sources/patches.json")
    official_state = read_json(ROOT / "sources/official-state.json")
    v2fly_data = ROOT / "sources/snapshot/v2fly"
    existing = {}
    for row in manifest["provenance"]:
        if row["tier"] == "core":
            existing.setdefault(row["vendor"], set()).add(Rule.from_text(row["rule"]))
    report = {
        "schema": 5, "review_required": [], "sources": {},
        "action": "Read-only radar. Covered/ignored changes are silent; uncovered domains never change production automatically.",
    }
    for source in config["sources"]:
        try:
            content = fetch(source["url"]).decode("utf-8-sig")
            pending, summary = analyze(source, content, existing, patches.get("drop", {}))
            report["review_required"].extend(
                enrich_pending(pending, catalog, patches, official_state, v2fly_data)
            )
            report["sources"][source["id"]] = summary
        except (OSError, ValueError) as exc:
            report["review_required"].append({
                "source_id": source["id"], "source": source["url"],
                "reason": "secondary-radar-unavailable", "error_type": type(exc).__name__,
            })
    work = ROOT / ".work"
    work.mkdir(exist_ok=True)
    (work / "source-audit.json").write_text(json_text(report), encoding="utf-8", newline="\n")
    print(f"OK: checked {len(config['sources'])} read-only radar source(s); {len(report['review_required'])} exception(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
