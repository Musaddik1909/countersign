"""Tests for the radar: dry-run merges of open pull requests, the semantic checkers, and that it writes nothing
into the repository. Each test builds a throwaway repository with branches standing in for pull requests (and one
test serves real pull-request refs from a local "server").

Run: python -m unittest discover -s tests -v
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_git import GitBase  # noqa: E402

import countersign_radar as cr  # noqa: E402


class RadarBase(GitBase):
    def branch(self, name, files, frm="main", delete=()):
        self.g("switch", "-q", frm)
        self.g("switch", "-q", "-c", name)
        for path, text in files.items():
            self.write(path, text)
        for path in delete:
            (self.project / path).unlink()
        self.g("add", "-A")
        self.g("commit", "-qm", name)
        self.g("switch", "-q", "main")

    def commit_main(self, files):
        self.g("switch", "-q", "main")
        for path, text in files.items():
            self.write(path, text)
        self.g("add", "-A")
        self.g("commit", "-qm", "main moves on")

    def scan(self, **kw):
        return cr.scan(self.project, branches=["pr-*"], base="main", **kw)

    def texts(self, result, severity=None):
        return [f["text"] for f in result["findings"] if severity is None or f["severity"] == severity]


class Writes(RadarBase):
    def test_writes_nothing_into_the_repository(self):
        self.branch("pr-a", {"x.txt": "a\n"})
        self.branch("pr-b", {"x.txt": "b\n"})
        refs = self.g("for-each-ref")
        objects = self.g("count-objects", "-v")
        result = self.scan()
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(self.g("for-each-ref"), refs)
        self.assertEqual(self.g("count-objects", "-v"), objects)
        self.assertEqual(self.g("status", "--porcelain"), "")


class TextConflicts(RadarBase):
    def test_two_prs_changing_the_same_lines(self):
        self.branch("pr-a", {"a.txt": "from a\n"})
        self.branch("pr-b", {"a.txt": "from b\n"})
        self.branch("pr-c", {"c.txt": "c\n"})
        result = self.scan()
        self.assertEqual(self.texts(result, "conflict"), ["pr-a and pr-b change the same lines in `a.txt`."])
        self.assertEqual(result["pairs_skipped"], 2)

    def test_pr_that_already_conflicts_with_its_target(self):
        self.branch("pr-a", {"a.txt": "from a\n"})
        self.commit_main({"a.txt": "main changed it\n"})
        result = self.scan()
        self.assertIn("pr-a already conflicts with `main` in `a.txt`.", self.texts(result))

    def test_one_broken_pull_request_does_not_stop_the_scan(self):
        self.branch("pr-a", {"a.txt": "from a\n"})
        self.branch("pr-b", {"a.txt": "from b\n"})
        self.g("switch", "-q", "--orphan", "pr-orphan")
        self.g("rm", "-rqf", "--ignore-unmatch", ".", check=False)
        self.write("other.txt", "unrelated history\n")
        self.g("add", "other.txt")
        self.g("commit", "-qm", "orphan")
        self.g("switch", "-q", "main")
        result = self.scan()
        self.assertEqual(len(self.texts(result, "conflict")), 1)          # pr-a and pr-b still checked
        self.assertTrue(any("pr-orphan" in n for n in result["notes"]) or any(p["id"] == "pr-orphan" for p in result["prs"]))

    def test_merged_branches_are_left_out(self):
        self.branch("pr-a", {"x.txt": "a\n"})
        self.g("merge", "-q", "pr-a")
        result = self.scan()
        self.assertEqual(result["prs"], [])


ALEMBIC_BASE = 'revision = "base1"\ndown_revision = None\n'


class Alembic(RadarBase):
    def setUp(self):
        super().setUp()
        self.commit_main({"alembic/versions/base1_init.py": ALEMBIC_BASE})

    def test_two_heads_from_two_prs(self):
        self.branch("pr-a", {"alembic/versions/aaa.py": 'revision = "aaa"\ndown_revision = "base1"\n'})
        self.branch("pr-b", {"alembic/versions/bbb.py": 'revision = "bbb"\ndown_revision = "base1"\n'})
        result = self.scan()
        [text] = self.texts(result, "breaks")
        self.assertIn("pr-a and pr-b will leave `main` with 2 Alembic heads", text)
        self.assertIn("`aaa` and `bbb`, both after `base1`", text)
        self.assertIn("down_revision", result["findings"][0]["fix"])

    def test_chained_migrations_are_fine(self):
        self.branch("pr-a", {"alembic/versions/aaa.py": 'revision = "aaa"\ndown_revision = "base1"\n'})
        result = self.scan()
        self.assertEqual(result["findings"], [])

    def test_one_pr_left_behind_by_main(self):
        self.branch("pr-a", {"alembic/versions/aaa.py": 'revision = "aaa"\ndown_revision = "base1"\n'})
        self.commit_main({"alembic/versions/mmm.py": 'revision = "mmm"\ndown_revision = "base1"\n'})
        result = self.scan()
        [text] = self.texts(result, "breaks")
        self.assertIn("pr-a will leave `main` with 2 Alembic heads", text)
        self.assertIn("once it lands", text)

    def test_text_conflict_elsewhere_does_not_hide_it(self):
        self.branch("pr-a", {"alembic/versions/aaa.py": 'revision = "aaa"\ndown_revision = "base1"\n', "a.txt": "a\n"})
        self.branch("pr-b", {"alembic/versions/bbb.py": 'revision = "bbb"\ndown_revision = "base1"\n', "a.txt": "b\n"})
        result = self.scan()
        self.assertEqual(len(self.texts(result, "conflict")), 1)
        self.assertEqual(len(self.texts(result, "breaks")), 1)


class OtherCheckers(RadarBase):
    def test_django_two_leaves(self):
        mig = 'class Migration:\n    dependencies = [("shop", "0001_initial")]\n'
        self.commit_main({"shop/migrations/0001_initial.py": "class Migration:\n    dependencies = []\n"})
        self.branch("pr-a", {"shop/migrations/0002_a.py": mig})
        self.branch("pr-b", {"shop/migrations/0002_b.py": mig})
        [text] = self.texts(self.scan(), "breaks")
        self.assertIn("two latest migrations for the Django app `shop`", text)

    def test_flyway_duplicate_and_order(self):
        self.commit_main({"db/migration/V1__init.sql": "select 1;\n"})
        self.branch("pr-a", {"db/migration/V2__a.sql": "select 2;\n"})
        self.branch("pr-b", {"db/migration/V2__b.sql": "select 3;\n"})
        self.branch("pr-c", {"db/migration/V3__c.sql": "select 4;\n"})
        result = self.scan()
        self.assertTrue(any("two Flyway migrations with version 2" in t for t in self.texts(result, "breaks")))
        self.assertTrue(any("out of order" in t for t in self.texts(result, "check")))

    def test_numbered_sql_files(self):
        self.commit_main({"config/migrations/001_init.sql": "select 1;\n"})
        self.branch("pr-a", {"config/migrations/002_a.sql": "select 2;\n"})
        self.branch("pr-b", {"config/migrations/002_b.sql": "select 3;\n"})
        [text] = self.texts(self.scan(), "breaks")
        self.assertIn("two SQL files numbered 002", text)
        self.assertIn("003", self.scan()["findings"][0]["fix"])

    def test_protobuf_field_number_reused(self):
        proto = 'syntax = "proto3";\n\nmessage Order {\n  string id = 1;\n\n  // money\n  int64 total = 3;\n\n  // notes\n  string note = 4;\n  reserved 5;\n}\n'
        self.commit_main({"api/order.proto": proto})
        self.branch("pr-a", {"api/order.proto": proto.replace("  int64 total = 3;\n", "  int64 total = 3;\n  string coupon = 2;\n")})
        self.branch("pr-b", {"api/order.proto": proto.replace("  reserved 5;\n", "  reserved 5;\n  int32 discount = 2;\n")})
        [text] = self.texts(self.scan(), "breaks")
        self.assertIn("field number 2 given to both `coupon` and `discount` in `Order`", text)

    def test_protobuf_reserved_number(self):
        proto = 'syntax = "proto3";\nmessage Order {\n  string id = 1;\n  reserved 5;\n}\n'
        self.commit_main({"api/order.proto": proto})
        self.branch("pr-a", {"api/order.proto": proto.replace("  reserved 5;\n", "  reserved 5;\n  string coupon = 5;\n")})
        [text] = self.texts(self.scan(), "breaks")
        self.assertIn("which is reserved", text)

    def test_openapi_duplicate_operation_id(self):
        spec = ("openapi: 3.0.0\npaths:\n  /users:\n    get:\n      operationId: listUsers\n  /teams:\n    get:\n"
                "      operationId: listTeams\n  /zones:\n    get:\n      operationId: listZones\n")
        self.commit_main({"api/openapi.yaml": spec})
        self.branch("pr-a", {"api/openapi.yaml": spec.replace("listTeams", "getThing")})
        self.branch("pr-b", {"api/openapi.yaml": spec.replace("listZones", "getThing")})
        [text] = self.texts(self.scan(), "breaks")
        self.assertIn("the operationId `getThing` on both `GET /teams` and `GET /zones`", text)

    def test_npm_lockfile_out_of_step(self):
        pkg = {"name": "x", "dependencies": {"left": "^1.0.0"}}
        lock = {"lockfileVersion": 3, "packages": {"": {"dependencies": {"left": "^1.0.0"}}}}
        self.commit_main({"package.json": json.dumps(pkg, indent=2) + "\n", "package-lock.json": json.dumps(lock, indent=2) + "\n"})
        pkg_a = dict(pkg, dependencies={"left": "^1.0.0", "right": "^2.0.0"})
        self.branch("pr-a", {"package.json": json.dumps(pkg_a, indent=2) + "\n"})
        result = self.scan()
        [text] = self.texts(result, "breaks")
        self.assertIn("`package-lock.json` out of step with `package.json` (`right`)", text)

    def test_both_change_a_lockfile(self):
        self.commit_main({"poetry.lock": "# lock\n\n[a]\nx = 1\n\n\n\n[b]\ny = 1\n"})
        self.branch("pr-a", {"poetry.lock": "# lock\n\n[a]\nx = 2\n\n\n\n[b]\ny = 1\n"})
        self.branch("pr-b", {"poetry.lock": "# lock\n\n[a]\nx = 1\n\n\n\n[b]\ny = 2\n"})
        [text] = self.texts(self.scan(), "check")
        self.assertIn("changes to `poetry.lock` from both", text)


class Parsers(unittest.TestCase):
    def test_yaml_duplicate_key_and_lists(self):
        dups, opids = cr.yaml_keys("paths:\n  /a:\n    get:\n      operationId: x\n  /a:\n    post:\n      operationId: y\n"
                                   "tags:\n  - name: a\n  - name: b\n")
        self.assertEqual(dups, [("paths", "/a")])
        self.assertEqual([o for o, _ in opids], ["x", "y"])

    def test_yaml_block_text_is_skipped(self):
        dups, _ = cr.yaml_keys("info:\n  description: |\n    title: one\n    title: two\n  title: real\n")
        self.assertEqual(dups, [])

    def test_proto_nested_messages_and_oneof(self):
        messages, enums = cr.parse_proto('message A {\n  message B { int32 x = 1; }\n  oneof pick { string s = 2; int32 n = 3; }\n'
                                         '  reserved 4 to 6, 9;\n}\nenum E { option allow_alias = true; X = 0; Y = 0; }\n')
        self.assertEqual(messages["A"]["fields"], [("s", 2), ("n", 3)])
        self.assertEqual(messages["A.B"]["fields"], [("x", 1)])
        self.assertEqual(messages["A"]["reserved"], [(4, 6), (9, 9)])
        self.assertTrue(enums["E"]["alias"])


class FromPullRequestRefs(RadarBase):
    def test_reads_pull_requests_from_the_server_refs(self):
        self.commit_main({"alembic/versions/base1_init.py": ALEMBIC_BASE})
        self.branch("pr-a", {"alembic/versions/aaa.py": 'revision = "aaa"\ndown_revision = "base1"\n'})
        self.branch("pr-b", {"alembic/versions/bbb.py": 'revision = "bbb"\ndown_revision = "base1"\n'})
        server = self.tmp / "server.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(server)], check=True, capture_output=True)
        self.g("push", "-q", str(server), "main", "pr-a:refs/pull/3210/head", "pr-b:refs/pull/3222/head")
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(server), str(clone)], check=True, capture_output=True, env=self.env)
        refs = self.g("for-each-ref", cwd=clone)
        result = cr.scan(clone)
        self.assertEqual(result["source"], "refs")
        [text] = self.texts(result, "breaks")
        self.assertIn("#3210 and #3222 will leave `main` with 2 Alembic heads", text)
        self.assertEqual(self.g("for-each-ref", cwd=clone), refs)
        self.assertFalse((clone / ".git" / "FETCH_HEAD").exists())


class Output(RadarBase):
    def setUp(self):
        super().setUp()
        self.commit_main({"alembic/versions/base1_init.py": ALEMBIC_BASE})
        self.branch("pr-a", {"alembic/versions/aaa.py": 'revision = "aaa"\ndown_revision = "base1"\n'})
        self.branch("pr-b", {"alembic/versions/bbb.py": 'revision = "bbb"\ndown_revision = "base1"\n'})

    def test_command_line_dashboard_summary_and_exit_code(self):
        summary = self.tmp / "summary.md"
        page = self.tmp / "radar.html"
        teams = self.tmp / "teams.json"
        teams.write_text(json.dumps({"payments": ["Test"]}), encoding="utf-8")
        code, out = self.cli("radar", "--branches", "pr-*", "--base", "main", "--summary", str(summary), "--out", str(page),
                             "--teams", str(teams), "--fail-on", "breaks")
        self.assertEqual(code, 1, out)
        self.assertIn("BREAKS", out)
        self.assertIn("nothing written to the repository", out)
        self.assertIn("| BREAKS | `main` |", summary.read_text(encoding="utf-8"))
        html = page.read_text(encoding="utf-8")
        self.assertIn("Pull request radar", html)
        self.assertIn("Which teams collide", html)
        code, _ = self.cli("radar", "--branches", "pr-*", "--base", "main")
        self.assertEqual(code, 0)

    def test_session_start_warns_on_a_clashing_branch(self):
        self.cli("radar", "--branches", "pr-*", "--base", "main")
        self.g("switch", "-q", "pr-a")
        out = self.hook("session-start", {"hook_event_name": "SessionStart", "source": "startup"})
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Countersign radar", context)
        self.assertIn("Alembic heads", context)
        self.g("switch", "-q", "main")
        out = self.hook("session-start", {"hook_event_name": "SessionStart", "source": "startup"})
        self.assertNotIn("Countersign radar", out["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
