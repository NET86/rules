"""Fail-closed review of V2Fly attributes across production and source radars."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit_sources
import automation
import intake
import notify_review
import release
import rules
import sync


class AttributePolicyTests(unittest.TestCase):
    @staticmethod
    def catalog(mode="sources"):
        row = {"id": "demo", "group": "global"}
        if mode == "sources":
            row["sources"] = ["dedicated"]
        else:
            row["select"] = {"dedicated": [
                "normal.example.com", "unknown.example.com",
                "mixed.example.com", "ads.example.com",
            ]}
        return {"vendors": [row], "profiles": {}}

    @staticmethod
    def patches():
        return {"add": [], "drop": {}, "surge_regex": {}}

    def test_known_nonproduction_neutral_and_unknown_metadata(self):
        self.assertEqual(rules.unreviewed_source_attributes({"@cn", "@!cn"}), [])
        self.assertFalse(rules.excluded_by_source_metadata({"@cn", "@!cn"}))
        for name in ("@ads", "@telemetry"):
            self.assertTrue(rules.excluded_by_source_metadata({name}))
        self.assertEqual(
            rules.unreviewed_source_attributes({"@cn", "@new-tag", "@!cn", "@future"}),
            ["@future", "@new-tag"],
        )
        self.assertTrue(rules.excluded_by_source_metadata({"@future"}))

    def test_dedicated_quarantines_and_reports_without_poisoning_good_rules(self):
        body = (
            "full:normal.example.com @cn\n"
            "full:unknown.example.com @preview\n"
            "full:mixed.example.com @telemetry @new-tag\n"
            "full:ads.example.com @ads\n"
            "full:neutral.example.com @!cn\n"
            "full:normal.example.com @preview\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "dedicated").write_text(body, encoding="utf-8")
            issues = []
            entries = rules.collect(self.catalog(), self.patches(), root,
                                    review_mode=True, attribute_issues=issues)
        self.assertEqual(
            {key[2].text for key in entries},
            {"DOMAIN,normal.example.com", "DOMAIN,neutral.example.com"},
        )
        self.assertEqual(
            {(i["rule"], tuple(i["attributes"])) for i in issues},
            {("DOMAIN,unknown.example.com", ("@preview",)),
             ("DOMAIN,normal.example.com", ("@preview",))},
        )
        self.assertTrue(all(i["vendor"] == "demo" and
                            i["source"] == "v2fly:data/dedicated" and
                            i["entrypoint"] == "dedicated" and
                            i["reason"] == "unreviewed-upstream-attribute"
                            for i in issues))

    def test_selected_domains_are_quarantined_and_unselected_remain_ignored(self):
        body = (
            "full:normal.example.com @!cn\n"
            "full:unknown.example.com @upcoming\n"
            "full:mixed.example.com @ads @preview\n"
            "full:ads.example.com @ads\n"
            "full:unselected.example.com @irrelevant\n"
        )
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            (data / "dedicated").write_text(body, encoding="utf-8")
            issues = []
            result = rules.collect(self.catalog("select"), self.patches(), data,
                                   review_mode=True, attribute_issues=issues)
        self.assertEqual({key[2].text for key in result}, {"DOMAIN,normal.example.com"})
        self.assertEqual(
            {row["rule"] for row in issues},
            {"DOMAIN,unknown.example.com"},
        )

    def test_transitive_origin_is_reported_without_inheriting_authority(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            (data / "dedicated").write_text("include:child\n", encoding="utf-8")
            (data / "child").write_text("full:child.example.com @drift\n", encoding="utf-8")
            issues = []
            result = rules.collect(self.catalog(), self.patches(), data,
                                   review_mode=True, attribute_issues=issues)
        self.assertFalse(result)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["source"], "v2fly:data/child")
        self.assertEqual(issues[0]["entrypoint"], "dedicated")

    def test_unreviewed_attributes_without_report_sink_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            (data / "dedicated").write_text("full:unknown.example.com @new-tag\n",
                                            encoding="utf-8")
            for kwargs in ({}, {"review_mode": True}):
                with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "review reporting"):
                    rules.collect(self.catalog(), self.patches(), data, **kwargs)

    def test_product_section_radar_ignores_nonproduction_and_unknown_rules(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "sources"
            source.mkdir()
            watch = {"vendor": "demo", "source": "dedicated", "sections": ["Product"]}
            (source / "patches.json").write_text(json.dumps(self.patches()), encoding="utf-8")
            (source / "catalog.json").write_text(json.dumps({
                "vendors": [{"id": "demo", "select": {
                    "dedicated": ["normal.example.com", "unknown.example.com"]
                }}]
            }), encoding="utf-8")
            data = root / "data"
            data.mkdir()
            (data / "dedicated").write_text(
                "# Product\nfull:normal.example.com @cn\n"
                "full:unknown.example.com @upcoming\n"
                "full:tracking.example.com @telemetry\n\nfull:unlabelled.example.com\n", encoding="utf-8")
            for boundary, expected in (({}, {"DOMAIN,normal.example.com", "DOMAIN,unlabelled.example.com"}),
                                       ({"stop_at_blank": True}, {"DOMAIN,normal.example.com"})):
                with self.subTest(boundary=boundary):
                    (source / "watch.json").write_text(json.dumps({"primary_sections": [watch | boundary]}),
                                                       encoding="utf-8")
                    pending = intake.analyze_selected_sources(root, data, {})
                    self.assertEqual({(p["rule"], p["reason"]) for p in pending},
                                     {(rule, "selected-product-uncovered-domain") for rule in expected})

    def test_secondary_radar_does_not_grant_unknown_tagged_authority(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            (data / "dedicated").write_text("full:unknown.example.com @unknown\n",
                                            encoding="utf-8")
            rows = audit_sources.enrich_pending(
                [{"vendor": "demo", "rule": "DOMAIN,unknown.example.com"}],
                {"vendors": [{"id": "demo", "sources": ["dedicated"]}], "profiles": {}},
                self.patches(), {"documents": {}}, data)
        self.assertEqual(rows[0]["block_reason"], "unreviewed-upstream-attribute")
        self.assertNotIn("等待规则同步", rows[0]["block_reason_label"])

    def test_issue_and_summary_show_the_tag_and_exact_origin(self):
        row = {"vendor": "demo", "rule": "DOMAIN,unknown.example.com",
               "source": "v2fly:data/child", "entrypoint": "dedicated",
               "attributes": ["@unknown"], "reason": "unreviewed-upstream-attribute"}
        issue = notify_review.issue_body("sync", {"review_required": [row]})
        self.assertIn('"attributes": [', issue)
        self.assertIn('"@unknown"', issue)
        self.assertIn('"entrypoint": "dedicated"', issue)
        self.assertIn('"source": "v2fly:data/child"', issue)
        self.assertIn("标签：@unknown", release.format_review_item(row))

    def test_unknown_tag_freezes_retirement_even_with_reviewed_removal_override(self):
        catalog = self.catalog()
        patches = self.patches()
        old = ("demo", "core", rules.Rule("DOMAIN", "old.example.com"))
        good = ("demo", "core", rules.Rule("DOMAIN", "normal.example.com"))
        origins = {"v2fly:data/dedicated"}
        previous = {"provenance": [automation.row_of(x, origins) for x in (old, good)]}
        candidates = {good: set(origins)}
        state, report = automation.reconcile(
            candidates, previous, catalog, patches,
            {"schema": 1, "pending": [], "retained": []},
            {"removal_grace_days": 0, "removal_min_observation_days": 1},
            allow_removals=True, unhealthy_vendors={"demo"}, contracts={"vendors": {}})
        self.assertEqual(report["deletion_observation_frozen_vendors"], ["demo"])
        self.assertEqual(report["automatically_removed"], [])
        self.assertEqual({automation.key_of(row) for row in state["retained"]}, {old})
        self.assertIn(old, automation.effective_entries(candidates, catalog, patches, state))
        self.assertNotIn(old, candidates)


class SyncIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "upstream"
        self.sources = self.root / "sources"
        self.sources.mkdir()
        self.enterContext(patch.dict(os.environ, GIT_CONFIG_COUNT="0", GIT_CONFIG_NOSYSTEM="1",
                                     GIT_CONFIG_GLOBAL=os.devnull))
        subprocess.run(["git", "init", "--template=", str(self.repo)], check=True, capture_output=True)
        (self.repo / "data").mkdir()
        shutil.copyfile(rules.ROOT / "sources/snapshot/V2FLY-LICENSE", self.repo / "LICENSE")
        self.voice = self.root / "voice.json"
        self.voice.write_text(json.dumps({"prefixes": [{"ipv4Prefix": "8.8.8.8/32"}]}), encoding="utf-8")

        profiles = {name: {"members": [vendor], "budget": 1} for name, vendor in
                    (("ai-daily", "openai"), ("ai-core", "openai"), ("ai-cn", "qwen"))}
        vendors = [{"id": "openai", "name": "OpenAI", "group": "global", "sources": ["dedicated"]},
                   {"id": "qwen", "name": "Qwen", "group": "cn",
                    "select": {"mixed-cn": ["qwen.example.net"], "mixed-other": ["other.example.net"]}}]
        self.write_input("catalog", {"vendors": vendors, "profiles": profiles})
        self.write_input("patches", {"add": [], "drop": {}, "surge_regex": {}})
        self.write_input("automation", {"removal_grace_days": 14, "removal_min_observation_days": 3})
        self.write_input("automation-state", {"schema": 1, "pending": [], "retained": []})
        self.write_input("official", {"sources": []})
        self.write_input("official-state", {"schema": 1, "documents": {}})
        self.write_input("intake-policy", {})
        self.write_input("watch", {"primary_sections": []})
        old = {"must_match": ["old.example.net"], "must_not_match": ["new.example.net"]}
        qwen = {"must_match": ["qwen.example.net"], "must_not_match": ["old.example.net"]}
        self.write_input("semantic-contracts", {"schema": 2, "vendors": {"openai": old, "qwen": qwen},
                                                "profiles": {"ai-core": old, "ai-daily": old, "ai-cn": qwen}})

    def write_input(self, name, data):
        (self.sources / f"{name}.json").write_text(rules.json_text(data), encoding="utf-8", newline="\n")

    def sync_revision(self, dedicated, mixed_cn, mixed_other):
        for name, text in (("dedicated", dedicated), ("mixed-cn", mixed_cn), ("mixed-other", mixed_other)):
            (self.repo / "data" / name).write_text(text, encoding="utf-8", newline="\n")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "fixture revision"], cwd=self.repo, check=True, capture_output=True)
        argv = ["sync.py", "--source-repo", str(self.repo), "--voice-file", str(self.voice)]
        with patch.object(sync, "ROOT", self.root), patch.object(sys, "argv", argv):
            self.assertEqual(sync.main(), 0)
        return rules.read_json(self.root / ".work/sync-report.json")

    def test_reviewed_group_migration_preserves_type_origin_and_product_scope(self):
        catalog = rules.read_json(self.sources / "catalog.json")
        catalog.update(schema=2, selection_source_groups={"paired": ["mixed-cn", "mixed-other"]})
        catalog["vendors"][1]["select"] = {"paired": ["DOMAIN-SUFFIX,qwen.example.net", "DOMAIN,other.example.net"]}
        self.write_input("catalog", catalog)
        self.write_input("watch", {"primary_sections": [{"vendor": "qwen", "source": "paired",
                         "sections": ["Old", "New"], "alternative_headings": True, "stop_at_blank": True}]})
        dedicated = "full:old.example.net\n"
        first = self.sync_revision(dedicated, "# Old\nqwen.example.net\n", "full:other.example.net\n")
        self.assertEqual(first["review_required"], [])
        self.assertEqual(first["selection_radar"], [])
        artifact = self.root / "rules/mihomo/qwen.yaml"
        original = artifact.read_bytes()
        moved = "# New\nqwen.example.net\n\nunrelated.example.net\n"
        second = self.sync_revision(dedicated, "# moved\n", "full:other.example.net\n" + moved)
        self.assertEqual(second["review_required"], [])
        self.assertEqual(second["selection_radar"], [])
        self.assertEqual(second["retained_count"], 0)
        self.assertEqual(original, artifact.read_bytes())
        provenance = rules.read_json(self.root / "rules/manifest.json")["provenance"]
        qwen = next(row for row in provenance if row["rule"] == "DOMAIN-SUFFIX,qwen.example.net")
        self.assertEqual(qwen["sources"], ["v2fly:data/mixed-other (selected explicit rule)"])
        third = self.sync_revision(dedicated, "# moved\n", "other.example.net\n" + moved)
        self.assertIn("selected-upstream-domain-disappeared-or-moved", {r["reason"] for r in third["review_required"]})
        self.assertEqual(third["retained_count"], 1)
        self.assertEqual(original, artifact.read_bytes())
        with self.assertRaisesRegex(ValueError, "typed rules"):
            rules.selection_files(dict(catalog, schema=1), "paired")

    def test_real_sync_replays_quarantine_alongside_an_independent_source_move(self):
        baseline = self.sync_revision("full:old.example.net\n", "qwen.example.net\n", "other.example.net\n")
        self.assertEqual(baseline["review_required"], [])
        report = self.sync_revision("full:old.example.net @newstatus\nfull:new.example.net @future\n",
                                    "# moved\n", "other.example.net\nqwen.example.net\n")
        old, new, moved = "DOMAIN,old.example.net", "DOMAIN,new.example.net", "DOMAIN-SUFFIX,qwen.example.net"
        frozen = {("openai", old), ("qwen", moved)}
        self.assertEqual({(r["vendor"], r["rule"]) for r in report["deletion_observation_frozen_rules"]}, frozen)
        self.assertEqual(report["deletion_observation_frozen_vendors"], [])
        self.assertEqual(report["quarantined_count"], 2)
        self.assertEqual(report["source_health"]["v2fly"], "reviewed-local-input")
        self.assertEqual([(r["vendor"], r["source"], r["value"]) for r in report["review_required"]
                          if r["reason"] == "selected-upstream-domain-disappeared-or-moved"],
                         [("qwen", "mixed-cn", "qwen.example.net")])
        tags = {(r["rule"], tuple(r["attributes"])) for r in report["review_required"]
                if r["reason"] == "unreviewed-upstream-attribute"}
        self.assertEqual(tags, {(old, ("@newstatus",)), (new, ("@future",))})
        state = rules.read_json(self.sources / "automation-state.json")
        self.assertEqual({(r["vendor"], r["rule"]) for r in state["retained"]}, frozen)
        manifest = rules.read_json(self.root / "rules/manifest.json")
        active = {(r["vendor"], r["rule"]) for r in manifest["provenance"]}
        self.assertTrue(frozen <= active)
        self.assertNotIn(("openai", new), active)
        for relative, body in rules.compile_outputs(self.root).items():
            self.assertEqual((self.root / relative).read_bytes(), body.encode(), relative)
        for target, ext in (("surge", "list"), ("mihomo", "yaml")):
            artifact = (self.root / f"rules/{target}/openai.{ext}").read_text(encoding="utf-8")
            self.assertIn(old, artifact)
            self.assertNotIn(new, artifact)
        self.write_input("automation-state", dict(state, attribute_quarantine=[]))
        with self.assertRaisesRegex(ValueError, "quarantine"):
            rules.compile_outputs(self.root)
