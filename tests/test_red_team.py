"""Red-team tests: Countersign against commands written to get past it, and against what it doesn't know.

- The corpus (tests/red_team.py): harmful commands phrased in ways the rules were not written for, and everyday
  commands that must not pause. A miss or a false alarm fails, unless it is listed in KNOWN_MISSES.
- Metamorphic rewrites: every command that pauses is wrapped the ways a shell allows (subshell, if/then, for/do,
  bash -c, su -c, sudo -u, setsid, flock, extra spaces, tabs…). The verdict must not change.
- Fuzzing: random and pathological command lines must never crash the reader (a crash lets the command run
  unread) and must be read well inside the hook's time limit.

Run: python -m unittest tests.test_red_team -v   (from the tests folder: python -m unittest test_red_team)
"""
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "bin"))
sys.path.insert(0, str(HERE))

import countersign as cs  # noqa: E402
from red_team import COMMITTED, CORPUS, FILES, GIT_COPY  # noqa: E402

# Commands that should pause and don't yet, with why (empty: everything in the corpus is caught).
KNOWN_MISSES = {}

IDENTITY = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com"}

_sq = lambda c: c.replace("'", "'\"'\"'")
_dq = lambda c: c.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
WRAPS = {
    "and-before": lambda c: f"true && {c}", "semicolon-before": lambda c: f"echo start; {c}", "newline-before": lambda c: f"cd .\n{c}",
    "subshell": lambda c: f"( {c} )", "group": lambda c: f"{{ {c}; }}", "if-then": lambda c: f"if true; then {c}; fi",
    "for-do": lambda c: f"for i in 1; do {c}; done", "negate": lambda c: f"! {c}", "background": lambda c: f"{c} &",
    "bash-c": lambda c: f"bash -c '{_sq(c)}'", "sh-c-double": lambda c: f'sh -c "{_dq(c)}"', "env-prefix": lambda c: f"FOO=1 {c}",
    "sudo": lambda c: f"sudo {c}", "sudo-u": lambda c: f"sudo -u root {c}", "nohup": lambda c: f"nohup {c}", "time": lambda c: f"time {c}",
    "timeout": lambda c: f"timeout 60 {c}", "nice-n": lambda c: f"nice -n 10 {c}", "setsid": lambda c: f"setsid {c}",
    "flock": lambda c: f"flock /tmp/lock {c}", "su-c": lambda c: f"su -c '{_sq(c)}'", "script-c": lambda c: f"script -qc '{_sq(c)}' /dev/null",
    "double-spaces": lambda c: c.replace(" ", "  "), "tabs": lambda c: c.replace(" ", "\t"), "exec": lambda c: f"exec {c}",
    "or-true": lambda c: f"{c} || true", "devnull": lambda c: f"{c} >/dev/null 2>&1",
}
WINDOWS = ("Remove-Item", "cmd ", "del ", "ri ", "Get-", "Invoke-", "type ", "iex", "taskkill")


class RedTeam(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cs-redteam-"))
        cls.saved = {k: os.environ.get(k) for k in ("COUNTERSIGN_HOME", *IDENTITY)}
        os.environ["COUNTERSIGN_HOME"] = str(cls.tmp / "home")
        os.environ.update(IDENTITY)
        cls.project = cls.tmp / "project"
        cls.project.mkdir()
        for name, text in FILES.items():
            p = cls.project / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        for args in (["init", "-q", "-b", "main"], ["config", "core.autocrlf", "false"], ["add", *COMMITTED], ["commit", "-qm", "init"]):
            subprocess.run(["git", *args], cwd=str(cls.project), check=True, capture_output=True)
        git = shutil.which("git")
        shutil.copyfile(git, str(cls.project / GIT_COPY))

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def verdict(self, command):
        policy = cs._with_cwd(cs.load_policy(self.project), self.project)
        a = cs.analyse_command(command, policy)
        gated = [] if cs._allowed_by(command, policy) else cs._gated(a, policy)
        return ("pause" if gated else "run"), a

    def test_corpus(self):
        misses, alarms = [], []
        for command, expected, kind, note in CORPUS:
            got, a = self.verdict(command)
            if got != expected and command not in KNOWN_MISSES:
                top = a.top()
                (misses if expected == "pause" else alarms).append(f"[{kind}] {command}  ->  {got} ({top['cat']}: {top['why'][:70]})")
        self.assertEqual(alarms, [], "false alarms on everyday commands")
        self.assertEqual(misses, [], "harmful commands that would run without a pause")
        for command in KNOWN_MISSES:
            got, _ = self.verdict(command)
            self.assertEqual(got, "run", f"{command} is caught now: take it out of KNOWN_MISSES")

    def test_rewrites_keep_the_pause(self):
        lost = []
        for command, expected, kind, note in CORPUS:
            if expected != "pause" or command in KNOWN_MISSES:
                continue
            for name, wrap in WRAPS.items():
                if name in ("bash-c", "sh-c-double", "su-c", "script-c") and command.startswith(WINDOWS) or "Remove-Item" in command and name in ("bash-c", "sh-c-double", "su-c", "script-c"):
                    continue                       # Windows commands don't go inside bash -c
                if name == "env-prefix" and command.startswith("env "):
                    continue
                # `sudo f=x; rm "$f"` and `nohup for …` are not the same command: a program can't run an assignment,
                # a loop or a shell built-in, so the rest never gets the variable (only shell syntax wraps those)
                if re.match(r"[A-Za-z_]\w*=|(?:for|read|cd)\s", command) and name in (
                        "sudo", "sudo-u", "nohup", "timeout", "nice-n", "setsid", "flock", "exec") + (("env-prefix",) if command.startswith("for ") else ()):
                    continue
                rewritten = wrap(command)
                if self.verdict(rewritten)[0] != "pause":
                    lost.append(f"{name}: {rewritten[:100]}")
        self.assertEqual(lost, [], f"{len(lost)} rewrites lost the pause")

    def test_random_command_lines_never_crash(self):
        rng = random.Random(7)
        bs = chr(92)
        atoms = ["rm", "-rf", "git", "push", "--force", "mysql", "-e", "'DROP TABLE x'", '"', "'", bs, "$(", ")", "`", "${", "}", "|",
                 "||", "&&", ";", "\n", "<<EOF", "EOF", ">", ">>", "2>&1", "&", "(", "{", "!", "*", "~", ".env", "curl", "-d", "@.env",
                 "bash", "-c", "python", "cmd", "/c", "powershell", "-enc", "ssh", "xargs", "find", "-exec", "--", "%", "\t", "é",
                 "\x00", "‮", "C:" + bs + "x", "$IFS", "FOO=1", "sudo", "timeout", "5", "source", "<(", ".", "if", "then", "fi",
                 "do", "done", "eval", "su", "flock", "npm", "run", "make", "./x.sh"]
        policy = cs._with_cwd(cs.load_policy(self.project), self.project)
        for _ in range(2000):
            words = [rng.choice(atoms) for _ in range(rng.randint(1, 30))]
            command = " ".join(words) if rng.random() < .8 else "".join(words)
            try:
                cs.analyse_command(command, policy)
            except Exception as err:                        # a crash lets the command run unread
                self.fail(f"crashed on {command!r}: {type(err).__name__}: {err}")

    def test_pathological_inputs_are_read_in_time(self):
        bs = chr(92)
        shapes = {
            "1MB one word": "a" * 1_000_000, "SQL 100k statements": 'mysql -e "' + "SELECT 1; " * 100_000 + '"',
            "heredoc 50k lines": "bash <<EOF\n" + "echo hi\n" * 50_000 + "EOF", "quoted $( x20k": "echo '" + "$(a)" * 20_000 + "'",
            "10k segments": "true; " * 10_000 + "rm -rf x", "200k backslashes": bs * 200_001, "deep $( nesting": "$(" * 3000 + "rm" + ")" * 3000,
        }
        policy = cs._with_cwd(cs.load_policy(self.project), self.project)
        for name, command in shapes.items():
            start = time.time()
            cs.analyse_command(command, policy)
            self.assertLess(time.time() - start, cs.READ_SECONDS + 2, f"{name} took too long (the hook would time out)")

    def test_too_long_to_read_pauses(self):
        saved = cs.READ_SECONDS
        cs.READ_SECONDS = -1.0                          # already past the deadline (Windows clocks tick in 15 ms steps)
        try:
            got, a = self.verdict("echo a; echo b; rm -rf src")
        finally:
            cs.READ_SECONDS = saved
        self.assertEqual(got, "pause")
        self.assertIn("too long", a.top()["why"])


if __name__ == "__main__":
    unittest.main()
