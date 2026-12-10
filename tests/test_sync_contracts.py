import copy
import http.client
import io
import ipaddress
import json
from pathlib import Path
import random
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import intake
import rules
import source_snapshot
import sync
import source_http
import verify_rules


class SyncContractTests(unittest.TestCase):
    def test_voice_intersection_agrees_with_individual_address_counts(self):
        rng = random.Random(86)
        for base in ("8.8.8.0", "2606:4700::"):
            first = ipaddress.ip_address(base)
            for _ in range(32):
                old, new = ({first + offset for offset in range(96) if rng.randrange(3)}
                            for _ in range(2))
                previous, current = (list(ipaddress.collapse_addresses(group)) for group in (old, new))
                self.assertEqual(sync.retained_addresses(previous, current), len(old & new))
                self.assertEqual(sync.retained_addresses(current, previous), len(old & new))

    def test_script_entry_uses_official_transport_with_diagnostics(self):
        cli = runpy.run_path(str(rules.ROOT / "scripts/sync.py"))
        url = "https://help.openai.com/en/articles/9247338"
        with patch.object(source_http.urllib.request, "build_opener") as factory, \
             patch.object(source_http.urllib.request, "urlopen", side_effect=AssertionError("unexpected generic opener")):
            response = factory.return_value.open.return_value.__enter__.return_value
            response.geturl.return_value = url
            response.status = 200
            response.headers = {}
            response.read1.side_effect = [b"official page", b""]
            diagnostics = []
            data, _ = intake.fetch_official({"url": url}, cli["fetch"], diagnostics=diagnostics)
        self.assertEqual(data, b"official page")
        self.assertEqual(diagnostics[-1]["final_url"], url)

    def test_removed_official_sources_leave_no_stale_observations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sources").mkdir()
            (root / "sources/official.json").write_text(json.dumps({"sources": []}))
            state = {"schema": 1, "documents": {}, "observations": {"removed": {"last_success_at": "old"}}}
            (root / "sources/official-state.json").write_text(json.dumps(state))
            updated, report = intake.refresh_official(root, lambda url: self.fail(url))
            self.assertEqual(updated, {"schema": 1, "documents": {}})
            self.assertEqual(report["sources"], {})

    def test_fixed_length_metadata_must_be_complete_even_when_prefix_is_valid(self):
        class Socket:
            def makefile(self, *args):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n{}")
        response = http.client.HTTPResponse(Socket())
        response.begin()
        response.url = "https://example.invalid/metadata"
        with patch.object(source_http.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(OSError, "[Ii]ncomplete"):
                sync.fetch(response.url, attempts=1)

    def test_independent_verifier_rejects_invalid_profile_composition(self):
        manifest = rules.read_json(rules.ROOT / "rules/manifest.json")
        bundles = {name: {t: verify_rules.parse_artifact((rules.ROOT / spec["path"]).read_bytes(), t)
                          for t, spec in formats.items()} for name, formats in manifest["bundles"].items()}
        for case in ("self-reference", "duplicate-member", "self-as-feature", "disabled-voice"):
            with self.subTest(case=case):
                bad = copy.deepcopy(manifest)
                if case == "self-reference":
                    bad["profiles"]["ai-daily"]["members"] = ["ai-daily"]
                elif case == "duplicate-member":
                    members = bad["profiles"]["ai-core"]["members"]
                    members.append(members[0])
                elif case == "self-as-feature":
                    bad["profile_features"]["ai-core"] = ["ai-core"]
                else:
                    bad["profile_features"] = {}
                with self.assertRaises(ValueError):
                    verify_rules.profile_equivalence(bad, bundles)

    def test_manifest_formats_cannot_alias_other_published_files(self):
        targets = rules.read_json(rules.ROOT / "rules/manifest.json")["bundles"]["openai"]
        for change in (lambda t: t.pop("mihomo"),
                       lambda t: t["surge"].update(path="rules/surge/claude.list"),
                       lambda t: t["mihomo"].update(path="rules/surge/openai.list")):
            bad = copy.deepcopy(targets)
            change(bad)
            with self.assertRaises(ValueError):
                list(verify_rules.artifact_specs("openai", bad))

    def test_catalog_rejects_colliding_vendor_names_and_invalid_groups(self):
        catalog = rules.read_json(rules.ROOT / "sources/catalog.json")
        for name, group in ((catalog["vendors"][0]["id"], "global"), ("ai-core", "global"),
                            ("openai-voice-ip", "global"), ("new-vendor", "other")):
            with self.subTest(name=name):
                bad = copy.deepcopy(catalog)
                bad["vendors"].append({"id": name, "group": group})
                with self.assertRaises(ValueError):
                    rules.validate_profiles(bad)

    def test_snapshot_reader_rejects_size_before_requesting_contents(self):
        oid = "a" * 40
        output = io.BytesIO(f"{oid} blob 5\n".encode())
        commands = io.BytesIO()
        with self.assertRaisesRegex(ValueError, "byte budget"):
            source_snapshot.GitBlobs(commands, output).read("HEAD:data/example", 4)
        self.assertEqual(commands.getvalue(), b"info HEAD:data/example\n")
        header = f"{oid} blob 5\n".encode()
        for body in (b"abc", b"abcde?", b"abcde"):
            with self.subTest(body=body), self.assertRaisesRegex(OSError, "Incomplete"):
                source_snapshot.GitBlobs(io.BytesIO(), io.BytesIO(header * 2 + body)).read(oid, 5)

    def test_snapshot_integrity_includes_nested_lock_files(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "snapshot"
            shutil.copytree(rules.ROOT / "sources/snapshot", snapshot)
            (snapshot / "v2fly/lock.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "Untracked"):
                rules.verify_snapshot(snapshot)

    def test_stale_file_refusal_preserves_old_subscriptions_and_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous = root / "sources/snapshot"
            previous.mkdir(parents=True)
            (previous / "old").write_bytes(b"old")
            staged = root / "stage"
            staged.mkdir()
            (staged / "new").write_bytes(b"new")
            artifact = root / "rules/surge/retired.list"
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b"keep")
            (root / "rules/unmanaged.txt").touch()
            with self.assertRaisesRegex(ValueError, "stale file"):
                sync.commit_stage(root, staged, {})
            self.assertEqual(artifact.read_bytes(), b"keep")
            self.assertEqual((previous / "old").read_bytes(), b"old")
            self.assertFalse((previous / "new").exists())
