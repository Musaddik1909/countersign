"""Countersign: what Python code the agent wrote for itself will do, worked out before it runs.

The rule for code the agent writes itself (`python -c`, a script saved in /tmp, a new file in the project) is that
every effect must be known before the code runs. Each call that reads, writes, deletes or moves files, runs a
program, talks to the network, runs SQL or loads more code is found with Python's own parser (`ast`), and its
arguments are worked out from the code: strings, joins, f-strings, os.path.join, chr() codes, base64, reversed
strings, loops over fixed lists, helper functions called with fixed values, the command line it is given.

Each effect comes back with its real value, so Countersign weighs it with the same rules as a typed command. An
effect whose value is only known while the code runs (a path read from a file, a command put together from a
program's output, a function looked up by a name built at run time, a library Countersign has no model of) comes
back as unknown, and Countersign asks the person first.

There is no list of tricks here: hidden values either fold back to what they really are, or stay unknown.
Standard library only; Python 3.8 or later.
"""
from __future__ import annotations

import ast
import base64
import binascii
import bz2
import codecs
import gzip
import lzma
import os
import zlib


class _Unknown:
    def __repr__(self):
        return "<unknown>"


UNKNOWN = _Unknown()

_MAX_STEPS = 60_000          # expression evaluations per piece of code; past this the rest counts as unknown
_MAX_STR = 200_000           # longest string worked out
_MAX_ITEMS = 2_000           # longest list or loop worked out
_MAX_DEPTH = 4               # helper functions calling helper functions


class OneOf:
    """One of several values, depending on a branch the code takes while it runs."""
    __slots__ = ("values",)

    def __init__(self, values):
        self.values = tuple(values)

    def __eq__(self, other):
        return isinstance(other, OneOf) and set(map(_key, self.values)) == set(map(_key, other.values))

    def __hash__(self):
        return hash(frozenset(map(_key, self.values)))

    def __repr__(self):
        return f"OneOf{self.values!r}"


class PathSet:
    """The files a listing finds while the code runs: glob.glob('data/*.csv'), os.listdir('logs'), os.walk('.')."""
    __slots__ = ("base", "pattern", "recursive", "hidden")

    def __init__(self, base: str, pattern: str = "*", recursive: bool = False, hidden: bool = True):
        self.base, self.pattern, self.recursive, self.hidden = base, pattern, recursive, hidden

    def describe(self) -> str:
        where = self.base.rstrip("/\\") or "."
        return f"every file {'under' if self.recursive else 'in'} `{where}`" + (f" matching `{self.pattern}`" if self.pattern != "*" else "")

    def expand(self, cwd: str, cap: int = 200) -> list:
        """The files that match right now (for checking: a secret among them, a file git has no copy of)."""
        import fnmatch
        out = []
        root = self.base if os.path.isabs(self.base) else os.path.join(cwd, self.base)
        try:
            if self.recursive:
                for folder, dirs, files in os.walk(root):
                    dirs[:] = [d for d in dirs if d not in (".git", "node_modules", ".venv", "venv", "__pycache__")]
                    for f in files:
                        if fnmatch.fnmatch(f, self.pattern) and (self.hidden or not f.startswith(".")):
                            out.append(os.path.relpath(os.path.join(folder, f), cwd))
                            if len(out) >= cap:
                                return out
            else:
                for f in sorted(os.listdir(root)):
                    if fnmatch.fnmatch(f, self.pattern) and (self.hidden or not f.startswith(".")) and os.path.isfile(os.path.join(root, f)):
                        out.append(os.path.relpath(os.path.join(root, f), cwd))
                        if len(out) >= cap:
                            return out
        except OSError:
            pass
        return out

    def __repr__(self):
        return f"PathSet({self.base!r}, {self.pattern!r}, recursive={self.recursive})"


class Temp:
    """A temporary file or folder the code makes (tempfile.mkstemp, NamedTemporaryFile, mkdtemp)."""

    def __repr__(self):
        return "<temp>"


class Mod:
    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"Mod({self.name})"


class Func:
    __slots__ = ("name", "bound")

    def __init__(self, name, bound=None):
        self.name, self.bound = name, bound      # bound: the object a method belongs to

    def __repr__(self):
        return f"Func({self.name})"


class Obj:
    """Something an effect returned: an open file, a socket, a database connection, a web session, a Path."""
    __slots__ = ("kind", "info")

    def __init__(self, kind: str, info=None):
        self.kind, self.info = kind, info

    def __repr__(self):
        return f"Obj({self.kind}, {self.info!r})"


class UserFunc:
    __slots__ = ("node", "name", "calls", "is_lambda", "mutates")

    def __init__(self, node, name):
        self.node, self.name, self.calls, self.is_lambda = node, name, 0, isinstance(node, ast.Lambda)
        self.mutates = None


class UserClass:
    __slots__ = ("node", "name", "methods", "bases")

    def __init__(self, node, name):
        self.node, self.name, self.methods, self.bases = node, name, {}, []


class BoundUser:
    """A method of a class written in the code, taken from one of its objects: called with that object first."""
    __slots__ = ("func", "obj")

    def __init__(self, func, obj):
        self.func, self.obj = func, obj


def _key(v):
    try:
        hash(v)
        return v
    except TypeError:
        return repr(v)


def known(v) -> bool:
    """True when this value is fully worked out (no part of it is only known at run time)."""
    if v is UNKNOWN:
        return False
    if isinstance(v, OneOf):
        return all(known(x) for x in v.values)
    if isinstance(v, (tuple, list)):
        return all(known(x) for x in v)
    if isinstance(v, dict):
        return all(known(k) and known(x) for k, x in v.items())
    if isinstance(v, Obj) and v.kind == "path":
        return known(v.info)
    return True


def alternatives(v) -> list:
    """Each value this may be: OneOf spread out."""
    if isinstance(v, OneOf):
        out = []
        for x in v.values:
            out.extend(alternatives(x))
        return out
    return [v]


def _merge(a, b):
    if a is b:
        return a
    try:
        if type(a) is type(b) and a == b:
            return a
    except Exception:
        pass
    if a is UNKNOWN or b is UNKNOWN:
        return UNKNOWN
    vals = []
    for x in alternatives(a) + alternatives(b):
        if not any(_same(x, y) for y in vals):
            vals.append(x)
    return vals[0] if len(vals) == 1 else (OneOf(vals) if len(vals) <= 16 else UNKNOWN)


def _same(x, y) -> bool:
    try:
        return type(x) is type(y) and x == y
    except Exception:
        return x is y


# ───────────────────────────────────────────────────────── the API model ───
# What Python's libraries do (which only compute, which read or write files) lives in countersign_knowledge.json, next
# to this file, with the rest of what Countersign knows. Calls into any library not named there are unknown.
def _load_knowledge() -> dict:
    import json
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "countersign_knowledge.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}                     # countersign.py pauses every command when the file is missing or broken


_KNOW = _load_knowledge()
_PY = _KNOW.get("python", {})
_PURE_MODULES = set(_PY.get("pure_modules", ()))
_DATA_LIBS = set(_PY.get("data_libraries", ()))
_DATA_READ = set(_PY.get("data_reads", ()))
_DATA_WRITE_PREFIX = tuple(_PY.get("data_write_prefixes", ()))

_SHELL_RUN = {"os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput", "asyncio.create_subprocess_shell",
              "commands.getoutput"}
_ARGV_RUN = {"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output", "subprocess.Popen",
             "asyncio.create_subprocess_exec", "pty.spawn"}
_EXEC_RUN = {"os.execv", "os.execve", "os.execvp", "os.execvpe", "os.execl", "os.execle", "os.execlp", "os.execlpe"}
_SPAWN_RUN = {"os.spawnv", "os.spawnve", "os.spawnvp", "os.spawnvpe", "os.spawnl", "os.spawnle", "os.spawnlp", "os.spawnlpe"}
_DELETE = {"os.remove", "os.unlink", "os.rmdir", "os.removedirs", "shutil.rmtree"}
_MOVE = {"os.rename", "os.replace", "os.renames", "shutil.move"}
_COPY = {"shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.copytree", "shutil.copymode", "shutil.copystat"}
_CHANGE = {"os.mkdir", "os.makedirs", "os.chmod", "os.chown", "os.lchown", "os.utime", "os.mkfifo",
           "os.lchmod", "shutil.chown"}
_LINK = {"os.symlink", "os.link"}
_HTTP_VERBS = {"get", "head", "options", "post", "put", "patch", "delete", "request", "stream"}
_NET_LIBS = {"requests", "httpx", "urllib3", "aiohttp"}
_UNSAFE_LOAD = {"pickle.load", "pickle.loads", "marshal.load", "marshal.loads", "shelve.open", "dbm.open"}
# Loaders in data libraries that can build any Python object (and so run code) from what they read
_UNSAFE_DATA_LOAD = set(_PY.get("unsafe_data_loads", ()))
_SAFE_YAML_LOADERS = {"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader"}
# Method names that act wherever they are called, even on an object Countersign can't follow (a function's parameter)
_EFFECT_METHODS = dict(_PY.get("effect_methods", {}))
_PATH_ENV = set(_PY.get("path_env", ()))


class Effect(dict):
    """kind: read | write | delete | move | copy | run | net | sql | code | change
    value: the path, command (a string for a shell, a tuple for a program and its words), address or SQL;
    UNKNOWN (or a value holding UNKNOWN) when it is only known while the code runs. line: where it is."""


class Vetter:
    def __init__(self, code: str, operands=(), cwd: str = "", script: str = ""):
        self.code = code
        self.operands = [str(x) for x in operands]
        self.cwd = cwd or os.getcwd()
        self.script = script
        self.effects: list = []
        self.steps = 0
        self.too_complex = False
        self.parsed = False
        self.error = ""
        self.depth = 0
        self.funcs: list = []
        self.called: set = set()
        self.returns: list | None = None
        self.volatile: set = set()       # names set with `global`/`nonlocal`: changed from places this walk can't order
        self.escaped: set = set()        # outer names a helper function changed (a list it appended to)
        self.cond = 0                    # inside a branch, loop or try: a change there may or may not happen
        self.cwd_prefix = ""             # where os.chdir moved to (UNKNOWN when it can't be known)
        self.local_module = None         # callback: name -> "tracked" | "untracked" | None, for modules beside the code
        self.mod_trust: dict = {}
        self.locals_stack: list = []     # the names each helper function being walked keeps to itself

    # ── results ──
    def effect(self, kind: str, value, node, call: str, **extra) -> None:
        line = getattr(node, "lineno", 0)
        text = ""
        try:
            text = (ast.get_source_segment(self.code, node) or "").strip().replace("\n", " ")
        except Exception:
            pass
        e = Effect(kind=kind, value=value, line=line, call=call, text=text[:120], **extra)
        for old in self.effects:
            if old["kind"] == kind and old["line"] == line and old["call"] == call and _same(old["value"], value):
                return
        if len(self.effects) < 400:
            self.effects.append(e)

    def run(self) -> "Vetter":
        try:
            tree = ast.parse(self.code)
        except (SyntaxError, ValueError, MemoryError, RecursionError) as err:
            self.error = f"isn't Python this Countersign can parse ({type(err).__name__})"
            return self
        self.parsed = True
        for n in ast.walk(tree):
            if isinstance(n, (ast.Global, ast.Nonlocal)):
                self.volatile.update(n.names)
        env = {"__name__": "__main__", "__file__": self.script or UNKNOWN}
        try:
            self.block(tree.body, env)
            # Functions nobody called by name: their effects count too, with what they are given unknown
            for f in list(self.funcs):
                if id(f) not in self.called:
                    self.call_user(f, [], {}, env, unknown_args=True)
        except RecursionError:
            self.too_complex = True
        except _Budget:
            self.too_complex = True
        return self

    # ── statements ──
    def block(self, body, env):
        for st in body:
            self.stmt(st, env)

    def stmt(self, st, env):
        self.tick()
        if isinstance(st, ast.Expr):
            self.ev(st.value, env)
        elif isinstance(st, ast.Assign):
            v = self.ev(st.value, env)
            for t in st.targets:
                self.bind(t, v, env)
        elif isinstance(st, ast.AnnAssign):
            if st.value is not None:
                self.bind(st.target, self.ev(st.value, env), env)
        elif isinstance(st, ast.AugAssign):
            cur = self.ev(st.target, env) if isinstance(st.target, ast.Name) else UNKNOWN
            v = self.binop(st.op, cur, self.ev(st.value, env))
            if isinstance(st.target, ast.Name):
                self.bind_name(st.target.id, v, env)
            else:                                         # parts[0] += x, self.path += x: the container changes
                self.ev(st.target, env)
                self.poison(_root_name(st.target), env, containers_only=True)
        elif isinstance(st, (ast.Import, ast.ImportFrom)):
            self.imports(st, env)
        elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            f = UserFunc(st, st.name)
            self.funcs.append(f)
            value = f
            # A decorator gives back what the name really means from here on (it may swap the function for another)
            for d in reversed(st.decorator_list):
                dv = self.ev(d, env)
                target = dv
                if isinstance(d, ast.Call):
                    target = self.ev(d.func, env)
                if isinstance(target, Func) and target.name in _PLAIN_DECORATORS:
                    continue
                if isinstance(dv, UserFunc):
                    value = self.call_user(dv, [value], {}, env)
                else:
                    value = UNKNOWN
            self.bind_name(st.name, value, env)
        elif isinstance(st, ast.ClassDef):
            cls = UserClass(st, st.name)
            for d in st.decorator_list:
                self.ev(d, env)
            for b in st.bases:
                bv = self.ev(b, env)
                cls.bases.append(bv)
                if isinstance(bv, UserClass):
                    cls.methods.update(bv.methods)
            self.bind_name(st.name, cls if not st.decorator_list else UNKNOWN, env)
            inner = dict(env)
            for sub in st.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    f = UserFunc(sub, f"{st.name}.{sub.name}")
                    self.funcs.append(f)
                    cls.methods[sub.name] = f
                else:
                    self.stmt(sub, inner)
        elif isinstance(st, ast.Return):
            v = self.ev(st.value, env) if st.value is not None else None
            if self.returns is not None:
                self.returns.append(v)
        elif isinstance(st, ast.If):
            self.ev(st.test, env)
            a, b = dict(env), dict(env)
            self.cond += 1
            try:
                self.block(st.body, a)
                self.block(st.orelse, b)
            finally:
                self.cond -= 1
            self.join(env, a, b)
        elif isinstance(st, (ast.For, ast.AsyncFor)):
            self.cond += 1
            try:
                self.loop(st, env)
            finally:
                self.cond -= 1
        elif isinstance(st, ast.While):
            # How many times it goes round isn't known: whatever the body sets is unknown, inside it and after it
            self.poison_all(st.body, env)
            self.cond += 1
            try:
                self.ev(st.test, env)
                body = dict(env)
                self.block(st.body, body)
                self.join(env, env, body)
                self.poison_all(st.body, env)
                self.block(st.orelse, env)
            finally:
                self.cond -= 1
        elif isinstance(st, (ast.With, ast.AsyncWith)):
            for item in st.items:
                v = self.ev(item.context_expr, env)
                if item.optional_vars is not None:
                    self.bind(item.optional_vars, v, env)
            self.block(st.body, env)
        elif isinstance(st, ast.Try) or type(st).__name__ == "TryStar":
            # A handler starts from wherever the body stopped: what the body sets is unknown there
            before = dict(env)
            self.cond += 1
            try:
                self.block(st.body, env)
                for h in st.handlers:
                    branch = dict(before)
                    self.poison_all(st.body, branch)
                    if h.name:
                        branch[h.name] = UNKNOWN
                    self.block(h.body, branch)
                    self.join(env, env, branch)
                self.block(st.orelse, env)
            finally:
                self.cond -= 1
            if st.finalbody:                              # `finally` also runs when the body stopped partway
                self.poison_all(list(st.body) + [s for h in st.handlers for s in h.body], env)
                self.block(st.finalbody, env)
        elif isinstance(st, ast.Delete):
            for t in st.targets:
                if isinstance(t, ast.Name):
                    env.pop(t.id, None)
                else:
                    self.ev(t, env)
        elif isinstance(st, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
            pass
        elif isinstance(st, ast.Raise):
            if st.exc is not None:
                self.ev(st.exc, env)
        elif isinstance(st, ast.Assert):
            self.ev(st.test, env)
        elif type(st).__name__ == "Match":
            self.ev(st.subject, env)
            branches = [dict(env)]
            self.cond += 1
            try:
                for case in st.cases:
                    b = dict(env)
                    for name in _pattern_names(case.pattern):
                        b[name] = UNKNOWN
                    self.block(case.body, b)
                    branches.append(b)
            finally:
                self.cond -= 1
            for b in branches:
                self.join(env, env, b)
        else:
            for child in ast.iter_child_nodes(st):
                if isinstance(child, ast.expr):
                    self.ev(child, env)
                elif isinstance(child, ast.stmt):
                    self.stmt(child, env)

    def join(self, env, a, b):
        for k in set(a) | set(b):
            if k in a and k in b:
                env[k] = _merge(a[k], b[k])
            else:
                env[k] = _merge(a.get(k, UNKNOWN), b.get(k, UNKNOWN))

    def loop(self, st, env):
        it = self.ev(st.iter, env)
        items = self.items(it)
        jumps = _jumps(st.body)
        if items is not None and len(items) <= 50 and not jumps:
            # Round by round, in order, as Python runs it: what one round sets, the next one sees
            for item in items:
                self.bind(st.target, item, env)
                self.block(st.body, env)
        else:
            # Not every round is known (unknown items, or a break/continue skips part of a round): what the body
            # sets is unknown, inside it and after it
            self.poison_all(st.body, env)
            rounds = items if items is not None and len(items) <= 50 else [self.element(it)]
            for item in rounds:
                body = dict(env)
                self.bind(st.target, item, body)
                self.poison_all(st.body, body)
                self.block(st.body, body)
            self.bind(st.target, UNKNOWN if items is None else _merge_all(items or [UNKNOWN]), env)
            self.poison_all(st.body, env)
        self.block(st.orelse, env)

    def element(self, it):
        """What a loop over this gives each time round when the items aren't all known."""
        if isinstance(it, PathSet):
            return it
        if isinstance(it, Obj) and it.kind == "walk":
            ps = it.info
            return (Obj("walkroot", ps), UNKNOWN, Obj("walkfiles", ps))
        if isinstance(it, Obj) and it.kind == "walkfiles":
            return Obj("walkfile", it.info)
        if isinstance(it, Obj) and it.kind == "enumerate":
            return (UNKNOWN, self.element(it.info))
        if isinstance(it, OneOf):
            return _merge_all([self.element(x) for x in it.values])
        return UNKNOWN

    def bind_name(self, name, v, env):
        env[name] = UNKNOWN if name in self.volatile else v

    def poison(self, name, env, containers_only: bool = False):
        """This name's value can no longer be known (a container changed in place, a round of a loop skipped).
        containers_only: only when it holds a list, dict or object (`os.remove(…)` looks like `list.remove(…)`)."""
        if not name:
            return
        old = env.get(name, UNKNOWN)
        if containers_only and isinstance(old, (Mod, Func, UserFunc, UserClass, str, bytes, int, float, type(None), PathSet, Temp)):
            return
        env[name] = UNKNOWN
        if isinstance(old, (tuple, list, dict)) and old:
            for other, value in list(env.items()):           # other names for the same list or dict
                if value is old or (type(value) is type(old) and _same(value, old)):
                    env[other] = UNKNOWN
        if self.locals_stack and name not in self.locals_stack[-1]:
            self.escaped.add(name)                         # a helper changed something its caller sees

    def poison_all(self, body, env):
        for name in _assigned(body, stores_only=True):
            self.poison(name, env)
        for name in _assigned(body) - _assigned(body, stores_only=True):
            self.poison(name, env, containers_only=True)

    def bind(self, target, v, env):
        if isinstance(target, ast.Name):
            self.bind_name(target.id, v, env)
        elif isinstance(target, (ast.Tuple, ast.List)):
            seq = v if isinstance(v, (tuple, list)) else None
            if isinstance(v, str) and len(v) == len(target.elts):
                seq = tuple(v)
            for i, t in enumerate(target.elts):
                if isinstance(t, ast.Starred):
                    self.bind(t.value, UNKNOWN, env)
                elif seq is not None and i < len(seq) and len(seq) == len(target.elts):
                    self.bind(t, seq[i], env)
                else:
                    self.bind(t, UNKNOWN, env)
        elif isinstance(target, ast.Starred):
            self.bind(target.value, UNKNOWN, env)
        elif isinstance(target, ast.Subscript):
            base = self.ev(target.value, env)
            key = self.ev(target.slice, env) if not _is_slice(target.slice) else UNKNOWN
            if isinstance(base, Obj) and base.kind == "environ":
                self.environ_change(key, target)
            elif isinstance(base, (Mod, Func)) and _root_module(base) in _CORE_MODULES:
                self.effect("code", UNKNOWN, target, getattr(base, "name", "?"), why="changes how Python itself behaves")
            elif _root_name(target.value) == "__builtins__":
                self.effect("code", UNKNOWN, target, "__builtins__", why="changes Python's built-in functions")
            else:
                self.poison(_root_name(target.value), env, containers_only=True)
        elif isinstance(target, ast.Attribute):
            obj = self.ev(target.value, env)
            # os.system = ..., sys.path = ..., builtins.open = ...: what later code calls is no longer what it says
            if isinstance(obj, (Mod, Func)) or _root_name(target.value) == "__builtins__":
                self.effect("code", UNKNOWN, target, f"{getattr(obj, 'name', '__builtins__')}.{target.attr}",
                            why="changes a module or Python itself while it runs, so later calls may not do what they say")
            else:
                self.poison(_root_name(target.value), env, containers_only=True)

    def imports(self, st, env):
        if isinstance(st, ast.Import):
            for alias in st.names:
                if alias.asname:
                    self.bind_name(alias.asname, Mod(alias.name), env)
                else:
                    top = alias.name.split(".")[0]
                    self.bind_name(top, Mod(top), env)
                self.check_module(alias.name, st)
        else:
            mod = ("." * (st.level or 0)) + (st.module or "")
            self.check_module(mod, st)
            for alias in st.names:
                if alias.name == "*":                     # from os import *: any later unknown name may be one of its
                    env["*"] = tuple(env.get("*", ())) + (mod,)
                    continue
                full = f"{mod}.{alias.name}" if mod else alias.name
                self.bind_name(alias.asname or alias.name, Func(full) if not _is_module_name(full) else Mod(full), env)

    def check_module(self, name: str, node):
        top = name.split(".")[0]
        if top in ("ctypes", "cffi", "_ctypes"):
            self.effect("code", UNKNOWN, node, name, why="loads native code (`ctypes`), which can do anything without Python calls")
        if top.startswith(".") or not top:
            self.effect("code", UNKNOWN, node, name, why=f"imports `{name}` from the package around it, which Countersign doesn't follow")
            return
        # A file beside the code with this name is what Python imports, even for `os` or `json` (it comes first)
        trust = self.local_module(top) if self.local_module else None
        if trust:
            self.mod_trust[top] = trust
            if trust not in ("tracked", "changed"):        # a changed project module is checked on its own
                self.effect("code", UNKNOWN, node, top, why=f"imports `{top}` from a file beside it that isn't part of the project "
                            "(Python takes that file first, even over its own modules of the same name)")

    # ── helper functions written in the code ──
    def call_user(self, f, args, kwargs, env, unknown_args=False, arg_nodes=()):
        if self.depth >= _MAX_DEPTH or f.calls >= 30:
            return UNKNOWN
        f.calls += 1
        self.called.add(id(f))
        node = f.node
        local = dict(env)
        a = node.args
        params = [p.arg for p in getattr(a, "posonlyargs", [])] + [p.arg for p in a.args]
        defaults = [self.ev(d, env) for d in a.defaults]
        pad = [UNKNOWN] * (len(params) - len(defaults)) + defaults
        for i, name in enumerate(params):
            if unknown_args:
                local[name] = UNKNOWN
            elif i < len(args):
                local[name] = args[i]
            elif name in kwargs:
                local[name] = kwargs[name]
            else:
                local[name] = pad[i]
        for p, d in zip(a.kwonlyargs, a.kw_defaults):
            local[p.arg] = UNKNOWN if unknown_args else kwargs.get(p.arg, self.ev(d, env) if d is not None else UNKNOWN)
        if a.vararg:
            local[a.vararg.arg] = UNKNOWN if unknown_args else tuple(args[len(params):])
        if a.kwarg:
            local[a.kwarg.arg] = UNKNOWN
        self.depth += 1
        saved, self.returns = self.returns, []
        own = set(params) | {p.arg for p in a.kwonlyargs} | ({a.vararg.arg} if a.vararg else set()) | \
            ({a.kwarg.arg} if a.kwarg else set()) | (set() if f.is_lambda else _assigned(node.body, stores_only=True))
        own -= self.volatile
        self.locals_stack.append(own)
        try:
            if f.is_lambda:
                result = self.ev(node.body, local)
            else:
                self.block(node.body, local)
                result = _merge_all(self.returns) if self.returns else None
        finally:
            self.returns = saved
            self.depth -= 1
            self.locals_stack.pop()
        # What the helper changed in place is unknown to its caller from here on: lists and dicts it was handed,
        # and outer names it changed
        if not unknown_args and f.mutates is None:
            f.mutates = _mutates(node)
        if f.mutates and arg_nodes:
            for n in arg_nodes:
                self.poison(_root_name(n), env, containers_only=True)
        for name in list(self.escaped):
            if name in env:
                env[name] = UNKNOWN
        return result

    # ── expressions ──
    def tick(self):
        self.steps += 1
        if self.steps > _MAX_STEPS:
            raise _Budget()

    def ev(self, node, env):
        self.tick()
        if node is None:
            return None
        t = type(node)
        if t is ast.Constant:
            v = node.value
            return v if not isinstance(v, (str, bytes)) or len(v) <= _MAX_STR else UNKNOWN
        if t is ast.Name:
            if node.id in self.volatile:
                return UNKNOWN
            if node.id in env:
                return env[node.id]
            if env.get("*"):
                return _merge_all([Func(f"{m}.{node.id}") for m in env["*"]] + ([Func("builtins." + node.id)] if node.id in _BUILTINS else []))
            if node.id in _BUILTINS:
                return Func("builtins." + node.id)
            return UNKNOWN
        if t is ast.JoinedStr:
            parts = []
            for v in node.values:
                if isinstance(v, ast.Constant):
                    parts.append(str(v.value))
                else:
                    x = self.ev(v.value, env)
                    spec = self.ev(v.format_spec, env) if v.format_spec is not None else ""
                    s = self.fmt(x, v.conversion, spec)
                    if s is UNKNOWN:
                        return UNKNOWN
                    parts.append(s)
            return self.cap("".join(parts))
        if t is ast.FormattedValue:
            return self.fmt(self.ev(node.value, env), node.conversion, "")
        if t in (ast.Tuple, ast.List, ast.Set):
            out = []
            for e in node.elts:
                if isinstance(e, ast.Starred):
                    inner = self.items(self.ev(e.value, env))
                    if inner is None:
                        return UNKNOWN
                    out.extend(inner)
                else:
                    out.append(self.ev(e, env))
            return tuple(out)
        if t is ast.Dict:
            d = {}
            for k, v in zip(node.keys, node.values):
                val = self.ev(v, env)
                if k is None:
                    if isinstance(val, dict):
                        d.update(val)
                    elif isinstance(val, Obj) and val.kind == "environ":
                        d[_INHERITED] = True                  # {**os.environ, ...}: the environment as it is
                    else:
                        return UNKNOWN
                    continue
                key = self.ev(k, env)
                if not known(key):
                    return UNKNOWN
                try:
                    d[key] = val
                except TypeError:
                    return UNKNOWN
            return d
        if t is ast.BinOp:
            return self.binop(node.op, self.ev(node.left, env), self.ev(node.right, env))
        if t is ast.UnaryOp:
            v = self.ev(node.operand, env)
            try:
                if known(v) and isinstance(v, (int, float, bool)):
                    return {ast.USub: lambda x: -x, ast.UAdd: lambda x: +x, ast.Not: lambda x: not x, ast.Invert: lambda x: ~x}[type(node.op)](v)
            except Exception:
                pass
            return UNKNOWN
        if t is ast.BoolOp:
            vals = [self.ev(v, env) for v in node.values]
            return _merge_all(vals)
        if t is ast.Compare:
            self.ev(node.left, env)
            for c in node.comparators:
                self.ev(c, env)
            return UNKNOWN
        if t is ast.IfExp:
            self.ev(node.test, env)
            return _merge(self.ev(node.body, env), self.ev(node.orelse, env))
        if t is ast.Attribute:
            return self.attr(self.ev(node.value, env), node.attr, node)
        if t is ast.Subscript:
            return self.subscript(node, env)
        if t is ast.Call:
            return self.call(node, env)
        if t in (ast.ListComp, ast.GeneratorExp, ast.SetComp):
            return self.comp(node, env)
        if t is ast.DictComp:
            self.comp(node, env)
            return UNKNOWN
        if t is ast.Lambda:
            f = UserFunc(node, "<lambda>")
            self.funcs.append(f)
            return f
        if t is ast.Starred:
            return self.ev(node.value, env)
        if t is getattr(ast, "NamedExpr", None):
            v = self.ev(node.value, env)
            self.bind(node.target, v, env)
            return v
        if t in (ast.Await, ast.Yield, ast.YieldFrom):
            self.ev(node.value, env)
            return UNKNOWN
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self.ev(child, env)
        return UNKNOWN

    def cap(self, v):
        if isinstance(v, (str, bytes)) and len(v) > _MAX_STR:
            return UNKNOWN
        return v

    def fmt(self, x, conversion, spec):
        if not known(x) or spec is UNKNOWN or isinstance(x, (Mod, Func, Obj, UserFunc, UserClass, PathSet, Temp, OneOf)):
            if isinstance(x, Obj) and x.kind == "path" and known(x.info):
                x = x.info
            else:
                return UNKNOWN
        try:
            if conversion == ord("r"):
                x = repr(x)
            elif conversion == ord("a"):
                x = ascii(x)
            elif conversion == ord("s"):
                x = str(x)
            return format(x, spec or "")
        except Exception:
            return UNKNOWN

    def binop(self, op, a, b):
        a, b = _plain(a), _plain(b)
        if isinstance(op, ast.Div) and _listing(a) is not None:
            j = _join_listing([a, b.info if isinstance(b, Obj) and b.kind == "path" else b])
            return Obj("path", j if j is not None else UNKNOWN)
        if isinstance(op, ast.Div) and isinstance(a, Obj) and a.kind == "path":          # Path('a') / 'b'
            if known(a.info) and isinstance(b, str):
                return Obj("path", _pjoin(a.info, b))
            if isinstance(b, Obj) and b.kind == "path" and known(a.info) and known(b.info):
                return Obj("path", _pjoin(a.info, b.info))
            return Obj("path", UNKNOWN)
        if isinstance(a, OneOf) or isinstance(b, OneOf):
            vals = [self.binop(op, x, y) for x in alternatives(a) for y in alternatives(b)][:16]
            return _merge_all(vals)
        if not known(a) or not known(b):
            return UNKNOWN
        try:
            if isinstance(op, ast.Add) and isinstance(a, (str, bytes, int, float, tuple)) and type(a) == type(b):
                return self.cap(a + b)
            if isinstance(op, ast.Mult):
                if isinstance(a, (str, bytes, tuple)) and isinstance(b, int) and len(a) * max(b, 0) <= _MAX_STR:
                    return a * b
                if isinstance(b, (str, bytes, tuple)) and isinstance(a, int) and len(b) * max(a, 0) <= _MAX_STR:
                    return b * a
                if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                    return a * b
            if isinstance(op, ast.Mod) and isinstance(a, (str, bytes)):
                return self.cap(a % (b if isinstance(b, (tuple, dict)) else (b,)))
            if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
                if isinstance(op, ast.Pow) and abs(b) > 64:
                    return UNKNOWN
                fn = {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.FloorDiv: lambda: a // b, ast.Div: lambda: a / b,
                      ast.Mod: lambda: a % b, ast.Pow: lambda: a ** b, ast.BitXor: lambda: a ^ b, ast.BitAnd: lambda: a & b,
                      ast.BitOr: lambda: a | b, ast.LShift: lambda: a << b if b < 64 else UNKNOWN, ast.RShift: lambda: a >> b}.get(type(op))
                if fn:
                    return fn()
        except Exception:
            return UNKNOWN
        return UNKNOWN

    def items(self, v):
        """The items of a list, tuple, string or dict when they are all known (None otherwise)."""
        v = _plain(v)
        if isinstance(v, (tuple, list)):
            return list(v)
        if isinstance(v, str) and len(v) <= _MAX_ITEMS:
            return list(v)
        if isinstance(v, bytes) and len(v) <= _MAX_ITEMS:
            return list(v)
        if isinstance(v, dict):
            return list(v.keys())
        if isinstance(v, Obj) and v.kind == "range":
            return list(v.info)
        if isinstance(v, Obj) and v.kind == "enumerate":
            inner = self.items(v.info)
            return None if inner is None else list(enumerate(inner))
        return None

    def comp(self, node, env):
        gens = node.generators
        results = []

        def walk(i, local):
            if len(results) > _MAX_ITEMS:
                raise _TooMany()
            if i == len(gens):
                results.append(self.ev(node.elt, local))
                return
            g = gens[i]
            it = self.ev(g.iter, local)
            items = self.items(it)
            if items is None or len(items) > _MAX_ITEMS:
                inner = dict(local)
                self.bind(g.target, self.element(it), inner)
                for cond in g.ifs:
                    self.ev(cond, inner)
                self.ev(node.elt, inner)
                raise _TooMany()
            for item in items:
                inner = dict(local)
                self.bind(g.target, item, inner)
                for cond in g.ifs:
                    self.ev(cond, inner)
                walk(i + 1, inner)
            if gens[i].ifs:
                raise _TooMany()          # a filter decides which items stay: the result isn't known exactly

        try:
            walk(0, dict(env))
        except _TooMany:
            # Not every item is known: the result as a whole isn't, but a listing stays a listing
            it = self.ev(gens[0].iter, env) if len(gens) == 1 else UNKNOWN
            if isinstance(it, PathSet) or (isinstance(it, Obj) and it.kind in ("walkfiles",)):
                return it
            return UNKNOWN
        return tuple(results)

    def subscript(self, node, env):
        base = _plain(self.ev(node.value, env))
        sl = node.slice
        if type(sl).__name__ == "Index":                      # Python 3.8
            sl = sl.value
        if isinstance(base, Mod) and base.name == "sys":
            return UNKNOWN
        if isinstance(base, Obj) and base.kind == "argv":
            i = self.ev(sl, env) if not _is_slice(sl) else UNKNOWN
            words = [self.script or "<script>"] + self.operands
            if isinstance(i, int) and -len(words) <= i < len(words):
                return words[i]
            if _is_slice(sl):
                return tuple(self.operands)
            return OneOf(self.operands) if self.operands else UNKNOWN
        if isinstance(base, Obj) and base.kind == "environ":
            key = self.ev(sl, env)
            return _env_value(key)
        if isinstance(sl, ast.Slice):
            lo = self.ev(sl.lower, env) if sl.lower is not None else None
            hi = self.ev(sl.upper, env) if sl.upper is not None else None
            st = self.ev(sl.step, env) if sl.step is not None else None
            if known(base) and isinstance(base, (str, bytes, tuple, list)) and all(x is None or isinstance(x, int) for x in (lo, hi, st)):
                try:
                    return base[lo:hi:st]
                except Exception:
                    return UNKNOWN
            return UNKNOWN
        key = self.ev(sl, env)
        if isinstance(base, OneOf):
            return _merge_all([self._index(b, key) for b in base.values])
        return self._index(base, key)

    def _index(self, base, key):
        if known(base) and known(key):
            try:
                if isinstance(base, dict):
                    return base[key] if key in base else UNKNOWN
                if isinstance(base, (str, bytes, tuple, list)) and isinstance(key, int):
                    return base[key]
            except Exception:
                return UNKNOWN
        if isinstance(base, tuple) and isinstance(key, int):
            try:
                return base[key]
            except IndexError:
                return UNKNOWN
        if isinstance(base, (tuple, list)) and not known(key) and base:
            return _merge_all(list(base))
        return UNKNOWN

    def attr(self, obj, name, node):
        if isinstance(obj, Mod):
            full = f"{obj.name}.{name}"
            if full == "sys.argv":
                return Obj("argv")
            if full == "os.environ":
                return Obj("environ")
            if full in ("os.sep",):
                return os.sep
            if full == "os.curdir":
                return "."
            if full == "os.linesep":
                return os.linesep
            if full in ("sys.stdin", "sys.stdout", "sys.stderr"):
                return Obj("stdio")
            if full == "sys.executable":
                return "python3"
            if full == "sys.platform":
                return UNKNOWN
            return Mod(full) if _is_module_name(full) else Func(full)
        if isinstance(obj, Func):
            return Func(f"{obj.name}.{name}")
        if isinstance(obj, Obj):
            if obj.kind == "path":
                p = obj.info
                if name in ("name", "stem", "suffix", "parent", "parts", "anchor"):
                    if not known(p):
                        return UNKNOWN if name != "parent" else Obj("path", UNKNOWN)
                    base = os.path.basename(p.rstrip("/\\"))
                    return {"name": base, "stem": os.path.splitext(base)[0], "suffix": os.path.splitext(base)[1],
                            "parent": Obj("path", os.path.dirname(p.rstrip("/\\")) or "."), "anchor": "",
                            "parts": tuple(x for x in p.replace("\\", "/").split("/") if x)}[name]
            if obj.kind in ("walkfile", "walkroot") and name in ("path", "name"):
                return obj
            if obj.kind == "args":
                return OneOf(self.operands) if self.operands else UNKNOWN
            if obj.kind == "instance" and isinstance(obj.info, UserClass):
                if name in obj.info.methods:
                    return BoundUser(obj.info.methods[name], obj)
                return UNKNOWN                              # what it holds isn't followed: unknown, never a guess
            return Func(f"<{obj.kind}>.{name}", bound=obj)
        if isinstance(obj, PathSet):
            if name in ("path",):
                return obj
            return Func(f"<listing>.{name}", bound=obj)
        if isinstance(obj, (str, bytes, tuple, list, dict, int, float)) or obj is None:
            return Func(f"<{type(obj).__name__}>.{name}", bound=obj)
        if isinstance(obj, UserClass):
            return obj.methods.get(name, UNKNOWN)
        return Func(f"<?>.{name}", bound=obj)

    # ── calls ──
    def call(self, node, env):
        fv = self.ev(node.func, env)
        args, star_unknown = [], False
        for a in node.args:
            if isinstance(a, ast.Starred):
                inner = self.items(self.ev(a.value, env))
                if inner is None:
                    star_unknown = True
                else:
                    args.extend(inner)
            else:
                args.append(self.ev(a, env))
        kwargs = {}
        for k in node.keywords:
            v = self.ev(k.value, env)
            if k.arg is None:
                if isinstance(v, dict):
                    kwargs.update({str(x): y for x, y in v.items()})
                else:
                    star_unknown = True
            else:
                kwargs[k.arg] = v
        if star_unknown:
            args.append(UNKNOWN)
        # parts.append(x), d.update(...), cmd.extend(...): the list or dict changes in place, so it is unknown from here
        if isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATORS and isinstance(fv, Func) \
                and (isinstance(fv.bound, (tuple, list, dict)) or fv.bound is UNKNOWN):
            self.poison(_root_name(node.func.value), env, containers_only=True)
        if isinstance(fv, UserFunc):
            return self.call_user(fv, args, kwargs, env, arg_nodes=[a for a in node.args if not isinstance(a, ast.Starred)]
                                  + [k.value for k in node.keywords])
        if isinstance(fv, BoundUser):
            return self.call_user(fv.func, [fv.obj] + args, kwargs, env)
        if isinstance(fv, UserClass):
            obj = Obj("instance", fv)
            for base in fv.bases:                          # a class built on a library's class: that library's code runs
                if isinstance(base, Func):
                    self.known_call(base, [], {}, node)
                elif not isinstance(base, UserClass):
                    self.effect("code", UNKNOWN, node, fv.name, why=f"makes a `{fv.name}`, built on a class only known while it runs")
            init = fv.methods.get("__init__")
            if init is not None:
                self.call_user(init, [obj] + args, kwargs, env)
            return obj
        if isinstance(fv, OneOf):
            return _merge_all([self.call_value(x, args, kwargs, node) for x in fv.values])
        return self.call_value(fv, args, kwargs, node)

    def call_value(self, fv, args, kwargs, node):
        if isinstance(fv, Func):
            return self.known_call(fv, args, kwargs, node)
        if isinstance(fv, UserFunc):
            return self.call_user(fv, args, kwargs, {})
        if isinstance(fv, BoundUser):
            return self.call_user(fv.func, [fv.obj] + args, kwargs, {})
        if isinstance(fv, (Mod, UserClass)):
            return UNKNOWN
        # A function picked while the code runs (getattr with a built name, a table lookup, a decoded name)
        self.effect("code", UNKNOWN, node, "<a function chosen while it runs>",
                    why="calls a function that is chosen while it runs, so nobody can tell which one first")
        return UNKNOWN

    def known_call(self, fv: Func, args, kwargs, node):
        name, bound = fv.name, fv.bound
        if name.startswith("builtins."):
            return self.builtin(name[9:], args, kwargs, node)
        top = name.split(".")[0]
        if bound is not None or name.startswith("<"):
            return self.method(name.rsplit(".", 1)[-1], bound, args, kwargs, node, name)
        if top in _PURE_MODULES or name in _PURE_CALLS:
            return self.module_call(name, args, kwargs, node)
        if top in _DATA_LIBS:
            leaf = name.rsplit(".", 1)[-1]
            if name in _UNSAFE_DATA_LOAD or name in ("yaml.load", "yaml.load_all") and not _safe_yaml_loader(node):
                self.effect("code", UNKNOWN, node, name,
                            why=f"runs `{name}`, which can build any Python object from the text, including code that runs as it loads")
            # an open file was checked where it was opened; a name or path is checked here
            elif leaf in _DATA_READ and args and not isinstance(args[0], Obj):
                self.effect("read", self.path_value(args[0]), node, name)
            elif leaf.startswith(_DATA_WRITE_PREFIX) and args and not isinstance(args[0], Obj):
                self.effect("write", self.path_value(args[0]), node, name)
            return Obj("data", name)
        if top.startswith("."):
            return UNKNOWN
        # A library Countersign has no model of: what it does is unknown
        self.effect("code", UNKNOWN, node, name, why=f"calls `{name}`, from a library Countersign has no model of")
        return UNKNOWN

    def path_value(self, v):
        v = self._path_value(v)
        if self.cwd_prefix:
            if self.cwd_prefix is UNKNOWN:
                return v if isinstance(v, str) and (os.path.isabs(v) or v.startswith("<")) else (v if isinstance(v, Temp) else UNKNOWN)
            if isinstance(v, str) and not os.path.isabs(v) and not v.startswith("<"):
                return os.path.join(self.cwd_prefix, v)
            if isinstance(v, PathSet) and not os.path.isabs(v.base):
                return PathSet(os.path.join(self.cwd_prefix, v.base), v.pattern, v.recursive, v.hidden)
        return v

    def _path_value(self, v):
        v = _plain(v)
        if isinstance(v, Obj) and v.kind == "path":
            return v.info
        if isinstance(v, Obj) and v.kind in ("walkfile", "walkroot", "walkfiles"):
            return v.info
        if isinstance(v, Obj) and v.kind == "tempfile":
            return Temp()
        if isinstance(v, OneOf):
            return _merge_all([self._path_value(x) for x in v.values])
        if isinstance(v, (str, PathSet, Temp)):
            return v
        if isinstance(v, bytes):
            try:
                return v.decode()
            except UnicodeDecodeError:
                return UNKNOWN
        if isinstance(v, int) and not isinstance(v, bool):
            return f"<file descriptor {v}>"
        return UNKNOWN

    def command_value(self, v, shell: bool):
        v = _plain(v)
        if isinstance(v, OneOf):
            return _merge_all([self.command_value(x, shell) for x in v.values])
        if isinstance(v, (tuple, list)):
            words = tuple(self.path_value(x) if isinstance(x, Obj) else x for x in v)
            if not all(isinstance(w, (str, int, float)) and not isinstance(w, bool) for w in words):
                return UNKNOWN
            words = tuple(str(w) for w in words)
            return " ".join(words) if shell and words else words
        if isinstance(v, bytes):
            try:
                v = v.decode()
            except UnicodeDecodeError:
                return UNKNOWN
        if isinstance(v, str):
            return v if shell else (v,)
        if isinstance(v, Obj) and v.kind == "path" and isinstance(v.info, str):
            return (v.info,)
        return UNKNOWN

    def environ_change(self, key, node):
        if risky_env(key):
            what = f"`{key}`" if isinstance(key, str) else "an environment variable named while it runs"
            self.effect("code", UNKNOWN, node, "os.environ", why=f"sets {what} for the programs it starts, which changes "
                        "which program runs or what it loads")

    def process_options(self, kwargs, node, name):
        """subprocess's env= and cwd=: a changed PATH (or GIT_*, LD_PRELOAD…) or folder changes what the command does."""
        env = kwargs.get("env")
        if env is not None:
            if not isinstance(env, dict):
                self.effect("code", UNKNOWN, node, name, why="starts the program with environment variables only known while it runs")
            else:
                for k in env:
                    if k != _INHERITED and risky_env(k):
                        self.environ_change(k, node)
                        break
        cwd = kwargs.get("cwd")
        if cwd is None:
            return self.cwd_prefix or None
        p = self.path_value(cwd)
        if not isinstance(p, str):
            self.effect("code", UNKNOWN, node, name, why="runs the program in a folder only known while it runs")
            return None
        return p

    def module_call(self, name, args, kwargs, node):
        a0 = args[0] if args else kwargs.get("path", kwargs.get("file", kwargs.get("src", UNKNOWN)))
        if name in ("os.chdir", "os.fchdir"):
            p = self.path_value(a0) if name == "os.chdir" else UNKNOWN
            if isinstance(p, str) and not self.cond and self.cwd_prefix is not UNKNOWN:
                self.cwd_prefix = os.path.join(self.cwd_prefix, p) if self.cwd_prefix else p
            else:
                self.cwd_prefix = UNKNOWN                  # every relative path after this is unknown
            return None
        if name.startswith(("sys.path", "sys.meta_path", "sys.path_hooks", "sys.modules", "sys.path_importer_cache")) \
                and name.rsplit(".", 1)[-1] in _MUTATORS | {"insert", "__setitem__"} or name in ("site.addsitedir", "site.main"):
            self.effect("code", UNKNOWN, node, name, why="changes where Python looks for modules, so later imports may load other code")
            return None
        if name in ("os.putenv", "os.unsetenv"):
            self.environ_change(a0, node)
            return None
        if name in _SHELL_RUN:
            where = self.process_options(kwargs, node, name)
            self.effect("run", self.command_value(a0 if args else kwargs.get("cmd", UNKNOWN), True), node, name, shell=True, cwd=where)
            return UNKNOWN if name != "os.popen" else Obj("pipe")
        if name in _ARGV_RUN:
            cmd = args[0] if args else kwargs.get("args", UNKNOWN)
            if name == "asyncio.create_subprocess_exec":
                cmd = tuple(args)
            shell = kwargs.get("shell", False)
            shell = True if not known(shell) else bool(shell)
            exe = kwargs.get("executable")
            if exe is not None:
                self.effect("run", UNKNOWN if not known(exe) else (str(self.path_value(exe)),), node, name,
                            why="names the program to run separately from its command line (`executable=`)")
            where = self.process_options(kwargs, node, name)
            self.effect("run", self.command_value(cmd, shell), node, name, shell=shell, cwd=where)
            return Obj("process") if name in ("subprocess.Popen", "subprocess.run") else UNKNOWN
        if name in _EXEC_RUN or name in _SPAWN_RUN:
            rest = args[1:] if name in _SPAWN_RUN else args
            if name.endswith(("v", "ve", "vp", "vpe")):
                words = rest[1] if len(rest) > 1 else UNKNOWN
            else:
                words = tuple(rest[1:]) if len(rest) > 1 else UNKNOWN
            if name.endswith(("le", "lpe")) and isinstance(words, tuple):
                words = words[:-1]
            self.effect("run", self.command_value(words, False), node, name)
            return UNKNOWN
        if name in ("os.posix_spawn", "os.posix_spawnp"):
            self.effect("run", self.command_value(args[1] if len(args) > 1 else UNKNOWN, False), node, name)
            return UNKNOWN
        if name == "os.startfile":
            self.effect("run", self.command_value(self.path_value(a0), False), node, name)
            return None
        if name in _DELETE:
            self.effect("delete", self.path_value(a0), node, name, tree=name == "shutil.rmtree")
            return None
        if name in _MOVE or name in _COPY or name in _LINK:
            src = self.path_value(args[0] if args else kwargs.get("src", UNKNOWN))
            dst = self.path_value(args[1] if len(args) > 1 else kwargs.get("dst", UNKNOWN))
            kind = "move" if name in _MOVE else ("copy" if name in _COPY else "write")
            self.effect(kind, (src, dst) if kind != "write" else dst, node, name)
            return dst if isinstance(dst, str) else None
        if name in _CHANGE:
            self.effect("change", self.path_value(a0), node, name)
            return None
        if name in ("shutil.make_archive", "os.truncate"):        # truncate empties the file: what it held is lost
            self.effect("write", self.path_value(a0), node, name)
            return UNKNOWN
        if name in ("shutil.unpack_archive",):
            self.effect("write", UNKNOWN, node, name, why="unpacks an archive; which files it writes can't be known first")
            return None
        if name in ("builtins.open", "io.open", "codecs.open", "os.open", "os.fdopen", "fileinput.input", "fileinput.FileInput",
                    "gzip.open", "bz2.open", "lzma.open", "tarfile.open", "zipfile.ZipFile", "shelve.open", "dbm.open"):
            return self.open_call(name, args, kwargs, node)
        if name in _UNSAFE_LOAD:
            if name.endswith(".loads"):
                self.effect("code", UNKNOWN, node, name, why=f"runs `{name}` on data, which can hold code that runs as it loads")
            return UNKNOWN
        if name == "sqlite3.connect":
            p = self.path_value(a0 if args else kwargs.get("database", UNKNOWN))
            self.effect("read", p, node, name, db=True)
            return Obj("db", p)
        if name in ("socket.create_connection",):
            self.effect("net", self.address(a0), node, name, sends=True)
            return Obj("socket", self.address(a0))
        if name in ("socket.socket", "socket.socketpair", "socket.fromfd"):
            return Obj("socket", None)
        if name in ("http.client.HTTPConnection", "http.client.HTTPSConnection"):
            return Obj("httpconn", a0 if args else kwargs.get("host", UNKNOWN))
        if name in ("smtplib.SMTP", "smtplib.SMTP_SSL", "ftplib.FTP", "ftplib.FTP_TLS", "telnetlib.Telnet", "imaplib.IMAP4",
                    "imaplib.IMAP4_SSL", "poplib.POP3", "xmlrpc.client.ServerProxy"):
            self.effect("net", a0 if args else kwargs.get("host", UNKNOWN), node, name, sends=True)
            return Obj("netclient", a0)
        if name in ("urllib.request.urlopen",):
            target = a0 if args else kwargs.get("url", UNKNOWN)
            data = args[1] if len(args) > 1 else kwargs.get("data")
            if isinstance(target, Obj) and target.kind == "request":
                url, req_data, method = target.info
                self.effect("net", url, node, name, sends=req_data is not None or method in ("POST", "PUT", "PATCH", "DELETE"),
                            method=method)
            else:
                self.effect("net", target, node, name, sends=data is not None, method="POST" if data is not None else "GET")
            return Obj("response")
        if name == "urllib.request.Request":
            url = a0 if args else kwargs.get("url", UNKNOWN)
            data = args[1] if len(args) > 1 else kwargs.get("data")
            method = kwargs.get("method", "POST" if data is not None else "GET")
            return Obj("request", (url, data, method if known(method) else UNKNOWN))
        if name in ("urllib.request.urlretrieve",):
            self.effect("net", a0, node, name, sends=False, method="GET")
            if len(args) > 1:
                self.effect("write", self.path_value(args[1]), node, name)
            return UNKNOWN
        if name == "webbrowser.open" or name.startswith("webbrowser.open"):
            self.effect("net", a0, node, name, sends=False, method="GET")
            return None
        top = name.split(".")[0]
        if top in _NET_LIBS:
            leaf = name.rsplit(".", 1)[-1].lower()
            if leaf in ("session", "client", "asyncclient", "clientsession", "poolmanager"):
                return Obj("session", name)
            if leaf in _HTTP_VERBS:
                return self.http(leaf, args, kwargs, node, name)
            return UNKNOWN
        if name in ("builtins.exec", "builtins.eval", "builtins.compile"):
            return self.builtin(name[9:], args, kwargs, node)
        if name in ("importlib.import_module", "builtins.__import__"):
            return self.builtin("__import__", args, kwargs, node)
        if name in ("runpy.run_path",):
            p = self.path_value(a0)
            self.effect("run", ("python3", p) if isinstance(p, str) else UNKNOWN, node, name)
            return UNKNOWN
        if name in ("runpy.run_module",):
            self.effect("run", ("python3", "-m", a0) if isinstance(a0, str) else UNKNOWN, node, name)
            return UNKNOWN
        if name.startswith(("ctypes.", "cffi.", "_ctypes.")):
            return UNKNOWN                                  # already reported at the import
        if name.startswith(("os.exec", "os.spawn", "os.fork", "os.kill", "os.killpg")):
            if name.startswith(("os.exec", "os.spawn")):
                self.effect("run", UNKNOWN, node, name)
            return UNKNOWN
        if name in ("importlib.reload", "importlib.util.spec_from_file_location", "importlib.machinery.SourceFileLoader",
                    "builtins.__build_class__", "code.interact", "code.InteractiveConsole", "codeop.compile_command"):
            self.effect("code", UNKNOWN, node, name, why=f"loads code with `{name}`")
            return UNKNOWN
        if name in ("zipfile.ZipFile.extractall", "tarfile.TarFile.extractall"):
            self.effect("write", UNKNOWN, node, name, why="unpacks an archive; which files it writes can't be known first")
            return None
        if name in ("logging.FileHandler", "logging.basicConfig"):
            p = kwargs.get("filename", args[0] if args and name == "logging.FileHandler" else None)
            if p is not None:
                self.effect("write", self.path_value(p), node, name)
            return UNKNOWN
        return self.fold(name, args, kwargs)

    def open_call(self, name, args, kwargs, node):
        a0 = args[0] if args else kwargs.get("file", kwargs.get("name", kwargs.get("filename", kwargs.get("files", UNKNOWN))))
        mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
        if name == "os.open":
            flags = args[1] if len(args) > 1 else kwargs.get("flags", UNKNOWN)
            writes = not (known(flags) and flags == os.O_RDONLY)
            self.effect("write" if writes else "read", self.path_value(a0), node, name)
            return UNKNOWN
        if name == "os.fdopen":
            return Obj("file", (UNKNOWN, mode))
        if name in ("fileinput.input", "fileinput.FileInput"):
            files = a0 if a0 is not UNKNOWN or args else kwargs.get("files", None)
            inplace = kwargs.get("inplace", False)
            for f in (files if isinstance(files, (tuple, list)) else [files]):
                if f is None:
                    continue
                self.effect("write" if (inplace or not known(inplace)) else "read", self.path_value(f), node, name)
            return Obj("file", (UNKNOWN, "r"))
        if name in ("zipfile.ZipFile", "tarfile.open", "shelve.open", "dbm.open"):
            mode = args[1] if len(args) > 1 else kwargs.get("mode", "r" if name != "shelve.open" else "c")
        p = self.path_value(a0)
        if isinstance(_plain(a0), Obj) and _plain(a0).kind == "stdio":
            return Obj("file", ("<stdio>", "r"))
        if not known(mode) or not isinstance(mode, str):
            self.effect("write", p, node, name, why="opens a file with a mode worked out while it runs")
            return Obj("file", (p, UNKNOWN))
        writes = any(c in mode for c in "wax+") or (name in ("shelve.open", "dbm.open") and mode in ("c", "n", "w"))
        self.effect("write" if writes else "read", p, node, name, mode=mode)
        return Obj("file", (p, mode))

    def address(self, v):
        v = _plain(v)
        if isinstance(v, tuple) and v:
            host = v[0]
            return host if known(host) and isinstance(host, str) else UNKNOWN
        if isinstance(v, str):
            return v
        return UNKNOWN

    def http(self, verb, args, kwargs, node, name):
        if verb == "request":
            method = args[0] if args else kwargs.get("method", UNKNOWN)
            url = args[1] if len(args) > 1 else kwargs.get("url", UNKNOWN)
        else:
            method, url = verb.upper(), (args[0] if args else kwargs.get("url", UNKNOWN))
        method = method.upper() if isinstance(method, str) else UNKNOWN
        files = kwargs.get("files")
        sends = method in ("POST", "PUT", "PATCH", "DELETE") or method is UNKNOWN or any(
            k in kwargs for k in ("data", "json", "files", "content"))
        uploads = []
        if files is not None:
            for f in (files.values() if isinstance(files, dict) else (files if isinstance(files, (tuple, list)) else [files])):
                f = _plain(f)
                if isinstance(f, tuple) and len(f) >= 2:
                    f = f[1]
                if isinstance(f, Obj) and f.kind == "file":
                    uploads.append(f.info[0])
                else:
                    uploads.append(UNKNOWN)
        data = kwargs.get("data")
        if isinstance(data, Obj) and data.kind == "file":
            uploads.append(data.info[0])
        self.effect("net", url, node, name, sends=sends, method=method, uploads=tuple(uploads))
        return Obj("response")

    def method(self, mname, obj, args, kwargs, node, full):
        obj = _plain(obj)
        a0 = args[0] if args else UNKNOWN
        # Methods of plain values: worked out
        if isinstance(obj, (str, bytes)) and known(obj):
            return self.str_method(obj, mname, args, kwargs)
        if isinstance(obj, (tuple, list, dict, int, float)) and not isinstance(obj, bool):
            if isinstance(obj, dict) and mname == "get":
                k = a0
                if known(k) and known(obj):
                    try:
                        return obj.get(k, args[1] if len(args) > 1 else None)
                    except TypeError:
                        return UNKNOWN
                return UNKNOWN
            if isinstance(obj, dict) and mname in ("keys", "values", "items") and known(obj):
                return tuple(getattr(obj, mname)())
            if isinstance(obj, (tuple, list)) and mname in ("index", "count") and known(obj) and known(a0):
                try:
                    return getattr(obj, mname)(a0)
                except Exception:
                    return UNKNOWN
            return UNKNOWN
        if isinstance(obj, Obj):
            k = obj.kind
            if k == "path":
                return self.path_method(obj, mname, args, kwargs, node)
            if k == "file":
                if mname in ("read", "readline", "readlines", "__iter__", "readable"):
                    return UNKNOWN
                return UNKNOWN
            if k == "environ":
                if mname == "get":
                    return _env_value(a0)
                if mname in ("update", "setdefault", "__setitem__"):
                    keys = list(a0.keys()) if isinstance(a0, dict) else ([a0] if mname != "update" else [UNKNOWN])
                    for key in keys + list(kwargs):
                        self.environ_change(key, node)
                    return None
                if mname in ("copy", "items", "keys", "values"):
                    return UNKNOWN
                return UNKNOWN
            if k == "db":
                if mname in ("execute", "executescript", "executemany"):
                    self.effect("sql", _plain(a0) if isinstance(_plain(a0), str) else UNKNOWN, node, full, db=obj.info)
                    return Obj("cursor", obj.info)
                if mname == "cursor":
                    return Obj("db", obj.info)
                if mname in ("backup",):
                    return UNKNOWN
                if mname in ("create_function", "create_aggregate", "load_extension", "enable_load_extension", "set_authorizer"):
                    if mname in ("load_extension",):
                        self.effect("code", UNKNOWN, node, full, why="loads a native SQLite extension")
                    return None
                return UNKNOWN
            if k == "cursor":
                if mname in ("execute", "executescript", "executemany"):
                    self.effect("sql", _plain(a0) if isinstance(_plain(a0), str) else UNKNOWN, node, full, db=obj.info)
                return obj if mname.startswith("execute") else UNKNOWN
            if k == "socket":
                if mname in ("connect", "connect_ex"):
                    self.effect("net", self.address(a0), node, full, sends=True)
                    return None
                if mname == "sendto":
                    self.effect("net", self.address(args[-1] if args else UNKNOWN), node, full, sends=True)
                    return None
                if mname in ("bind", "listen", "accept", "recv", "recv_into", "recvfrom", "settimeout", "setsockopt", "close",
                             "send", "sendall", "makefile", "fileno", "shutdown", "setblocking", "getsockname", "getpeername"):
                    return UNKNOWN
                return UNKNOWN
            if k == "httpconn":
                if mname == "request":
                    method = args[0] if args else kwargs.get("method", UNKNOWN)
                    body = args[2] if len(args) > 2 else kwargs.get("body")
                    self.effect("net", obj.info, node, full, sends=body is not None or method != "GET",
                                method=method if known(method) else UNKNOWN)
                return UNKNOWN
            if k == "session":
                low = mname.lower()
                if low in _HTTP_VERBS:
                    return self.http(low, args, kwargs, node, full)
                return UNKNOWN
            if k == "netclient":
                return UNKNOWN
            if k in ("process", "pipe", "response", "stdio", "data", "instance", "self", "request", "range", "enumerate", "args"):
                if k == "data" and mname.startswith(_DATA_WRITE_PREFIX) and args:
                    self.effect("write", self.path_value(a0), node, full)
                if k == "argparse" or mname == "parse_args":
                    return Obj("args")
                return UNKNOWN
            if k in ("tempfile",):
                return UNKNOWN
            if k in ("walkroot", "walkfile", "walkfiles"):
                return obj if mname in ("strip",) else UNKNOWN
            if k == "parser":
                if mname in ("parse_args", "parse_known_args"):
                    return Obj("args")
                return UNKNOWN
            if k == "archive":
                if mname in ("extractall", "extract"):
                    self.effect("write", UNKNOWN, node, full, why="unpacks an archive; which files it writes can't be known first")
                return UNKNOWN
            return UNKNOWN
        if isinstance(obj, PathSet):
            return UNKNOWN
        if isinstance(obj, UserClass):
            return UNKNOWN
        # A method on something that can't be followed (a function's parameter, an unknown library's object):
        # only a method that acts wherever it is called counts
        kind = _EFFECT_METHODS.get(mname)
        if kind == "sql":
            self.effect("sql", _plain(a0) if isinstance(_plain(a0), str) else UNKNOWN, node, full, db=UNKNOWN)
        elif kind == "run":
            self.effect("run", UNKNOWN, node, full)
        elif kind == "net":
            self.effect("net", UNKNOWN, node, full, sends=True)
        elif kind in ("delete", "write", "move"):
            self.effect(kind, UNKNOWN, node, full)
        return UNKNOWN

    def path_method(self, obj, mname, args, kwargs, node):
        p = obj.info
        a0 = args[0] if args else UNKNOWN
        if mname in ("read_text", "read_bytes"):
            self.effect("read", p, node, f"Path.{mname}")
            return UNKNOWN
        if mname == "open":
            mode = args[0] if args else kwargs.get("mode", "r")
            return self.open_call("builtins.open", [obj, mode], {}, node)
        if mname in ("write_text", "write_bytes", "touch", "mkdir", "chmod", "lchmod", "symlink_to", "hardlink_to"):
            self.effect("write" if mname in ("write_text", "write_bytes", "touch", "symlink_to", "hardlink_to") else "change", p, node, f"Path.{mname}")
            return None
        if mname in ("unlink", "rmdir"):
            self.effect("delete", p, node, f"Path.{mname}")
            return None
        if mname in ("rename", "replace"):
            dst = self.path_value(a0)
            self.effect("move", (p, dst), node, f"Path.{mname}")
            return Obj("path", dst)
        if mname in ("iterdir",):
            return PathSet(p, "*") if isinstance(p, str) else UNKNOWN
        if mname in ("glob", "rglob"):
            pat = a0 if isinstance(a0, str) else UNKNOWN
            if isinstance(p, str) and isinstance(pat, str):
                rec = mname == "rglob" or "**" in pat
                return PathSet(os.path.join(p, os.path.dirname(pat)) if "/" in pat and "**" not in pat else p,
                               os.path.basename(pat) or "*", rec, hidden=True)
            return UNKNOWN
        if mname in ("resolve", "absolute", "expanduser"):
            if isinstance(p, str):
                q = os.path.expanduser(p)
                return Obj("path", q if os.path.isabs(q) else os.path.join(self.cwd, q))
            return obj
        if mname in ("joinpath",):
            out = p
            for x in args:
                x = self.path_value(x)
                out = _pjoin(out, x) if isinstance(out, str) and isinstance(x, str) else UNKNOWN
            return Obj("path", out)
        if mname in ("with_name", "with_suffix", "with_stem") and isinstance(p, str) and isinstance(a0, str):
            d, base = os.path.split(p)
            stem, suf = os.path.splitext(base)
            new = {"with_name": a0, "with_suffix": stem + a0, "with_stem": a0 + suf}[mname]
            return Obj("path", os.path.join(d, new) if d else new)
        if mname in ("exists", "is_file", "is_dir", "stat", "lstat", "samefile", "is_symlink", "match", "owner", "group",
                     "relative_to", "as_posix", "__str__", "__fspath__"):
            if mname in ("as_posix", "__str__", "__fspath__"):
                return p
            return UNKNOWN
        return UNKNOWN

    def str_method(self, s, m, args, kwargs):
        if m == "join":
            items = self.items(args[0]) if args else None
            if items is None or not all(isinstance(x, type(s)) for x in items):
                if args and (isinstance(_plain(args[0]), PathSet)):
                    return UNKNOWN
                return UNKNOWN
            return self.cap(s.join(items))
        if m == "format" or m == "format_map":
            if all(known(a) for a in args) and all(known(v) for v in kwargs.values()):
                try:
                    return self.cap(s.format(*[_plain_str(a) for a in args], **{k: _plain_str(v) for k, v in kwargs.items()})
                                    if m == "format" else s.format_map(args[0]))
                except Exception:
                    return UNKNOWN
            return UNKNOWN
        if not all(known(a) for a in args) or not all(known(v) for v in kwargs.values()):
            return UNKNOWN
        if m in _STR_METHODS:
            try:
                return self.cap(getattr(s, m)(*args, **kwargs))
            except Exception:
                return UNKNOWN
        if m == "decode" and isinstance(s, bytes):
            try:
                return s.decode(*args, **kwargs)
            except Exception:
                return UNKNOWN
        return UNKNOWN

    def builtin(self, name, args, kwargs, node):
        a0 = args[0] if args else UNKNOWN
        if name == "open":
            return self.open_call("builtins.open", args, kwargs, node)
        if name in ("exec", "eval", "compile"):
            src = _plain(a0)
            if isinstance(src, bytes):
                try:
                    src = src.decode()
                except UnicodeDecodeError:
                    src = UNKNOWN
            if isinstance(src, str) and self.depth < _MAX_DEPTH:
                inner = Vetter(src, self.operands, self.cwd, self.script)
                inner.depth = self.depth + 1
                inner.steps = self.steps
                inner.run()
                self.steps = inner.steps
                if not inner.parsed:
                    self.effect("code", UNKNOWN, node, name, why=f"hands `{name}` text that isn't Python Countersign can parse")
                for e in inner.effects:
                    e = Effect(e)
                    e["line"] = getattr(node, "lineno", e["line"])
                    e["call"] = f"{name} → {e['call']}"
                    self.effects.append(e)
                if inner.too_complex:
                    self.too_complex = True
                return UNKNOWN
            if isinstance(src, Obj) and src.kind == "code":
                return UNKNOWN
            self.effect("code", UNKNOWN, node, name, why=f"runs code with `{name}` that is only put together while it runs")
            return UNKNOWN
        if name == "__import__":
            mod = _plain(a0)
            if isinstance(mod, str):
                self.check_module(mod, node)
                return Mod(mod.split(".")[0] if not kwargs.get("fromlist") and not (len(args) > 3 and args[3]) else mod)
            self.effect("code", UNKNOWN, node, "__import__", why="loads a module whose name is only known while it runs")
            return UNKNOWN
        if name in ("getattr",):
            obj, attr = _plain(a0), _plain(args[1]) if len(args) > 1 else UNKNOWN
            if isinstance(attr, str):
                if isinstance(obj, (Mod, Func, Obj, PathSet)) or obj is UNKNOWN or isinstance(obj, (str, bytes, tuple, list, dict)):
                    return self.attr(obj, attr, node)
                return UNKNOWN
            # A name worked out at run time on a module: any of its functions could be the one
            if isinstance(obj, (Mod, Obj)):
                return Obj("dynamic", obj)
            return UNKNOWN
        if name in ("setattr", "delattr"):
            obj = _plain(a0)
            if isinstance(obj, Mod):
                self.effect("code", UNKNOWN, node, name, why=f"changes the module `{obj.name}` while it runs")
            return None
        if name in ("globals", "locals", "vars"):
            return Obj("namespace")
        if name == "breakpoint":
            return None
        if name == "input":
            return UNKNOWN
        if name == "print":
            return None
        return self.fold("builtins." + name, args, kwargs)

    def fold(self, name, args, kwargs):
        """Pure functions worked out on known values: joins, decoders, chr(), os.path, the home folder."""
        if name in ("pathlib.Path", "pathlib.PurePath", "pathlib.PosixPath", "pathlib.WindowsPath", "os.path.join"):
            joined = _join_listing(args)
            if joined is not None:
                return Obj("path", joined) if name.startswith("pathlib") else joined
            if name.startswith("pathlib"):
                parts = [self.path_value(a) for a in args]
                if all(isinstance(x, str) for x in parts):
                    return Obj("path", os.path.join(*parts) if parts else ".")
                return Obj("path", UNKNOWN)
        fn = _PURE_CALLS.get(name)
        if fn is None:
            return _RESULT_OBJECTS.get(name, lambda s, a, k: UNKNOWN)(self, args, kwargs)
        try:
            return self.cap(fn(self, args, kwargs))
        except _TooMany:
            return UNKNOWN
        except Exception:
            return UNKNOWN


class _Budget(Exception):
    pass


class _TooMany(Exception):
    pass


def _merge_all(values):
    values = list(values)
    if not values:
        return UNKNOWN
    out = values[0]
    for v in values[1:]:
        out = _merge(out, v)
    return out


def _plain(v):
    return v


_MUTATORS = {"append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse", "update", "setdefault", "popitem",
             "add", "discard", "appendleft", "extendleft", "rotate", "__setitem__", "__delitem__", "__iadd__", "difference_update",
             "intersection_update", "symmetric_difference_update"}
_CORE_MODULES = {"sys", "builtins", "os", "subprocess", "importlib", "io", "shutil", "pathlib", "socket", "site", "posix", "nt"}
_PLAIN_DECORATORS = set(_PY.get("plain_decorators", ()))
_INHERITED = "<the environment as it is>"
# Environment variables that change which program runs, or what a program loads, for every program started after
_RISKY_ENV = set(_KNOW.get("environment", {}).get("risky", ()))
_RISKY_ENV_PREFIX = tuple(_KNOW.get("environment", {}).get("risky_prefixes", ()))


def risky_env(key) -> bool:
    if not isinstance(key, str):
        return True
    k = key.upper()
    return k in _RISKY_ENV or k.startswith(_RISKY_ENV_PREFIX)


def _root_name(node):
    while node is not None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, (ast.Attribute, ast.Subscript, ast.Starred)):
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        else:
            return None
    return None


def _root_module(v):
    name = getattr(v, "name", "") or ""
    return name.split(".")[0]


def _own_nodes(body):
    """The nodes of these statements, not counting the bodies of functions and classes defined inside them."""
    stack = list(body)
    while stack:
        n = stack.pop()
        yield n
        for child in ast.iter_child_nodes(n):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                yield child                                  # its name is set here; its body is its own
                continue
            stack.append(child)


def _assigned(body, stores_only: bool = False) -> set:
    """Every name these statements set, and (unless stores_only) every name whose list or dict they change in place."""
    out = set()
    for n in _own_nodes(body):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            out.add(n.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for alias in n.names:
                out.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(n, ast.ExceptHandler) and n.name:
            out.add(n.name)
        elif not stores_only:
            if isinstance(n, (ast.Subscript, ast.Attribute)) and isinstance(n.ctx, (ast.Store, ast.Del)):
                out.add(_root_name(n))
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _MUTATORS:
                out.add(_root_name(n.func.value))
            elif isinstance(n, ast.AugAssign):
                out.add(_root_name(n.target))
    out.discard(None)
    return out


def _jumps(body) -> bool:
    """A break or continue that belongs to this loop (not to a loop inside it)."""
    stack = list(body)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.Break, ast.Continue)):
            return True
        for child in ast.iter_child_nodes(n):
            if not isinstance(child, (ast.For, ast.AsyncFor, ast.While, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                stack.append(child)
            elif isinstance(child, (ast.For, ast.AsyncFor, ast.While)):
                stack.extend(child.orelse)                   # a loop's else belongs to the loop around it
    return False


def _mutates(fnode) -> bool:
    """True when a function changes a list, dict or object in place somewhere in its body."""
    for n in ast.walk(fnode):
        if isinstance(n, (ast.Subscript, ast.Attribute)) and isinstance(getattr(n, "ctx", None), (ast.Store, ast.Del)):
            return True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _MUTATORS:
            return True
        if isinstance(n, ast.AugAssign) and not isinstance(n.target, ast.Name):
            return True
    return False


def _listing(v):
    """The PathSet behind a value that stands for files found by a listing, or None."""
    if isinstance(v, PathSet):
        return v
    if isinstance(v, Obj) and v.kind in ("walkroot", "walkfile", "walkfiles"):
        return v.info
    if isinstance(v, Obj) and v.kind == "path" and isinstance(v.info, PathSet):
        return v.info
    return None


def _join_listing(args):
    """os.path.join / Path() with a listing among the parts: the files the listing finds, under the folder named."""
    ps = next((_listing(a) for a in args if _listing(a) is not None), None)
    if ps is None:
        return None
    first = args[0]
    if isinstance(first, Obj) and first.kind == "path":
        first = first.info
    if isinstance(first, str) and _listing(args[-1]) is not None and len(args) == 2:
        return PathSet(first, ps.pattern, ps.recursive, ps.hidden)
    if _listing(first) is not None and len(args) == 1:
        return ps
    if _listing(first) is not None and len(args) == 2 and _listing(args[1]) is not None:
        return ps                                          # os.path.join(root, f) inside os.walk
    last = args[-1]
    if _listing(first) is not None and isinstance(last, str) and "/" not in last and "\\" not in last:
        return PathSet(ps.base, last, True, True)          # every folder's config.json, at any depth
    return UNKNOWN


def _plain_str(v):
    if isinstance(v, Obj) and v.kind == "path":
        return v.info
    return v


def _is_slice(node) -> bool:
    return isinstance(node, ast.Slice) or type(node).__name__ == "ExtSlice"


def _safe_yaml_loader(node) -> bool:
    """yaml.load(text, Loader=yaml.SafeLoader) only builds plain data; any other loader, or none, can build objects."""
    if not isinstance(node, ast.Call):
        return False
    loader = next((k.value for k in node.keywords if k.arg == "Loader"), node.args[1] if len(node.args) > 1 else None)
    name = loader.attr if isinstance(loader, ast.Attribute) else loader.id if isinstance(loader, ast.Name) else ""
    return name in _SAFE_YAML_LOADERS


def _is_module_name(name: str) -> bool:
    return name in _PURE_MODULES or name.split(".")[0] in _DATA_LIBS and name.count(".") == 0


def _pjoin(a: str, b: str) -> str:
    return os.path.join(a, b) if a else b


def _pattern_names(pattern) -> list:
    names = []
    for n in ast.walk(pattern):
        for attr in ("name", "rest"):
            v = getattr(n, attr, None)
            if isinstance(v, str):
                names.append(v)
    return names


def _env_value(key):
    key = _plain(key)
    if isinstance(key, str) and key.upper() in _PATH_ENV:
        v = os.environ.get(key)
        return v if v is not None else UNKNOWN
    return UNKNOWN


def _all_known(*vals) -> bool:
    return all(known(v) and not isinstance(v, (Mod, Func, Obj, UserFunc, UserClass, OneOf)) for v in vals)


def _strs(vals) -> list:
    out = []
    for v in vals:
        if isinstance(v, Obj) and v.kind == "path":
            v = v.info
        if not isinstance(v, str):
            raise ValueError
        out.append(v)
    return out


def _seq(vetter, v):
    items = vetter.items(v)
    if items is None or len(items) > _MAX_ITEMS:
        raise _TooMany()
    return items


def _map(vetter, args, kwargs):
    if len(args) != 2:
        raise ValueError
    f, items = args[0], _seq(vetter, args[1])
    out = []
    for x in items:
        if isinstance(f, Func):
            out.append(vetter.known_call(f, [x], {}, None) if f.name.startswith("builtins.") else UNKNOWN)
        elif isinstance(f, UserFunc):
            out.append(vetter.call_user(f, [x], {}, {}))
        else:
            out.append(UNKNOWN)
    return tuple(out)


def _decode(data, kind):
    if isinstance(data, str):
        data = data.encode()
    return {"b64": base64.b64decode, "u64": base64.urlsafe_b64decode, "b32": base64.b32decode, "b16": base64.b16decode,
            "a85": base64.a85decode, "b85": base64.b85decode, "hex": binascii.unhexlify, "zlib": zlib.decompress,
            "gzip": gzip.decompress, "bz2": bz2.decompress, "lzma": lzma.decompress}[kind](data)


def _codecs(args, encode=False):
    data, codec = args[0], (args[1] if len(args) > 1 else "utf-8")
    c = codec.lower().replace("-", "_")
    if c in ("rot13", "rot_13"):
        return codecs.encode(data, "rot13") if isinstance(data, str) else UNKNOWN
    if encode:
        return codecs.encode(data, codec)
    if c in ("base64", "base_64", "hex", "zlib", "bz2", "uu", "quopri"):
        data = data.encode() if isinstance(data, str) else data
    return codecs.decode(data, codec)


def _need(vals):
    if not _all_known(*vals):
        raise ValueError
    return vals


_HOME = os.path.expanduser("~")

_PURE_CALLS = {
    "builtins.str": lambda v, a, k: (_plain_str(_need(a)[0]) if isinstance(_plain_str(a[0]), str) else str(_need(a)[0])) if a else "",
    "builtins.repr": lambda v, a, k: repr(_need(a)[0]),
    "builtins.chr": lambda v, a, k: chr(_need(a)[0]),
    "builtins.ord": lambda v, a, k: ord(_need(a)[0]),
    "builtins.int": lambda v, a, k: int(*_need(a)),
    "builtins.float": lambda v, a, k: float(*_need(a)),
    "builtins.bool": lambda v, a, k: bool(*_need(a)),
    "builtins.hex": lambda v, a, k: hex(_need(a)[0]),
    "builtins.oct": lambda v, a, k: oct(_need(a)[0]),
    "builtins.bin": lambda v, a, k: bin(_need(a)[0]),
    "builtins.len": lambda v, a, k: len(_seq(v, a[0])),
    "builtins.abs": lambda v, a, k: abs(_need(a)[0]),
    "builtins.round": lambda v, a, k: round(*_need(a)),
    "builtins.min": lambda v, a, k: min(_seq(v, a[0]) if len(a) == 1 else _need(a)),
    "builtins.max": lambda v, a, k: max(_seq(v, a[0]) if len(a) == 1 else _need(a)),
    "builtins.sum": lambda v, a, k: sum(_need(_seq(v, a[0]))),
    "builtins.bytes": lambda v, a, k: bytes(_seq(v, a[0])) if a and not isinstance(a[0], str) else bytes(*_need(a)),
    "builtins.bytearray": lambda v, a, k: bytes(_seq(v, a[0])) if a and not isinstance(a[0], str) else bytes(*_need(a)),
    "builtins.list": lambda v, a, k: tuple(_seq(v, a[0])) if a else (),
    "builtins.tuple": lambda v, a, k: tuple(_seq(v, a[0])) if a else (),
    "builtins.set": lambda v, a, k: tuple(dict.fromkeys(_seq(v, a[0]))) if a else (),
    "builtins.frozenset": lambda v, a, k: tuple(dict.fromkeys(_seq(v, a[0]))) if a else (),
    "builtins.sorted": lambda v, a, k: tuple(sorted(_need(_seq(v, a[0])), reverse=bool(k.get("reverse")))),
    "builtins.reversed": lambda v, a, k: tuple(reversed(_seq(v, a[0]))),
    "builtins.range": lambda v, a, k: Obj("range", range(*_need(a))) if len(range(*_need(a))) <= _MAX_ITEMS else UNKNOWN,
    "builtins.enumerate": lambda v, a, k: Obj("enumerate", a[0]),
    "builtins.zip": lambda v, a, k: tuple(zip(*[_seq(v, x) for x in a])),
    "builtins.map": _map,
    "builtins.dict": lambda v, a, k: dict(k) if not a else (dict(_seq(v, a[0])) if isinstance(a[0], tuple) else (a[0] if isinstance(a[0], dict) else UNKNOWN)),
    "builtins.format": lambda v, a, k: format(*_need(a)),
    "builtins.ascii": lambda v, a, k: ascii(_need(a)[0]),
    "builtins.isinstance": lambda v, a, k: UNKNOWN,
    "base64.b64decode": lambda v, a, k: _decode(_need(a)[0], "b64"),
    "base64.urlsafe_b64decode": lambda v, a, k: _decode(_need(a)[0], "u64"),
    "base64.standard_b64decode": lambda v, a, k: _decode(_need(a)[0], "b64"),
    "base64.decodebytes": lambda v, a, k: _decode(_need(a)[0], "b64"),
    "base64.b32decode": lambda v, a, k: _decode(_need(a)[0], "b32"),
    "base64.b16decode": lambda v, a, k: _decode(_need(a)[0], "b16"),
    "base64.a85decode": lambda v, a, k: _decode(_need(a)[0], "a85"),
    "base64.b85decode": lambda v, a, k: _decode(_need(a)[0], "b85"),
    "base64.b64encode": lambda v, a, k: base64.b64encode(_need(a)[0]),
    "binascii.unhexlify": lambda v, a, k: _decode(_need(a)[0], "hex"),
    "binascii.a2b_hex": lambda v, a, k: _decode(_need(a)[0], "hex"),
    "binascii.a2b_base64": lambda v, a, k: _decode(_need(a)[0], "b64"),
    "builtins.bytes.fromhex": lambda v, a, k: bytes.fromhex(_need(a)[0]),
    "zlib.decompress": lambda v, a, k: _decode(_need(a)[0], "zlib"),
    "gzip.decompress": lambda v, a, k: _decode(_need(a)[0], "gzip"),
    "bz2.decompress": lambda v, a, k: _decode(_need(a)[0], "bz2"),
    "lzma.decompress": lambda v, a, k: _decode(_need(a)[0], "lzma"),
    "codecs.decode": lambda v, a, k: _codecs(_need(a)),
    "codecs.encode": lambda v, a, k: _codecs(_need(a), encode=True),
    "builtins.str.maketrans": lambda v, a, k: str.maketrans(*_need(a)),
    "os.path.join": lambda v, a, k: os.path.join(*_strs(a)),
    "os.path.expanduser": lambda v, a, k: os.path.expanduser(_strs(a)[0]),
    "os.path.expandvars": lambda v, a, k: _strs(a)[0] if "$" not in _strs(a)[0] and "%" not in _strs(a)[0] else UNKNOWN,
    "os.path.abspath": lambda v, a, k: os.path.normpath(os.path.join(v.cwd, os.path.expanduser(_strs(a)[0]))),
    "os.path.realpath": lambda v, a, k: os.path.normpath(os.path.join(v.cwd, os.path.expanduser(_strs(a)[0]))),
    "os.path.normpath": lambda v, a, k: os.path.normpath(_strs(a)[0]),
    "os.path.basename": lambda v, a, k: os.path.basename(_strs(a)[0]),
    "os.path.dirname": lambda v, a, k: os.path.dirname(_strs(a)[0]),
    "os.path.splitext": lambda v, a, k: os.path.splitext(_strs(a)[0]),
    "os.path.split": lambda v, a, k: os.path.split(_strs(a)[0]),
    "os.path.relpath": lambda v, a, k: os.path.relpath(*_strs(a)) if len(a) > 1 else os.path.relpath(_strs(a)[0], v.cwd),
    "os.path.exists": lambda v, a, k: UNKNOWN,
    "os.path.isfile": lambda v, a, k: UNKNOWN,
    "os.path.isdir": lambda v, a, k: UNKNOWN,
    "os.getcwd": lambda v, a, k: v.cwd,
    "os.getcwdb": lambda v, a, k: v.cwd.encode(),
    "os.fspath": lambda v, a, k: _strs(a)[0],
    "os.fsencode": lambda v, a, k: _strs(a)[0].encode(),
    "os.fsdecode": lambda v, a, k: a[0].decode() if isinstance(a[0], bytes) else _strs(a)[0],
    "os.getenv": lambda v, a, k: _env_value(a[0]) if _env_value(a[0]) is not UNKNOWN else UNKNOWN,
    "os.path.expanduser.__call__": lambda v, a, k: UNKNOWN,
    "os.listdir": lambda v, a, k: PathSet(_strs(a)[0] if a else ".", "*"),
    "os.scandir": lambda v, a, k: PathSet(_strs(a)[0] if a else ".", "*"),
    "os.walk": lambda v, a, k: Obj("walk", PathSet(_strs(a)[0], "*", recursive=True)),
    "glob.glob": lambda v, a, k: _glob_set(_strs(a)[0], bool(k.get("recursive")), k.get("root_dir")),
    "glob.iglob": lambda v, a, k: _glob_set(_strs(a)[0], bool(k.get("recursive")), k.get("root_dir")),
    "pathlib.Path": lambda v, a, k: Obj("path", os.path.join(*_strs(a)) if a else "."),
    "pathlib.PurePath": lambda v, a, k: Obj("path", os.path.join(*_strs(a)) if a else "."),
    "pathlib.PosixPath": lambda v, a, k: Obj("path", os.path.join(*_strs(a)) if a else "."),
    "pathlib.WindowsPath": lambda v, a, k: Obj("path", os.path.join(*_strs(a)) if a else "."),
    "pathlib.Path.home": lambda v, a, k: Obj("path", _HOME),
    "pathlib.Path.cwd": lambda v, a, k: Obj("path", v.cwd),
    "tempfile.gettempdir": lambda v, a, k: __import__("tempfile").gettempdir(),
    "tempfile.mkdtemp": lambda v, a, k: Temp(),
    "tempfile.mkstemp": lambda v, a, k: (UNKNOWN, Temp()),
    "tempfile.mktemp": lambda v, a, k: Temp(),
    "shlex.split": lambda v, a, k: tuple(__import__("shlex").split(_strs(a)[0])),
    "shlex.quote": lambda v, a, k: __import__("shlex").quote(_strs(a)[0]),
    "shlex.join": lambda v, a, k: __import__("shlex").join(_strs(_seq(v, a[0]))),
    "operator.add": lambda v, a, k: v.binop(ast.Add(), a[0], a[1]),
    "operator.concat": lambda v, a, k: v.binop(ast.Add(), a[0], a[1]),
    "functools.reduce": lambda v, a, k: _reduce(v, a),
    "string.ascii_letters": lambda v, a, k: UNKNOWN,
    "json.dumps": lambda v, a, k: __import__("json").dumps(_need(a)[0]),
    "json.loads": lambda v, a, k: __import__("json").loads(_need(a)[0]),
    "urllib.parse.unquote": lambda v, a, k: __import__("urllib.parse").parse.unquote(_strs(a)[0]),
    "urllib.parse.unquote_plus": lambda v, a, k: __import__("urllib.parse").parse.unquote_plus(_strs(a)[0]),
    "urllib.parse.urljoin": lambda v, a, k: __import__("urllib.parse").parse.urljoin(*_strs(a)),
    "html.unescape": lambda v, a, k: __import__("html").unescape(_strs(a)[0]),
}
_STR_METHODS = {"upper", "lower", "strip", "lstrip", "rstrip", "replace", "split", "rsplit", "title", "capitalize", "swapcase",
                "casefold", "zfill", "center", "ljust", "rjust", "encode", "removeprefix", "removesuffix", "partition",
                "rpartition", "splitlines", "expandtabs", "translate", "hex", "startswith", "endswith", "find", "rfind",
                "count", "index", "isdigit", "isalpha", "isalnum", "isspace", "isupper", "islower"}


def _parser(v, a, k):
    return Obj("parser")


_RESULT_OBJECTS = {
    "argparse.ArgumentParser": _parser,
    "tempfile.NamedTemporaryFile": lambda v, a, k: Obj("tempfile"),
    "tempfile.TemporaryFile": lambda v, a, k: Obj("tempfile"),
    "tempfile.SpooledTemporaryFile": lambda v, a, k: Obj("tempfile"),
    "tempfile.TemporaryDirectory": lambda v, a, k: Obj("tempfile"),
    "io.StringIO": lambda v, a, k: Obj("stdio"),
    "io.BytesIO": lambda v, a, k: Obj("stdio"),
    "subprocess.PIPE": lambda v, a, k: UNKNOWN,
}


def _reduce(v, a):
    if len(a) < 2:
        raise ValueError
    f, items = a[0], _seq(v, a[1])
    acc = a[2] if len(a) > 2 else (items.pop(0) if items else UNKNOWN)
    for x in items:
        if isinstance(f, UserFunc):
            acc = v.call_user(f, [acc, x], {}, {})
        elif isinstance(f, Func) and f.name in ("operator.add", "operator.concat"):
            acc = v.binop(ast.Add(), acc, x)
        else:
            return UNKNOWN
    return acc


def _glob_set(pattern: str, recursive: bool, root):
    if root is not None and not isinstance(root, str):
        return UNKNOWN
    pattern = pattern.replace("\\", "/")
    folder, leaf = (pattern.rsplit("/", 1) + [""])[:2] if "/" in pattern else ("", pattern)
    rec = recursive and "**" in folder
    if rec:
        folder = folder.split("**", 1)[0].rstrip("/")
    if any(c in folder for c in "*?["):
        return PathSet(folder.split("*", 1)[0].rsplit("/", 1)[0] or ".", leaf or "*", True, hidden=False)
    base = os.path.join(root, folder) if root else (folder or ".")
    return PathSet(base, leaf or "*", rec, hidden=False)


import builtins as _builtins_module
_BUILTINS = set(dir(_builtins_module)) - {"__builtins__", "__loader__", "__spec__", "__build_class__"}


def vet(code: str, operands=(), cwd: str = "", script: str = "") -> Vetter:
    """Works out what this Python code does (see the module's docstring). Never raises."""
    v = Vetter(code, operands, cwd, script)
    try:
        return v.run()
    except Exception as err:            # never let the check itself break the hook
        v.error = v.error or f"couldn't be worked through ({type(err).__name__})"
        v.too_complex = True
        return v


def unresolved(v: Vetter) -> list:
    """The effects whose value is only known while the code runs, in order."""
    out = []
    for e in v.effects:
        val = e["value"]
        if e["kind"] == "move" or e["kind"] == "copy":
            ok = isinstance(val, tuple) and all(_path_known(x) for x in val)
        elif e["kind"] in ("read", "write", "delete", "change"):
            ok = _path_known(val)
        elif e["kind"] == "net":
            ok = all(isinstance(x, str) for x in alternatives(val)) and all(u is not UNKNOWN for u in e.get("uploads", ()))
        else:
            ok = known(val)
        if e.get("why") and e["kind"] in ("code",):
            ok = False
        if e.get("why") and e["kind"] == "write" and val is UNKNOWN:
            ok = False
        if not ok:
            out.append(e)
    return out


def _path_known(val) -> bool:
    return all(isinstance(x, (str, PathSet, Temp)) for x in alternatives(val))
