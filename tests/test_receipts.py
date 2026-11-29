"""Tests for the Agent Receipt format, countersignatures, commit trailers, the pull-request check and the
team report. Signing tests make a throwaway SSH key; they never touch the person's own keys."""
import copy
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

from test_countersign import Base, cs, SCRIPT

import countersign_receipts as cr

KEYGEN = shutil.which("ssh-keygen")
GIT_ENV = dict(GIT_AUTHOR_NAME="Test Person", GIT_AUTHOR_EMAIL="test@example.com",
               GIT_COMMITTER_NAME="Test Person", GIT_COMMITTER_EMAIL="test@example.com")


class Receipts(Base):
    def record_session(self, session="s1"):
        """A realistic session made through the hooks: a request, a risky step a person approved, a check, a claim."""
        self.hook("prompt", {"session_id": session, "hook_event_name": "UserPromptSubmit", "prompt": "clean the build folder and check the site"})
        risky = dict(self.bash("rm -rf build", "Remove old build output", tool_use_id=f"{session}-a"), session_id=session)
        self.hook("pre-tool", risky)
        self.hook("post-tool", dict(risky, hook_event_name="PostToolUse", tool_response={"stdout": "", "stderr": "", "interrupted": False}))
        check = dict(self.bash("curl -s http://localhost:8000/health", "Check the site answers", tool_use_id=f"{session}-b"), session_id=session)
        self.hook("pre-tool", check)
        self.hook("post-tool", dict(check, hook_event_name="PostToolUse", tool_response={"stdout": "ok", "stderr": "", "interrupted": False}))
        self.hook("stop", {"session_id": session, "hook_event_name": "Stop", "last_assistant_message": "Done: the site works now.", "stop_hook_active": False})

    def make_key(self, name="key"):
        key = self.tmp / name
        subprocess.run([KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)], check=True, capture_output=True)
        return key

    def allowed(self, signer, key, name="allowed_signers"):
        path = self.tmp / name
        pub = " ".join(key.with_name(key.name + ".pub").read_text().split()[:2])
        path.write_text(f'{signer} namespaces="{cr.NAMESPACE}" {pub}\n', encoding="utf-8")
        return path

    # ── format ──
    def test_export_is_valid_and_verifies(self):
        self.record_session()
        bundle = cr.export_bundle(self.project)
        self.assertEqual(bundle["format"], "agent-receipt/0.1")
        self.assertEqual(bundle["range"]["anchor"], cs.GENESIS)
        result = cr.verify_bundle(bundle)
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["summary"]["actions"], 2)
        self.assertEqual(result["summary"]["approved_by_person"], 1)
        problems = cr.schema_problems(bundle)
        if problems is None:
            self.skipTest("jsonschema not installed")
        self.assertEqual(problems, [])

    def test_any_edit_to_a_bundle_shows(self):
        self.record_session()
        bundle = cr.export_bundle(self.project)
        for name, edit in [
            ("hide who approved", lambda b: next(r for r in b["receipts"] if r.get("approval"))["approval"].update(by="automatic")),
            ("remove a receipt", lambda b: b["receipts"].pop(2)),
            ("reorder", lambda b: b["receipts"].insert(1, b["receipts"].pop(3))),
            ("swap the head", lambda b: b["range"].update(head="f" * 64)),
            ("wrong format", lambda b: b.update(format="agent-receipt/9")),
        ]:
            with self.subTest(name):
                tampered = copy.deepcopy(bundle)
                edit(tampered)
                self.assertFalse(cr.verify_bundle(tampered)["ok"])

    def test_one_session_exports_on_its_own(self):
        self.record_session("first")
        self.record_session("second")
        bundle = cr.export_bundle(self.project, session="second")
        self.assertNotEqual(bundle["range"]["anchor"], cs.GENESIS)
        self.assertTrue(all(r.get("session") == "second" for r in bundle["receipts"]))
        self.assertTrue(cr.verify_bundle(bundle)["ok"])

    def test_cli_export_then_verify(self):
        self.record_session()
        out = self.tmp / "bundle.json"
        run = lambda *a: subprocess.run([sys.executable, str(SCRIPT), *a], cwd=str(self.project), env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(run("export", "--out", str(out)).returncode, 0)
        done = run("verify", str(out))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Bundle intact", done.stdout)

    # ── countersignatures ──
    @unittest.skipUnless(KEYGEN, "ssh-keygen not installed")
    def test_sign_and_verify(self):
        self.record_session()
        key = self.make_key()
        entry = cr.sign(self.project, key, signer="asha@example.com")
        self.assertEqual(entry["type"], "countersign")
        self.assertTrue(cs.verify_chain(cs.read_ledger(self.project))["ok"])
        bundle = cr.export_bundle(self.project)
        result = cr.verify_bundle(bundle, self.allowed("asha@example.com", key))
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(len(result["signatures"]), 1)
        sig = result["signatures"][0]
        self.assertTrue(sig["valid"] and sig["trusted"] and sig["covers"])
        stranger = self.make_key("stranger")
        self.assertFalse(cr.verify_bundle(bundle, self.allowed("asha@example.com", stranger, "other_signers"))["signatures"][0]["trusted"])
        if cr.schema_problems(bundle) is not None:
            self.assertEqual(cr.schema_problems(bundle), [])

    @unittest.skipUnless(KEYGEN, "ssh-keygen not installed")
    def test_a_signature_cannot_be_moved_to_another_statement(self):
        self.record_session()
        entry = cr.sign(self.project, self.make_key(), signer="asha@example.com")
        forged = copy.deepcopy(entry)
        forged["statement"]["entries"] = 999
        self.assertFalse(cr.check_signature(forged)["valid"])
        other = copy.deepcopy(entry)
        other["public_key"] = " ".join(self.make_key("other").with_name("other.pub").read_text().split()[:2])
        self.assertFalse(cr.check_signature(other)["valid"])

    @unittest.skipUnless(KEYGEN, "ssh-keygen not installed")
    def test_an_altered_record_is_never_signed(self):
        self.record_session()
        path = cs.ledger_file(self.project)
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[2] = lines[2].replace("rm -rf build", "rm -rf bilud")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(cr.ReceiptError):
            cr.sign(self.project, self.make_key(), signer="asha@example.com")

    # ── commits ──
    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.project), capture_output=True, text=True, env=dict(os.environ, **GIT_ENV), timeout=30)

    def test_trailers_cover_only_work_since_the_last_commit(self):
        self.git("init", "-q")
        (self.project / "a.txt").write_text("a", encoding="utf-8")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "first")
        self.assertEqual(cr.trailers(self.project), [])
        time.sleep(1.2)                                         # git times are whole seconds
        self.record_session()
        lines = cr.trailers(self.project)
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^Agent-Receipts: 2 actions, 1 paused \(1 approved by a person\); record [0-9a-f]{12}$")
        if KEYGEN:
            cr.sign(self.project, self.make_key(), signer="asha@example.com")
            self.assertTrue(cr.trailers(self.project)[-1].startswith("Countersigned-by: asha@example.com (SHA256:"))

    def test_git_hook_adds_trailers_and_never_overwrites(self):
        self.git("init", "-q")
        (self.project / "a.txt").write_text("a", encoding="utf-8")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "first")
        self.assertIn("Installed", cr.install_git_hook(self.project))
        self.assertIn("Already installed", cr.install_git_hook(self.project))
        time.sleep(1.2)
        self.record_session()
        (self.project / "b.txt").write_text("b", encoding="utf-8")
        self.git("add", "b.txt")
        done = self.git("commit", "-q", "-m", "Clean the build folder")
        self.assertEqual(done.returncode, 0, done.stderr)
        message = self.git("log", "-1", "--format=%B").stdout
        self.assertIn("Agent-Receipts: 2 actions", message)
        other = self.tmp / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(other), check=True)
        hook = other / ".git" / "hooks" / "prepare-commit-msg"
        hook.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        with self.assertRaises(cr.ReceiptError):
            cr.install_git_hook(other)
        self.assertEqual(hook.read_text(encoding="utf-8"), "#!/bin/sh\necho mine\n")

    # ── pull requests and teams ──
    def test_pull_request_check(self):
        self.record_session()
        folder = self.tmp / "pr"
        folder.mkdir()
        good = cr.export_bundle(self.project)
        (folder / "good.json").write_text(json.dumps(good), encoding="utf-8")
        ok, md = cr.check_bundles([folder])
        self.assertTrue(ok, md)
        self.assertIn("All agent receipts check out", md)
        self.assertIn("rm -rf build", md)                      # the risky step and who approved it
        ok, md = cr.check_bundles([folder], require_countersign=True)
        self.assertFalse(ok)
        self.assertIn("no valid countersignature", md)
        bad = copy.deepcopy(good)
        bad["receipts"][2]["command"] = "echo nothing to see"
        (folder / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
        ok, md = cr.check_bundles([folder])
        self.assertFalse(ok)
        self.assertIn("**altered**", md)
        self.assertEqual(cr.check_bundles([self.tmp / "empty-dir-that-does-not-exist"]), (True, "### Agent receipts\n\nNo agent receipts in this change.\n"))

    def test_team_report(self):
        self.record_session("asha-1")
        one = self.tmp / "asha.json"
        one.write_text(json.dumps(cr.export_bundle(self.project, session="asha-1")), encoding="utf-8")
        self.record_session("ravi-1")
        two = self.tmp / "ravi.json"
        two.write_text(json.dumps(cr.export_bundle(self.project, session="ravi-1")), encoding="utf-8")
        page = cr.team_report([one, two])
        self.assertIn("Team AI activity report", page)
        self.assertIn("asha.json", page)
        self.assertIn("ravi.json", page)
        self.assertIn("Record intact", page)


if __name__ == "__main__":
    unittest.main()
