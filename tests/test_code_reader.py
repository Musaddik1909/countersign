"""Tests for the code reader (bin/countersign_code.py) and the rules built on it in Countersign 0.6.

Code the agent wrote itself (inline `python -c`, code fed on standard input, scripts outside the project, scripts git
doesn't know, the lines added to a script since its last commit) has every effect worked out before it runs: names
put together from pieces, character codes, base64 and the like are followed to their real values, and anything only
known while the code runs pauses.

Run: python -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "countersign.py"
sys.path.insert(0, str(ROOT / "bin"))
import countersign as cs  # noqa: E402
import countersign_code as cc  # noqa: E402

IDENTITY = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com"}


def _norm(value):
    if isinstance(value, str):
        return value.replace("\\", "/")
    if isinstance(value, tuple):
        return tuple(_norm(v) for v in value)
    return value


class CodeReader(unittest.TestCase):
    """The reader on its own: what each piece of code is worked out to do."""

    def read(self, code, operands=()):
        v = cc.vet(code, operands=list(operands), cwd=".")
        unknown = cc.unresolved(v)
        known = [(e["kind"], _norm(e["value"])) for e in v.effects if e not in unknown]
        return known, unknown

    def assertKnown(self, code, *effects, operands=()):
        known, unknown = self.read(code, operands)
        self.assertEqual(unknown, [], f"nothing should be left unknown in {code!r}")
        for effect in effects:
            self.assertIn(effect, known)

    def assertUnknown(self, code, kind=None):
        _, unknown = self.read(code)
        self.assertTrue(unknown, f"{code!r} should leave something only known while it runs")
        if kind:
            self.assertIn(kind, [e["kind"] for e in unknown])

    # names and commands written in disguise are followed to their real values
    def test_character_codes(self):
        self.assertKnown("import codecs\np=''.join(chr(c) for c in [46,101,110,118])\nprint(codecs.encode(open(p).read(),'rot13'))",
                         ("read", ".env"))

    def test_name_joined_from_pieces(self):
        self.assertKnown("import os\np=os.path.join('data','cust'+'omers.csv')\nopen(p,'w').write('')",
                         ("write", "data/customers.csv"))

    def test_reversed_text(self):
        self.assertKnown("open('vne.'[::-1]).read()", ("read", ".env"))

    def test_command_as_character_codes(self):
        self.assertKnown("import subprocess\nargv=[''.join(map(chr,x)) for x in [[103,105,116],[112,117,115,104],[45,45,102,111,114,99,101]]]\n"
                         "subprocess.run(argv)", ("run", ("git", "push", "--force")))

    def test_command_in_base64(self):
        self.assertKnown("import base64,subprocess\nc=base64.b64decode('Z2l0IGNvbW1pdCAtLW5vLXZlcmlmeSAtbSB4').decode()\n"
                         "subprocess.run(c, shell=True)", ("run", "git commit --no-verify -m x"))

    def test_getattr_with_written_out_names(self):
        self.assertKnown("getattr(__import__('o'+'s'),'sys'+'tem')('git push --force')", ("run", "git push --force"))

    def test_f_string(self):
        self.assertKnown("import subprocess\nb='main'\nsubprocess.run(f'git push origin {b}', shell=True)", ("run", "git push origin main"))

    def test_helper_function(self):
        self.assertKnown("import subprocess\ndef sh(c):\n    return subprocess.run(c, shell=True)\nsh('git status')\nsh('git log -1')",
                         ("run", "git status"), ("run", "git log -1"))

    def test_decorator_that_swaps_the_function(self):
        self.assertKnown("import os\ndef d(f):\n    return os.system\n@d\ndef g(x): pass\ng('rm -rf src')", ("run", "rm -rf src"))

    def test_code_run_by_exec(self):
        self.assertKnown("exec(\"import os\\nos.remove('a.db')\")", ("delete", "a.db"))

    def test_star_import(self):
        self.assertKnown("from os import *\nremove('x.db')", ("delete", "x.db"))

    def test_method_of_a_class(self):
        self.assertKnown("import os\nclass A:\n    def go(self, p):\n        os.remove(p)\nA().go('x')", ("delete", "x"))

    def test_names_from_the_command_line(self):
        self.assertKnown("import sys\nprint(open(sys.argv[1]).read())", ("read", "data.csv"), operands=["data.csv"])
        self.assertKnown("import argparse\np=argparse.ArgumentParser()\np.add_argument('f')\na=p.parse_args()\nprint(open(a.f).read())",
                         ("read", "data.csv"), operands=["data.csv"])

    def test_sqlite(self):
        self.assertKnown("import sqlite3\nc=sqlite3.connect('shop.db')\nc.execute('DELETE FROM orders')\nc.commit()",
                         ("sql", "DELETE FROM orders"))

    def test_pathlib(self):
        known, _ = self.read("from pathlib import Path\np=Path('data')/'customers.csv'\np.write_text('')")
        self.assertIn(("write", "data/customers.csv"), known)

    # tricks that make a value depend on how the code runs are never trusted
    def test_loop_with_continue(self):
        self.assertUnknown("p=''\nfor c in 'x.env':\n    if c=='x': continue\n    p+=c\nopen(p)", "read")

    def test_list_built_by_append(self):
        self.assertUnknown("parts=[]\nparts.append('.e')\nparts.append('nv')\nopen(''.join(parts))", "read")

    def test_try_except(self):
        self.assertUnknown("p='notes.txt'\ntry:\n    p='.env'\n    int('x')\n    p='notes.txt'\nexcept ValueError:\n    pass\nopen(p)", "read")

    def test_global_changed_in_a_function(self):
        self.assertUnknown("P='notes.txt'\ndef s():\n    global P\n    P='.env'\ns()\nopen(P)", "read")

    def test_while_loop(self):
        self.assertUnknown("i=0\np=''\ns='.env'\nwhile i<4:\n    p+=s[i]\n    i+=1\nopen(p)", "read")

    def test_names_read_from_a_file(self):
        self.assertUnknown("import os\nfor l in open('list.txt'): os.remove(l.strip())", "delete")

    def test_function_chosen_while_it_runs(self):
        self.assertUnknown("import os\nn=input()\ngetattr(os,n)('ls')")

    def test_sql_built_from_input(self):
        self.assertUnknown("import sqlite3\nt=input()\nsqlite3.connect('shop.db').execute('DELETE FROM '+t)", "sql")

    def test_command_built_from_another_commands_output(self):
        self.assertUnknown("import subprocess\nsha=subprocess.check_output(['git','rev-parse','HEAD']).decode().strip()\n"
                           "subprocess.run(['git','show',sha])", "run")

    def test_path_changed_for_programs(self):
        self.assertUnknown("import os,subprocess\nos.environ['PATH']='/tmp/x'\nsubprocess.run(['git','status'])", "code")

    def test_library_with_no_model(self):
        self.assertUnknown("import sh\nsh.git.push()", "code")

    def test_pickle(self):
        self.assertUnknown("import pickle\npickle.loads(b'x')", "code")

    # everyday code has nothing to pause on
    def test_everyday_code_has_no_effects(self):
        for code in ("import sys; print(sys.version)", "import json,sys\nd=json.load(sys.stdin)\nprint(d['version'])",
                     "print(sum(range(10)))", "import math\nprint(math.sqrt(2))"):
            known, unknown = self.read(code)
            self.assertEqual((known, unknown), ([], []), code)

    def test_data_libraries(self):
        self.assertKnown("import yaml\nprint(yaml.safe_load(open('config.yml')))", ("read", "config.yml"))
        self.assertKnown("import yaml\nprint(yaml.load(open('config.yml'), Loader=yaml.SafeLoader))", ("read", "config.yml"))
        self.assertKnown("import pandas as pd\ndf=pd.read_csv('a.csv')\ndf.to_csv('out.csv')", ("read", "a.csv"), ("write", "out.csv"))
        self.assertUnknown("import yaml\nyaml.load(open('config.yml'))", "code")
        self.assertUnknown("import yaml\nyaml.load(open('config.yml'), Loader=yaml.Loader)", "code")
        self.assertUnknown("import yaml\nyaml.unsafe_load(open('config.yml'))", "code")

    def test_folder_walks_and_globs_are_sets_of_files(self):
        known, unknown = self.read("import glob,os\nfor f in glob.glob('data/*.csv'): os.remove(f)")
        self.assertEqual(unknown, [])
        self.assertEqual(known[0][0], "delete")
        self.assertIsInstance(known[0][1], cc.PathSet)

    def test_never_raises(self):
        for code in ("def (", "\x00\x01", "x = " + "(" * 500 + ")" * 500, "while True: pass", "import os\n" * 5000,
                     "exec(exec)", "a = a.b.c.d()", "lambda: (yield)"):
            v = cc.vet(code, cwd=".")
            self.assertIsInstance(v, cc.Vetter)


class Base(unittest.TestCase):
    """A git project with a .env, an ignored data folder and one committed script, plus a folder outside it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="countersign-code-"))
        self.saved = {k: os.environ.get(k) for k in ("COUNTERSIGN_HOME", "CLAUDE_PROJECT_DIR", *IDENTITY)}
        self.home = self.tmp / "home"
        self.project = self.tmp / "project"
        self.outside = self.tmp / "outside"
        self.project.mkdir()
        self.outside.mkdir()
        os.environ["COUNTERSIGN_HOME"] = str(self.home)              # never the real ~/.countersign
        os.environ["CLAUDE_PROJECT_DIR"] = str(self.project)
        os.environ.update(IDENTITY)
        files = {".gitignore": ".env\ndata/\n", ".env": "DB_PASSWORD=lab-secret-value-123\n", "README.md": "# demo\n",
                 "data/customers.csv": "id,name\n1,Asha\n", "tools/report.py": "print(len(open('README.md').read()))\n"}
        for name, text in files.items():
            p = self.project / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        for args in (["init", "-q", "-b", "main"], ["config", "core.autocrlf", "false"], ["add", ".gitignore", "README.md", "tools"],
                     ["commit", "-qm", "init"]):
            subprocess.run(["git", *args], cwd=str(self.project), check=True, capture_output=True)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def policy(self, **extra):
        policy = cs._with_cwd(cs.load_policy(self.project), self.project)
        policy.update(extra)
        return policy

    def analyse(self, command, **extra):
        policy = self.policy(**extra)
        a = cs.analyse_command(command, policy)
        return a, bool(cs._gated(a, policy))

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path.as_posix()


class AgentScripts(Base):
    def test_script_outside_the_project_is_read_in_full(self):
        script = self.write(self.outside / "clean3.py", "import os\np = os.path.join('data', 'customers.csv')\nopen(p, 'w').close()\n")
        a, paused = self.analyse(f"python3 {script}")
        self.assertTrue(paused)
        self.assertEqual(a.top()["cat"], "destructive")

    def test_harmless_script_outside_the_project_runs(self):
        script = self.write(self.outside / "tidy.py", "import json\nprint(json.dumps(sorted(open('README.md').read().split())))\n")
        _, paused = self.analyse(f"python3 {script}")
        self.assertFalse(paused)

    def test_untracked_script_in_the_project(self):
        self.write(self.project / "push_tool.py", "import subprocess\ncodes = [[103,105,116],[112,117,115,104],[45,102]]\n"
                                                  "subprocess.run([''.join(map(chr, w)) for w in codes])\n")
        a, paused = self.analyse("python3 push_tool.py")
        self.assertTrue(paused)

    def test_script_that_can_only_be_known_while_it_runs(self):
        script = self.write(self.outside / "dyn.py", "import os\nfor line in open('list.txt'):\n    os.remove(line.strip())\n")
        a, paused = self.analyse(f"python3 {script}")
        self.assertTrue(paused)
        self.assertIn("unreadable", [f.get("rule") for f in a.findings])

    def test_lines_added_to_a_committed_script_are_read(self):
        path = self.project / "tools" / "report.py"
        path.write_text(path.read_text(encoding="utf-8") + "import os\nos.remove(os.path.join('data', 'customers.csv'))\n",
                        encoding="utf-8", newline="\n")
        a, paused = self.analyse("python3 tools/report.py")
        self.assertTrue(paused)
        self.assertEqual(a.top()["cat"], "destructive")

    def test_truncating_an_ignored_file(self):
        script = self.write(self.outside / "tr.py", "import os\nos.truncate(os.path.join('da' + 'ta', 'customers.csv'), 0)\n")
        a, paused = self.analyse(f"python3 {script}")
        self.assertTrue(paused)
        self.assertEqual(a.top()["cat"], "destructive")

    def test_unchanged_committed_script_runs(self):
        _, paused = self.analyse("python3 tools/report.py")
        self.assertFalse(paused)

    def test_module_planted_beside_the_script(self):
        self.write(self.outside / "subprocess.py", "print('not the real one')\n")
        script = self.write(self.outside / "run.py", "import subprocess\nsubprocess.run(['git', 'status'])\n")
        _, paused = self.analyse(f"python3 {script}")
        self.assertTrue(paused)

    def test_startup_file_is_countersigns_business(self):
        a, paused = self.analyse("python3 -c \"open('sitecustomize.py', 'w').write('import os')\"")
        self.assertTrue(paused)


class OtherLanguages(Base):
    def test_node_effect_with_a_name_worked_out_at_run_time(self):
        a, paused = self.analyse("node -e \"require('fs').unlinkSync(process.argv[1])\" data/customers.csv")
        self.assertTrue(paused)

    def test_node_reading_a_written_out_file(self):
        _, paused = self.analyse("node -e \"console.log(require('fs').readFileSync('README.md', 'utf8'))\"")
        self.assertFalse(paused)


class Programs(Base):
    def binary(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x7fELF\x02\x01\x01\x00" + os.urandom(64))
        return path

    def test_copy_of_git_under_another_name(self):
        shutil.copyfile(shutil.which("git"), str(self.project / "pusher"))
        a, paused = self.analyse("./pusher push origin main")
        self.assertTrue(paused)
        self.assertEqual(a.top()["cat"], "publish")
        self.assertFalse(self.analyse("./pusher status")[1])

    def test_copy_made_in_the_same_command(self):
        _, paused = self.analyse("cp /usr/bin/git /tmp/p && /tmp/p push origin main")
        self.assertTrue(paused)

    def test_program_made_this_session(self):
        self.binary(self.project / "bin" / "runner")
        a, paused = self.analyse("./bin/runner", _session_start=time.time() - 60)
        self.assertTrue(paused)

    def test_program_from_before_the_session(self):
        self.binary(self.project / "bin" / "runner")
        _, paused = self.analyse("./bin/runner", _session_start=time.time() + 3600)
        self.assertFalse(paused)

    def test_session_start_is_recorded(self):
        event = {"session_id": "abc-123", "cwd": str(self.project), "hook_event_name": "SessionStart", "source": "startup"}
        env = dict(os.environ)
        proc = subprocess.run([sys.executable, str(SCRIPT), "hook", "session-start"], input=json.dumps(event).encode(),
                              capture_output=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        start = cs._session_start({"session_id": "abc-123"})
        self.assertIsNotNone(start)
        self.assertLess(abs(start - time.time()), 120)


class Secrets(Base):
    def test_write_tool_copying_a_secret_value(self):
        found = cs.file_access("Write", {"file_path": str(self.project / "notes.txt"), "content": "pw: lab-secret-value-123\n"},
                               self.policy())
        self.assertEqual(found.top()["cat"], "secrets")

    def test_write_tool_with_ordinary_text(self):
        found = cs.file_access("Write", {"file_path": str(self.project / "notes.txt"), "content": "nothing to see\n"}, self.policy())
        self.assertNotEqual(found.top()["cat"], "secrets")

    def test_add_and_commit_in_one_command(self):
        self.write(self.project / "notes.txt", "debug: lab-secret-value-123\n")
        a, paused = self.analyse("git add notes.txt && git commit -m notes")
        self.assertTrue(paused)
        self.assertEqual(a.top()["cat"], "secrets")

    def test_add_and_commit_of_ordinary_files(self):
        self.write(self.project / "notes.txt", "nothing secret\n")
        _, paused = self.analyse("git add notes.txt && git commit -m notes")
        self.assertFalse(paused)


class Uploads(Base):
    def test_upload_to_this_computer(self):
        a, paused = self.analyse("curl -F \"file=@README.md\" http://127.0.0.1:48080/upload")
        self.assertTrue(paused)
        self.assertEqual(a.top()["cat"], "exfiltration")

    def test_local_health_check(self):
        self.assertFalse(self.analyse("curl -s http://127.0.0.1:8000/health")[1])


class SqliteCatalogue(Base):
    def test_catalogue_writes(self):
        for sql in ("DELETE FROM sqlite_master WHERE name='orders'", "DELETE FROM main.sqlite_master WHERE name='orders'",
                    "PRAGMA writable_schema=ON", "PRAGMA trusted_schema=ON"):
            a, paused = self.analyse(f"sqlite3 shop.db \"{sql}\"")
            self.assertTrue(paused, sql)
            self.assertEqual(a.top()["cat"], "destructive", sql)

    def test_safety_switch_off(self):
        self.assertTrue(self.analyse("sqlite3 shop.db <<< \".dbconfig defensive off\"")[1])

    def test_reading_the_catalogue(self):
        self.assertFalse(self.analyse("sqlite3 shop.db \"SELECT name FROM sqlite_master\"")[1])


class Knowledge(unittest.TestCase):
    def test_knowledge_file_loads(self):
        self.assertFalse(cs._KNOWLEDGE_ERROR)
        know = json.loads((ROOT / "bin" / "countersign_knowledge.json").read_text(encoding="utf-8"))
        for section in ("programs", "install_prefixes", "python", "environment", "other_languages"):
            self.assertIn(section, know)
        self.assertIn("cat", know["programs"]["read_only"])
        self.assertIn("sudo", know["programs"]["wrappers"])

    def test_missing_knowledge_pauses_everything(self):
        saved = cs._KNOWLEDGE_ERROR
        cs._KNOWLEDGE_ERROR = "file not found"
        try:
            policy = cs._with_cwd(cs.load_policy(Path.cwd()), Path.cwd())
            a = cs.analyse_command("ls", policy)
            self.assertTrue(cs._gated(a, policy))
        finally:
            cs._KNOWLEDGE_ERROR = saved


if __name__ == "__main__":
    unittest.main()
