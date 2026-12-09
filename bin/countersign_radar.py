"""Countersign radar: which open pull requests will clash, including clashes git can't see.

Every open pull request is dry-run against its target branch and against every other pull request into the same
branch with `git merge-tree`, in a sandbox: new objects go to a temporary folder, fetches update no refs and no
FETCH_HEAD, so the radar writes nothing into the repository. On top of the text conflicts git reports, checkers
look at the merged result for clashes that leave no conflict but break the branch once both land:

  alembic     two Alembic heads                       django      two latest migrations in one app
  flyway      duplicate Flyway versions, interleaving   prisma      migrations generated without each other's change
  sqlnumbers  two SQL files with the same number       protobuf    one field number used twice, or a reserved one
  openapi     one operationId twice, or a path/schema defined twice
  lockfiles   a lockfile out of step with its manifest, or hand-merged from two sides

A clash is reported only when it appears in the combined result and in neither pull request alone (and a pull
request that breaks its target on its own is reported on its own). Standard library only; git 2.38 or later.
"""
from __future__ import annotations

import datetime as _dt
import fnmatch
import html
import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import countersign as cs
import countersign_git as cg

SEVERITY = {"breaks": 0, "conflict": 1, "check": 2}
SAY = {"breaks": "BREAKS", "conflict": "CONFLICT", "check": "CHECK"}


# ═════════════════════════════════════════════════════════════════ the sandbox ══

class Sandbox:
    """git against a repository with every new object kept in a temporary folder (the repository's own objects
    are read through git's alternates), so nothing is written into the repository."""

    def __init__(self, repo: Path):
        self.repo = repo
        objects = Path(cg.git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", timeout=10).strip())
        self.tmp = Path(tempfile.mkdtemp(prefix="cs-radar-"))
        (self.tmp / "objects" / "pack").mkdir(parents=True)
        (self.tmp / "objects" / "info").mkdir()
        self.env = dict(cg.BOT, GIT_OBJECT_DIRECTORY=str(self.tmp / "objects"), GIT_ALTERNATE_OBJECT_DIRECTORIES=str(objects))
        self.cfg = ["-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "fetch.writeCommitGraph=false"]
        self.reader = None

    def run(self, *args, data: bytes | None = None, timeout: float = 300.0):
        return cg.run(self.repo, [*self.cfg, *args], env=self.env, data=data, timeout=timeout)

    def git(self, *args, timeout: float = 300.0) -> str:
        code, out, err = self.run(*args, timeout=timeout)
        if code != 0:
            raise cg.GitError((err.strip() or out.strip() or f"git {args[0]} failed")[:800])
        return out

    def fetch(self, remote: str, refs: list) -> None:
        for i in range(0, len(refs), 150):
            code, _, err = self.run("fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--quiet", remote, *refs[i:i + 150],
                                    timeout=900)
            if code != 0:
                raise cg.GitError(f"Couldn't fetch the pull requests from `{remote}`: {err.strip()[:400]}")

    def blob(self, tree: str, path: str) -> bytes | None:
        if self.reader is None:
            full = dict(os.environ, **self.env)
            self.reader = subprocess.Popen(["git", *self.cfg, "cat-file", "--batch"], cwd=str(self.repo), env=full,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.reader.stdin.write(f"{tree}:{path}\n".encode("utf-8"))
        self.reader.stdin.flush()
        header = self.reader.stdout.readline().decode("utf-8", "replace").split()
        if len(header) != 3:
            return None
        size = int(header[2])
        data = self.reader.stdout.read(size)
        self.reader.stdout.read(1)
        if size > 5_000_000:
            return None                                # checkers read source files, not 5 MB blobs (and never parse giant ones)
        return data if header[1] == "blob" else None

    def close(self) -> None:
        if self.reader:
            try:
                self.reader.stdin.close()
                self.reader.wait(timeout=10)
            except Exception:
                self.reader.kill()
            finally:
                self.reader.stdout.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class View:
    """The files of one tree (a branch, or a dry-run merge), read on demand."""

    def __init__(self, box: Sandbox, tree: str):
        self.box, self.tree, self._ls = box, tree, {}

    def files(self, spec: str) -> list:
        if spec not in self._ls:
            code, out, _ = self.box.run("ls-tree", "-r", "-z", "--name-only", self.tree, "--", spec or ".", timeout=60)
            self._ls[spec] = [p for p in out.split("\0") if p] if code == 0 else []
        return self._ls[spec]

    def text(self, path: str) -> str | None:
        data = self.box.blob(self.tree, path)
        return None if data is None else data.decode("utf-8", "replace")


def problem(group: str, text: str, fix_pair: str, fix_one: str, paths: list, severity: str = "breaks", key: str | None = None) -> dict:
    return {"group": group, "key": key or group, "text": text, "fix_pair": fix_pair, "fix_one": fix_one, "paths": paths, "severity": severity}


def _folder(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _ticks(items, limit: int = 4) -> str:
    items = ["`" + str(x) + "`" for x in items]
    if len(items) > limit:
        return ", ".join(items[:limit]) + f" and {len(items) - limit} more"
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


# ═══════════════════════════════════════════════════════════════════ checkers ══

class Checker:
    name = ""
    title = ""

    def relevant(self, path: str) -> bool:
        return False

    def scope(self, paths: list) -> set:
        return {_folder(p) for p in paths if self.relevant(p)}

    def problems(self, view: View, scope: set) -> list:
        return []

    def pair(self, ctx: dict) -> list:
        return []


class Alembic(Checker):
    name, title = "alembic", "Alembic migrations"
    REV = re.compile(r"^revision\s*(?::[^=\n]+)?=\s*['\"]([^'\"]+)['\"]", re.M)
    DOWN = re.compile(r"^down_revision\s*(?::[^=\n]+)?=\s*(.+)$", re.M)

    def relevant(self, path):
        return path.endswith(".py") and "/versions/" in "/" + path

    def problems(self, view, scope):
        out = []
        for folder in sorted(scope):
            revs, dupes = {}, []
            for path in view.files(folder):
                if not path.endswith(".py"):
                    continue
                text = view.text(path) or ""
                m = self.REV.search(text)
                if not m:
                    continue
                d = self.DOWN.search(text)
                downs = set(re.findall(r"['\"]([^'\"]+)['\"]", d.group(1))) if d else set()
                if m.group(1) in revs:
                    dupes.append((m.group(1), revs[m.group(1)][0], path))
                revs[m.group(1)] = (path, downs)
            pointed = set().union(*[d for _, d in revs.values()]) if revs else set()
            heads = sorted(r for r in revs if r not in pointed)
            if len(heads) > 1:
                parents = sorted(set().union(*[revs[h][1] for h in heads]))
                after = (f", {'both' if len(heads) == 2 else 'all'} after `{parents[0]}`") if len(parents) == 1 else ""
                out.append(problem(f"alembic-heads:{folder}", f"{len(heads)} Alembic heads in `{folder}` ({_ticks(heads)}{after})",
                                   "Whoever lands second points their migration's `down_revision` at the other one's revision "
                                   "(or adds a merge revision with `alembic merge heads`).",
                                   "Before it lands, point its migration's `down_revision` at the current head of the target branch "
                                   "(or add a merge revision with `alembic merge heads`).",
                                   [revs[h][0] for h in heads], key=f"alembic-heads:{folder}:{','.join(heads)}"))
            for rev, first, second in dupes:
                out.append(problem(f"alembic-dup:{folder}:{rev}", f"two Alembic migrations with the revision id `{rev}` (`{first}`, `{second}`)",
                                   "Whoever lands second gives theirs a new revision id.", "Give its migration a new revision id.",
                                   [first, second]))
        return out


class Django(Checker):
    name, title = "django", "Django migrations"
    MIG = re.compile(r"(^|/)migrations/(\d{4}_\w+)\.py$")
    DEP = re.compile(r"\(\s*['\"]([\w.]+)['\"]\s*,\s*['\"](\w+)['\"]\s*\)")

    def relevant(self, path):
        return bool(self.MIG.search(path))

    @staticmethod
    def _block(text: str, name: str) -> str:
        m = re.search(r"^\s*" + name + r"\s*=\s*\[", text, re.M)
        if not m:
            return ""
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"[": 1, "]": -1}.get(text[i], 0)
            i += 1
        return text[m.end(): i]

    def problems(self, view, scope):
        out = []
        for folder in sorted(scope):
            app = folder.rsplit("/", 2)[-2] if "/" in folder else ""
            nodes, replaces = {}, {}
            for path in view.files(folder):
                m = self.MIG.search(path)
                if not m or _folder(path) != folder:
                    continue
                text = view.text(path) or ""
                nodes[m.group(2)] = {d[1] for d in self.DEP.findall(self._block(text, "dependencies")) if d[0] == app}, path
                rep = {d[1] for d in self.DEP.findall(self._block(text, "replaces")) if d[0] == app}
                if rep:
                    replaces[m.group(2)] = rep
            pointed = set().union(*[deps for deps, _ in nodes.values()]) if nodes else set()
            for squash, rep in replaces.items():
                if rep & pointed:
                    pointed.add(squash)
            replaced = set().union(*replaces.values()) if replaces else set()
            leaves = sorted(n for n in nodes if n not in pointed and n not in replaced)
            if len(leaves) > 1:
                out.append(problem(f"django-leaves:{folder}",
                                   f"two latest migrations for the Django app `{app}` ({_ticks(leaves)}): Django refuses to migrate "
                                   "(\"Conflicting migrations detected\")",
                                   "Whoever lands second runs `python manage.py makemigrations --merge`, or renumbers theirs to follow "
                                   "the other and updates its `dependencies`.",
                                   "Before it lands, make its migration depend on the latest one on the target branch "
                                   "(or run `python manage.py makemigrations --merge`).",
                                   [nodes[n][1] for n in leaves], key=f"django-leaves:{folder}:{','.join(leaves)}"))
        return out


def _version(text: str) -> tuple:
    parts = [int(x) for x in re.split(r"[._]", text) if x.isdigit()]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _vtext(v: tuple) -> str:
    return ".".join(str(x) for x in v)


class Flyway(Checker):
    name, title = "flyway", "Flyway migrations"
    VER = re.compile(r"(?:^|/)V(\d+(?:[._]\d+)*)__[^/]*\.(sql|java|kt|py|scala|groovy)$")

    def relevant(self, path):
        return bool(self.VER.search(path))

    def _versions(self, view, folder):
        found = {}
        for path in view.files(folder):
            m = self.VER.search(path)
            if m:
                found.setdefault(_version(m.group(1)), []).append(path)
        return found

    def problems(self, view, scope):
        out = []
        for folder in sorted(scope):
            versions = self._versions(view, folder)
            top = max(versions) if versions else (0,)
            for v, paths in sorted(versions.items()):
                if len(paths) > 1:
                    nxt = _vtext((top[0] + 1,))
                    out.append(problem(f"flyway-dup:{folder}:{_vtext(v)}", f"two Flyway migrations with version {_vtext(v)} ({_ticks(paths)}): "
                                       "Flyway refuses to run", f"Whoever lands second renumbers theirs to V{nxt}.",
                                       f"Before it lands, renumber its migration to V{nxt}.", paths))
        return out

    def pair(self, ctx):
        added = {}
        for side in ("a", "b"):
            added[side] = sorted({_version(m.group(1)) for p in ctx[side + "_files"] for m in [self.VER.search(p)] if m})
        if not added["a"] or not added["b"] or set(added["a"]) & set(added["b"]):
            return []
        A, B = ctx["a_id"], ctx["b_id"]
        return [problem(f"flyway-order:{ctx['base_name']}", f"migrations from both: {A} adds V{_vtext(max(added['a']))}, {B} adds "
                        f"V{_vtext(max(added['b']))}. Whichever deploys second must have the higher version, or Flyway refuses it as "
                        "out of order (unless `outOfOrder` is on)",
                        "Whoever lands second checks theirs has the highest version and renumbers it if not.", "", [], "check")]


class Prisma(Checker):
    name, title = "prisma", "Prisma migrations"
    MIG = re.compile(r"(^|/)migrations/(\d{14})_[^/]+/migration\.sql$")

    def relevant(self, path):
        return bool(self.MIG.search(path)) or path.endswith("schema.prisma")

    def scope(self, paths):
        return set()

    def pair(self, ctx):
        mig = {s: sorted({m.group(0).strip("/").split("/")[-2] for p in ctx[s + "_files"] for m in [self.MIG.search(p)] if m}) for s in ("a", "b")}
        schema = {s: any(p.endswith("schema.prisma") for p in ctx[s + "_files"]) for s in ("a", "b")}
        if not (mig["a"] and mig["b"] and schema["a"] and schema["b"]):
            return []
        return [problem(f"prisma:{ctx['base_name']}", f"Prisma migrations from both ({_ticks(mig['a'] + mig['b'])}), each made without the "
                        "other's schema change",
                        "Whoever lands second runs `prisma migrate dev` after merging: it adds a migration if the merged schema and the "
                        "migrations drifted apart.", "", [], "check")]


class SqlNumbers(Checker):
    name, title = "sqlnumbers", "numbered SQL files"
    NUM = re.compile(r"(?:^|/)(\d{1,6})[_\-.][^/]*\.sql$", re.I)
    DIRS = {"migrations", "migration", "migrate", "sql", "db", "database", "schema", "schemas", "patches", "updates", "upgrades",
            "changes", "deltas", "changesets"}

    def relevant(self, path):
        parts = path.lower().split("/")
        return bool(self.NUM.search(path)) and any(p in self.DIRS for p in parts[:-1])

    def problems(self, view, scope):
        out = []
        for folder in sorted(scope):
            found = {}
            for path in view.files(folder):
                m = self.NUM.search(path)
                if m and _folder(path) == folder:
                    found.setdefault(int(m.group(1)), []).append(path)
            top = max(found) if found else 0
            for n, paths in sorted(found.items()):
                if len(paths) > 1:
                    width = len(self.NUM.search(paths[0]).group(1))
                    nxt = str(top + 1).zfill(width)
                    out.append(problem(f"sqlnum:{folder}:{n}", f"two SQL files numbered {str(n).zfill(width)} in `{folder}` ({_ticks(paths)})",
                                       f"Whoever lands second renumbers theirs to {nxt}.", f"Before it lands, renumber its file to {nxt}.", paths))
        return out


def parse_proto(text: str) -> tuple:
    """(messages, enums): message -> {"fields": [(name, number)], "reserved": [(lo, hi)], "names": set},
    enum -> {"values": [(name, number)], "alias": bool}."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    stack, messages, enums, pos = [], {}, {}, 0
    for m in re.finditer(r"[{};]", text):
        chunk = text[pos:m.start()].strip()
        pos = m.end()
        if m.group() == "{":
            head = re.search(r"\b(message|enum|oneof|service|extend)\s+([\w.]+)\s*$", chunk)
            kind, name = (head.group(1), head.group(2)) if head else ("other", "")
            stack.append((kind, name))
            qual = ".".join(n for k, n in stack if k in ("message", "enum"))
            if kind == "message":
                messages.setdefault(qual, {"fields": [], "reserved": [], "names": set()})
            elif kind == "enum":
                enums.setdefault(qual, {"values": [], "alias": False})
            continue
        if m.group() == "}":
            if stack:
                stack.pop()
            continue
        if not stack or not chunk:
            continue
        kind = stack[-1][0]
        owner = [n for k, n in stack if k in ("message", "enum")]
        if kind == "enum":
            q = ".".join(owner)
            if re.match(r"option\s+allow_alias\s*=\s*true", chunk):
                enums[q]["alias"] = True
            v = re.match(r"(\w+)\s*=\s*(-?\d+)", chunk)
            if v and not chunk.startswith(("option", "reserved")):
                enums[q]["values"].append((v.group(1), int(v.group(2))))
        elif kind in ("message", "oneof"):
            q = ".".join(n for k, n in stack if k == "message")
            if q not in messages:
                continue
            if chunk.startswith("reserved"):
                for lo, hi in re.findall(r"(\d+)(?:\s+to\s+(\d+|max))?", chunk):
                    messages[q]["reserved"].append((int(lo), 536870911 if hi == "max" else int(hi or lo)))
                messages[q]["names"] |= set(re.findall(r"\"(\w+)\"", chunk))
            elif not chunk.startswith(("option", "extensions", "import", "package", "syntax", "edition")):
                f = re.match(r"(?:(?:repeated|optional|required)\s+)?(map\s*<[^>]*>|[\w.]+)\s+(\w+)\s*=\s*(\d+)", chunk)
                if f:
                    messages[q]["fields"].append((f.group(2), int(f.group(3))))
    return messages, enums


class Protobuf(Checker):
    name, title = "protobuf", "protobuf field numbers"

    def relevant(self, path):
        return path.endswith(".proto")

    def scope(self, paths):
        return {p for p in paths if self.relevant(p)}

    def problems(self, view, scope):
        out = []
        for path in sorted(scope):
            text = view.text(path)
            if text is None:
                continue
            messages, enums = parse_proto(text)
            for msg, info in messages.items():
                used = [n for _, n in info["fields"]] + [n for lo, hi in info["reserved"] if hi - lo < 1000 for n in range(lo, hi + 1)]
                nxt = max(used + [0]) + 1
                by_num = {}
                for name, num in info["fields"]:
                    by_num.setdefault(num, []).append(name)
                for num, names in sorted(by_num.items()):
                    if len(names) > 1:
                        out.append(problem(f"proto-num:{path}:{msg}:{num}", f"field number {num} given to both {_ticks(names)} in `{msg}` (`{path}`)",
                                           f"Whoever lands second moves theirs to {nxt}.", f"Before it lands, move it to {nxt}.", [path]))
                for name, num in info["fields"]:
                    if any(lo <= num <= hi for lo, hi in info["reserved"]):
                        out.append(problem(f"proto-reserved:{path}:{msg}:{num}", f"`{msg}.{name}` on field number {num}, which is reserved "
                                           f"(it belonged to a removed field; `{path}`)", f"Whoever lands second uses {nxt} instead.",
                                           f"Use {nxt} instead.", [path]))
                    if name in info["names"]:
                        out.append(problem(f"proto-rname:{path}:{msg}:{name}", f"`{msg}.{name}`, a reserved field name (`{path}`)",
                                           "Whoever lands second picks another name.", "Pick another name.", [path]))
                names = [n for n, _ in info["fields"]]
                for name in sorted({n for n in names if names.count(n) > 1}):
                    out.append(problem(f"proto-name:{path}:{msg}:{name}", f"two fields named `{name}` in `{msg}` (`{path}`)",
                                       "Whoever lands second renames theirs.", "Rename it.", [path]))
            for enum, info in enums.items():
                if info["alias"]:
                    continue
                by_num = {}
                for name, num in info["values"]:
                    by_num.setdefault(num, []).append(name)
                for num, names in sorted(by_num.items()):
                    if len(names) > 1:
                        nxt = max(n for _, n in info["values"]) + 1
                        out.append(problem(f"proto-enum:{path}:{enum}:{num}", f"the value {num} given to both {_ticks(names)} in the enum `{enum}` (`{path}`)",
                                           f"Whoever lands second moves theirs to {nxt}.", f"Before it lands, move it to {nxt}.", [path]))
        return out


_YAML_KEY = re.compile(r"""^("(?:[^"\\]|\\.)*"|'[^']*'|[^\s#'"\-][^#]*?|-[^\s][^#]*?)\s*:(?:\s+(.*))?$""")


def yaml_keys(text: str) -> tuple:
    """(duplicate key paths, [(operationId, path)]) from a YAML document, by indentation."""
    stack, seen, dups, opids, block, item = [], {}, [], [], None, 0
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#") or len(raw) > 2000:
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if block is not None:
            if indent > block:
                continue
            block = None
        line = raw.strip()
        while line == "-" or line.startswith("- "):
            item += 1
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, f"[{item}]"))
            rest = line[1:].lstrip()
            indent += len(line) - len(rest)
            line = rest
        if not line:
            continue
        m = _YAML_KEY.match(line)
        if not m:
            continue
        key = m.group(1).strip().strip("'\"")
        value = re.split(r"\s+#", (m.group(2) or "").strip(), 1)[0].strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = tuple(seg for _, seg in stack) + (key,)
        if path in seen:
            dups.append(path)
        seen[path] = True
        if key == "operationId" and value:
            opids.append((value.strip("'\""), path[:-1]))
        if value.startswith(("|", ">")):
            block = indent
        stack.append((indent, key))
    return dups, opids


def json_keys(text: str) -> tuple:
    dups = []

    def hook(pairs):
        seen = set()
        for k, _ in pairs:
            if k in seen:
                dups.append((k,))
            seen.add(k)
        return dict(pairs)

    data = json.loads(text, object_pairs_hook=hook)
    opids = []
    for route, methods in ((data or {}).get("paths") or {}).items() if isinstance(data, dict) else []:
        for method, op in (methods or {}).items() if isinstance(methods, dict) else []:
            if isinstance(op, dict) and op.get("operationId"):
                opids.append((op["operationId"], ("paths", route, method)))
    return dups, opids


def _operation(path: tuple) -> str:
    if "paths" in path:
        i = path.index("paths")
        rest = [p for p in path[i + 1:] if not p.startswith("[")]
        if len(rest) >= 2:
            return f"{rest[1].upper()} {rest[0]}"
        if rest:
            return rest[0]
    return "/".join(p for p in path if not p.startswith("["))


class OpenAPI(Checker):
    name, title = "openapi", "OpenAPI contracts"

    def relevant(self, path):
        low = path.lower()
        return low.endswith((".yaml", ".yml", ".json")) and bool(re.search(r"(openapi|swagger)", low))

    def scope(self, paths):
        return {p for p in paths if self.relevant(p)}

    def problems(self, view, scope):
        out = []
        for path in sorted(scope):
            text = view.text(path)
            if not text:
                continue
            try:
                dups, opids = json_keys(text) if path.lower().endswith(".json") else yaml_keys(text)
            except ValueError:
                continue
            for dup in sorted(set(dups)):
                where = _operation(dup) if "paths" in dup else "/".join(p for p in dup if not p.startswith("["))
                out.append(problem(f"openapi-dup:{path}:{'/'.join(dup)}", f"`{where}` defined twice in `{path}` (the second silently replaces "
                                   "the first)", "Whoever lands second merges their definition into the other one.",
                                   "Before it lands, merge its definition into the existing one.", [path]))
            by_id = {}
            for opid, at in opids:
                by_id.setdefault(opid, []).append(_operation(at))
            for opid, ops in sorted(by_id.items()):
                if len(ops) > 1:
                    out.append(problem(f"openapi-opid:{path}:{opid}", f"the operationId `{opid}` on both {_ticks(ops)} in `{path}` (generated "
                                       "clients need unique names)", "Whoever lands second renames theirs.",
                                       "Before it lands, rename its operationId.", [path]))
        return out


LOCK_COMMANDS = {name: command for name, (_, command) in cg.LOCKFILES.items()}
LOCK_COMMANDS.update({"go.sum": "go mod tidy", "bun.lock": "bun install"})
MANIFESTS = {"package.json", "composer.json", "pyproject.toml", "Pipfile", "Cargo.toml", "Gemfile", "go.mod"}


class Lockfiles(Checker):
    name, title = "lockfiles", "lockfiles"

    def relevant(self, path):
        name = path.rsplit("/", 1)[-1]
        return name in LOCK_COMMANDS or name in MANIFESTS

    def scope(self, paths):
        out = set()
        for p in paths:
            if self.relevant(p):
                folder = _folder(p)
                for name in ("package.json", "package-lock.json", "yarn.lock", "Cargo.toml", "Cargo.lock"):
                    out.add(f"{folder}/{name}" if folder else name)
        return out

    def problems(self, view, scope):
        out = []
        folders = sorted({_folder(p) for p in scope})
        for folder in folders:
            at = lambda name: f"{folder}/{name}" if folder else name
            pkg_text = view.text(at("package.json")) if at("package.json") in scope else None
            if pkg_text:
                try:
                    pkg = json.loads(pkg_text)
                except ValueError:
                    pkg = None
                if isinstance(pkg, dict):
                    out += self._npm(view, at, pkg) + self._yarn(view, at, pkg)
            out += self._cargo(view, at, scope)
        return out

    @staticmethod
    def _deps(pkg: dict, keys=("dependencies", "devDependencies", "optionalDependencies")) -> dict:
        deps = {}
        for k in keys:
            if isinstance(pkg.get(k), dict):
                deps.update(pkg[k])
        return deps

    def _npm(self, view, at, pkg):
        text = view.text(at("package-lock.json"))
        if not text:
            return []
        try:
            lock = json.loads(text)
        except ValueError:
            return [problem(f"npm-broken:{at('package-lock.json')}", f"`{at('package-lock.json')}` that isn't valid JSON",
                            "Whoever lands second regenerates it (`npm install`).", "Regenerate it (`npm install`).", [at("package-lock.json")])]
        deps = self._deps(pkg)
        if lock.get("lockfileVersion", 1) >= 2 and isinstance(lock.get("packages"), dict):
            root = lock["packages"].get("", {})
            locked = self._deps(root)
            off = sorted(d for d in deps if locked.get(d) != deps[d])
        else:
            off = sorted(d for d in deps if d not in (lock.get("dependencies") or {}))
        if not off:
            return []
        return [problem(f"npm-sync:{at('package-lock.json')}", f"`{at('package-lock.json')}` out of step with `{at('package.json')}` "
                        f"({_ticks(off)}): `npm ci` refuses to install", "Whoever lands second runs `npm install` and commits the lockfile it makes.",
                        "Before it lands, run `npm install` and commit the lockfile it makes.", [at("package-lock.json")],
                        key=f"npm-sync:{at('package-lock.json')}:{','.join(off)}")]

    def _yarn(self, view, at, pkg):
        text = view.text(at("yarn.lock"))
        if not text or "__metadata:" in text:
            return []                                  # Yarn 2+ lockfiles name entries differently
        entries = set()
        for line in text.splitlines():
            if line and not line[0].isspace() and not line.startswith("#") and line.rstrip().endswith(":"):
                for part in line.rstrip()[:-1].split(","):
                    entries.add(part.strip().strip('"'))
        deps = self._deps(pkg)
        off = sorted(d for d, spec in deps.items() if f"{d}@{spec}" not in entries)
        if not off:
            return []
        return [problem(f"yarn-sync:{at('yarn.lock')}", f"`{at('yarn.lock')}` out of step with `{at('package.json')}` ({_ticks(off)})",
                        "Whoever lands second runs `yarn install` and commits the lockfile it makes.",
                        "Before it lands, run `yarn install` and commit the lockfile.", [at("yarn.lock")],
                        key=f"yarn-sync:{at('yarn.lock')}:{','.join(off)}")]

    def _cargo(self, view, at, scope):
        try:
            import tomllib
        except ImportError:
            return []
        if at("Cargo.toml") not in scope:
            return []
        manifest, lock = view.text(at("Cargo.toml")), view.text(at("Cargo.lock"))
        if not manifest or not lock:
            return []
        try:
            man, lk = tomllib.loads(manifest), tomllib.loads(lock)
        except Exception:
            return []
        names = set()
        tables = [man.get(k) for k in ("dependencies", "dev-dependencies", "build-dependencies")]
        tables += [t.get(k) for t in (man.get("target") or {}).values() if isinstance(t, dict) for k in ("dependencies", "dev-dependencies", "build-dependencies")]
        for table in tables:
            for name, spec in (table or {}).items():
                names.add(spec.get("package", name) if isinstance(spec, dict) else name)
        locked = {p.get("name") for p in lk.get("package") or []}
        off = sorted(n for n in names if n not in locked)
        if not off:
            return []
        return [problem(f"cargo-sync:{at('Cargo.lock')}", f"`{at('Cargo.lock')}` missing {_ticks(off)} from `{at('Cargo.toml')}`",
                        "Whoever lands second runs `cargo metadata` (or a build) and commits the updated Cargo.lock.",
                        "Before it lands, run a build and commit the updated Cargo.lock.", [at("Cargo.lock")],
                        key=f"cargo-sync:{at('Cargo.lock')}:{','.join(off)}")]

    def pair(self, ctx):
        locks = sorted(p for p in set(ctx["a_files"]) & set(ctx["b_files"]) if p.rsplit("/", 1)[-1] in LOCK_COMMANDS)
        out = []
        for lock in locks:
            command = LOCK_COMMANDS[lock.rsplit("/", 1)[-1]]
            out.append(problem(f"lock-both:{lock}", f"changes to `{lock}` from both: git can merge the text, but the result was never "
                               "made by the package manager", f"Whoever lands second regenerates it after merging (`{command}`); "
                               "`countersign resolve --regenerate` does it.", "", [lock], "check"))
        return out


CHECKERS = [Alembic(), Django(), Flyway(), Prisma(), SqlNumbers(), Protobuf(), OpenAPI(), Lockfiles()]


# ═══════════════════════════════════════════════════════════════ pull requests ══

def _branch_prs(repo: Path, remote: str, patterns: list, base: str) -> list:
    refs = []
    for pattern in patterns:
        if pattern.startswith("refs/"):
            refs.append(pattern)
        else:
            refs += [f"refs/heads/{pattern}", f"refs/remotes/{pattern}", f"refs/remotes/{remote}/{pattern}"]
    out = cg.ok(repo, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(authorname)%00%(subject)", *refs, timeout=30) or ""
    prs, seen = [], set()
    for line in out.splitlines():
        ref, sha, author, subject = (line.split("\0") + ["", "", "", ""])[:4]
        name = cg.short(ref)
        if name.endswith("/HEAD") or name in (base, f"{remote}/{base}") or sha in seen:
            continue
        seen.add(sha)
        prs.append({"number": None, "id": name, "title": subject, "author": author, "head": name, "base": base, "sha": sha,
                    "url": "", "draft": False, "fetch": None})
    return prs


def discover(repo: Path, box: Sandbox, remote: str, source: str, base: str | None, branches: list | None,
             since_days: int, fetch: bool) -> tuple:
    """(pull requests with their head commit, {base branch: tip commit}, where they came from, notes)."""
    notes = []
    if branches:
        base = base or next((b for b in cg.TRUNKS if cg.ok(repo, "rev-parse", "-q", "--verify", b)), "main")
        tip = cg.ok(repo, "rev-parse", "-q", "--verify", base + "^{commit}")
        if not tip:
            raise cg.GitError(f"There's no branch `{base}` here; give the target with --base.")
        return _branch_prs(repo, remote, branches, base), {base: tip}, "branches", notes
    prs, how = cg.list_prs(repo, remote, source, base)
    if how == "refs":
        notes.append("Pull requests read from the remote's refs (no signed-in gh/glab/az): titles and authors come from the commits, "
                     "and pull requests closed without merging may show up.")
    remote_refs, _ = cg.remote_heads(repo, remote) if fetch else ({}, None)
    bases = sorted({p["base"] for p in prs if p.get("base")})
    if fetch:
        box.fetch(remote, [p["fetch"] for p in prs if p.get("fetch")] + [f"refs/heads/{b}" for b in bases])
        tips = {b: remote_refs.get(f"refs/heads/{b}") for b in bases}
    else:
        tips = {b: cg.ok(repo, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/{b}") for b in bases}
    for p in prs:
        sha = remote_refs.get(p["fetch"]) or p.get("sha")
        if p.get("via_merge_ref") and sha:
            head = box.run("rev-parse", "-q", "--verify", f"{sha}^2")[1].strip()
            target = box.run("rev-parse", "-q", "--verify", f"{sha}^1")[1].strip()
            named = next((cg.short(r) for r, s in remote_refs.items() if r.startswith("refs/heads/") and s == target), None)
            sha = head or sha
            if named:
                p["base"] = named
                tips.setdefault(named, remote_refs.get(f"refs/heads/{named}"))
        p["sha"] = sha
    kept = []
    for p in prs:
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(p.get("sha") or "")) or box.run("cat-file", "-e", f"{p['sha']}^{{commit}}")[0] != 0:
            notes.append(f"{p['id']}: its commits couldn't be fetched; skipped.")
            continue
        meta = box.run("log", "-1", "--format=%an%x00%s%x00%ct", p["sha"])[1].strip().split("\0")
        if len(meta) == 3:
            p["author"] = p.get("author") or meta[0]
            p["title"] = p.get("title") or meta[1]
            if how == "refs" and since_days and time.time() - int(meta[2] or 0) > since_days * 86400:
                continue
        kept.append(p)
    return kept, tips, how, notes


# ═══════════════════════════════════════════════════════════════════ the scan ══

def _merge(box: Sandbox, a: str, b: str) -> tuple:
    """(tree, conflicted files) of merging b into a; raises when git can't."""
    code, out, err = box.run("merge-tree", "--write-tree", "--name-only", "--no-messages", a, b)
    lines = [l for l in out.splitlines() if l.strip()]
    if code not in (0, 1) or not lines:
        raise cg.GitError(f"`git merge-tree` failed: {err.strip()[:300]}")
    return lines[0], (lines[1:] if code == 1 else [])


def _problems(cache: dict, checkers: list, view: View, scope: dict) -> dict:
    """Problems in one tree, keyed by group, for the checkers' scopes."""
    found = {}
    for checker in checkers:
        sc = scope.get(checker.name) or set()
        if not sc:
            continue
        key = (checker.name, view.tree, tuple(sorted(sc)))
        if key not in cache:
            try:
                cache[key] = checker.problems(view, sc)
            except Exception as err:
                cs.log_error(f"radar {checker.name}", err)
                cache[key] = []
        for p in cache[key]:
            found.setdefault(p["group"], dict(p, checker=checker.name))
    return found


def scan(repo: Path, remote: str = "origin", source: str = "auto", base: str | None = None, branches: list | None = None,
         checks: list | None = None, since_days: int = 90, fetch: bool = True) -> dict:
    if cg.version() < (2, 38):
        raise cg.GitError("The radar needs git 2.38 or later (for `git merge-tree --write-tree`).")
    if (cg.ok(repo, "rev-parse", "--is-shallow-repository") or "") == "true":
        raise cg.GitError("This is a shallow clone, so merge bases are missing. Fetch the full history first "
                          "(`git fetch --unshallow`, or `fetch-depth: 0` in actions/checkout).")
    checkers = [c for c in CHECKERS if not checks or c.name in checks]
    started = time.time()
    box = Sandbox(repo)
    try:
        prs, tips, how, notes = discover(repo, box, remote, source, base, branches, since_days, fetch)
        findings, groups, pairs_checked, pairs_skipped = [], {}, 0, 0
        cache = {}
        for p in prs:
            groups.setdefault(p["base"], []).append(p)
        result_prs = []
        for base_name, group in sorted(groups.items()):
            tip = tips.get(base_name)
            if not tip:
                notes.append(f"Couldn't find `{base_name}`, the target of {_ticks([p['id'] for p in group])}; skipped them.")
                continue
            base_tree = box.git("rev-parse", f"{tip}^{{tree}}").strip()
            base_view = View(box, base_tree)
            live = []
            for p in group:
                if cg.is_ancestor(repo, p["sha"], tip, env=box.env):
                    continue                                   # already merged
                code, out, _ = box.run("diff", "--name-only", "-z", f"{tip}...{p['sha']}")
                p["files"] = [f for f in out.split("\0") if f] if code == 0 else []
                p["kinds"] = {c.name for c in checkers if any(c.relevant(f) for f in p["files"])}
                try:                                           # one odd pull request (no shared history…) must not stop the rest
                    p["tree"], p["conflicts"] = _merge(box, tip, p["sha"])
                    p["view"] = View(box, p["tree"])
                    if not p["conflicts"]:
                        p["commit"] = box.git("commit-tree", p["tree"], "-p", tip, "-p", p["sha"], "-m", "countersign radar").strip()
                except cg.GitError as err:
                    notes.append(f"{p['id']}: couldn't be merged with `{base_name}` even as a dry run ({str(err)[:120]}); skipped.")
                    continue
                live.append(p)
                result_prs.append({k: p.get(k) for k in ("id", "number", "title", "author", "head", "base", "sha", "url", "draft")})
            for p in live:
                if p["conflicts"]:
                    findings.append({"severity": "conflict", "base": base_name, "prs": [p["id"]], "files": p["conflicts"][:20],
                                     "text": f"{p['id']} already conflicts with `{base_name}` in {_ticks(p['conflicts'])}.",
                                     "fix": f"{p['id']}'s author merges `{base_name}` in and settles them."})
                    continue
                scope = {c.name: c.scope(p["files"]) for c in checkers if c.name in p["kinds"]}
                before = _problems(cache, checkers, base_view, scope)
                after = _problems(cache, checkers, p["view"], scope)
                for g, prob in after.items():
                    if g not in before:
                        findings.append({"severity": prob["severity"], "base": base_name, "prs": [p["id"]], "checker": prob["checker"],
                                         "files": prob["paths"], "text": f"{p['id']} will leave `{base_name}` with {prob['text']} once it lands.",
                                         "fix": prob["fix_one"]})
            for a, b in itertools.combinations(live, 2):
                overlap = sorted(set(a["files"]) & set(b["files"]))
                kinds = a["kinds"] & b["kinds"]
                if not overlap and not kinds:
                    pairs_skipped += 1
                    continue
                pairs_checked += 1
                try:
                    if a["conflicts"] or b["conflicts"]:
                        _, both = _merge(box, a["sha"], b["sha"])
                        if both:
                            findings.append({"severity": "conflict", "base": base_name, "prs": [a["id"], b["id"]], "files": both[:20],
                                             "text": f"{a['id']} and {b['id']} change the same lines in {_ticks(both)}.",
                                             "fix": "Whoever lands second settles them (or the two agree on one version first)."})
                        continue
                    tree, both = _merge(box, a["commit"], b["sha"])
                except cg.GitError as err:
                    notes.append(f"{a['id']} and {b['id']}: couldn't be merged together even as a dry run ({str(err)[:100]}); skipped.")
                    continue
                if both:
                    findings.append({"severity": "conflict", "base": base_name, "prs": [a["id"], b["id"]], "files": both[:20],
                                     "text": f"{a['id']} and {b['id']} change the same lines in {_ticks(both)}.",
                                     "fix": "Whoever lands second settles them (or the two agree on one version first)."})
                if not kinds:
                    continue
                # A text conflict in one file doesn't hide a clash elsewhere: check the rest of the merged result
                active = [c for c in checkers if c.name in kinds]
                scope = {c.name: c.scope(a["files"]) | c.scope(b["files"]) for c in active}
                combined = View(box, tree)
                singles = set(_problems(cache, active, a["view"], scope)) | set(_problems(cache, active, b["view"], scope))
                for g, prob in _problems(cache, active, combined, scope).items():
                    if both and set(prob["paths"]) & set(both):
                        continue
                    if g not in singles:
                        findings.append({"severity": prob["severity"], "base": base_name, "prs": [a["id"], b["id"]], "checker": prob["checker"],
                                         "files": prob["paths"], "text": f"{a['id']} and {b['id']} will leave `{base_name}` with {prob['text']}.",
                                         "fix": prob["fix_pair"]})
                ctx = {"base_name": base_name, "a_id": a["id"], "b_id": b["id"], "a_files": a["files"], "b_files": b["files"],
                       "base": base_view, "a": a["view"], "b": b["view"], "ab": combined}
                for c in active:
                    for prob in c.pair(ctx):
                        findings.append({"severity": prob["severity"], "base": base_name, "prs": [a["id"], b["id"]], "checker": c.name,
                                         "files": prob["paths"], "text": f"{a['id']} and {b['id']}: {prob['text']}.", "fix": prob["fix_pair"]})
        findings.sort(key=lambda f: (SEVERITY[f["severity"]], f["base"], f["prs"]))
        name = repo.resolve().name
        return {"format": "countersign-radar/1", "repo": name, "path": str(repo), "remote": remote, "source": how,
                "ran_at": cs.now_iso(), "seconds": round(time.time() - started, 1), "prs": result_prs, "findings": findings,
                "pairs_checked": pairs_checked, "pairs_skipped": pairs_skipped, "notes": notes,
                "checkers": [c.name for c in checkers]}
    finally:
        box.close()


# ═════════════════════════════════════════════════════════════════════ output ══

def as_text(result: dict) -> list:
    prs = result["prs"]
    bases = {}
    for p in prs:
        bases.setdefault(p["base"], []).append(p)
    source = {"gh": "GitHub (gh)", "glab": "GitLab (glab)", "az": "Azure DevOps (az)", "refs": "the remote's pull-request refs",
              "branches": "local branches"}.get(result["source"], result["source"])
    lines = [f"Radar · {result['repo']} · {len(prs)} open pull request{'s' if len(prs) != 1 else ''} from {source} · "
             f"{result['seconds']} s · nothing written to the repository"]
    for base, group in sorted(bases.items()):
        found = [f for f in result["findings"] if f["base"] == base]
        lines.append("")
        lines.append(f"Into `{base}` ({len(group)}): " + ("no clashes found." if not found else f"{len(found)} to look at"))
        for f in found:
            lines.append(f"  {SAY[f['severity']]:<9} {f['text']}")
            if f.get("fix"):
                lines.append(f"  {'':<9} {f['fix']}")
    lines.append("")
    lines.append(f"Checked {result['pairs_checked']} pair{'s' if result['pairs_checked'] != 1 else ''} that touch the same files or the "
                 f"same kind of file; {result['pairs_skipped']} share nothing and can't clash.")
    lines += ["Note: " + n for n in result["notes"]]
    return lines


def as_markdown(results: list) -> str:
    out = ["## Countersign radar", ""]
    for r in results:
        out.append(f"**{r['repo']}**: {len(r['prs'])} open pull requests, {len(r['findings'])} clash{'es' if len(r['findings']) != 1 else ''} "
                   f"(checked {r['pairs_checked']} pairs).")
        if r["findings"]:
            out += ["", "| | Into | What | Fix |", "|---|---|---|---|"]
            for f in r["findings"]:
                cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
                out.append(f"| {SAY[f['severity']]} | `{f['base']}` | {cell(f['text'])} | {cell(f.get('fix', ''))} |")
        out += [f"- {n}" for n in r["notes"]]
        out.append("")
    return "\n".join(out)


def _teams(path: str | None) -> dict:
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    mapping = {}
    for k, v in data.items():
        if isinstance(v, list):
            for person in v:
                mapping[str(person).lower()] = k
        else:
            mapping[str(k).lower()] = str(v)
    return mapping


def _when(ts: str) -> str:
    try:
        return _dt.datetime.fromisoformat(ts).strftime("%d %b %Y, %H:%M")
    except (TypeError, ValueError):
        return str(ts)


def as_html(results: list, teams: dict) -> str:
    e = html.escape
    def md(s):
        return re.sub(r"`([^`]+)`", lambda m: "<code>" + m.group(1) + "</code>", e(str(s)))
    total = sum(len(r["findings"]) for r in results)
    rows, cards = [], []
    team_pairs = {}
    for r in results:
        by_id = {p["id"]: p for p in r["prs"]}
        counts = {s: sum(1 for f in r["findings"] if f["severity"] == s) for s in SEVERITY}
        rows.append(f"<tr><td><b>{e(r['repo'])}</b></td><td class=n>{len(r['prs'])}</td>"
                    + "".join(f"<td class=n>{counts[s] or ''}</td>" for s in SEVERITY) + f"<td class=n>{r['pairs_checked']}</td></tr>")
        items = []
        for f in r["findings"]:
            who = []
            for pid in f["prs"]:
                p = by_id.get(pid, {})
                label = f'<a href="{e(p["url"])}">{e(pid)}</a>' if p.get("url") else e(pid)
                who.append(f"{label} <span class=sub>{e(p.get('author') or '')}{(' · ' + e(p.get('title') or '')[:80]) if p.get('title') else ''}</span>")
            if teams and len(f["prs"]) == 2:
                ta = teams.get(str(by_id.get(f["prs"][0], {}).get("author", "")).lower(), "unassigned")
                tb = teams.get(str(by_id.get(f["prs"][1], {}).get("author", "")).lower(), "unassigned")
                key = tuple(sorted((ta, tb)))
                team_pairs[key] = team_pairs.get(key, 0) + 1
            items.append(f'<li class="f {f["severity"]}"><span class="sev">{SAY[f["severity"]]}</span><div><p>{md(f["text"])}</p>'
                         f'<p class=fix>{md(f.get("fix", ""))}</p><p class=who>{" &nbsp;·&nbsp; ".join(who)}</p></div></li>')
        body = f"<ul class=list>{''.join(items)}</ul>" if items else '<p class="none">No clashes between open pull requests.</p>'
        notes = "".join(f"<p class=sub>{e(n)}</p>" for n in r["notes"])
        cards.append(f'<section><h2>{e(r["repo"])}</h2><p class=sub>{len(r["prs"])} open pull requests · from {e(r["source"])} · '
                     f'checked {r["pairs_checked"]} pairs, {r["pairs_skipped"]} share nothing · {e(_when(r["ran_at"]))}</p>{body}{notes}</section>')
    team_html = ""
    if team_pairs:
        team_rows = "".join(f"<tr><td>{e(a)}</td><td>{e(b)}</td><td class=n>{n}</td></tr>"
                            for (a, b), n in sorted(team_pairs.items(), key=lambda kv: -kv[1]))
        team_html = (f'<section><h2>Which teams collide</h2><div class=tablewrap><table><thead><tr><th>Team</th><th>With</th>'
                     f'<th class=n>Clashes</th></tr></thead><tbody>{team_rows}</tbody></table></div></section>')
    when = _dt.datetime.now().strftime("%d %b %Y, %H:%M")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pull request radar</title>
<style>
:root {{ --bg:#F6F4F1; --card:#FFFFFF; --ink:#1B1917; --ink2:#4A4541; --ink3:#7A736D; --line:#E4DFDA; --accent:#B4361F;
        --good:#1F7A4D; --warn:#A6620A; --bad:#B4361F; --code:#F1EEEA; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#141210; --card:#1D1A18; --ink:#F1ECE7; --ink2:#C9C1BA; --ink3:#968D86;
        --line:#2F2A27; --accent:#F0785F; --good:#4CC38A; --warn:#E3A43B; --bad:#F0785F; --code:#262220; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink); font:15px/1.55 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }}
main {{ max-width:1080px; margin:0 auto; padding:40px 16px 80px; }}
h1 {{ font-size:28px; line-height:1.2; margin:0 0 6px; }} h2 {{ font-size:18px; margin:0 0 4px; }}
section {{ margin-top:32px; }}
.sub {{ color:var(--ink3); font-size:13px; margin:2px 0 0; }}
.tablewrap {{ overflow-x:auto; }}
table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
th, td {{ text-align:left; padding:10px 12px; border-top:1px solid var(--line); font-size:14px; }}
th {{ font-size:12px; color:var(--ink3); font-weight:600; border-top:0; }}
.n {{ text-align:right; font-variant-numeric:tabular-nums; }}
.list {{ list-style:none; margin:12px 0 0; padding:0; background:var(--card); border:1px solid var(--line); border-radius:10px; }}
.f {{ display:grid; grid-template-columns:96px 1fr; gap:12px; padding:14px 16px; border-top:1px solid var(--line); }}
.f:first-child {{ border-top:0; }}
.f p {{ margin:0; }} .fix {{ color:var(--ink2); margin-top:4px !important; }} .who {{ margin-top:6px !important; font-size:13px; }}
.sev {{ font-size:12px; font-weight:700; letter-spacing:.04em; padding:2px 8px; border-radius:999px; height:fit-content; text-align:center; justify-self:start; min-width:88px; }}
.breaks .sev {{ background:color-mix(in srgb, var(--bad) 16%, transparent); color:var(--bad); }}
.conflict .sev {{ background:color-mix(in srgb, var(--warn) 18%, transparent); color:var(--warn); }}
.check .sev {{ background:color-mix(in srgb, var(--ink3) 16%, transparent); color:var(--ink2); }}
code {{ font:13px/1.45 ui-monospace, "Cascadia Code", Consolas, monospace; background:var(--code); padding:1px 5px; border-radius:4px; word-break:break-word; }}
a {{ color:var(--accent); }} .none {{ color:var(--good); }}
@media (max-width:600px) {{ .f {{ grid-template-columns:1fr; }} }}
</style></head><body><main>
<h1>Pull request radar</h1>
<p class=sub>{total} clash{'es' if total != 1 else ''} across {len(results)} repositor{'ies' if len(results) != 1 else 'y'} · {e(when)} ·
Countersign dry-runs every merge in a sandbox and writes nothing to the repositories.</p>
<section><div class=tablewrap><table><thead><tr><th>Repository</th><th class=n>Open</th><th class=n>Breaks</th><th class=n>Conflicts</th>
<th class=n>To check</th><th class=n>Pairs checked</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div></section>
{team_html}{''.join(cards)}
</main></body></html>
"""


def last_file(repo: Path) -> Path:
    folder = cs.data_dir() / "radar"
    folder.mkdir(exist_ok=True)
    return folder / (cs.project_key(repo) + ".json")


def session_note(project: Path) -> str:
    """One or two lines for the agent at the start of a session, when the radar saw this branch clash."""
    repo = cg.toplevel(project)
    if not repo:
        return ""
    path = last_file(repo)
    if not path.exists() or time.time() - path.stat().st_mtime > 7 * 86400:
        return ""
    result = json.loads(path.read_text(encoding="utf-8"))
    branch = cg.current_branch(repo)
    head = cg.ok(repo, "rev-parse", "-q", "--verify", "HEAD", timeout=5)
    mine = {p["id"] for p in result.get("prs", []) if p.get("head") in (branch, f"refs/heads/{branch}")
            or (branch and str(p.get("head", "")).endswith("/" + str(branch))) or (head and p.get("sha") == head)}
    hits = [f for f in result.get("findings", []) if mine & set(f["prs"])]
    if not hits:
        return ""
    age = (time.time() - path.stat().st_mtime) / 3600
    lines = [f"Countersign radar ({age:.0f} h ago) found clashes for this branch's pull request; tell the person before pushing:"]
    for f in hits[:3]:
        text = re.sub(r"[\x00-\x1f]", " ", f"{f['text']} {f.get('fix', '')}")[:300]
        lines.append(f"- {SAY[f['severity']]}: {cs.redact(text)}")
    return "\n".join(lines)


def cmd_radar(args) -> int:
    repos = [Path(r) for r in (args.repo or [os.getcwd()])]
    results = []
    failed = False
    for r in repos:
        top = cg.toplevel(r)
        if not top:
            print(f"{r} isn't a git repository.")
            failed = True
            continue
        try:
            result = scan(top, remote=args.remote, source=args.source, base=args.base, branches=args.branches,
                          checks=args.checks.split(",") if args.checks else None, since_days=args.since_days, fetch=not args.no_fetch)
        except cg.GitError as err:
            print(f"{top.name}: {err}")
            failed = True
            continue
        results.append(result)
        try:
            last_file(top).write_text(json.dumps(result, indent=1), encoding="utf-8")
        except OSError as err:
            cs.log_error("radar save", err)
        print("\n".join(as_text(result)))
        if len(repos) > 1:
            print()
    if args.json:
        Path(args.json).write_text(json.dumps(results if len(results) != 1 else results[0], indent=1), encoding="utf-8")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(as_markdown(results) + "\n")
    if args.out or args.open:
        out = Path(args.out) if args.out else cs.data_dir() / "reports" / f"radar-{_dt.datetime.now():%Y%m%d-%H%M%S}.html"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(as_html(results, _teams(args.teams)), encoding="utf-8")
        print(str(out))
        if args.open:
            import webbrowser
            webbrowser.open(out.resolve().as_uri())
    if failed:
        return 2
    worst = min((SEVERITY[f["severity"]] for r in results for f in r["findings"]), default=99)
    limit = {"never": -1, "breaks": 0, "conflict": 1, "check": 2}[args.fail_on]
    return 1 if worst <= limit else 0
