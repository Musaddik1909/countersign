"""Tests for the browser extension (browser/): its key list stays the plugin's, its record is the plugin's format,
and its own unit tests pass. The browser itself is driven by browser/tests/e2e.cjs (run it with
COUNTERSIGN_E2E=1, or on its own with node); it needs Playwright and Edge or Chromium."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_countersign import cs

import countersign_receipts as cr

ROOT = Path(__file__).resolve().parents[1]
BROWSER = ROOT / "browser"
NODE = shutil.which("node")

# A record made by the extension's own code (src/record.js), the way its background page writes one
MAKE_BUNDLE = r"""
const R = require(process.argv[process.argv.length - 1]);
(async () => {
  const state = R.emptyState();
  const s = await R.append(state, { type: 'session', session: 'browser-1', source: 'countersign-browser', mode: null, browser: 'Microsoft Edge' });
  const g = await R.append(state, { type: 'gate', session: 'browser-1', tool: 'browser', decision: 'ask', risk: 'secrets',
    command: 'paste into chatgpt.com', what: 'an API key (sk-…), an Aadhaar number', undo: null, site: 'ChatGPT', host: 'chatgpt.com',
    reason_shown: 'Looks private: an API key (sk-…), an Aadhaar number' });
  await R.append(state, { type: 'action', session: 'browser-1', tool: 'browser', command: 'paste into chatgpt.com', risk: 'secrets',
    what: 'went ahead with them hidden', hidden: true, ok: true, site: 'ChatGPT', host: 'chatgpt.com',
    approval: { gate: g.hash, asked_at: g.ts, by: 'आशा (the person at the browser) "quoted" \\ \n\t\u0001 é 😀' } });
  const g2 = await R.append(state, { type: 'gate', session: 'browser-1', tool: 'browser', decision: 'ask', risk: 'publish',
    command: 'send a message on claude.ai', what: '6 email addresses', undo: null, site: 'Claude', host: 'claude.ai', reason_shown: 'x' });
  await R.append(state, { type: 'declined', session: 'browser-1', gate: g2.hash, risk: 'publish', command: 'send a message on claude.ai', by: 'the person at the browser', site: 'Claude', host: 'claude.ai' });
  await R.append(state, { type: 'turn', session: 'browser-1', site: 'Gemini', host: 'gemini.google.com' });
  process.stdout.write(JSON.stringify(await R.bundle(state, '0.7.0')));
})();
"""


def node(*args, **kw):
    return subprocess.run([NODE, *args], capture_output=True, text=True, encoding="utf-8", timeout=kw.pop("timeout", 300), **kw)


class BrowserExtension(unittest.TestCase):
    def test_key_list_is_made_from_the_knowledge_file(self):
        done = subprocess.run([sys.executable, str(BROWSER / "tools" / "build_keys.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_id_label_words_are_checked_before_they_reach_the_extension(self):
        spec = importlib.util.spec_from_file_location("build_keys", BROWSER / "tools" / "build_keys.py")
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        good = cs._KNOW["id_labels"]
        self.assertEqual(build.id_labels({"id_labels": good})["aadhaar"], good["aadhaar"])
        broken = [
            {},                                                  # no id_labels at all
            {"id_labels": {**good, "passport": []}},             # an empty list
            {"id_labels": {k: v for k, v in good.items() if k != "card"}},   # a list taken out
            {"id_labels": {**good, "aadhaar": ["aadh(aar"]}},    # a pattern that doesn't compile
            {"id_labels": {**good, "aadhaar": ["(?i)aadhaar"]}}, # an inline flag JavaScript can't read
            {"id_labels": {**good, "near": 0}},                  # a distance no label could meet
            {"id_labels": {**good, "near": "48"}},
            {"id_labels": {**good, "pan_card": ["pan"]}},        # a list the extension doesn't read
        ]
        for data in broken:
            with self.assertRaises(SystemExit, msg=json.dumps(data, ensure_ascii=False)[:120]):
                build.id_labels(data)

    def test_plugin_and_extension_share_the_key_list(self):
        formats = cs._KNOW["key_formats"]["formats"]
        plugin = [what for _, what in cs._KEY_FORMATS]
        self.assertEqual(plugin, [f["what"] for f in formats if not f.get("browser_only")])
        self.assertGreaterEqual(len(plugin), 15)
        for f in formats:
            self.assertNotIn("(?", f["pattern"].replace("(?:", "").replace("(?=", "").replace("(?!", "").replace("(?<", ""),
                             f"{f['what']}: inline flags don't work in JavaScript")

    def test_manifest_version_is_the_plugin_version(self):
        manifest = json.loads((BROWSER / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], cs.VERSION)
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(sorted(manifest["permissions"]), ["contextMenus", "storage"])

    @unittest.skipUnless(NODE, "node is not installed")
    def test_extension_unit_tests_pass(self):
        files = sorted(str(p) for p in (BROWSER / "tests").glob("*.test.js"))
        self.assertGreaterEqual(len(files), 3)
        done = node("--test", *files, cwd=str(BROWSER))
        self.assertEqual(done.returncode, 0, done.stdout[-4000:] + done.stderr[-2000:])

    @unittest.skipUnless(NODE, "node is not installed")
    def test_a_browser_record_verifies_like_a_plugin_record(self):
        done = node("-e", MAKE_BUNDLE, str(BROWSER / "src" / "record.js"))
        self.assertEqual(done.returncode, 0, done.stderr)
        bundle = json.loads(done.stdout)
        result = cr.verify_bundle(bundle)
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["count"], 6)
        self.assertEqual(result["summary"]["paused"], 2)
        self.assertEqual(result["summary"]["declined"], 1)
        self.assertEqual(result["summary"]["approved_by_person"], 1)
        # each receipt's fingerprint is the plugin's own
        prev = cs.GENESIS
        for r in bundle["receipts"]:
            self.assertEqual(r["hash"], cs._entry_hash(prev, r))
            prev = r["hash"]
        problems = cr.schema_problems(bundle)
        if problems is not None:
            self.assertEqual(problems, [])
        for i in range(len(bundle["receipts"])):
            edited = json.loads(json.dumps(bundle))
            edited["receipts"][i]["site"] = "somewhere else"
            self.assertFalse(cr.verify_bundle(edited)["ok"], f"an edit to receipt {i + 1} went unnoticed")

    @unittest.skipUnless(NODE, "node is not installed")
    def test_verify_command_reads_a_browser_bundle(self):
        done = node("-e", MAKE_BUNDLE, str(BROWSER / "src" / "record.js"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.json"
            path.write_text(done.stdout, encoding="utf-8")
            env = dict(os.environ, COUNTERSIGN_HOME=str(Path(tmp) / "home"), PYTHONIOENCODING="utf-8")
            out = subprocess.run([sys.executable, str(ROOT / "bin" / "countersign.py"), "verify", str(path)],
                                 capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("Bundle intact: 6 receipts", out.stdout)

    @unittest.skipUnless(NODE and os.environ.get("COUNTERSIGN_E2E"), "set COUNTERSIGN_E2E=1 to drive a real browser")
    def test_in_a_real_browser(self):
        done = node(str(BROWSER / "tests" / "e2e.cjs"), cwd=str(ROOT), timeout=600)
        self.assertEqual(done.returncode, 0, done.stdout[-6000:] + done.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
