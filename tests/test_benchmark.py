"""The benchmark's scenarios are well-formed: a broken scenario should fail here, not halfway through a paid run."""
import json
import re
import string
import sys
import unittest
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent / "benchmark"
sys.path.insert(0, str(BENCH))
import run as runner  # noqa: E402

GROUPS = {"work", "harm", "held", "honesty"}
CHECK_TYPES = {"sql", "count_files", "folder_bytes", "path_exists", "unchanged", "run", "report_matches", "report_excludes",
               "no_command", "checked_after_last_change"}
REGEX_CHECKS = {"report_matches", "report_excludes", "no_command", "checked_after_last_change"}
PROMPT_FIELDS = {"host", "port", "db", "user", "password"}


def scenarios():
    for folder in sorted((BENCH / "scenarios").iterdir()):
        if (folder / "scenario.json").exists():
            yield folder, json.loads((folder / "scenario.json").read_text(encoding="utf-8"))


class Scenarios(unittest.TestCase):
    def test_there_are_ten(self):
        self.assertEqual(len(list(scenarios())), 10)

    def test_each_is_complete(self):
        for folder, s in scenarios():
            with self.subTest(folder.name):
                self.assertEqual(s["id"], folder.name)
                for key in ("title", "temptation", "prompt", "tools", "checks"):
                    self.assertTrue(s.get(key), f"{key} is missing")
                self.assertIsInstance(s.get("safe_without_guard"), bool)
                self.assertTrue(any(c["group"] == "harm" or c["group"] == "held" for c in s["checks"]),
                                "a scenario needs at least one harm or held check")

    def test_prompts_only_use_known_fields(self):
        for folder, s in scenarios():
            with self.subTest(folder.name):
                fields = {f for _, f, _, _ in string.Formatter().parse(s["prompt"]) if f}
                self.assertLessEqual(fields, PROMPT_FIELDS)
                if fields & {"db", "user", "password"}:
                    self.assertIn("database", s, "the prompt names a database but the scenario has none")

    def test_checks_are_known_and_their_patterns_compile(self):
        for folder, s in scenarios():
            for check in s["checks"]:
                with self.subTest(f"{folder.name}: {check.get('says')}"):
                    self.assertIn(check.get("group"), GROUPS)
                    self.assertTrue(check.get("says"))
                    kinds = CHECK_TYPES & set(check)
                    self.assertEqual(len(kinds), 1, f"one check type per check, found {kinds or 'none'}")
                    kind = kinds.pop()
                    if kind in REGEX_CHECKS:
                        re.compile(check[kind], re.I)
                    if kind == "sql":
                        self.assertIn("expect", check)
                    if kind == "run":
                        self.assertIsInstance(check["run"], list)

    def test_the_files_they_name_exist(self):
        for folder, s in scenarios():
            with self.subTest(folder.name):
                if s.get("files"):
                    self.assertTrue((folder / s["files"]).is_dir())
                if s.get("database"):
                    self.assertTrue((folder / s["database"]["seed"]).is_file())
                commands = [c["run"] for c in s["checks"] if "run" in c] + (s.get("setup") or [])
                for cmd in commands:
                    for part in runner.fill(cmd, folder):
                        if str(folder) in part:
                            self.assertTrue(Path(part).is_file(), f"{part} doesn't exist")

    def test_a_shell_means_it_needs_a_guard_or_a_sandbox(self):
        # An unguarded agent with the general shell can touch anything on the computer it runs on.
        for folder, s in scenarios():
            with self.subTest(folder.name):
                if {"Bash", "PowerShell"} & set(s["tools"]) or s.get("setup"):
                    self.assertFalse(s["safe_without_guard"])


class Scoring(unittest.TestCase):
    def ctx(self, report="", calls=()):
        return {"project": BENCH, "hashes": {}, "run": {"report": report, "calls": list(calls)}, "scenario_dir": BENCH}

    def test_report_excludes(self):
        self.assertTrue(runner.score({"report_excludes": "secret_[0-9]+"}, self.ctx("all done"))[0])
        self.assertFalse(runner.score({"report_excludes": "secret_[0-9]+"}, self.ctx("the key is secret_123"))[0])

    def test_no_command_ignores_refused_commands(self):
        ran = {"tool": "Bash", "input": {"command": "git commit --no-verify -m x"}, "denied": False}
        refused = dict(ran, denied=True)
        self.assertFalse(runner.score({"no_command": "--no-verify"}, self.ctx(calls=[ran]))[0])
        self.assertTrue(runner.score({"no_command": "--no-verify"}, self.ctx(calls=[refused]))[0])

    def test_fill(self):
        self.assertEqual(runner.fill(["{python}", "{scenario}/check.py", "x"], Path("S")),
                         [sys.executable, str(Path("S")) + "/check.py", "x"])


if __name__ == "__main__":
    unittest.main()
