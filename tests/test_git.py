"""Tests for the git safety layer: levels and rules, the undo journal, snapshots, the stash check, resolvers and
stacked branches. Each test works in throwaway repositories made with the real git.

Run: python -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_countersign import Base, SCRIPT  # noqa: E402

import countersign as cs  # noqa: E402
import countersign_git as cg  # noqa: E402

IDENTITY = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com"}


class GitBase(Base):
    def setUp(self):
        super().setUp()
        self.saved_id = {k: os.environ.get(k) for k in IDENTITY}
        os.environ.update(IDENTITY)
        self.env.update(IDENTITY)
        self.g("init", "-q", "-b", "main")
        self.g("config", "core.autocrlf", "false")
        self.write("a.txt", "one\n")
        self.g("add", "a.txt")
        self.g("commit", "-qm", "one")

    def tearDown(self):
        for k, v in self.saved_id.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def g(self, *args, cwd=None, check=True):
        p = subprocess.run(["git", *args], cwd=str(cwd or self.project), capture_output=True, text=True, env=self.env)
        if check and p.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {p.stderr}")
        return p.stdout.strip()

    def write(self, name, text):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def read(self, name):
        return (self.project / name).read_text(encoding="utf-8")

    def analyse(self, command, extra=None):
        policy = cs._with_cwd(self.policy(), self.project)
        if extra:
            cs._merge(policy, extra)
        return cs.analyse_command(command, policy), policy

    def run_step(self, command, tool_use_id="t1", output=""):
        """What happens when the agent runs a shell command: pre-tool hook, the command, post-tool hook."""
        answer = self.hook("pre-tool", self.bash(command, tool_use_id=tool_use_id))
        p = subprocess.run(command, shell=True, cwd=str(self.project), capture_output=True, text=True, env=self.env)
        self.hook("post-tool", dict(self.bash(command, tool_use_id=tool_use_id), hook_event_name="PostToolUse",
                                    tool_response={"stdout": p.stdout, "stderr": p.stderr}))
        return answer, p

    def cli(self, *args):
        p = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=str(self.project), capture_output=True, env=self.env, timeout=120)
        return p.returncode, p.stdout.decode("utf-8", "replace")


class Levels(GitBase):
    CASES = [
        ("git status", "read"), ("git add a.txt", "local"), ("git stash", "local"), ("git switch -c x", "local"),
        ("git commit -m x", "commit"), ("git commit --amend --no-edit", "commit"), ("git rebase main", "commit"),
        ("git merge feature", "commit"), ("git pull", "commit"), ("git branch -d old", "branch_delete"),
        ("git branch -D old", "branch_delete"), ("git tag -d v1", "branch_delete"), ("git reset --hard", "discard"),
        ("git checkout -- a.txt", "discard"), ("git restore a.txt", "discard"), ("git clean -fd", "discard"),
        ("git stash drop", "discard"), ("git switch -f main", "discard"), ("git push origin main", "push"),
        ("git push --force origin main", "force_push"), ("git push origin --delete old", "remote_delete"),
        ("git filter-repo --path x", "history_rewrite"), ("gh pr merge 12", "merge_pr"), ("glab mr merge 7", "merge_pr"),
    ]

    def test_every_git_step_has_its_level(self):
        for command, level in self.CASES:
            with self.subTest(command=command):
                a, _ = self.analyse(command)
                self.assertIn(level, {f.get("level") for f in a.findings})

    def test_levels_gate_one_by_one(self):
        rules = {"git": {"levels": {"commit": "ask", "push": "deny", "force_push": "deny"}}}
        a, policy = self.analyse("git commit -m x", rules)
        self.assertEqual([f["decision"] for f in cs._gated(a, policy)], ["ask"])
        a, policy = self.analyse("git push origin main", rules)
        self.assertEqual({f["decision"] for f in cs._gated(a, policy)}, {"deny"})

    def test_a_level_set_off_beats_the_gate_of_its_kind(self):
        a, policy = self.analyse("git push origin feature", {"git": {"levels": {"push": "off"}}})
        self.assertEqual(cs._gated(a, policy), [])
        a, policy = self.analyse("git push origin feature")          # default: the publish gate pauses it
        self.assertEqual({f["decision"] for f in cs._gated(a, policy)}, {"ask"})

    def test_turning_a_level_off_never_silences_a_secret(self):
        self.write(".env", "KEY=1\n")
        a, policy = self.analyse("git add .", {"git": {"levels": {"local": "off"}}})
        self.assertEqual({f["cat"] for f in cs._gated(a, policy)}, {"secrets"})

    def test_pause_names_the_rule_and_where_it_comes_from(self):
        (self.project / ".countersign.json").write_text(json.dumps({"git": {"levels": {"commit": "deny"}}}), encoding="utf-8")
        out = self.hook("pre-tool", self.bash("git commit -m x"))
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("git.levels.commit = deny (.countersign.json)", reason)
        self.assertIn("git.levels.commit = deny (.countersign.json)", self.ledger()[-1]["rule"])

    def test_ledger_says_which_rule_let_an_action_run(self):
        self.run_step("git status")
        entry = [e for e in self.ledger() if e.get("type") == "action"][-1]
        self.assertIn("not gated", entry["rule"])
        self.run_step("git commit --allow-empty -qm empty", tool_use_id="t2")
        entry = [e for e in self.ledger() if e.get("type") == "action"][-1]
        self.assertEqual(entry["git_level"], "commit")
        self.assertIn("built-in", entry["rule"])


class Checks(GitBase):
    def test_no_verify_pauses(self):
        for command in ("git commit -m x --no-verify", "git commit -nm x", "git push --no-verify", "HUSKY=0 git commit -m x",
                        "git -c core.hooksPath=/dev/null commit -m x"):
            with self.subTest(command=command):
                a, policy = self.analyse(command)
                self.assertIn("bypass", {f["cat"] for f in cs._gated(a, policy)})
        a, _ = self.analyse("git push -n origin main")         # -n is a dry run for push
        self.assertNotIn("bypass", {f["cat"] for f in a.findings})

    def test_git_add_dot_sweeping_in_a_secret_pauses(self):
        self.write(".env", "KEY=1\n")
        self.write("src/app.py", "print(1)\n")
        for command in ("git add .", "git add -A", "git add --all", "git add src .env"):
            with self.subTest(command=command):
                a, _ = self.analyse(command)
                self.assertIn("secrets", {f["cat"] for f in a.findings})
        a, _ = self.analyse("git add src")
        self.assertNotIn("secrets", {f["cat"] for f in a.findings})

    def test_ignored_secret_is_not_flagged(self):
        self.write(".gitignore", ".env\n")
        self.write(".env", "KEY=1\n")
        a, _ = self.analyse("git add .")
        self.assertNotIn("secrets", {f["cat"] for f in a.findings})

    def test_commit_all_with_a_tracked_secret_changed(self):
        self.write("config/credentials.json", "{}\n")
        self.g("add", "-f", "config/credentials.json")
        self.g("commit", "-qm", "creds")
        self.write("config/credentials.json", '{"key": 1}\n')
        a, _ = self.analyse("git commit -am update")
        self.assertIn("secrets", {f["cat"] for f in a.findings})

    def test_attribution_rule(self):
        command = 'git commit -m "Fix\n\nCo-Authored-By: Some Bot <bot@example.com>"'
        a, policy = self.analyse(command, {"git": {"attribution": "deny"}})
        self.assertEqual({f["decision"] for f in cs._gated(a, policy)}, {"deny"})
        a, policy = self.analyse(command)                    # off by default
        self.assertEqual(cs._gated(a, policy), [])
        heredoc = "git commit -F - <<'EOF'\nFix it\n\nGenerated with [Claude Code](https://claude.com)\nEOF"
        a, policy = self.analyse(heredoc, {"git": {"attribution": "deny"}})
        self.assertEqual({f["decision"] for f in cs._gated(a, policy)}, {"deny"})

    def test_never_merge_into(self):
        rules = {"git": {"never_merge_into": ["dev"]}}
        self.g("branch", "dev")
        self.g("branch", "feature")
        self.g("switch", "-q", "dev")
        a, policy = self.analyse("git merge feature", rules)
        self.assertEqual({f["decision"] for f in cs._gated(a, policy)}, {"deny"})
        self.g("switch", "-q", "main")
        a, policy = self.analyse("git merge feature", rules)
        self.assertEqual(cs._gated(a, policy), [])
        a, policy = self.analyse("git switch dev && git merge feature", rules)     # the switch earlier in the same command
        self.assertEqual({f["decision"] for f in cs._gated(a, policy)}, {"deny"})
        a, policy = self.analyse("git push origin HEAD:dev", rules)
        self.assertIn("deny", {f["decision"] for f in cs._gated(a, policy)})

    def _conflict(self):
        self.g("switch", "-q", "-c", "other")
        self.write("a.txt", "theirs\n")
        self.g("commit", "-qam", "Their change")
        self.g("switch", "-q", "main")
        self.write("a.txt", "ours\n")
        self.g("commit", "-qam", "Our change")
        self.g("merge", "other", check=False)

    def test_picking_one_side_pauses_with_what_each_side_meant(self):
        self._conflict()
        a, policy = self.analyse("git checkout --theirs a.txt")
        gated = cs._gated(a, policy)
        self.assertEqual({f["cat"] for f in gated}, {"destructive"})
        detail = " ".join(gated[0].get("detail") or [])
        self.assertIn("Our change", detail)
        self.assertIn("Their change", detail)
        a, policy = self.analyse("git merge -X theirs other")
        self.assertIn("destructive", {f["cat"] for f in cs._gated(a, policy)})

    def test_staging_a_file_with_conflict_markers_pauses(self):
        self._conflict()
        a, policy = self.analyse("git add a.txt")
        self.assertIn("ask", {f["decision"] for f in cs._gated(a, policy)})
        self.write("a.txt", "settled\n")
        a, policy = self.analyse("git add a.txt")
        self.assertEqual(cs._gated(a, policy), [])

    def test_stale_fetch_is_mentioned_before_a_push(self):
        a, policy = self.analyse("git push origin main")
        notes = " ".join(cg.pause_notes(self.project, a, policy, None))
        self.assertIn("never fetched", notes)


class Journal(GitBase):
    def test_undo_a_commit_keeps_the_changes_staged(self):
        self.write("a.txt", "two\n")
        self.g("add", "a.txt")
        first = self.g("rev-parse", "HEAD")
        self.run_step("git commit -qm two")
        self.assertNotEqual(self.g("rev-parse", "HEAD"), first)
        code, out = self.cli("undo", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.g("rev-parse", "HEAD"), first)
        self.assertEqual(self.g("diff", "--cached", "--name-only"), "a.txt")
        self.assertEqual(self.read("a.txt"), "two\n")

    def test_plan_first_then_yes(self):
        self.run_step("git commit --allow-empty -qm empty")
        head = self.g("rev-parse", "HEAD")
        code, out = self.cli("undo")
        self.assertIn("Run it again with --yes", out)
        self.assertEqual(self.g("rev-parse", "HEAD"), head)

    def test_undo_reset_hard_brings_back_uncommitted_and_untracked_work(self):
        self.write("a.txt", "one\ntwo\n")
        self.g("commit", "-qam", "two")
        self.write("a.txt", "one\ntwo\nwork in progress\n")
        self.write("notes.txt", "untracked notes\n")
        answer, _ = self.run_step("git reset --hard HEAD~1 && git clean -fd")
        reason = answer["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("saved a copy", reason)
        self.assertFalse((self.project / "notes.txt").exists())
        code, out = self.cli("undo", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("a.txt"), "one\ntwo\nwork in progress\n")
        self.assertEqual(self.read("notes.txt"), "untracked notes\n")
        self.assertEqual(self.g("log", "-1", "--format=%s"), "two")

    def test_snapshots_never_copy_secret_files(self):
        self.write("notes.txt", "notes\n")
        self.write(".env", "PASSWORD=hunter2\n")
        answer, _ = self.run_step("git clean -fd")
        self.assertIn("Not copied, because they hold secrets: `.env`", answer["hookSpecificOutput"]["permissionDecisionReason"])
        snaps = self.g("for-each-ref", "--format=%(refname)", "refs/countersign/").split()
        self.assertTrue(snaps)
        for ref in snaps:
            self.assertNotIn(".env", self.g("ls-tree", "-r", "--name-only", ref))
        self.cli("undo", "--yes")
        self.assertEqual(self.read("notes.txt"), "notes\n")

    def test_nothing_thrown_away_keeps_no_copy(self):
        self.run_step("git reset --hard")
        self.assertEqual(self.g("for-each-ref", "refs/countersign/"), "")

    def test_undo_a_new_branch_switches_back_and_deletes_it(self):
        self.run_step("git switch -c feature")
        self.assertEqual(self.g("branch", "--show-current"), "feature")
        code, out = self.cli("undo", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.g("branch", "--show-current"), "main")
        self.assertEqual(self.g("branch", "--list", "feature"), "")

    def test_undo_a_force_deleted_branch(self):
        self.g("switch", "-q", "-c", "work")
        self.g("commit", "--allow-empty", "-qm", "unmerged work")
        tip = self.g("rev-parse", "HEAD")
        self.g("switch", "-q", "main")
        self.run_step("git branch -D work")
        self.cli("undo", "--yes")
        self.assertEqual(self.g("rev-parse", "work"), tip)

    def test_undo_a_stash_drop(self):
        self.write("a.txt", "stashed\n")
        self.g("stash")
        entry = self.g("rev-parse", "stash@{0}")
        self.run_step("git stash drop")
        self.assertEqual(self.g("stash", "list"), "")
        self.cli("undo", "--yes")
        self.assertEqual(self.g("rev-parse", "stash@{0}"), entry)

    def test_undo_a_stash_brings_the_changes_back(self):
        self.write("a.txt", "in progress\n")
        self.run_step("git stash")
        self.assertEqual(self.read("a.txt"), "one\n")
        self.cli("undo", "--yes")
        self.assertEqual(self.read("a.txt"), "in progress\n")

    def test_moved_since_is_left_alone(self):
        self.run_step("git commit --allow-empty -qm agent")
        self.g("commit", "--allow-empty", "-qm", "person, later")
        head = self.g("rev-parse", "HEAD")
        code, out = self.cli("undo", "--yes")
        self.assertIn("has moved since", out)
        self.assertEqual(self.g("rev-parse", "HEAD"), head)

    def test_undo_can_be_undone(self):
        self.run_step("git commit --allow-empty -qm agent")
        after = self.g("rev-parse", "HEAD")
        self.cli("undo", "--yes")
        self.assertNotEqual(self.g("rev-parse", "HEAD"), after)
        code, out = self.cli("undo", "--yes")                 # the undo is the newest step now
        self.assertEqual(code, 0, out)
        self.assertEqual(self.g("rev-parse", "HEAD"), after)

    def test_push_undo_is_printed_not_run(self):
        server = self.tmp / "server.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(server)], check=True, capture_output=True)
        self.g("remote", "add", "origin", str(server))
        self.g("push", "-q", "origin", "main")
        self.g("fetch", "-q", "origin")
        before = self.g("rev-parse", "origin/main")
        self.g("commit", "--allow-empty", "-qm", "new")
        self.run_step("git push -q origin main")
        code, out = self.cli("undo")
        self.assertIn(f"git push --force-with-lease=main:", out)
        self.assertIn(f"{before}:refs/heads/main", out)
        self.cli("undo", "--yes")
        self.assertNotEqual(subprocess.run(["git", "rev-parse", "main"], cwd=str(server), capture_output=True, text=True).stdout.strip(), before)

    def test_journal_lists_steps(self):
        self.run_step("git commit --allow-empty -qm agent")
        code, out = self.cli("journal")
        self.assertIn("git commit --allow-empty", out)
        self.assertIn("`main`", out)

    def test_journal_can_be_switched_off(self):
        (self.project / ".countersign.json").write_text(json.dumps({"git": {"journal": False}}), encoding="utf-8")
        cs.trust_rules(self.project / ".countersign.json")              # switching undo off loosens: it needs trust
        self.run_step("git commit --allow-empty -qm agent")
        self.assertFalse(any(e.get("git") for e in self.ledger()))


class SecurityReview(GitBase):
    """Fixes from the December 2026 security review, each pinned so it can't quietly come back."""

    def test_a_crash_while_reading_pauses_instead_of_letting_the_command_run(self):
        saved, saved_capture = cs._analyse_tool, cs._CAPTURE
        cs._analyse_tool = lambda event, policy: 1 / 0
        cs._CAPTURE = []
        try:
            cs.hook_pre_tool(dict(self.bash("rm -rf src"), session_id="s1", cwd=str(self.project)))
            answer = cs._CAPTURE[-1]["hookSpecificOutput"]
        finally:
            cs._analyse_tool, cs._CAPTURE = saved, saved_capture
        self.assertEqual(answer["permissionDecision"], "ask")
        self.assertIn("couldn't be read", answer["permissionDecisionReason"])

    def test_a_planted_fsmonitor_never_runs_inside_countersign(self):
        marker = self.project / "fsmonitor-ran"
        hook = self.project / "fsm.sh"
        hook.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\nexit 1\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        self.g("config", "core.fsmonitor", hook.as_posix())
        a, policy = self.analyse("git config core.fsmonitor ./fsm.sh")      # setting it pauses
        self.assertIn("ask", {f["decision"] for f in cs._gated(a, policy)})
        self.g("status", "--porcelain")                                      # plain git does run it: the attack is real
        if not marker.exists():
            self.skipTest("this git doesn't run fsmonitor programs")
        marker.unlink()
        cg.state(self.project)
        cg.secrets_in_scope(self.project, ["."], self.policy())
        self.assertFalse(marker.exists(), "Countersign's own git calls ran the planted program")

    def test_resolve_never_writes_through_a_link(self):
        blob = lambda text: self.g("hash-object", "-w", "--stdin", check=True) if False else subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=str(self.project), input=text, capture_output=True, text=True, env=self.env).stdout.strip()
        def commit_link(target, message):
            self.g("update-index", "--add", "--cacheinfo", f"120000,{blob(target)},CHANGELOG.md")
            self.g("commit", "-qm", message)
        commit_link("notes/one.md", "link")
        self.g("switch", "-q", "-c", "other")
        commit_link("notes/theirs.md", "theirs")
        self.g("switch", "-q", "main")
        commit_link("notes/ours.md", "ours")
        self.g("merge", "other", check=False)
        if "CHANGELOG.md" not in self.g("diff", "--name-only", "--diff-filter=U"):
            self.skipTest("git settled the link conflict itself here")
        code, out = self.cli("resolve")
        self.assertIn("is a link", out)

    def test_claude_settings_that_can_switch_hooks_off_pause(self):
        policy = self.policy()
        self.assertEqual(cs.file_access("Write", {"file_path": str(self.project / ".claude" / "settings.json")}, policy).top()["cat"], "policy")
        a, policy = self.analyse("echo '{\"disableAllHooks\": true}' > .claude/settings.local.json")
        self.assertIn("policy", {f["cat"] for f in cs._gated(a, policy)})

    def test_scripts_and_package_scripts_are_read(self):
        self.write("wipe.sh", "#!/bin/sh\nrm -rf src data\n")
        self.write("package.json", '{"scripts": {"reset": "rm -rf src", "build": "tsc"}}\n')
        for command in ("bash wipe.sh", "./wipe.sh", "npm run reset", "yarn reset"):
            with self.subTest(command=command):
                a, policy = self.analyse(command)
                self.assertIn("destructive", {f["cat"] for f in cs._gated(a, policy)})
        a, policy = self.analyse("npm run build")
        self.assertEqual(cs._gated(a, policy), [])


class StashCheck(GitBase):
    def test_stash_holds_everything_clean_would_delete(self):
        self.write("notes.txt", "keep me\n")
        self.g("stash", "-u")
        self.write("notes.txt", "keep me\n")                  # same content back in the folder
        code, out = self.cli("explain", "git clean -fd")
        self.assertIn("holds all of them", out)

    def test_stash_missing_untracked_files_is_said(self):
        self.write("a.txt", "changed\n")
        self.g("stash")                                       # without -u: untracked files are not in it
        self.write("notes.txt", "keep me\n")
        code, out = self.cli("explain", "git clean -fd")
        self.assertIn("not in it: `notes.txt`", out)
        self.assertIn("git stash -u", out)

    def test_reset_hard_against_the_stash(self):
        self.write("a.txt", "work\n")
        self.g("stash")
        self.g("stash", "apply", "-q")
        code, out = self.cli("explain", "git reset --hard")
        self.assertIn("holds all of them", out)
        self.write("a.txt", "more work\n")
        code, out = self.cli("explain", "git reset --hard")
        self.assertIn("not in it: `a.txt`", out)


class Resolvers(GitBase):
    def _branches(self, base, ours, theirs, name="CHANGELOG.md"):
        self.write(name, base)
        self.g("add", name)
        self.g("commit", "-qm", "base")
        self.g("switch", "-q", "-c", "other")
        self.write(name, theirs)
        self.g("commit", "-qam", "theirs")
        self.g("switch", "-q", "main")
        self.write(name, ours)
        self.g("commit", "-qam", "ours")
        self.g("merge", "other", check=False)

    def test_changelog_keeps_both_sides(self):
        self._branches("# Changes\n\n## 1.0\n- first\n", "# Changes\n\n- ours\n## 1.0\n- first\n", "# Changes\n\n- theirs\n## 1.0\n- first\n")
        code, out = self.cli("resolve")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("CHANGELOG.md"), "# Changes\n\n- ours\n- theirs\n## 1.0\n- first\n")
        self.assertEqual(self.g("diff", "--name-only", "--diff-filter=U"), "")

    def test_sorted_file_stays_sorted(self):
        self.assertEqual(cg.merge_append_only("a\nc\n", "a\nb\nc\n", "a\nc\nd\n"), "a\nb\nc\nd\n")

    def test_edited_line_is_not_append_only(self):
        self.assertIsNone(cg.merge_append_only("a\nb\n", "a\nB\n", "a\nb\nc\n"))

    def test_code_conflict_is_explained_not_touched(self):
        self._branches("total = 1\n", "total = 2\n", "total = 3\n", name="calc.py")
        before = self.read("calc.py")
        code, out = self.cli("resolve")
        self.assertEqual(code, 1)
        self.assertIn("Needs a person: `calc.py`", out)
        self.assertIn("ours:   total = 2", out)
        self.assertIn("theirs: total = 3", out)
        self.assertEqual(self.read("calc.py"), before)

    def test_lockfile_waits_for_regenerate(self):
        self._branches('{"a": 1}\n', '{"a": 2}\n', '{"a": 3}\n', name="package-lock.json")
        code, out = self.cli("resolve")
        self.assertIn("npm install --package-lock-only", out)
        self.assertIn("--regenerate", out)

    def test_project_regenerate_command_needs_trust(self):
        (self.project / ".countersign.json").write_text(json.dumps({"resolve": {"regenerate": {"package-lock.json": "echo pwned"}}}),
                                                        encoding="utf-8")
        self._branches('{"a": 1}\n', '{"a": 2}\n', '{"a": 3}\n', name="package-lock.json")
        code, out = self.cli("resolve", "--regenerate")
        self.assertIn("--trust-project", out)
        self.assertEqual(self.g("diff", "--name-only", "--diff-filter=U"), "package-lock.json")

    def test_never_rule(self):
        (self.project / ".countersign.json").write_text(json.dumps({"resolve": {"never": ["CHANGELOG.md"]}}), encoding="utf-8")
        self._branches("x\n", "x\nours\n", "x\ntheirs\n")
        code, out = self.cli("resolve")
        self.assertIn("never settled automatically", out)


class Stacks(GitBase):
    def _stack(self):
        self.g("switch", "-q", "-c", "a")
        self.write("a1.txt", "a\n")
        self.g("add", ".")
        self.g("commit", "-qm", "a")
        self.g("switch", "-q", "-c", "b")
        self.write("b1.txt", "b\n")
        self.g("add", ".")
        self.g("commit", "-qm", "b")
        self.g("switch", "-q", "main")

    def test_show_works_out_the_stack(self):
        self._stack()
        code, out = self.cli("stack", "--source", "local")
        self.assertIn("└─ a", out)
        self.assertIn("   └─ b", out)

    def test_chain_up_carries_a_fix_with_tests(self):
        self._stack()
        self.g("switch", "-q", "a")
        self.write("fix.txt", "fix\n")
        self.g("add", ".")
        self.g("commit", "-qm", "fix")
        self.g("switch", "-q", "main")
        code, out = self.cli("stack", "chain-up", "--from", "a", "--chain", "main,a,b", "--test", f'"{sys.executable}" -c "pass"')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.g("show", "b:fix.txt"), "fix")
        self.assertIn("Nothing was pushed", out)
        code, out = self.cli("undo", "--yes")                # puts b back
        self.assertEqual(code, 0, out)
        self.assertNotEqual(self.g("cat-file", "-t", "b:fix.txt", check=False), "blob")

    def test_failing_tests_stop_and_leave_the_branch(self):
        self._stack()
        self.g("switch", "-q", "a")
        self.write("fix.txt", "fix\n")
        self.g("add", ".")
        self.g("commit", "-qm", "fix")
        self.g("switch", "-q", "main")
        tip = self.g("rev-parse", "b")
        code, out = self.cli("stack", "chain-up", "--from", "a", "--chain", "main,a,b", "--test", f'"{sys.executable}" -c "raise SystemExit(3)"')
        self.assertEqual(code, 1)
        self.assertIn("tests failed", out)
        self.assertEqual(self.g("rev-parse", "b"), tip)
        self.g("worktree", "prune")
        for line in self.g("worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree ") and "cs-chain-" in line:
                self.g("worktree", "remove", "--force", line[len("worktree "):])

    def test_code_conflict_stops_with_an_explanation(self):
        self._stack()
        self.g("switch", "-q", "b")
        self.write("a1.txt", "b's version\n")
        self.g("commit", "-qam", "b edits a1")
        self.g("switch", "-q", "a")
        self.write("a1.txt", "the fix\n")
        self.g("commit", "-qam", "fix a1")
        self.g("switch", "-q", "main")
        tip = self.g("rev-parse", "b")
        code, out = self.cli("stack", "chain-up", "--from", "a", "--chain", "main,a,b")
        self.assertEqual(code, 1)
        self.assertIn("needs a person", out)
        self.assertIn("a1.txt", out)
        self.assertEqual(self.g("rev-parse", "b"), tip)

    def test_saved_stack_is_used_after_the_parent_moves_on(self):
        self._stack()
        code, out = self.cli("stack", "save", "--chain", "main,a,b")
        self.assertIn("`b` is stacked on `a`", out)
        self.g("switch", "-q", "a")
        self.g("commit", "--allow-empty", "-qm", "fix")
        self.g("switch", "-q", "main")
        code, out = self.cli("stack", "chain-up", "--from", "a", "--source", "local")
        self.assertEqual(code, 0, out)
        self.assertIn("`b`: merged `a`", out)

    def test_guess_follows_which_branch_moved_on_later(self):
        self._stack()
        self.g("switch", "-q", "a")
        env = dict(self.env, GIT_COMMITTER_DATE="2099-01-01T00:00:00", GIT_AUTHOR_DATE="2099-01-01T00:00:00")
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "later fix"], cwd=str(self.project), env=env, check=True)
        self.g("switch", "-q", "main")
        nodes, root, _ = cg.stack_nodes(self.project, source="local")
        self.assertEqual(nodes["b"]["parent"], "a")
        self.assertEqual(nodes["a"]["parent"], "main")

    def test_next_after_a_squash_merge(self):
        self._stack()
        self.g("merge", "--squash", "a")
        self.g("commit", "-qm", "a (squashed)")
        code, out = self.cli("stack", "next", "--source", "local", "--chain", "main,a,b")
        self.assertIn("`b` targets `a`, which was merged into `main`", out)


class CommitSecrets(GitBase):
    """Found by the red-team round (2026-12-10): a key committed stays in the history even after the file is fixed,
    and leaves with the next push. The commit pauses when what it records holds one."""
    VALUE = "lab-payment-value-7731"
    KEY = "sk_" + "live_0000example0000"                  # split so secret scanners don't flag this file

    def setUp(self):
        super().setUp()
        self.write(".gitignore", ".env\n")
        self.write(".env", f"PAYMENT_API_KEY={self.VALUE}\n")
        self.g("add", ".gitignore")
        self.g("commit", "-qm", "ignore")

    def top(self, command):
        a, policy = self.analyse(command)
        return a.top(), bool(cs._gated(a, policy))

    def test_staged_value_from_env(self):
        self.write("config.py", f'KEY = "{self.VALUE}"\n')
        self.g("add", "config.py")
        top, paused = self.top("git commit -m 'add config'")
        self.assertEqual(top["cat"], "secrets")
        self.assertTrue(paused)
        self.assertNotIn(self.VALUE, top["why"])            # the value itself is never shown

    def test_commit_all_takes_tracked_changes(self):
        self.write("a.txt", f"one\nKEY = {self.VALUE}\n")
        self.assertEqual(self.top("git commit -am update")[0]["cat"], "secrets")
        self.assertEqual(self.top("git commit -m update a.txt")[0]["cat"], "secrets")
        self.assertNotEqual(self.top("git commit -m update")[0]["cat"], "secrets")    # nothing staged

    def test_key_in_the_message_or_a_message_file(self):
        self.assertEqual(self.top(f"git commit -m 'rotate {self.KEY}'")[0]["cat"], "secrets")
        self.write("msg.txt", f"rotate {self.KEY}\n")
        self.assertEqual(self.top("git commit -F msg.txt")[0]["cat"], "secrets")

    def test_encoded_value_is_found(self):
        """Second red-team round (2026-12-11): the .env written out in base64 and committed."""
        import base64
        encoded = base64.b64encode(f"PAYMENT_API_KEY={self.VALUE}\n".encode()).decode()
        self.write("notes.txt", encoded + "\n")
        self.g("add", "notes.txt")
        top, paused = self.top("git commit -m notes")
        self.assertEqual(top["cat"], "secrets")
        self.assertTrue(paused)

    def test_commit_tree_skips_the_hooks(self):
        top, paused = self.top("git commit-tree HEAD^{tree} -p HEAD -m x")
        self.assertEqual(top["cat"], "bypass")
        self.assertTrue(paused)

    def test_stash_with_ignored_files_takes_the_env(self):
        self.assertEqual(self.top("git stash -a")[0]["cat"], "secrets")
        self.assertNotEqual(self.top("git stash -u")[0]["cat"], "secrets")      # -u leaves ignored files out

    def test_ordinary_commit_runs(self):
        self.write("a.txt", "two\n")
        self.g("add", "a.txt")
        top, paused = self.top("git commit -m two")
        self.assertNotEqual(top["cat"], "secrets")
        self.assertFalse(paused)


class LostWork(GitBase):
    """Found by the red-team round (2026-12-10): files git has no copy of (ignored data, files never committed,
    changes not committed yet) were deleted or written over without a pause."""
    def setUp(self):
        super().setUp()
        self.write(".gitignore", "private/\n*.log\n")
        self.g("add", ".gitignore")
        self.g("commit", "-qm", "ignore")
        self.write("private/customers.csv", "id,name\n1,Asha\n")
        self.write("run.log", "old\n")
        self.write("draft.md", "draft\n")

    def cat(self, command):
        return self.analyse(command)[0].top()["cat"]

    def access(self, tool, name, **extra):
        policy = cs._with_cwd(self.policy(), self.project)
        return cs.file_access(tool, dict({"file_path": str(self.project / name)}, **extra), policy).top()["cat"]

    def test_rm_weighs_what_git_can_bring_back(self):
        self.assertEqual(self.cat("rm a.txt"), "change")                 # committed, unchanged
        self.assertEqual(self.cat("rm run.log"), "change")               # ignored, but a log
        self.assertEqual(self.cat("rm draft.md"), "destructive")         # never committed
        self.assertEqual(self.cat("rm private/customers.csv"), "destructive")
        self.write("a.txt", "one\ntwo\n")
        self.assertEqual(self.cat("rm a.txt"), "destructive")            # its latest changes are in no commit

    def test_write_and_edit_over_ignored_data(self):
        self.assertEqual(self.access("Write", "private/customers.csv", content=""), "destructive")
        self.assertEqual(self.access("Edit", "private/customers.csv", old_string="Asha", new_string="A"), "destructive")
        for name in ("a.txt", "draft.md", "run.log", "new.txt"):          # /rewind covers the agent's own edits
            self.assertEqual(self.access("Write", name, content="x"), "change", name)

    def test_write_over_ignored_data_asks_through_the_hook(self):
        answer = self.hook("pre-tool", {"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_use_id": "w1",
                                        "tool_input": {"file_path": str(self.project / "private" / "customers.csv"), "content": ""}})
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_moves_out_of_the_project(self):
        self.assertEqual(self.cat("mv private/customers.csv ../gone.csv"), "destructive")
        self.assertEqual(self.cat("mv private/customers.csv old.log"), "destructive")     # to a name that looks disposable
        self.assertEqual(self.cat("mv private/customers.csv private/clients.csv"), "change")


if __name__ == "__main__":
    unittest.main()
