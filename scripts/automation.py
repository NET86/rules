"""Conservative unattended reconciliation; trust declared direct sources, quarantine policy ambiguity."""
from __future__ import annotations

from datetime import date

from rules import Rule, forbidden_core, selection_files, selection_key


def key_of(row):
    return row["vendor"], row["tier"], Rule.from_text(row["rule"])


def row_of(key, sources):
    vendor, tier, rule = key
    return {"vendor": vendor, "tier": tier, "rule": rule.text, "sources": sorted(sources)}


def vendor_spec(catalog, vendor):
    return next((row for row in catalog["vendors"] if row["id"] == vendor), None)


def patch_adds_rule(key, patches):
    vendor, tier, rule = key
    return any(
        patch.get("vendor") == vendor
        and patch.get("tier") == tier
        and patch.get("rule") == rule.text
        for patch in patches.get("add", [])
    )


def scope_problem(key, sources, catalog, patches):
    """Return why a candidate is not locally authorized, otherwise None.

    Authorization has only three existing sources of truth:
    - vendor.sources: trust rules written directly in that dedicated V2Fly file;
    - vendor.select: trust only explicitly selected values from mixed V2Fly files;
    - patches.add: trust explicit locally reviewed additions.

    Transitive includes never inherit vendor.sources authority.
    """
    vendor, tier, rule = key
    if tier != "core":
        return "unsupported-tier"
    if rule.kind not in {"DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-REGEX"}:
        return "unsupported-or-broad-matching"
    if forbidden_core(rule.value):
        return "shared-platform-forbidden-in-core"
    if rule.text in patches.get("drop", {}).get(vendor, {}):
        return "locally-dropped-rule"
    if rule.kind == "DOMAIN-REGEX" and rule.value not in patches.get("surge_regex", {}):
        return "unreviewed-surge-regex-adapter"

    spec = vendor_spec(catalog, vendor)
    if spec is None:
        return "source-not-authorized-by-catalog"
    origins = set(sources or ())

    if patch_adds_rule(key, patches):
        return None

    for source in spec.get("sources", []):
        if f"v2fly:data/{source}" in origins:
            return None

    for source, selected in spec.get("select", {}).items():
        if selection_key(catalog, rule) in selected and any(
            f"v2fly:data/{path} (selected explicit rule)" in origins for path in selection_files(catalog, source)
        ):
            return None

    return "source-not-authorized-by-catalog"


def effective_entries(candidates, catalog, patches, state):
    """Offline compilation cannot promote quarantined entries or revoked carryovers."""
    entries = {
        key: set(value)
        for key, value in candidates.items()
        if not scope_problem(key, value, catalog, patches)
    }
    for row in state.get("retained", []):
        key = key_of(row)
        if scope_problem(key, row["sources"], catalog, patches):
            raise ValueError(f"Retained rule no longer authorized: {key}")
        entries.setdefault(key, set()).update(row["sources"])
    return entries


def reconcile(candidates, previous_manifest, catalog, patches, previous_state, policy,
              today=None, allow_removals=False, contracts=None,
              source_observation_healthy=True, unhealthy_vendors=(), unhealthy_keys=()):
    """Retire after a calendar grace period and distinct healthy observations."""
    today = today or date.today()
    day = today.isoformat()
    contracts = contracts or {"vendors": {}}
    unhealthy_vendors = set(unhealthy_vendors)
    unhealthy_keys = set(unhealthy_keys)
    quarantined_regexes = {rule for _, _, rule in unhealthy_keys
                           if rule.kind == "DOMAIN-REGEX"}
    accepted = {
        key: set(value)
        for key, value in candidates.items()
        if not scope_problem(key, value, catalog, patches)
    }
    old_pending = {key_of(row): row for row in previous_state.get("pending", [])}
    pending = []
    for key, sources in sorted(candidates.items()):
        reason = scope_problem(key, sources, catalog, patches)
        if reason:
            row = row_of(key, sources)
            row.update(reason=reason, first_seen=old_pending.get(key, {}).get("first_seen", day))
            pending.append(row)

    before = {key_of(row): row for row in previous_manifest.get("provenance", [])}
    old_retained = {key_of(row): row for row in previous_state.get("retained", [])}
    retained, removed = [], []
    missing = set(before) - set(accepted)
    # Withdrawn local authority cannot serve as replacement coverage for another
    # retirement considered earlier in the same pass.
    available = set(accepted) | {
        key for key in missing
        if not scope_problem(key, before[key].get("sources", []), catalog, patches)
    }
    frozen_vendors = set()
    frozen_rules = set()

    for key in sorted(missing):
        vendor, tier, rule = key
        local_problem = scope_problem(key, before[key].get("sources", []), catalog, patches)
        if local_problem:
            # A local catalog/patch policy withdrawal is not an upstream disappearance.
            available.discard(key)
            removed.append(dict(
                row_of(key, before[key].get("sources", [])),
                reason="local-policy-withdrawn",
                policy_reason=local_problem,
            ))
            continue

        if rule.kind in {"DOMAIN", "DOMAIN-SUFFIX"} and any(
            v == vendor and t == tier and other.kind == "DOMAIN-SUFFIX" and other.matches(rule.value)
            for v, t, other in accepted
        ):
            available.discard(key)
            removed.append(dict(row_of(key, before[key]["sources"]), reason="covered-by-current-rule"))
            continue

        observation_healthy = (
            source_observation_healthy and vendor not in unhealthy_vendors
            and key not in unhealthy_keys
        )
        prior = old_retained.get(key, {})
        observations = set(prior.get("observation_days", []))
        first = prior.get("first_missing")
        if observation_healthy:
            observations.add(day)
            first = first or day
        else:
            if not source_observation_healthy or vendor in unhealthy_vendors:
                frozen_vendors.add(vendor)
            frozen_rules.add((vendor, rule.text))
        observations = sorted(observations)
        age = (today - date.fromisoformat(first)).days if first else 0
        row = row_of(key, before[key]["sources"])
        row.update(observation_days=observations, protected=False)
        if first:
            row["first_missing"] = first

        remaining = {k for k in available if k != key and k[0] == vendor and k[1] == tier
                     and k[2] not in quarantined_regexes}
        critical_hosts = contracts.get("vendors", {}).get(vendor, {}).get("must_match", [])
        # Quarantined patterns cannot establish either lost or replacement
        # coverage. Keep them without running their matcher.
        protected = rule in quarantined_regexes or not remaining or (tier == "core" and any(
            rule.matches(host) and not any(k[2].matches(host) for k in remaining)
            for host in critical_hosts
        ))
        if tier == "core" and not protected:
            for profile, spec in catalog.get("profiles", {}).items():
                members = set(spec["members"])
                if vendor not in members:
                    continue
                profile_hosts = contracts.get("profiles", {}).get(profile, {}).get("must_match", [])
                profile_remaining = {k for k in available if k != key and k[0] in members
                                     and k[1] == "core" and k[2] not in quarantined_regexes}
                if any(rule.matches(host) and not any(k[2].matches(host) for k in profile_remaining)
                       for host in profile_hosts):
                    protected = True
                    break
        row["protected"] = protected
        ready = (
            observation_healthy
            and first is not None
            and age >= policy["removal_grace_days"]
            and len(observations) >= policy["removal_min_observation_days"]
        )
        # Maintainer override skips the time buffer, never source-health or semantic protection.
        if observation_healthy and (ready or allow_removals) and not protected:
            available.discard(key)
            removed.append(dict(row_of(key, row["sources"]), reason="confirmed-upstream-removal"))
        else:
            keep = policy["removal_min_observation_days"]
            row["observation_days"] = (
                observations[:max(0, keep - 1)]
                + observations[max(max(0, keep - 1), len(observations) - 1):]
            )
            retained.append(row)

    state = {"schema": 1, "pending": pending, "retained": retained}
    report = {
        "schema": 2,
        "review_required": pending + [
            dict(row, reason="protected-upstream-removal")
            for row in retained if row["protected"]
        ],
        "quarantined_count": len(pending),
        "retained_count": len(retained),
        "automatically_removed": removed,
        "deletion_observation_frozen_vendors": sorted(frozen_vendors),
        "deletion_observation_frozen_rules": [
            {"vendor": vendor, "rule": rule}
            for vendor, rule in sorted(frozen_rules)
        ],
        "action": (
            "Declared direct vendor sources update automatically; mixed/select/patch boundaries remain explicit. "
            "Calendar grace and distinct healthy observations are both required; unhealthy runs cannot retire rules."
        ),
    }
    return state, report
