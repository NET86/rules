"""Exercise the boundaries between automatic recovery and a change of authority."""
import http.client
import json
import ssl
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import intake
import rules
import source_health
import sync


class SourceHealthTests(unittest.TestCase):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def test_official_outage_recovers_without_extending_the_last_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sources = root / "sources"
            sources.mkdir()
            source = {"id": "fixture", "url": "https://example.org/doc", "vendor": "fixture",
                      "format": "html", "sections": ["Hosts"], "min_hosts": 1,
                      "required_hosts": ["api.example.org"]}
            config = sources / "official.json"
            config.write_text(json.dumps({"sources": [source]}))
            cache = sources / "official-state.json"
            cache.write_text(json.dumps({"schema": 1, "documents": {}, "observations": None}))
            def online(url):
                return b"<h2>Hosts</h2>api.example.org"
            def offline(url):
                raise urllib.error.HTTPError(url, 503, "unavailable", {}, None)
            good, _ = intake.refresh_official(root, online, now=self.now)
            cache.write_text(json.dumps(good))
            for hours, review in ((6, False), (12, True), (24, True)):
                with self.subTest(hours=hours):
                    kept, report = intake.refresh_official(root, offline, now=self.now + timedelta(hours=hours))
                    self.assertEqual(kept, good)
                    self.assertEqual(bool(report["review_required"]), review)
                    self.assertEqual(report["sources"]["fixture"].get("action"), None if review else "retry-next-sync")
            for fetch in (lambda url: b"<h2>Renamed</h2>api.example.org",
                          lambda url: b"<h2>Hosts</h2>unrelated.example.org"):
                _, report = intake.refresh_official(root, fetch, now=self.now)
                self.assertTrue(report["review_required"])
            recovered, report = intake.refresh_official(root, online, now=self.now + timedelta(hours=18))
            self.assertEqual(report["review_required"], [])
            self.assertNotEqual(good["observations"], recovered["observations"])
            altered = json.loads(json.dumps(good))
            altered["documents"]["fixture"]["rules"].append("DOMAIN,extra.example.org")
            cache.write_text(json.dumps(altered))
            stale, report = intake.refresh_official(root, offline, now=self.now)
            self.assertNotIn("observations", stale)
            self.assertTrue(report["review_required"])
            cache.write_text(json.dumps(good))
            for key, change in (("sections", ["Renamed"]), ("required_hosts", ["new.example.org"]),
                                ("redirect_hosts", ["docs.example.org"]), ("min_hosts", 2)):
                config.write_text(json.dumps({"sources": [dict(source, **{key: change})]}))
                with self.subTest(key=key):
                    stale, report = intake.refresh_official(root, offline, now=self.now)
                    self.assertFalse(stale["documents"])
                    self.assertNotIn("observations", stale)
                    self.assertEqual(report["sources"]["fixture"]["status"], "unavailable-no-baseline")
                    self.assertTrue(report["review_required"])

    def test_core_success_clocks_are_bound_to_the_verified_input(self):
        ids = {"openai_voice": "a" * 64, "v2fly": "b" * 64}
        def record(old_state, status, hours, failures, current=ids):
            state, report = {}, {"source_health": dict.fromkeys(current, status), "review_required": []}
            sync.record_source_health(state, report, old_state, current, failures, self.now + timedelta(hours=hours))
            return state, report
        good, _ = record({"source_observations": []}, "fresh", 0, {})
        failure = {k: (True, {"source_id": k, "reason": "offline"}) for k in ids}
        for hours, review in ((-1, True), (6, False), (12, True)):
            with self.subTest(hours=hours):
                kept, report = record(good, "retained-last-good", hours, failure)
                self.assertEqual(kept, good)
                self.assertEqual(len(report["review_required"]), 2 if review else 0)
                self.assertEqual(len(report.get("retry_next_sync", [])), 0 if review else 2)
        kept, _ = record(good, "reviewed-local-input", 1, {})
        self.assertEqual(kept, good)
        changed = dict(ids, openai_voice="c" * 64)
        kept, report = record(good, "retained-last-good", 1, failure, changed)
        self.assertNotIn("openai_voice", kept["source_observations"])
        self.assertEqual([r["source_id"] for r in report["review_required"]], ["openai_voice"])
        _, report = record(good, "retained-last-good", 1, {"v2fly": (False, {"reason": "license changed"})})
        self.assertEqual(report["review_required"], [{"reason": "license changed"}])

    def test_transport_classification_preserves_authority_errors(self):
        self.assertTrue(source_health.transient_fetch_error(http.client.IncompleteRead(b"short")))
        for code, retry in ((429, True), (503, True), (403, False), (404, False)):
            self.assertEqual(source_health.transient_fetch_error(urllib.error.HTTPError("url", code, "", {}, None)), retry)
        self.assertFalse(source_health.transient_fetch_error(urllib.error.URLError(ssl.SSLCertVerificationError())))
        self.assertFalse(source_health.recent_success("invalid", self.now))

    def test_larger_voice_feeds_still_require_coverage_and_bounded_input(self):
        rows = [{"ipv4Prefix": f"8.8.{n // 128}.{(n % 128) * 2}/32"} for n in range(1200)]
        baseline = {"prefixes": rows[:870]}
        self.assertIsNone(sync.voice_change_problem(baseline, {"prefixes": rows}))
        self.assertIn("expanded", sync.voice_change_problem(baseline, {"prefixes": rows + [{"ipv4Prefix": "9.9.0.0/16"}]}))
        self.assertIn("retained", sync.voice_change_problem(baseline, {"prefixes": rows[500:]}))
        with self.assertRaises(ValueError):
            rules.voice_rules({"prefixes": [rows[0]] * (2 * rules.MAX_VOICE_PREFIXES + 1)})
