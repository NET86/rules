"""Regression guards for observed discovery, policy and publication blind spots."""
import copy
import json
import os
import subprocess
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import automation
import intake
import release
import rules
import sync
import source_snapshot
import verify_rules


class SemanticShapeTests(unittest.TestCase):
    def test_empty_missing_and_contradictory_contracts_are_rejected(self):
        baseline = rules.read_json(rules.ROOT / "sources/semantic-contracts.json")
        mutations = [
            lambda c: c.update(vendors={}),
            lambda c: c["vendors"].pop("openai"),
            lambda c: c["vendors"].pop("tencent-ai"),
            lambda c: c["profiles"].pop("ai-cn"),
            lambda c: c["profiles"]["ai-daily"].update(must_match=[]),
            lambda c: c["profiles"]["ai-core"].update(must_not_match=[]),
            lambda c: c["vendors"]["openai"].update(must_not_match=["api.openai.com"]),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sources").mkdir()
            for mutate in mutations:
                contract = copy.deepcopy(baseline)
                mutate(contract)
                data = rules.json_text(contract).encode()
                (root / "sources/semantic-contracts.json").write_bytes(data)
                manifest = rules.read_json(rules.ROOT / "rules/manifest.json")
                manifest["semantic_contract"]["sha256"] = rules.sha256(data)
                with self.assertRaises(ValueError):
                    verify_rules.load_contracts(root, manifest)

    def test_valid_gate_reports_real_independent_case_count(self):
        report = verify_rules.verify(rules.ROOT)
        contract = rules.read_json(rules.ROOT / "sources/semantic-contracts.json")
        expected = sum(len(c[field]) for group in ("vendors", "profiles")
                       for c in contract[group].values() for field in ("must_match", "must_not_match"))
        self.assertEqual(report["semantic_case_count"], expected)
        self.assertGreater(expected, 0)

    def test_vendor_swap_cannot_hide_inside_an_unchanged_aggregate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copytree(rules.ROOT / "sources", root / "sources")
            files = rules.compile_outputs(root)
            manifest_path = "rules/manifest.json"
            manifest = json.loads(files[manifest_path])
            baidu = manifest["bundles"]["baidu-wenxin"]
            tencent = manifest["bundles"]["tencent-ai"]

            # Swap the vendor artifacts while preserving the aggregate and
            # each artifact's integrity metadata.
            for target in ("surge", "mihomo"):
                left, right = baidu[target], tencent[target]
                left_path, right_path = left["path"], right["path"]
                files[left_path], files[right_path] = files[right_path], files[left_path]
                for field in ("sha256", "count"):
                    left[field], right[field] = right[field], left[field]
            files[manifest_path] = rules.json_text(manifest)
            rules.publish_files(root, files)
            with self.assertRaisesRegex(ValueError, "Semantic contract miss: vendor/(baidu-wenxin|tencent-ai)"):
                verify_rules.verify(root)

    def test_legacy_contracts_can_be_recovered_but_not_compile_new_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copytree(rules.ROOT / "sources", root / "sources")
            contracts = rules.read_json(root / "sources/semantic-contracts.json")
            contracts["schema"] = 1
            contracts["vendors"] = {name: contracts["vendors"][name] for name in
                                    ("openai", "claude", "grok", "perplexity", "google-ai", "cursor")}
            data = rules.json_text(contracts).encode()
            (root / "sources/semantic-contracts.json").write_bytes(data)
            manifest = rules.read_json(rules.ROOT / "rules/manifest.json")
            manifest["semantic_contract"]["sha256"] = rules.sha256(data)
            # A published schema 1 release retains its original daily profile,
            # independent of later catalog membership changes.
            manifest["profiles"]["ai-daily"] = {
                "budget": 5, "members": ["openai", "google-ai", "claude", "grok", "perplexity"]
            }
            self.assertEqual(verify_rules.load_contracts(root, manifest)["schema"], 1)
            with self.assertRaisesRegex(ValueError, "schema 2 contracts"):
                rules.compile_outputs(root)

    def test_vendor_and_profile_contracts_preserve_critical_coverage(self):
        manifest = rules.read_json(rules.ROOT / "rules/manifest.json")
        for vendor, host in (("tencent-ai", "yuanbao.tencent.com"), ("elevenlabs", "elevenlabs.com")):
            with self.subTest(vendor=vendor):
                entries = {automation.key_of(row): set(row["sources"]) for row in manifest["provenance"]}
                key = next(key for key in entries if key[0] == vendor and key[2].value == host)
                entries.pop(key)
                state, _ = automation.reconcile(entries, manifest,
                    rules.read_json(rules.ROOT / "sources/catalog.json"),
                    rules.read_json(rules.ROOT / "sources/patches.json"), {},
                    rules.read_json(rules.ROOT / "sources/automation.json"), allow_removals=True,
                    contracts=rules.read_json(rules.ROOT / "sources/semantic-contracts.json"))
                self.assertTrue(any(automation.key_of(row) == key and row["protected"] for row in state["retained"]))


class LocalInputHealthTests(unittest.TestCase):
    def test_parser_drift_retains_snapshot_without_blocking_fresh_voice(self):
        catalog = rules.read_json(rules.ROOT / "sources/catalog.json")
        cases = [(mode, text) for mode in ("sources", "select")
                 for text in (b"unknown:parser-drift.test", b"regexp:[")]
        first_source = next(iter(next(v["sources"] for v in catalog["vendors"] if v.get("sources"))))
        cases.append(("sources", f"include:{first_source}".encode()))
        for mode, bad_line in cases:
            name = next(iter(next(v[mode] for v in catalog["vendors"] if v.get(mode))))
            with self.subTest(mode=mode, bad_line=bad_line), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                for directory in ("sources", "rules"):
                    shutil.copytree(rules.ROOT / directory, root / directory)
                baseline = root / "sources/snapshot"
                old_voice = {"prefixes": [{"ipv4Prefix": "8.8.8.8/32"}]}
                (baseline / "openai-voice.json").write_text(rules.json_text(old_voice), encoding="utf-8")
                lock = rules.read_json(baseline / "lock.json")
                lock["sha256"]["openai-voice.json"] = rules.sha256((baseline / "openai-voice.json").read_bytes())
                (baseline / "lock.json").write_text(rules.json_text(lock), encoding="utf-8")
                rules.publish_files(root, rules.compile_outputs(root))
                fresh_voice = {"prefixes": old_voice["prefixes"] + [{"ipv4Prefix": "8.8.8.9/32"}]}
                official = (rules.read_json(root / "sources/official-state.json"), {"sources": {}, "review_required": []})

                def upstream_blob(ref, remaining):
                    relative = ref.split(":", 1)[1]
                    path = baseline / ("V2FLY-LICENSE" if relative == "LICENSE" else relative.replace("data/", "v2fly/", 1))
                    data = path.read_bytes()
                    if relative == f"data/{name}":
                        data = data + b"\n" + bad_line + b"\n"
                    return data

                with patch.object(sync, "ROOT", root), patch.object(sys, "argv", ["sync.py"]), \
                        patch.object(sync.subprocess, "run"), \
                        patch.object(sync.subprocess, "check_output", return_value="f" * 40), \
                        patch.object(source_snapshot, "open_git_blobs") as reader, \
                        patch.object(sync, "fetch", return_value=rules.json_text(fresh_voice).encode()), \
                        patch.object(sync, "refresh_official", return_value=official):
                    read = reader.return_value.__enter__.return_value.read
                    read.side_effect = upstream_blob
                    self.assertEqual(sync.main(), 0)
                    self.assertIn("f" * 40 + f":data/{name}", [call.args[0] for call in read.call_args_list])
                report = rules.read_json(root / ".work/sync-report.json")
                self.assertEqual(report["source_health"]["v2fly"], "retained-last-good")
                self.assertEqual(report["source_health"]["openai_voice"], "fresh")
                self.assertEqual(rules.read_json(baseline / "openai-voice.json"), fresh_voice)
                self.assertEqual(rules.verify_snapshot(baseline)["v2fly_revision"], lock["v2fly_revision"])
                self.assertEqual(verify_rules.verify(root)["result"], "PASS")

    def test_snapshot_export_enforces_include_resource_budgets(self):
        voice = (rules.ROOT / "sources/snapshot/openai-voice.json").read_bytes()
        catalog = {"vendors": [{"id": "demo", "sources": ["n0"], "select": {}}]}

        def run_case(files, constant, value, message):
            with tempfile.TemporaryDirectory() as td:
                snapshot = Path(td) / "snapshot"

                repo = Path(td) / "upstream"
                env = dict(os.environ, GIT_CONFIG_COUNT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
                subprocess.run(["git", "init", "--template=", str(repo)], env=env, check=True, capture_output=True)
                (repo / "data").mkdir()
                for name, data in files.items():
                    (repo / "data" / name).write_bytes(data)
                (repo / "LICENSE").write_bytes(b"fixture license")
                subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                "commit", "-qm", "fixture"], cwd=repo, env=env, check=True, capture_output=True)
                with patch.dict(os.environ, env), patch.object(source_snapshot, constant, value):
                    with self.assertRaisesRegex(ValueError, message):
                        sync.snapshot_from_repo(repo, snapshot, catalog, voice)

        run_case(
            {"n0": b"include:n1\n", "n1": b"include:n2\n", "n2": b"leaf.example.com\n"},
            "MAX_INCLUDE_DEPTH", 2, "Include depth",
        )
        run_case(
            {"n0": b"include:n1\n", "n1": b"leaf.example.com\n"},
            "MAX_SOURCE_FILES", 1, "Source file budget",
        )
        run_case(
            {"n0": b"leaf.example.com\n"},
            "MAX_SOURCE_BYTES", 4, "Source byte budget",
        )
        run_case(
            {"n0": b"one.example.com\ntwo.example.com\n"},
            "MAX_SOURCE_RULES", 1, "Source rule budget",
        )

    def test_explicit_local_inputs_are_not_reported_as_live_fetches_or_outages(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for directory in ("sources", "rules"):
                shutil.copytree(rules.ROOT / directory, root / directory)
            def export(repo, snapshot, catalog, voice):
                shutil.copytree(rules.ROOT / "sources/snapshot", snapshot)
            argv = ["sync.py", "--source-repo", str(root / "fixture-repo"),
                    "--voice-file", str(root / "sources/snapshot/openai-voice.json")]
            official = (rules.read_json(root / "sources/official-state.json"), {"sources": {}, "review_required": []})
            with patch.object(sync, "ROOT", root), patch.object(sys, "argv", argv), \
                    patch.object(sync, "snapshot_from_repo", side_effect=export), \
                    patch.object(sync, "refresh_official", return_value=official):
                self.assertEqual(sync.main(), 0)
            report = rules.read_json(root / ".work/sync-report.json")
            self.assertEqual(report["source_health"]["v2fly"], "reviewed-local-input")
            self.assertEqual(report["source_health"]["openai_voice"], "reviewed-local-input")
            self.assertFalse(any(row["reason"].startswith("official-voice") for row in report["review_required"]))
            summary = release.render_actions_summary({}, {}, report, {"result": "PASS"})
            self.assertIn("OpenAI 语音：采用维护者指定的本地输入", summary)
            self.assertNotIn("抓取成功", summary)


class ScopeBoundaryTests(unittest.TestCase):
    def test_shared_roots_are_quarantined_but_exact_tenant_rules_still_pass(self):
        catalog = {"vendors": [{"id": "demo", "sources": ["demo"]}]}
        patches = {"add": [], "drop": {}, "surge_regex": {}}
        origins = {"v2fly:data/demo"}
        boundaries = {"co.uk", "s3.eu-west-2.amazonaws.com", "s3-cn-north-1.amazonaws.com.cn",
                      "workers.dev", "github.io", "unpkg.com", "s3.us-east-1.amazonaws.com",
                      "cloudinary.com", "res.cloudinary.com", "api.cloudinary.com", "b-cdn.net",
                      "githubassets.com", "host.livekit.cloud", "turn.livekit.cloud",
                      "tencentcloudapi.com", "cloud.tencent.com", "xf-yun.com",
                      "aliyuncs.com", "baidubce.com", "volces.com"} | set(rules.read_json(
                          rules.ROOT / "sources/intake-policy.json")["official_shared_suffixes"])
        for value in sorted(boundaries):
            with self.subTest(boundary=value):
                for kind in ("DOMAIN", "DOMAIN-SUFFIX"):
                    key = ("demo", "core", rules.Rule(kind, value))
                    self.assertEqual(automation.scope_problem(key, origins, catalog, patches),
                                     "shared-platform-forbidden-in-core")
                tenant = ("demo", "core", rules.Rule("DOMAIN", "product." + value))
                self.assertIsNone(automation.scope_problem(tenant, origins, catalog, patches))

    def test_regional_s3_root_is_excluded_but_tenant_facts_require_review(self):
        policy = rules.read_json(rules.ROOT / "sources/intake-policy.json")
        root_domain = "s3.us-east-1.amazonaws.com"
        tenant = "unreviewed-tenant." + root_domain
        source = {"id": "fixture", "vendor": "cursor", "url": "https://official.example/network"}
        state = {"documents": {"fixture": dict(source, rules=[
            "DOMAIN-SUFFIX," + root_domain, "DOMAIN," + tenant])}}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sources").mkdir()
            for name, content in (("intake-policy.json", policy), ("official.json", {"sources": [source]}),
                                  ("patches.json", {"drop": {}})):
                (root / "sources" / name).write_text(rules.json_text(content), encoding="utf-8")
            entries = {}
            report = intake.analyze_official(root, state, entries)
        self.assertEqual([row["rule"] for row in report["review_required"]], ["DOMAIN," + tenant])
        self.assertEqual([row["rule"] for row in report["decisions"]], ["DOMAIN-SUFFIX," + root_domain])
        self.assertEqual(entries, {})
        key = ("cursor", "core", rules.Rule("DOMAIN", tenant))
        self.assertEqual(automation.scope_problem(key, {source["url"]},
            {"vendors": [{"id": "cursor", "sources": ["cursor"]}]},
            {"add": [], "drop": {}, "surge_regex": {}}), "source-not-authorized-by-catalog")


class VoiceChangeTests(unittest.TestCase):
    @staticmethod
    def payload(*values):
        return {"prefixes": [{"ipv4Prefix": value} for value in values]}

    def test_truncated_voice_response_retains_verified_previous_list(self):
        # A valid production baseline can contain just one range. The truncation
        # fixture must keep its own known size instead of constraining live data.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snapshot = root / "sources/snapshot"
            shutil.copytree(rules.ROOT / "sources/snapshot", snapshot)
            previous = rules.json_text(self.payload(*(f"8.8.8.{i}/32" for i in range(8, 16)))).encode()
            (snapshot / "openai-voice.json").write_bytes(previous)
            lock = rules.read_json(snapshot / "lock.json")
            lock["sha256"]["openai-voice.json"] = rules.sha256(previous)
            (snapshot / "lock.json").write_text(rules.json_text(lock), encoding="utf-8")
            candidate = self.payload("8.8.8.8/32")
            with patch.object(sync, "fetch", return_value=json.dumps(candidate).encode()):
                payload, status = sync.fetch_voice(root)
            self.assertEqual(payload, previous)
            self.assertEqual(status, "retained-suspicious-change")

    def test_small_changes_and_equivalent_consolidation_are_automatic(self):
        before = self.payload("8.8.8.8/32", "8.8.8.9/32", "8.8.8.10/32", "8.8.8.11/32")
        self.assertIsNone(sync.voice_change_problem(before, self.payload("8.8.8.8/30")))
        self.assertIsNone(sync.voice_change_problem(before, self.payload("8.8.8.8/32", "8.8.8.9/32", "8.8.4.4/32")))
        self.assertIsNone(sync.voice_change_problem(self.payload("8.8.8.0/24"),
                                                   self.payload("8.8.8.0/25", "8.8.8.128/25")))

    def test_address_space_expansion_and_new_family_require_review(self):
        before = self.payload("8.8.8.8/32")
        self.assertIn("expanded", sync.voice_change_problem(before, self.payload("8.8.0.0/16")))
        self.assertIn("shrank", sync.voice_change_problem(self.payload("8.8.8.0/24"), before))
        after = copy.deepcopy(before)
        after["prefixes"].append({"ipv6Prefix": "2606:4700::/48"})
        self.assertIn("IPv6", sync.voice_change_problem(before, after))


class SelectionRadarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Production sync runs these tests after refreshing upstreams. Use a
        # fixed fixture so legitimate pending candidates cannot fail the suite.
        self.data = self.root / "sources/snapshot/v2fly"
        self.data.mkdir(parents=True)
        self.source = self.data / "google-deepmind"
        self.source.write_text("# NotebookLM\nnotebook.google\n", encoding="utf-8")
        fixtures = {
            "catalog.json": {"vendors": [{"id": "google-ai", "select": {
                "google-deepmind": ["notebook.google"]}}]},
            "patches.json": {"drop": {}},
            "watch.json": {"primary_sections": [{"vendor": "google-ai",
                "source": "google-deepmind", "sections": ["NotebookLM"]}]},
        }
        for name, value in fixtures.items():
            (self.root / "sources" / name).write_text(rules.json_text(value), encoding="utf-8")
        self.entries = {("google-ai", "core", rules.Rule("DOMAIN-SUFFIX", "notebook.google")):
                        {"v2fly:data/google-deepmind (selected explicit rule)"}}

    def test_new_product_endpoint_stays_pending_without_becoming_production(self):
        self.assertFalse(intake.analyze_selected_sources(self.root, self.data, self.entries))
        self.source.write_text(self.source.read_text().replace("# NotebookLM", "# NotebookLM\nnew-notebook.google"))
        before = copy.deepcopy(self.entries)
        first = intake.analyze_selected_sources(self.root, self.data, self.entries)
        second = intake.analyze_selected_sources(self.root, self.data, self.entries)
        self.assertEqual(first, second)
        self.assertEqual(first[0]["rule"], "DOMAIN-SUFFIX,new-notebook.google")
        self.assertEqual(self.entries, before)
        key = ("google-ai", "core", rules.Rule("DOMAIN-SUFFIX", "new-notebook.google"))
        self.entries[key] = {"reviewed"}
        self.assertFalse(intake.analyze_selected_sources(self.root, self.data, self.entries))

    def test_reviewed_exclusion_and_out_of_scope_sections_are_quiet(self):
        self.source.write_text(self.source.read_text().replace("# NotebookLM", "# NotebookLM\nexcluded.google")
                               + "\n# Unmaintained product\nunrelated.google\n")
        path = self.root / "sources/patches.json"
        patches = rules.read_json(path)
        patches["drop"]["google-ai"] = {"DOMAIN-SUFFIX,excluded.google": "Explicit scope decision"}
        path.write_text(rules.json_text(patches), encoding="utf-8")
        self.assertFalse(intake.analyze_selected_sources(self.root, self.data, self.entries))

    def test_changed_section_name_is_visible(self):
        self.source.write_text(self.source.read_text().replace("# NotebookLM", "# Renamed product"))
        report = intake.analyze_selected_sources(self.root, self.data, self.entries)
        self.assertEqual(report[0]["reason"], "selected-product-section-drift")
        self.assertEqual(report[0]["section"], "NotebookLM")


class ReleaseSurfaceTests(unittest.TestCase):
    def test_product_and_contract_changes_cannot_be_skipped(self):
        baseline = rules.read_json(rules.ROOT / "rules/manifest.json")
        publisher = release.Publisher(rules.ROOT)
        for field in ("bundles", "profiles", "profile_features", "semantic_contract", "conversion_warnings", "license", "formats"):
            changed = copy.deepcopy(baseline)
            changed[field] = "changed fixture"
            with patch.object(publisher, "git", side_effect=[json.dumps(baseline), json.dumps(changed)]):
                self.assertFalse(publisher.same_release("candidate", "stable"), field)
