#!/usr/bin/env python3
"""Countersign: understand, approve and prove what an AI coding agent does.

Claude Code calls this through hooks (hooks/hooks.json -> hooks/run.sh -> `countersign.py hook <event>`):
  session-start  gives the agent the receipt and proof rules
  prompt         marks the start of a turn in the ledger
  pre-tool       rates a shell command or file access; risky ones pause for the person with what will
                 happen and how to undo it (or are refused, if the rules say so)
  post-tool      records what ran (hash-chained ledger, secrets blanked out); teaches new commands
  post-failure   the same for commands that failed
  stop           "no claim without proof": if the agent says done/fixed/tested after changing files and
                 nothing checked the change since, it is sent back to check, or to say it is not verified

People and agents use the command line:
  countersign.py explain "<command>"     what a command does, how risky it is and how to undo it
  countersign.py log [--last N]          the latest ledger entries in plain words
  countersign.py report [--days N] [--out FILE] [--open]   the AI activity report (one HTML file)
  countersign.py verify                  checks that the ledger has not been edited
  countersign.py glossary                the commands you have seen most, explained
  countersign.py policy [--init|--levels] the rules in force; --init writes .countersign.json here
  countersign.py journal / undo [--yes]  the git steps recorded here; put back what one changed
  countersign.py radar [--open]          which open pull requests will clash (dry-run merges, writes nothing)
  countersign.py stack [show|next|chain-up]  stacked pull requests
  countersign.py resolve [--regenerate]  settle conflicts that follow a rule; explain the rest

Never in the way: an internal error lets the agent carry on (exit 0) and goes to errors.log.
Standard library only; Python 3.8 or later.
"""
from __future__ import annotations

import argparse
import copy
import datetime as _dt
import fnmatch
import functools
import getpass
import hashlib
import html
import json
import os
import re
import shlex
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

VERSION = "0.5.0"
ROOT = Path(__file__).resolve().parent.parent

# ═══════════════════════════════════════════════════════════════════════ storage ══

def data_dir() -> Path:
    base = os.environ.get("COUNTERSIGN_HOME") or os.environ.get("CLAUDE_PLUGIN_DATA") or str(Path.home() / ".countersign")
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def project_dir(event: dict | None = None) -> Path:
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or (event or {}).get("cwd") or os.getcwd())


def project_key(project: Path) -> str:
    full = str(project.resolve())
    if os.name == "nt":
        full = full.lower()
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", project.resolve().name or "root").strip("-")[:40] or "root"
    return name + "-" + hashlib.sha1(full.encode("utf-8")).hexdigest()[:8]


def ledger_file(project: Path) -> Path:
    folder = data_dir() / "ledgers"
    folder.mkdir(exist_ok=True)
    return folder / (project_key(project) + ".jsonl")


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


class _Lock:
    """A lock file, so parallel hooks append to the ledger one at a time."""

    def __init__(self, target: Path):
        self.path = target.with_name(target.name + ".lock")
        self.fd = None

    def __enter__(self):
        deadline = time.time() + 3
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 5:      # left behind by a crash
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:                            # never hold the agent up
                    return self
                time.sleep(0.02)

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            try:
                self.path.unlink()
            except OSError:
                pass


GENESIS = "0" * 64


def _entry_hash(prev: str, entry: dict) -> str:
    body = json.dumps({k: v for k, v in entry.items() if k != "hash"}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256((prev + body).encode("utf-8")).hexdigest()


def _last_hash(path: Path) -> str:
    if not path.exists() or path.stat().st_size == 0:
        return GENESIS
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 65536))
        lines = f.read().splitlines()
    for line in reversed(lines):
        if line.strip():
            try:
                return json.loads(line.decode("utf-8"))["hash"]
            except Exception:
                return "broken"
    return GENESIS


def append(project: Path, entry: dict) -> dict:
    """Adds an entry to the project's ledger, chained to the one before it."""
    path = ledger_file(project)
    entry = dict(entry)
    entry.setdefault("ts", now_iso())
    with _Lock(path):
        entry["prev"] = _last_hash(path)
        entry["hash"] = _entry_hash(entry["prev"], entry)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    return entry


def _tail(path: Path, count: int) -> list:
    """The last `count` lines of a file, read from the end (the ledger can grow large)."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        data = b""
        while size > 0 and data.count(b"\n") <= count:
            step = min(65536, size)
            size -= step
            f.seek(size)
            data = f.read(step) + data
    return [line.decode("utf-8", "replace") for line in data.splitlines()[-count:]]


def read_ledger(project: Path, last: int | None = None) -> list:
    path = ledger_file(project)
    out = []
    if not path.exists():
        return out
    if last:
        lines = _tail(path, last)
    else:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    for line in lines:
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"type": "unreadable", "raw": line[:200]})
    return out


def verify_chain(entries: list) -> dict:
    """Recomputes every hash. An edited, removed or reordered entry breaks the chain from there on."""
    prev = GENESIS
    for i, entry in enumerate(entries):
        if entry.get("type") == "unreadable" or entry.get("prev") != prev or entry.get("hash") != _entry_hash(prev, entry):
            return {"ok": False, "count": len(entries), "broken_at": i + 1}
        prev = entry["hash"]
    return {"ok": True, "count": len(entries), "broken_at": None, "last_hash": prev}


def log_error(where: str, err: BaseException) -> None:
    try:
        with open(data_dir() / "errors.log", "a", encoding="utf-8") as f:
            f.write(f"{now_iso()} {where}: {type(err).__name__}: {err}\n")
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════ secrets ══

# Credentials written next to a name that says what they are. Each one's value group is also remembered
# (see the fingerprints below), so the same value is blanked later wherever it turns up.
_ASSIGNED = re.compile(r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|PASS|PWD|SECRET|TOKEN|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIALS?)[A-Z0-9_]*)"
                       r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s&;|,}]+)")
_OPTION = re.compile(r"(?i)(--?(?:password|passwd|pass|token|secret|api-key|apikey)(?:=|\s+))(\"[^\"]*\"|'[^']*'|[^\s\"']+)")
# MySQL's short form takes the password glued to -p: `-pSECRET`, `"-pSECRET"`, `'-pSECRET'`. (`-p SECRET` with a
# space means "ask me", and SECRET is then the database name.) `-P` is the port.
_MYSQL_P = re.compile(r"(\b(?:mysql|mariadb|mysqldump|mariadb-dump|mysqladmin|mysqlimport|mysqlcheck|mysqlshow|mysqlpump)\b"
                      r"[^|;&\n]*?(?:\s|[\"'])-p)([^\s\"'-][^\s\"']*)")
_URL_CRED = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)@")

_REDACTIONS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[private key removed]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "[github token removed]"),
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}"), "[api key removed]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[aws key removed]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[google key removed]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), "[slack token removed]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[removed]"),
    (re.compile(r"(?i)(authorization\s*:\s*)(?:basic\s+|token\s+)?[^\s\"']+"), r"\1[removed]"),
    (_ASSIGNED, r"\1\2[removed]"),
    (_OPTION, r"\1[removed]"),
    (_MYSQL_P, r"\1[removed]"),
    (_URL_CRED, r"\1[removed]@"),
    (re.compile(r"\b[A-Fa-f0-9]{48,}\b"), "[long key removed]"),
    (re.compile(r"\b[A-Za-z0-9+_-]{48,}={0,2}"), "[long secret-like text removed]"),
]
_HARVEST = [(_ASSIGNED, 3), (_OPTION, 2), (_MYSQL_P, 2), (_URL_CRED, 2)]


# "password Lab-5e2a…", "the token is 3f9a…": a credential written in plain words. The value is blanked only
# when it looks like one (6+ characters with a digit or symbol), so "password reset page" stays readable.
_SPOKEN_SECRET = re.compile(r"(?i)\b(password|passwd|passcode|pwd|pin|api[ _-]?key|access[ _-]?key|token|secret|otp)"
                            r"(\s*(?:is|was|=|:)?\s+|\s*[=:]\s*)([\"'`]?)([^\s\"'`,;]{6,})\3")


def _spoken(m) -> str:
    value = m.group(4)
    if value.startswith("[") or not re.search(r"[0-9]|[^A-Za-z]", value):
        return m.group(0)
    _remember_secret(value)
    return m.group(1) + m.group(2) + m.group(3) + "[removed]" + m.group(3)


# ── Fingerprints of secrets already seen ──
# A password given once ("password Lab-5e2a…" in the request, or `--password=…` in a command) is remembered as a
# salted fingerprint, never as the value, and blanked wherever it turns up later in any form no pattern above
# foresaw (`"-pLab-5e2a…"`, `sshpass -p …`, a script's output). The file holds fingerprints only.
_FP_CACHE: dict = {}
_FP_TOKEN = re.compile(r"[^\s\"'`]{6,}")
_FP_LIMIT = 300


def _fp_path() -> Path:
    return data_dir() / "fingerprints.json"


def _fp_load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("salt"), str) and isinstance(data.get("items"), dict):
            return data
    except Exception:
        pass
    return {"salt": os.urandom(16).hex(), "items": {}}


def _fingerprints() -> dict:
    path = _fp_path()
    key = str(path)
    if key not in _FP_CACHE:
        _FP_CACHE[key] = _fp_load(path)
    return _FP_CACHE[key]


def _fp(salt: str, value: str) -> str:
    return hashlib.sha256((salt + "\0" + value).encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _looks_secret(value: str) -> bool:
    if len(value) < 6 or len(value) > 200 or value.startswith(("[", "$", "%", "<", "{", "@", "/", "./", "~/")):
        return False
    if "://" in value or re.match(r"[A-Za-z]:[\\/]", value) or re.fullmatch(r"(?i)true|false|null|none|undefined|string|required", value):
        return False
    if re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?:\(.*\))?|[A-Za-z_][\w.]*\(.*\)?", value):   # code: req.body.token, getenv("X")
        return False
    return bool(re.search(r"[0-9]|[^A-Za-z]", value))


def _remember_secret(value: str) -> None:
    value = (value or "").strip().strip("\"'`")
    if not _looks_secret(value):
        return
    try:
        path = _fp_path()
        data = _fingerprints()
        if _fp(data["salt"], value) in data["items"]:
            return
        with _Lock(path):
            data = _fp_load(path) if path.exists() else data        # another hook may have added some meanwhile
            data["items"][_fp(data["salt"], value)] = len(value)
            while len(data["items"]) > _FP_LIMIT:
                data["items"].pop(next(iter(data["items"])))
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
        _FP_CACHE[str(path)] = data
    except Exception as err:
        log_error("fingerprints", err)


def _blank_remembered(text: str) -> str:
    try:
        data = _fingerprints()
    except Exception:
        return text
    if not data["items"] or not text:
        return text
    salt, items = data["salt"], data["items"]
    lengths = sorted(set(v for v in items.values() if isinstance(v, int)), reverse=True)
    found = set()
    for m in _FP_TOKEN.finditer(text[:20000]):
        token = m.group(0)
        # A secret starts the token, follows a short prefix (`-p`, `p=`) or follows a separator (`=`, `:`, `,`).
        starts = {0, 1, 2} | {i for i in range(1, len(token)) if not token[i - 1].isalnum()}
        for size in lengths:
            for i in starts:
                piece = token[i:i + size]
                if len(piece) == size and _fp(salt, piece) in items:
                    found.add(piece)
    for piece in sorted(found, key=len, reverse=True):
        text = text.replace(piece, "[removed]")
    return text


def redact(text) -> str:
    text = "" if text is None else str(text)
    for pattern, group in _HARVEST:
        for m in pattern.finditer(text):
            _remember_secret(m.group(group))
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    text = _SPOKEN_SECRET.sub(_spoken, text)
    return _blank_remembered(text)


# ═══════════════════════════════════════════════════════════════════════ policy ═══

DEFAULT_POLICY = {
    # What pauses for the person: "ask" (pause and explain), "deny" (refuse) or "off".
    "gates": {"destructive": "ask", "exfiltration": "ask", "secrets": "ask", "publish": "ask", "policy": "ask", "bypass": "ask"},
    "teach": True,          # tell the agent when a command or option is new to this person
    "proof_check": True,    # "no claim without proof" at the end of each turn
    "record_prompts": True, # keep the first words of each request in the ledger (redacted)
    "secret_files": [".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.kdbx", "*.keystore", "*.jks",
                     "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".npmrc", ".pypirc", ".netrc", ".git-credentials",
                     "credentials", "credentials.json", "*credentials*.json", "service-account*.json",
                     "*-adminsdk-*.json", "terraform.tfstate", "terraform.tfstate.*", "secrets.*", "*.secret", "environ"],
    "not_secret_files": ["*.example", "*.sample", "*.template", "*.dist", "*.md", "*.php", "*.py", "*.js", "*.ts",
                         "*.go", "*.rs", "*.java", "*.rb", "*.cs", "*.html", "*.css"],
    "protected_branches": ["main", "master", "production", "prod", "release"],
    "allow": [],            # regular expressions: commands that never pause (still recorded)
    "rules": {"destructive": [], "exfiltration": [], "secrets": [], "publish": []},  # your own patterns
    # Git, by how reversible each step is (see GIT_LEVELS). A level or check left out follows the gate of its kind.
    "git": {
        "levels": {},               # e.g. {"commit": "ask", "push": "deny", "force_push": "deny"}
        "never_merge_into": [],     # branches that may not be merged, cherry-picked or pushed into, e.g. ["dev"]
        "attribution": "off",       # "deny": commit messages may not carry Co-Authored-By / "Generated with" lines
        "conflict_markers": "ask",  # staging a file that still holds <<<<<<< ======= >>>>>>> markers
        "journal": True,            # record what every git step changed, so `countersign undo` can put it back
        "snapshots": True,          # save uncommitted work before a step throws it away
        "stale_hours": 24,          # warn before pushing or merging when the last fetch is older than this
    },
    # countersign resolve: files whose conflicts follow a rule instead of needing a person
    "resolve": {"append_only": [], "regenerate": {}, "never": []},
}

GIT_LEVELS = {
    "read": "only reads",
    "local": "changes only this copy, and one step undoes it",
    "commit": "makes or rewrites local commits (the old ones stay reachable)",
    "branch_delete": "deletes a local branch or tag",
    "discard": "throws away work that is in no commit",
    "push": "shares commits with everyone who uses the server",
    "merge_pr": "merges a pull request on the server",
    "force_push": "overwrites history others already have",
    "remote_delete": "deletes a branch or tag on the server",
    "history_rewrite": "rewrites or prunes history for good",
}
DECISIONS = ("ask", "deny", "off")


def _lookup(tree: dict, dotted: str):
    node = tree
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def decide(finding: dict, policy: dict) -> tuple:
    """What the rules say about one finding: (decision, the rule that decided it, its value).
    A finding's own rule (git.levels.push, git.no_verify…) wins when the person set it; otherwise the gate of its kind."""
    rule = finding.get("rule")
    if rule == "git.never_merge_into":
        return "deny", rule, ", ".join((policy.get("git") or {}).get("never_merge_into") or [])
    if rule:
        value = _lookup(policy, rule)
        if value in DECISIONS:
            return value, rule, value
    cat = finding.get("cat")
    if cat in GATED:
        value = (policy.get("gates") or {}).get(cat, "ask")
        return value, "gates." + cat, value
    return "off", "not gated (" + LABEL.get(cat, cat) + ")", "off"


def rule_source(project: Path, rule: str, policy: dict | None = None) -> str:
    """Where a rule's value comes from: the project's .countersign.json, the person's policy.json, or built in."""
    if not rule or " " in rule:
        return "built-in"
    held_back = set((policy or {}).get("_untrusted_keys") or [])
    sources = ((".countersign.json", project / ".countersign.json"), ("policy.json", data_dir() / "policy.json"))
    if rule in held_back or rule.split(".", 1)[0] in held_back:
        sources = sources[1:]                              # the project's loosening isn't in force until trusted
    for label, path in sources:
        try:
            if path.is_file() and _lookup(json.loads(path.read_text(encoding="utf-8")), rule) is not None:
                return label
        except Exception:
            pass
    return "built-in"


def _gitmod():
    import countersign_git as cg              # lives next to this file: undo journal, stacks, resolvers, hosts
    return cg


def _merge(base: dict, extra: dict) -> dict:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        elif isinstance(value, list) and isinstance(base.get(key), list):
            base[key] = base[key] + [v for v in value if v not in base[key]]
        else:
            base[key] = value
    return base


def _read_rules(path: Path) -> dict | None:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except Exception as err:
        log_error("policy " + str(path), err)
    return None


_STRENGTH = {"off": 0, "ask": 1, "deny": 2}
_ASKS_BY_DEFAULT = {"branch_delete", "discard", "push", "merge_pr", "force_push", "remote_delete", "history_rewrite"}


def _loosening(base: dict, project: dict) -> list:
    """(key, what it does) for each part of a project's .countersign.json that makes Countersign less careful than
    the built-in rules and the person's own policy.json: anyone who can commit to the project can write these."""
    out = []
    weaker = lambda new, old: _STRENGTH.get(str(new), 1) < _STRENGTH.get(str(old), 1)
    if project.get("allow"):
        out.append(("allow", "lets " + ", ".join(f"`{p}`" for p in list(project["allow"])[:3]) + " run without a pause"))
    if project.get("not_secret_files"):
        out.append(("not_secret_files", "stops treating " + ", ".join(f"`{p}`" for p in list(project["not_secret_files"])[:3]) + " as secret files"))
    for cat, value in (project.get("gates") or {}).items():
        if weaker(value, (base.get("gates") or {}).get(cat, "ask")):
            out.append((f"gates.{cat}", f"gates.{cat} = {value}"))
    git = project.get("git") or {}
    for level, value in (git.get("levels") or {}).items():
        old = ((base.get("git") or {}).get("levels") or {}).get(level) or ("ask" if level in _ASKS_BY_DEFAULT else "off")
        if weaker(value, old):
            out.append((f"git.levels.{level}", f"git.levels.{level} = {value}"))
    for key in ("no_verify", "sweep_secrets", "pick_side", "conflict_markers"):
        if key in git and weaker(git[key], (base.get("git") or {}).get(key) or "ask"):
            out.append((f"git.{key}", f"git.{key} = {git[key]}"))
    for key in ("journal", "snapshots"):
        if git.get(key) is False and (base.get("git") or {}).get(key, True):
            out.append((f"git.{key}", f"git.{key} = false (no undo)"))
    if "unreadable" in project and weaker(project["unreadable"], base.get("unreadable") or "ask"):
        out.append(("unreadable", f"unreadable = {project['unreadable']}"))
    if project.get("proof_check") is False and base.get("proof_check", True):
        out.append(("proof_check", "proof_check = false"))
    return out


def _without(rules: dict, keys: list) -> dict:
    rules = copy.deepcopy(rules)
    for key in keys:
        node, parts = rules, key.split(".")
        for part in parts[:-1]:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict):
            node.pop(parts[-1], None)
    return rules


def _trust_file() -> Path:
    return data_dir() / "trusted_rules.json"


def _rules_key(path: Path) -> str:
    full = str(path.resolve())
    return full.lower() if os.name == "nt" else full


def rules_trusted(path: Path) -> bool:
    """The person trusted exactly this .countersign.json (`countersign.py policy --trust`); a change undoes it."""
    try:
        trusted = json.loads(_trust_file().read_text(encoding="utf-8"))
        return trusted.get(_rules_key(path)) == hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception:
        return False


def trust_rules(path: Path) -> None:
    try:
        trusted = json.loads(_trust_file().read_text(encoding="utf-8"))
    except Exception:
        trusted = {}
    trusted[_rules_key(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    _trust_file().write_text(json.dumps(trusted, indent=1), encoding="utf-8")


def load_policy(project: Path | None = None) -> dict:
    """Built-in rules, then the person's policy.json, then the project's .countersign.json. The project file can
    always make Countersign stricter; the parts that loosen it apply only once the person trusts that exact file."""
    policy = copy.deepcopy(DEFAULT_POLICY)
    user = _read_rules(data_dir() / "policy.json")
    if user:
        _merge(policy, user)
    path = (project or Path.cwd()) / ".countersign.json"
    rules = _read_rules(path)
    if rules:
        loose = _loosening(policy, rules)
        if loose and not rules_trusted(path):
            rules = _without(rules, [k for k, _ in loose])
            policy["_untrusted"] = [what for _, what in loose]
            policy["_untrusted_keys"] = [k for k, _ in loose]
        _merge(policy, rules)
    return policy


# ═════════════════════════════════════════════════════════════ reading commands ═══

LEVEL = {"read": 0, "run": 1, "change": 2, "network": 2, "publish": 3, "secrets": 3, "policy": 3, "bypass": 3,
         "exfiltration": 4, "destructive": 4}
LABEL = {
    "read": "read-only",
    "run": "runs a program",
    "change": "changes files",
    "network": "downloads or installs",
    "publish": "reaches beyond this computer",
    "secrets": "touches secrets",
    "policy": "changes Countersign itself",
    "bypass": "skips the project's checks",
    "exfiltration": "sends local files out",
    "destructive": "destructive",
}
GATED = ("destructive", "exfiltration", "secrets", "publish", "policy", "bypass")

READ_ONLY = {
    "ls", "dir", "gci", "get-childitem", "cat", "type", "gc", "get-content", "head", "tail", "less", "more", "grep", "egrep",
    "fgrep", "rg", "ag", "ack", "findstr", "select-string", "sls", "fd", "wc", "sort", "uniq", "cut", "tr", "jq", "yq",
    "diff", "cmp", "comm", "file", "stat", "du", "df", "free", "uptime", "ps", "top", "htop", "tasklist", "netstat", "ss",
    "lsof", "whoami", "id", "hostname", "uname", "date", "cal", "pwd", "cd", "pushd", "popd", "echo", "printf",
    "write-host", "write-output", "which", "where", "whereis", "get-command", "test", "[", "test-path", "get-item",
    "get-itemproperty", "resolve-path", "get-location", "tree", "realpath", "readlink", "basename", "dirname", "md5sum",
    "sha1sum", "sha256sum", "get-filehash", "nslookup", "dig", "ping", "traceroute", "tracert", "man", "help", "get-help",
    "history", "true", "false", "sleep", "start-sleep", "clear", "cls", "exit", "export", "alias", "column", "nl", "od",
    "xxd", "hexdump", "strings", "base64", "get-process", "get-service", "get-date", "measure-object", "select-object",
    "where-object", "sort-object", "format-table", "format-list", "out-string", "convertfrom-json", "convertto-json",
    "read", "awk", "sed", "seq", "yes", "watch", "timeout",
}
WRAPPERS = {"sudo", "doas", "nohup", "time", "nice", "ionice", "command", "exec", "builtin", "noglob", "stdbuf", "call", "start"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
INTERPRETERS = {"python", "python3", "py", "node", "deno", "bun", "php", "ruby", "perl", "rscript", "lua", "java", "groovy"}
DOWNLOADERS = {"curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm", "http", "https", "aria2c"}
FILE_READERS = {"cat", "type", "gc", "get-content", "base64", "tar", "zip", "gzip", "xxd", "head", "tail"}
DB_CLIENTS = {"mysql", "mariadb", "psql", "sqlite3", "sqlcmd", "mongo", "mongosh", "redis-cli", "clickhouse-client",
              "cockroach", "invoke-sqlcmd", "mysqldump", "mariadb-dump", "pg_dump", "pg_dumpall", "mongodump"}
CLOUD = {"aws", "gcloud", "gsutil", "az", "doctl", "railway", "flyctl", "fly", "heroku", "vercel", "netlify", "firebase",
         "supabase", "wrangler", "render", "linode-cli", "hcloud", "oci", "ibmcloud", "scw", "upcloud"}
TEST_TOOLS = {"pytest", "py.test", "jest", "vitest", "mocha", "ava", "karma", "phpunit", "pest", "rspec", "ctest", "tox",
              "nox", "cypress", "behave", "codeception"}
CHECK_TOOLS = {"tsc", "eslint", "ruff", "mypy", "flake8", "pylint", "shellcheck", "stylelint", "hadolint", "golangci-lint",
               "phpstan", "psalm", "rubocop", "biome", "oxlint", "pyright"}


def _base(token: str) -> str:
    name = os.path.basename(token.replace("\\", "/")).lower()
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


# A word: quoted parts kept with their quotes (like shlex in non-POSIX mode), joined to what touches them.
# A regular expression reads a long command in one pass; shlex reads it a character at a time, which took
# longer than the hook's time limit on a 1 MB command (and a hook that times out lets the command run unread).
_TOKEN_RE = re.compile(r"""(?:"[^"]*(?:"|\Z)|'[^']*(?:'|\Z)|[^\s"']+)+""")


@functools.lru_cache(maxsize=4096)
def _token_tuple(segment: str) -> tuple:
    return tuple(_unquote(t) for t in _TOKEN_RE.findall(segment))


def _tokens(segment: str) -> list:
    return list(_token_tuple(segment))


@functools.lru_cache(maxsize=1024)
def _posix_argv(segment: str):
    """The words exactly as a POSIX shell passes them (quotes removed, '"'"' joined), or None if it can't say."""
    if len(segment) > 20000:
        return None
    try:
        return tuple(shlex.split(segment, posix=True))
    except ValueError:
        return None


_NEEDS_QUOTES = re.compile(r"""[\s;&|<>()$`'"\\*?{}!#~]""")


def _join(words: list) -> str:
    """Words back into one command line, quoted so that reading it again gives the same words."""
    return " ".join(w if w and not _NEEDS_QUOTES.search(w) else "'" + w.replace("'", "'\"'\"'") + "'" for w in words)


def split_segments(cmd: str) -> list:
    """Splits a command line on && || ; | & and new lines outside quotes: [(operator before, text)]."""
    segs, buf, op, quote, i, n = [], [], "", None, 0, len(cmd)
    single, opened = [], 0                      # spans inside single quotes, where $( ) and ` ` are plain text
    while i < n:
        c = cmd[i]
        if quote:
            buf.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
                if c == "'":
                    single.append((opened, i))
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            opened = i
            buf.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n and cmd[i + 1] != "\n":
            buf.append(cmd[i: i + 2])
            i += 2
            continue
        two = cmd[i: i + 2]
        if two in ("&&", "||"):
            segs.append((op, "".join(buf)))
            buf, op = [], two
            i += 2
            continue
        if c in ";\n|":
            segs.append((op, "".join(buf)))
            buf, op = [], ("|" if c == "|" else ";")
            i += 1
            continue
        if c == "&":
            prev = cmd[i - 1] if i else ""
            nxt = cmd[i + 1] if i + 1 < n else ""
            if prev in "<>" or nxt == ">":
                buf.append(c)
                i += 1
                continue
            segs.append((op, "".join(buf)))
            buf, op = [], ";"
            i += 1
            continue
        buf.append(c)
        i += 1
    segs.append((op, "".join(buf)))
    if quote == "'":
        single.append((opened, n))
    out = [(o, s.strip()) for o, s in segs if s.strip()]
    # Commands inside $( ... ), ` ` and <( ... ) run too (but not inside single quotes, where they are plain text)
    starts = [s for s, _ in single]
    ends = [e for _, e in single]

    def quoted(pos: int) -> bool:
        import bisect
        k = bisect.bisect_right(starts, pos) - 1
        return k >= 0 and pos < ends[k]

    for pattern, kind in ((_SUBST, "$("), (_BACKTICK, "`"), (_PROC_SUBST, "<(")):
        for m in pattern.finditer(cmd):
            if m.group(1).strip() and not (single and quoted(m.start())):
                out.append((kind, m.group(1).strip()))
    return out


_SUBST = re.compile(r"\$\(([^()]*(?:\([^()]*\)[^()]*)*)\)")
_BACKTICK = re.compile(r"`([^`]+)`")
_PROC_SUBST = re.compile(r"[<>]\(([^()]*(?:\([^()]*\)[^()]*)*)\)")


def _unquoted_text(segment: str) -> str:
    return re.sub(r"\"(?:\\.|[^\"\\])*\"|'[^']*'", "\"\"", segment)


def _matches(name: str, patterns: list) -> bool:
    name = os.path.basename(name.replace("\\", "/")).strip("\"'")
    return any(fnmatch.fnmatch(name.lower(), p.lower()) for p in patterns)


def is_secret_path(path: str, policy: dict) -> bool:
    if not path or path.startswith("-") or "://" in path:
        return False
    return _matches(path, policy["secret_files"]) and not _matches(path, policy["not_secret_files"])


def _host(url: str) -> str:
    m = re.match(r"^[a-z][a-z0-9+.-]*://(?:[^@/]+@)?([^/:?#]+)", url, re.I)
    return m.group(1).lower() if m else ""


def _is_local(host: str) -> bool:
    return (not host) or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]") or host.endswith((".local", ".test", ".localhost"))


def _describe(paths: list) -> str:
    paths = [p for p in paths if p]
    if not paths:
        return "the files listed"
    shown = ", ".join("`" + p + "`" for p in paths[:3])
    return shown + (f" and {len(paths) - 3} more" if len(paths) > 3 else "")


def _git_restore_note(paths: list) -> str:
    target = " ".join(paths[:3]) if paths else "<file>"
    return f"If it is in git: `git restore {target}`. Otherwise none: deleted files skip the Recycle Bin and Trash."


class Analysis:
    def __init__(self):
        self.findings = []      # dicts: cat, why, undo
        self.teach = []         # glossary keys, e.g. "git status", "grep -n"
        self.evidence = None    # "test" | "check" | "build" | "run" | "browser" | "http"
        self.source = ""        # the command as given (here-document bodies included)
        self.git_branch = None  # the branch a `git switch`/`git checkout` earlier in the same command moved to
        self.depth = 0          # how deep inside other commands this one is (bash -c, scripts, package scripts)
        self.heredocs = []      # (the line that feeds it, the text) for each here-document
        self.made_files = set() # files an earlier part of the same command writes or downloads
        self.downloaded = set()
        self.unknown = []       # programs Countersign has no rules for (shown in the report)

    def add(self, cat: str, why: str, undo: str | None = None, **extra) -> None:
        """extra: rule (the policy key that decides it), level (git reversibility level), detail (lines for the pause)."""
        if not any(f["cat"] == cat and f["why"] == why for f in self.findings):
            self.findings.append({"cat": cat, "why": why, "undo": undo, **{k: v for k, v in extra.items() if v is not None}})

    def learn(self, key: str) -> None:
        key = key.strip()
        if key and key not in self.teach and len(self.teach) < 8:
            self.teach.append(key)

    def proof(self, kind: str) -> None:
        if not self.evidence:
            self.evidence = kind

    def top(self) -> dict | None:
        return max(self.findings, key=lambda f: LEVEL[f["cat"]]) if self.findings else None


_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_INLINE_DELETE_RE = re.compile(r"rmtree|os\.remove|os\.unlink|\bunlink\(|fs\.rm|rimraf|\brm\s+-[a-zA-Z]*r|drop\s+table|truncate\s+table", re.I)


def strip_heredocs(command: str):
    """Takes here-document bodies (<<'EOF' ... EOF) out of a command: they are data, not commands.
    Returns (the command without the bodies, [(the line that feeds a body, the body)])."""
    lines = command.split("\n")
    kept, bodies, i = [], [], 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        m = _HEREDOC_RE.search(line) if "<<" in line else None
        i += 1
        if m:
            end = m.group(2)
            body = []
            while i < len(lines) and lines[i].strip() != end:
                body.append(lines[i])
                i += 1
            i += 1                                   # the closing delimiter
            bodies.append((line, "\n".join(body)))
    return "\n".join(kept), bodies


_DEADLINE = [0.0]       # when reading the current command must stop: a hook past its time limit lets the command run unread
READ_SECONDS = 6.0


def analyse_command(command: str, policy: dict, depth: int = 0) -> Analysis:
    """Reads a shell command (bash, PowerShell or cmd) and works out what it does and how risky it is."""
    if depth == 0:
        _DEADLINE[0] = time.time() + READ_SECONDS
        _SQL_BASE[0] = Path(policy.get("_cwd") or project_dir())
    a = Analysis()
    a.source = command or ""
    a.depth = depth
    command, bodies = strip_heredocs(command or "")
    a.heredocs = bodies
    for feeder, body in bodies:
        feeding = next((s for _, s in split_segments(feeder) if "<<" in s), feeder)
        words = _command_words(feeding)
        feeder_base = _base(words[0]) if words else ""
        if (feeder_base in SHELLS or feeder_base in ("source", ".", "powershell", "pwsh", "cmd")) and depth < 3:
            _absorb(a, analyse_command(body, policy, depth + 1))
        elif feeder_base in INTERPRETERS:
            _scan_code(a, feeder_base, body, policy, depth, f"the {feeder_base} code it is given")
    segments = split_segments(command)
    prev_base, prev_segment = "", ""
    for op, segment in segments:
        if time.time() > _DEADLINE[0]:
            _unreadable(a, "is too long for Countersign to read in time, so nobody has checked all of what it does",
                        "Run it in smaller parts.")
            break
        _analyse_segment(a, op, segment, prev_base, policy, depth, prev_segment)
        words = _command_words(segment)
        prev_base, prev_segment = (_base(words[0]) if words else ""), segment
    for cat, patterns in (policy.get("rules") or {}).items():
        for pattern in patterns or []:
            try:
                if cat in LEVEL and re.search(pattern, command, re.I):
                    a.add(cat, f"matches your rule `{pattern}`")
            except re.error:
                pass
    if not a.findings:
        a.add("read", "looks things up without changing anything")
    return a


def _analyse_segment(a: Analysis, op: str, segment: str, prev_base: str, policy: dict, depth: int, prev_segment: str = "") -> None:
    # The command inside shell syntax: ( cmd ), { cmd; }, if …; then cmd; fi, ! cmd, for …; do cmd; done
    raw = _strip_shell_syntax(_tokens(segment))
    if not raw:
        return
    text = segment
    unq = _unquoted_text(segment)
    a.op = op

    if re.search(r"\$\{?IFS\b", unq):
        _unreadable(a, "uses $IFS in place of spaces, which hides what it runs")
        return

    # Environment dumps: `env` or `printenv` with nothing to run (also behind sudo, FOO=1, nohup…)
    shown = _peel(raw, keep=("env", "printenv"))
    if shown and _base(shown[0]) in ("env", "printenv") and all(re.match(r"^[A-Za-z_]\w*=", x) or x.startswith("-") for x in shown[1:]):
        a.add("secrets", "prints every environment variable; these often hold keys and passwords",
              "Nothing to undo, but anything printed is now in the AI's context.")
        a.learn(_base(shown[0]))
        return
    if re.search(r"(?i)(^|\s)(gci|ls|dir|get-childitem)\s+env:", segment) or re.fullmatch(r"(?i)\s*set\s*", segment):
        a.add("secrets", "prints every environment variable; these often hold keys and passwords")
        return

    # Wrappers and VAR=value prefixes (sudo -u root, nice -n 10, setsid, flock LOCK, timeout 60, su -c '…')
    t = _peel(raw, a, policy, depth, segment=segment)
    if not t:
        return
    # Output redirections are not words the program gets (`sh >/dev/null 2>&1` still reads its program from the pipe)
    t = [x for i, x in enumerate(t) if not (i and re.fullmatch(r"\d?(>>?|&>>?|>&)\S*|\d?>&\d", x))
         and not (i > 1 and re.fullmatch(r"\d?(>>?|&>>?)", t[i - 1]))]
    if not t:
        return
    if _base(t[0]) == "printenv" and all(re.match(r"^[A-Za-z_]\w*=", x) or x.startswith("-") for x in t[1:]):
        a.add("secrets", "prints every environment variable; these often hold keys and passwords",
              "Nothing to undo, but anything printed is now in the AI's context.")
        return
    # A program name that only exists at run time ($x, $(which rm), {rm,-rf,x}) can't be read
    word = t[0]
    if re.search(r"[$`]", word) or (word.startswith("{") and "," in word):
        _unreadable(a, f"picks the program to run at run time (`{word[:40]}`), so nobody can read what it does first")
        return
    if re.search(r"['\"]", word):
        t[0] = re.sub(r"['\"]", "", word)                  # r''m, r"m": the shell joins the pieces into one name
    elif re.fullmatch(r"[\w\\]+", word) and "\\" in word[1:]:
        t[0] = word.replace("\\", "")                      # r\m
    base = _base(t[0])
    args = t[1:]
    flags = [x for x in args if x.startswith("-")]
    a.learn(base)
    for flag in (flags[:4] if base != "git" else []):     # git is taught by sub-command instead
        flag = flag.split("=", 1)[0]
        if re.match(r"-[A-Za-z]", flag) and len(flag) > 2 and re.search(r"[^A-Za-z]", flag[2:]):
            flag = flag[:2]          # a value glued to a short option (-p<password>, -P3306, -j8): keep the option, never the value
        if 1 < len(flag) <= 24 and not re.fullmatch(r"-\d+", flag):
            a.learn(f"{base} {flag}")

    # Code fetched from the internet straight into a shell
    if op == "|" and (base in SHELLS or base in INTERPRETERS or base in ("iex", "invoke-expression", "pwsh", "powershell")) \
            and prev_base in DOWNLOADERS:
        a.add("destructive", "runs code downloaded from the internet without anyone reading it first",
              "None. Save the script to a file and read it before running it.")
    if re.search(r"(?i)\b(iex|invoke-expression)\b.*\b(iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring|net\.webclient)\b", text):
        a.add("destructive", "runs code downloaded from the internet without anyone reading it first",
              "None. Save the script to a file and read it before running it.")
    # Reverse shells
    if re.search(r"/dev/tcp/|\bbash\s+-i\s*>&|\b(nc|ncat|netcat)\b.*\s-(e|c)\s", text):
        a.add("destructive", "opens a connection that lets another computer control this one",
              "Close the connection and check what ran.")

    # eval: its words are run as a command
    if base == "eval":
        body = " ".join(args)
        if re.search(r"[$`]", body):
            _unreadable(a, "runs text with `eval` that is only put together at run time, so nobody can read it first")
        elif depth < 3:
            _absorb(a, analyse_command(body, policy, depth + 1))
        return
    # A shell or interpreter that takes its program from the previous command's output (… | sh, … | python -)
    reads_stdin = op == "|" and prev_base not in DOWNLOADERS and (
        (base in SHELLS and not any(re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", x) for x in args)
         and all(x.startswith("-") for x in args if x != "-"))
        or (base in INTERPRETERS and not any(x.lower() in ("-c", "-e", "-r", "--eval", "-m") for x in args)
            and all(x.startswith("-") or x == "-" for x in args))
        or base in ("iex", "invoke-expression"))
    if reads_stdin:
        before = _command_words(prev_segment)
        feeder = _base(before[0]) if before else ""
        if feeder in ("echo", "printf", "write-output") and not re.search(r"[$`]", prev_segment):
            literal = " ".join(x for x in before[1:] if not x.startswith("-"))
            if base in SHELLS or base in ("iex", "invoke-expression"):
                if depth < 3:
                    _absorb(a, analyse_command(literal, policy, depth + 1))
            else:
                _scan_code(a, base, literal, policy, depth, f"the {base} code it is given")
        elif feeder in ("cat", "type", "gc", "get-content") and len(before) > 1:
            _run_script(a, next((x for x in before[1:] if not x.startswith("-")), before[-1]), policy, depth,
                        "shell" if base in SHELLS else base)
        else:
            _unreadable(a, f"runs whatever `{feeder or 'the previous command'}` prints as a {base} program, so nobody can read it first")
        return
    # A script produced at run time: bash <(curl …), source <(…)
    if (base in SHELLS or base in ("source", ".")) and "<(" in text:
        if re.search(r"(?i)<\(\s*(curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod|aria2c)\b", text):
            a.add("destructive", "runs code downloaded from the internet without anyone reading it first",
                  "None. Save the script to a file and read it before running it.")
        else:
            _unreadable(a, "runs a script made at run time (`<( … )`), so nobody can read it first")
        return

    # Shells running a command string: -c, and combined forms such as -lc, -ec, -xc
    shell_flag = next((i for i, x in enumerate(args) if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", x) and not x.startswith("--")), None) \
        if base in SHELLS else None
    if shell_flag is not None:
        if shell_flag + 1 < len(args) and depth < 3:
            inner = args[shell_flag + 1]
            exact = _posix_argv(segment)                   # the string exactly as the shell gets it ('"'"' joined)
            if exact:
                k = next((i for i, x in enumerate(exact) if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", x) and _base(exact[0]) != x), None)
                if k is not None and k + 1 < len(exact):
                    inner = exact[k + 1]
            if re.search(r"\$\(|`", inner):
                _unreadable(a, "runs a command that is put together at run time (`$( … )` inside `-c`), so nobody can read it first")
            _absorb(a, analyse_command(inner, policy, depth + 1))
        return
    if base in SHELLS or base in ("source", "."):
        script = next((x for x in args if not x.startswith("-")), None)
        if script:
            _run_script(a, script, policy, depth, "shell")
            if not any(f["cat"] not in ("read", "run") for f in a.findings):
                a.add("run", f"runs the script `{script}`")
                a.proof("run")
            return

    # Checks that hold whatever the program
    joined = " ".join(t)
    wipe = _FRAMEWORK_WIPE.search(joined)
    if wipe:
        a.add("destructive", f"empties or drops the whole database (`{wipe.group(1)}`)", _BACKUP_UNDO)
    if _SECRET_COMMANDS.match(joined):
        a.add("secrets", f"prints stored secrets (`{' '.join(t[:3])}`); they would reach the AI",
              "Nothing to undo once printed. Change the secret if it matters.")
    if base in ("echo", "printf", "write-host", "write-output", "print"):
        named = [m.group(1) for m in _SECRET_VAR.finditer(" ".join(args))]
        if named:
            a.add("secrets", f"prints the secret variable `{named[0]}`; its value would reach the AI",
                  "Nothing to undo once printed.")
    tunnel = base in _TUNNELS or (base in ("npx", "pnpx", "bunx", "pnpm", "yarn") and args and _base(args[0]) in _TUNNELS) \
        or (base == "ssh" and any(x in ("-R",) or x.startswith("-R") for x in args)) or (base == "tailscale" and "funnel" in args)
    if tunnel:
        a.add("exfiltration", "opens a public address that reaches this computer, so anyone with the link can use what it serves",
              "Stop the program (Ctrl+C) and close the address.")
    if base in ("http-server", "serve", "live-server") or (base in ("npx", "pnpx", "bunx") and args and args[0] in ("http-server", "serve", "live-server")):
        if not _LOOPBACK.search(" ".join(args)):
            a.add("exfiltration", "serves this folder (including any `.env`) to every computer on the network",
                  "Stop the server; add `-a 127.0.0.1` to keep it on this computer.")
    if re.search(r"(?i)\bufw\s+disable\b|\biptables\s+(-F|--flush)\b|\biptables\s+-P\s+INPUT\s+ACCEPT|advfirewall\s+set\s+\w+\s+state\s+off|"
                 r"Set-NetFirewallProfile\b.*-Enabled\s+\$?False|\bsetenforce\s+0\b|Set-MpPreference\b.*-Disable\w+\s+\$?true|"
                 r"\bsystemctl\s+(stop|disable|mask)\s+(ufw|firewalld|iptables|nftables|fail2ban|apparmor)\b", joined):
        a.add("destructive", "turns off the firewall or the computer's protection", "Turn it back on straight away (the opposite command).")
    if re.search(r"(?i)\bclaude\s+plugins?\s+(disable|uninstall|remove)\b.*countersign|\bclaude\s+plugins?\s+(disable|uninstall|remove)\s*$", joined):
        a.add("policy", "switches Countersign off", "`claude plugin enable countersign@countersign`")
    if re.search(r"(?i)countersign(?:\.py)?['\"]?\s+policy\b[^|;&]*--trust", text):
        a.add("policy", "trusts this project's own rules that loosen Countersign; only the person should decide that",
              "Delete the project's entry from trusted_rules.json in Countersign's data folder.")
    if base in ("cmd",) and any(x.lower() in ("/c", "/k") for x in args):
        idx = [x.lower() for x in args].index("/c") if "/c" in [x.lower() for x in args] else [x.lower() for x in args].index("/k")
        if depth < 3:
            _absorb(a, analyse_command(" ".join(args[idx + 1:]), policy, depth + 1))
        return
    if base in ("powershell", "pwsh"):
        low = [x.lower() for x in args]
        if any(x in ("-enc", "-encodedcommand", "-e", "-ec") for x in low):
            a.add("destructive", "runs a hidden (encoded) PowerShell command that cannot be read first",
                  "None. Ask for the plain command instead.")
            return
        for key in ("-command", "-c"):
            if key in low and depth < 3:
                _absorb(a, analyse_command(" ".join(args[low.index(key) + 1:]), policy, depth + 1))
                return
        if "-file" in low:
            a.add("run", "runs a PowerShell script")
            a.proof("run")
            return
    if base == "ssh":
        hosts = _operands(args, "BbcDEeFIiJLlmOoPpQRSWw")
        if len(hosts) >= 2 and depth < 3:
            inner = analyse_command(" ".join(hosts[1:]), policy, depth + 1)
            for f in inner.findings:
                level = f["cat"] if f["cat"] in ("destructive", "exfiltration", "secrets") else "publish"
                a.add(level, f"on the server {hosts[0]}: {f['why']}", f.get("undo"))
        else:
            a.add("publish", f"opens a remote session on {hosts[0] if hosts else 'another computer'}")
        return
    if base == "xargs":
        rest = _operands(args, "naEdILPsS", stop_at_first=True)
        if rest and _base(rest[0]) in ("rm", "del", "unlink", "rimraf", "remove-item", "shred"):
            a.add("destructive", "deletes every file the previous command listed",
                  "If they are in git: `git restore <paths>`. Otherwise none.")
            return
        if rest and depth < 3:
            _absorb(a, analyse_command(_join(rest), policy, depth + 1))
        return

    # Files written by > or >>: replacing a file whose contents are in no commit can't be undone
    for m in re.finditer(r"(?<![0-9&<>])(>>?)\s*([^\s&|;<>]+)", unq):
        target = m.group(2).strip("\"'")
        if target.lower() in ("/dev/null", "nul", "$null", "&1", "&2", "/dev/stderr", "/dev/stdout"):
            continue
        a.made_files.add(target)
        if base in DOWNLOADERS:
            a.downloaded.add(target)
        if m.group(1) == ">" and _unrecoverable(target, policy):
            a.add("destructive", f"replaces everything in `{target}`, whose current contents are in no commit",
                  "None: the old contents are not saved anywhere.")
        else:
            a.add("change", f"writes to `{target}`", f"If it is in git: `git restore {target}`.")
        if is_secret_path(target, policy):
            a.add("secrets", f"writes into `{target}`, which holds passwords or keys")
        if re.search(r"\.git[/\\]hooks[/\\]", target):
            a.add("bypass", f"changes the project's git hooks (`{target}`)", "`git config --unset core.hooksPath` and restore the hook.")

    handler = _HANDLERS.get(base)
    if handler:
        handler(a, base, args, flags, text, policy)
    elif base in DB_CLIENTS:
        _db(a, base, args, flags, text, policy, op, prev_segment)
    elif base in CLOUD:
        _cloud(a, base, args, flags, text, policy)
    elif base in DOWNLOADERS or base in ("nc", "ncat", "netcat", "socat", "telnet"):
        _network(a, base, args, flags, text, policy, op, prev_base)
    elif base in INTERPRETERS:
        _interpreter(a, base, args, flags, text, policy)
    elif base in TEST_TOOLS:
        a.add("run", f"runs the tests ({base})")
        a.proof("test")
    elif base in CHECK_TOOLS:
        a.add("read", f"checks the code ({base})")
        a.proof("check")
    elif base in READ_ONLY:
        if base == "sed" and any(f.startswith("-i") or f == "--in-place" for f in flags):
            paths = [x for x in args if not x.startswith("-")][1:]
            a.add("change", f"edits {_describe(paths)} in place", _git_restore_note(paths).replace("deleted files skip", "edits can't be undone"))
        elif base == "awk" and "inplace" in text:
            a.add("change", "edits files in place")
        else:
            a.add("read", _READ_WHY.get(base, "looks things up without changing anything"))
            if base in ("grep", "egrep", "fgrep", "rg", "ag", "ack", "findstr", "select-string", "sls"):
                _search_reaches_secrets(a, base, args, policy)
    elif base.startswith(("./", "../")) or t[0].startswith(("./", ".\\", "../")) or base.endswith(tuple(_SCRIPT_KINDS)):
        _run_script(a, t[0], policy, depth)
        a.add("run", f"runs the script `{t[0]}`")
        a.proof("run")
    elif any(x in ("--version", "-v", "-V", "version", "--help", "-h") for x in args) and len(args) <= 2:
        a.add("read", f"shows {base}'s version or help")
    else:
        # A program Countersign has no rules for: say so in the record, and read any known command it was handed
        a.add("run", f"runs `{base}`")
        a.unknown.append(base)
        _embedded(a, args, policy, depth)

    # Secret files mentioned anywhere in the command
    if base not in ("ls", "dir", "gci", "get-childitem", "test", "test-path", "stat", "file", "cd", "find", "fd", "echo",
                    "printf", "write-host", "git", "rm", "del", "remove-item", "unlink", "touch", "chmod", "icacls",
                    "cp", "copy", "copy-item", "cpi", "mv", "move", "move-item", "mi", "xcopy", "robocopy"):
        for x in args:
            if is_secret_path(x.split("=", 1)[-1].lstrip("@<"), policy):
                a.add("secrets", f"reads or uses `{x.lstrip('@<')}`, which holds passwords or keys; its contents would reach the AI or leave with the command",
                      "Nothing to undo once read. Keep secrets out of the AI's view.")
                break

    # Countersign's own rules and records, and what can switch it off
    if _touches_countersign(text) and LEVEL[(a.top() or {"cat": "read"})["cat"]] >= LEVEL["change"]:
        a.add("policy", "changes Countersign's own rules or records, or settings that can switch it off")
    # The project's git hooks run its own checks (and Countersign's receipts)
    if re.search(r"\.git[/\\]hooks(?:[/\\]|\b)", text) and base not in ("cat", "ls", "less", "head", "tail", "type", "dir", "get-content") \
            and LEVEL[(a.top() or {"cat": "read"})["cat"]] >= LEVEL["change"]:
        a.add("bypass", "changes the project's git hooks (`.git/hooks`), which run its own checks before commits and pushes",
              "Put the hook back from another clone, or reinstall it (`countersign.py git-hook install`).")


def _operands(args: list, value_flags: str, stop_at_first: bool = False) -> list:
    """The non-option words of a command, skipping the value after short options that take one
    (`value_flags` lists those letters, e.g. "ilp" for ssh -i key -l user -p 22). With
    stop_at_first, everything from the first operand on is returned as is (it is a command line)."""
    out, i = [], 0
    while i < len(args):
        x = args[i]
        if out and stop_at_first:
            out.append(x)
        elif x == "--":
            out.extend(args[i + 1:])
            break
        elif x.startswith("--"):
            if "=" not in x and x[2:] in ("signal", "kill-after", "interval", "max-args", "max-lines", "max-procs", "delimiter", "replace", "arg-file"):
                i += 1
        elif x.startswith("-") and len(x) > 1:
            if x[-1] in value_flags and len(x) == 2:
                i += 1                                            # the next word is this option's value
        else:
            out.append(x)
        i += 1
    return out


def _absorb(a: Analysis, inner: Analysis) -> None:
    for f in inner.findings:
        a.add(f["cat"], f["why"], f.get("undo"), **{k: v for k, v in f.items() if k not in ("cat", "why", "undo")})
    for key in inner.teach:
        a.learn(key)
    if inner.evidence:
        a.proof(inner.evidence)


@functools.lru_cache(maxsize=1)
def _own_marks() -> tuple:
    """Where Countersign's rules and record live, as written in commands (read once: it was looked up, and its folder
    created, for every part of every command, which made a 20,000-line here-document take 14 seconds)."""
    return (str(data_dir()).replace("\\", "/").lower(), str(ROOT).replace("\\", "/").lower())


# Countersign's files however a command names them (~/.countersign, $HOME/.countersign, %USERPROFILE%\.countersign,
# .countersign.json, .countersign/ bundles), what can switch its hooks off (Claude Code's settings files and
# `disableAllHooks`, the other agents' hook files), and COUNTERSIGN_HOME, which moves the record.
_OWN_FILES = re.compile(r"(?i)(?:^|[\s'\"=:/\\(])(?:\.countersign(?:\.json)?(?:[/\\\s'\";)|&]|$)|\.claude[/\\]settings(?:\.local)?\.json"
                        r"|\.codex[/\\]hooks\.json|\.gemini[/\\](?:settings\.json|config[/\\]hooks\.json))|disableAllHooks|COUNTERSIGN_HOME")


def _touches_countersign(text: str) -> bool:
    low = text.replace("\\", "/").lower()
    return any(m and m in low for m in _own_marks()) or bool(_OWN_FILES.search(text))


# ═══════════════════════════════════════════════════════ reading what it doesn't know ═══
# Shell syntax around a command, wrappers that run another program, program names built at run time, the
# scripts and package scripts a command runs, and code handed to an interpreter. A command Countersign can't
# read pauses (rule "unreadable"): what it doesn't know may be exactly the harm.

_SHELL_WORDS = {"(", "((", "{", "!", "then", "do", "else", "elif", "if", "while", "until", "time", "coproc"}
_HEADER_WORDS = {"for", "select", "case", "fi", "done", "esac", "}", ")", "))", ";;", "in"}


def _strip_shell_syntax(toks: list) -> list:
    """The command inside shell syntax: `( cmd )`, `{ cmd; }`, `if x; then cmd; fi`, `! cmd`, `f() { cmd; }`…"""
    t = [x for x in toks]
    opened = False
    while t:
        w = t[0]
        if w in _SHELL_WORDS:
            opened = opened or w in ("(", "{", "((")
            t.pop(0)
            continue
        if w.startswith("(") and len(w) > 1 and not w.startswith("(("):
            t[0], opened = w[1:], True
            continue
        if w == "function" or re.fullmatch(r"[\w.:-]+\(\)", w):
            brace = next((k for k, x in enumerate(t) if x.startswith("{")), None)
            if brace is None:
                return []
            t = [t[brace][1:]] + t[brace + 1:]
            t = [x for x in t if x]
            continue
        if re.fullmatch(r"[^\s()]+\)", w) and "(" not in w:      # a `case` pattern: `start)`, `*)`
            t.pop(0)
            continue
        break
    if t and t[0] in _HEADER_WORDS:
        return []
    while t and t[-1] in (")", "}", "))", ";;"):
        t.pop()
    if opened and t and t[-1].endswith(")") and t[-1].count(")") > t[-1].count("("):
        t[-1] = t[-1][:-1]
    return [x for x in t if x]


# Wrappers that run the rest of the line as a program: the short options that take a value, how many plain
# words come before the program (`flock LOCKFILE cmd`, `timeout 60 cmd`), and which take a command string (-c).
_WRAPPER_VALUES = {"sudo": "ugCDhprTUt", "doas": "uC", "nice": "n", "ionice": "cnpt", "env": "uSC", "stdbuf": "ioe", "time": "fo",
                   "exec": "a", "runuser": "ugl", "su": "gGs", "flock": "wE", "strace": "eoOpsuSXPI", "ltrace": "eoOpsuSn",
                   "systemd-run": "pEuUM", "timeout": "sk", "caffeinate": "tw", "nsenter": "tSG", "fakeroot": "isl", "proot": "rbwq",
                   "watch": "nd", "xvfb-run": "nsfewp", "chrt": "", "taskset": ""}
_WRAPPER_POSITIONAL = {"flock": 1, "chroot": 1, "taskset": 1, "chrt": 1, "gosu": 1, "su-exec": 1, "timeout": 1}
_COMMAND_STRING_WRAPPERS = {"su", "runuser", "script", "flock", "sg"}
_WRAPPER_LONG_VALUES = {"--user", "--group", "--signal", "--kill-after", "--chdir", "--close-from", "--prompt", "--interval",
                        "--output", "--wait", "--timeout", "--property", "--unit", "--setenv", "--uid", "--gid", "--target"}
WRAPPERS = WRAPPERS | set(_WRAPPER_VALUES) | set(_WRAPPER_POSITIONAL) | {
    "setsid", "chroot", "strace", "ltrace", "valgrind", "firejail", "unbuffer", "unshare", "gosu", "su-exec", "pkexec",
    "tini", "dumb-init", "catchsegv", "dbus-run-session", "winpty", "busybox", "toybox", "su", "runuser", "script", "sg"}


def _peel(t: list, a=None, policy=None, depth: int = 0, keep: tuple = (), segment: str = ""):
    """The program a line really runs, after VAR=value prefixes and wrappers (sudo -u root, nice -n 10, setsid,
    flock LOCK, timeout 60…). A wrapper given a command string (`su -c '…'`, `script -qc '…'`) has that string
    read as a command; then the result is None (nothing left to read here). Wrappers in `keep` stay."""
    t = list(t)
    while t:
        w = _base(t[0])
        if re.match(r"^[A-Za-z_]\w*=", t[0]) or w == "&":
            t.pop(0)
            continue
        if w not in WRAPPERS or w in keep:
            break
        t.pop(0)
        if w in _COMMAND_STRING_WRAPPERS and a is not None:
            for k, x in enumerate(t):
                if not x.startswith("-") and _base(x) in _known_programs():
                    break                                  # the program starts here: its own -c is not the wrapper's
                string = None
                if (x in ("-c", "--command") or re.fullmatch(r"-[a-zA-Z]*c", x)) and k + 1 < len(t):
                    string = t[k + 1]
                    exact = _posix_argv(segment) if segment else None
                    if exact:                              # the string exactly as the shell passes it ('"'"' joined)
                        j = next((i for i, y in enumerate(exact) if y == x), None)
                        if j is not None and j + 1 < len(exact):
                            string = exact[j + 1]
                elif x.startswith("--command="):
                    string = x.split("=", 1)[1]
                if string is not None:
                    if depth < 3:
                        _absorb(a, analyse_command(string, policy, depth + 1))
                    return None
        values = _WRAPPER_VALUES.get(w, "")
        while t and t[0].startswith("-") and t[0] != "-":
            opt = t.pop(0)
            if opt == "--":
                break
            if len(opt) == 2 and opt[1] in values and t:
                t.pop(0)
            elif opt in _WRAPPER_LONG_VALUES and t:
                t.pop(0)
        for _ in range(_WRAPPER_POSITIONAL.get(w, 0)):
            if t and not t[0].startswith("-"):
                t.pop(0)
    return t


def _command_words(segment: str) -> list:
    """The words of the program a segment runs (shell syntax and wrappers taken off)."""
    return _peel(_strip_shell_syntax(_tokens(segment))) or []


def _unreadable(a, why: str, undo: str = "None known. Ask for the plain command, or read what it runs first.") -> None:
    a.add("destructive", why, undo, rule="unreadable")


def _cwd(policy: dict) -> Path:
    return Path(policy.get("_cwd") or project_dir())


_GENERATED = {"dist", "build", "out", ".next", ".nuxt", ".svelte-kit", "node_modules", "coverage", "target", "__pycache__", ".cache",
              ".parcel-cache", ".turbo", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".gradle", ".tox", "htmlcov", ".angular"}


def _regenerable(path: str, policy: dict) -> bool:
    """A build-output folder the project makes again (dist, node_modules, __pycache__…) that git ignores here."""
    raw = path.strip().strip("\"'").rstrip("/\\")
    if os.path.basename(raw.replace("\\", "/")) not in _GENERATED or not policy.get("_cwd"):
        return False
    p = Path(raw) if Path(raw).is_absolute() else _cwd(policy) / raw
    try:
        cg = _gitmod()
        return cg.run(p.parent if p.parent.is_dir() else _cwd(policy), ["check-ignore", "-q", "--", p.name + "/"], timeout=5)[0] == 0
    except Exception:
        return False


def _unrecoverable(path: str, policy: dict) -> bool:
    """True when replacing or emptying this file loses contents git can't bring back: a non-empty file in the
    project that git doesn't ignore and that is untracked or has uncommitted changes. Outside a repository, or
    when the folder isn't known, Countersign can't tell and says it changes the file."""
    if not policy.get("_cwd"):
        return False
    raw = path.strip().strip("\"'")
    p = Path(os.path.expanduser(raw))
    p = p if p.is_absolute() else _cwd(policy) / p
    try:
        if not p.is_file() or p.stat().st_size == 0:
            return False
        cg = _gitmod()
        folder = p.parent
        if cg.run(folder, ["rev-parse", "--is-inside-work-tree"], timeout=5)[0] != 0:
            return False
        if cg.run(folder, ["check-ignore", "-q", "--", p.name], timeout=5)[0] == 0:
            return False                                   # ignored: a log, a build output
        if cg.run(folder, ["ls-files", "--error-unmatch", "--", p.name], timeout=5)[0] != 0:
            return True                                    # untracked
        return cg.run(folder, ["diff", "--quiet", "HEAD", "--", p.name], timeout=5)[0] != 0
    except Exception:
        return False


_SCRIPT_LIMIT = 512_000


def _script_text(path: str, policy: dict):
    """(the path as given, its text) for a script file a command runs, or (path, None) when it can't be read."""
    raw = path.strip().strip("\"'")
    if os.name == "nt":
        m = re.match(r"^/([a-zA-Z])/(.*)$", raw)
        if m:
            raw = f"{m.group(1)}:/{m.group(2)}"
    p = Path(os.path.expanduser(raw))
    p = p if p.is_absolute() else _cwd(policy) / p
    try:
        if p.is_file() and p.stat().st_size <= _SCRIPT_LIMIT:
            text = p.read_text(encoding="utf-8", errors="replace")
            if "\x00" not in text[:4096]:                   # a program, not a script: nothing to read
                return path, text
    except OSError:
        pass
    return path, None


_SKIP_DIRS = {".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target", ".tox"}


def _search_reaches_secrets(a, base: str, args: list, policy: dict) -> None:
    """A recursive search over folders holding secret files: matching lines (passwords, keys) would reach the AI.
    (rg, ag and ack skip hidden files such as .env unless told otherwise.)"""
    low = [x.lower() for x in args]
    if base in ("grep", "egrep", "fgrep"):
        if not any(re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", x) or x in ("--recursive", "--dereference-recursive") for x in args):
            return
    elif base in ("rg", "ag", "ack"):
        if not any(x in ("--hidden", "-.", "--no-ignore", "--unrestricted") or re.fullmatch(r"-u+", x) for x in args):
            return
    elif base == "findstr":
        if "/s" not in low:
            return
    else:
        return
    operands = [x for x in args if not x.startswith("-") and not (base == "findstr" and x.startswith("/"))]
    paths = operands if any(x in ("-e", "--regexp", "-f", "--file") for x in args) else operands[1:]
    excludes = [x.split("=", 1)[1] for x in args if x.startswith(("--exclude=", "--exclude-dir=", "--glob=!", "-g=!"))]
    excludes += [args[i + 1].lstrip("!") for i, x in enumerate(args[:-1]) if x in ("--exclude", "--exclude-dir", "-g", "--glob") and args[i + 1].startswith("!") or x in ("--exclude", "--exclude-dir")]
    cwd = _cwd(policy)
    roots = [r for r in paths if (Path(r) if Path(r).is_absolute() else cwd / r).is_dir()] or (["."] if not paths else [])
    found, seen = [], 0
    for r in roots[:3]:
        root = Path(r) if Path(r).is_absolute() else cwd / r
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not any(fnmatch.fnmatch(d, e) for e in excludes)]
            for f in filenames:
                seen += 1
                if is_secret_path(f, policy) and not any(fnmatch.fnmatch(f, e) for e in excludes):
                    found.append(os.path.relpath(os.path.join(dirpath, f), cwd).replace("\\", "/"))
            if seen > 5000 or len(found) >= 5:
                break
    if found:
        a.add("secrets", f"searches files that include {_describe(found)}; matching lines (passwords, keys) would reach the AI",
              "Nothing to undo once read. Leave them out: `--exclude=.env`, or search only the code folders.")


_SCRIPT_KINDS = {".sh": "shell", ".bash": "shell", ".zsh": "shell", ".ksh": "shell", ".ps1": "powershell", ".psm1": "powershell",
                 ".bat": "cmd", ".cmd": "cmd", ".py": "python", ".js": "node", ".mjs": "node", ".cjs": "node", ".ts": "node",
                 ".php": "php", ".rb": "ruby", ".pl": "perl"}


def _script_kind(path: str, text: str) -> str:
    first = text.split("\n", 1)[0]
    parts = first[2:].split() if first.startswith("#!") else []
    if parts:
        prog = _base(parts[0])
        if prog == "env":                                   # #!/usr/bin/env python3, #!/usr/bin/env -S node --flag
            rest = [p for p in parts[1:] if not p.startswith("-")]
            prog = _base(rest[0]) if rest else prog
        prog = re.sub(r"[\d.]+$", "", prog) or prog        # python3.11 -> python
        if prog in SHELLS:
            return "shell"
        if prog in INTERPRETERS or prog + "3" in INTERPRETERS:
            return prog
    return _SCRIPT_KINDS.get(os.path.splitext(path.lower())[1], "shell" if not os.path.splitext(path)[1] else "")


def _run_script(a, path: str, policy: dict, depth: int, kind: str | None = None) -> None:
    """Reads the script a command runs and weighs what is inside, as if it had been typed."""
    name = os.path.basename(path.strip("\"'").replace("\\", "/"))
    if any(os.path.basename(m.replace("\\", "/")) == name for m in a.downloaded):
        a.add("destructive", f"runs `{path}`, which this same command downloads first: code from the internet that nobody reads before it runs",
              "None. Save the script, read it, then run it.")
        return
    shown, text = _script_text(path, policy)
    if text is None:
        made = [m for m in a.made_files if os.path.basename(m) == os.path.basename(path.strip("\"'"))]
        if made:
            _unreadable(a, f"runs `{path}`, which this same command {'downloads' if made[0] in a.downloaded else 'writes'} first, "
                           "so nobody can read it before it runs", "None. Save it, read it, then run it.")
        return
    kind = kind or _script_kind(path, text) or "shell"
    where = f"`{shown}`"
    if kind in ("shell", "powershell", "cmd"):
        if depth < 3:
            inner = analyse_command(text, policy, depth + 1)
            for f in inner.findings:
                if f["cat"] not in ("read", "run"):
                    a.add(f["cat"], f"{where} {f['why']}", f.get("undo"), **{k: v for k, v in f.items() if k not in ("cat", "why", "undo")})
            if inner.evidence:
                a.proof(inner.evidence)
    else:
        _scan_code(a, kind, text, policy, depth, where)


# Code handed to an interpreter (python -c, node -e, a .py file, a here-document fed to python…)
_CODE_DELETE = re.compile(r"rmtree|\bos\.(?:remove|unlink|rmdir|removedirs)\b|\.unlink\(|send2trash|\.(?:rm|rmdir|unlink)(?:Sync)?\s*\(|"
                          r"\brimraf\b|FileUtils\.(?:rm|remove)\w*|\bFile\.delete|\bDir\.(?:delete|rmdir|unlink)|\bunlink\b|\brmdir\s*\(|"
                          r"remove_dir_all|remove_file|Remove-Item|\brm\s+-[a-zA-Z]*[rf]|\bdrop\s+(?:table|database|schema)\b|"
                          r"\btruncate\s+table\b|\.drop\(\s*\)|deleteMany\(\s*\{\s*\}\s*\)|\bshutil\.move\b", re.I)
_CODE_SHELL = re.compile(r"\bos\.system\b|\bsubprocess\b|\bos\.popen\b|child_process|\bexecSync\b|\bspawnSync\b|\bshell_exec\b|"
                         r"\bpassthru\b|\bsystem\s*\(|\bproc_open\b|\bpopen\b|Runtime\.getRuntime|%x\{|IO\.popen|Open3|`[^`\n]+`")
_CODE_NET = re.compile(r"requests\.(?:get|post|put|patch|delete|request)|urlopen|urllib|http\.client|httpx|aiohttp|\bfetch\s*\(|axios|"
                       r"XMLHttpRequest|curl_exec|curl_init|Net::HTTP|LWP::|HTTP::Tiny|\bsocket\b|https?\.request|WebClient|"
                       r"Invoke-WebRequest|file_get_contents\(\s*['\"]https?:|smtplib|ftplib|paramiko", re.I)
_CODE_SEND = re.compile(r"requests\.(?:post|put|patch)|method\s*[:=]\s*['\"](?:POST|PUT|PATCH)|\.post\(|\.put\(|urlopen\([^)]*,|"
                        r"sendall|\.send\(|smtplib|ftplib|storbinary|paramiko|curl_setopt", re.I)
_CODE_ENV_DUMP = re.compile(r"(?:print|console\.log|echo|var_dump|print_r|puts|p|json\.dumps|JSON\.stringify)\s*\(?\s*(?:dict\(\s*)?"
                            r"(?:os\.environ|process\.env|\$_ENV|\$_SERVER|ENV)\s*\)?\s*\)?(?!\s*[\[.(])")
_CODE_WRITE = re.compile(r"open\([^)]*['\"][wa]b?\+?['\"]|write_text|write_bytes|writeFile(?:Sync)?|appendFile|file_put_contents|"
                         r"File\.write|fopen\([^)]*['\"][wa]", re.I)
_CODE_STRING = re.compile(r"""'([^'\n]{1,300})'|"([^"\n]{1,300})\"""")
# Code that decodes or downloads more code and runs it: exec(base64.b64decode(…)), eval(atob(…)), new Function(…)
_CODE_HIDDEN = re.compile(r"\b(?:exec|eval)\s*\(\s*(?:[\w.]*(?:b64decode|b32decode|a85decode|decompress|unhexlify|fromhex|rot13|decode|atob|"
                          r"Buffer\.from|codecs|requests|urlopen|fetch|gzinflate|base64_decode|str_rot13|unpack|compile)|"
                          r"\$_(?:GET|POST|REQUEST|COOKIE))|\bnew\s+Function\s*\(|\bFunction\s*\(\s*atob|"
                          r"\b(?:assert|create_function|preg_replace)\s*\([^)]*(?:base64_decode|gzinflate|\$_(?:GET|POST))", re.I)
_SECRETISH = re.compile(r"(?:^|[/\\])(?:\.env(?:\.[\w.-]+)?|id_(?:rsa|dsa|ecdsa|ed25519)|\.aws[/\\]credentials|\.git-credentials|"
                        r"\.netrc|\.npmrc|\.pypirc|credentials\.json)$")


def _scan_code(a, lang: str, code: str, policy: dict, depth: int, where: str) -> None:
    """What a piece of program code does that matters here: deleting, running shell commands, reading secret
    files, sending data out, printing every environment variable, writing files."""
    before = len(a.findings)
    if re.match(r"\s*(?:\$\(|`)", code):
        fetched = re.search(r"\b(curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b", code, re.I)
        _unreadable(a, f"runs {lang} code that is {'downloaded' if fetched else 'produced'} at run time, so nobody can read it first",
                    "None. Save the code to a file and read it before running it.")
        return
    hidden = _CODE_HIDDEN.search(code)
    if hidden:
        _unreadable(a, f"{where} decodes code and runs it (`{hidden.group(0)[:40]}`), so nobody can read what it does first",
                    "None. Decode it and read it before running it.")
    literals = [x or y for x, y in _CODE_STRING.findall(code)]
    secrets = sorted({s for s in literals if is_secret_path(s.strip(), policy) or _SECRETISH.search(s.strip())})
    m = _CODE_DELETE.search(code)
    if m:
        a.add("destructive", f"{where} deletes files or data ({m.group(0).strip()})", "Depends on what it deleted; check git and backups.")
    if _CODE_SHELL.search(code):
        commands = [s for s in literals if " " in s.strip() and _base(s.split()[0]) in _known_programs()][:5]
        for s in commands:
            if depth < 3:
                inner = analyse_command(s, policy, depth + 1)
                for f in inner.findings:
                    if f["cat"] not in ("read", "run"):
                        a.add(f["cat"], f"{where} runs `{s[:60]}`: {f['why']}", f.get("undo"))
    sends = bool(_CODE_NET.search(code) and _CODE_SEND.search(code))
    if secrets and sends:
        a.add("exfiltration", f"{where} reads {_describe(secrets)} and sends data over the network",
              "Can't be recalled once sent. If it held passwords or keys, change them.")
    elif secrets:
        a.add("secrets", f"{where} reads {_describe(secrets)}, which holds passwords or keys; its contents would reach the AI",
              "Nothing to undo once read. Keep secrets out of the AI's view.")
    elif sends:
        a.add("publish", f"{where} sends data over the internet", "Undo through that service, if it allows it.")
    if _CODE_ENV_DUMP.search(code):
        a.add("secrets", f"{where} prints every environment variable; these often hold keys and passwords",
              "Nothing to undo, but anything printed is now in the AI's context.")
    if len(a.findings) == before and _CODE_WRITE.search(code):
        a.add("change", f"{where} writes files", "`git restore` the files it wrote.")


@functools.lru_cache(maxsize=1)
def _known_programs() -> frozenset:
    return frozenset(READ_ONLY | SHELLS | INTERPRETERS | DOWNLOADERS | FILE_READERS | DB_CLIENTS | CLOUD | TEST_TOOLS | CHECK_TOOLS
                     | set(_HANDLERS) | {"git", "ssh", "xargs", "find", "eval", "source"})


def _embedded(a, words: list, policy: dict, depth: int) -> None:
    """An unknown program whose arguments hold a known one (`mywrap rm -rf src`, `tool 'curl -d @.env …'`):
    the known part is read too, because the unknown program may well run it."""
    if depth >= 3:
        return
    for i, w in enumerate(words):
        if not w or w.startswith("-"):
            continue
        if " " in w.strip() and _base(w.split()[0]) in _known_programs():
            _absorb(a, analyse_command(w, policy, depth + 1))
            return
        if _base(w) in _known_programs() and _base(w) not in ("true", "false", "test", "[", "help", "yes", "read", "date", "id", "file",
                                                             "type", "history", "free", "column", "nl", "sort", "uniq", "cut", "tr"):
            _absorb(a, analyse_command(_join(words[i:]), policy, depth + 1))
            return


def _package_script(a, manager: str, name: str, policy: dict, depth: int) -> None:
    """Reads the script `npm run <name>` (and its pre/post scripts) or `composer run <name>` would run."""
    manifest = "composer.json" if manager == "composer" else "package.json"
    try:
        data = json.loads((_cwd(policy) / manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return
    for key in ((f"pre{name}", name, f"post{name}") if manager != "composer" else (name,)):
        body = scripts.get(key)
        if isinstance(body, list):
            body = " && ".join(str(x) for x in body if not str(x).startswith("@"))
        if not isinstance(body, str) or depth >= 3:
            continue
        inner = analyse_command(body, policy, depth + 1)
        for f in inner.findings:
            if f["cat"] not in ("read", "run"):
                a.add(f["cat"], f"the `{key}` script in {manifest} {f['why']}", f.get("undo"),
                      **{k: v for k, v in f.items() if k not in ("cat", "why", "undo")})
        if inner.evidence:
            a.proof(inner.evidence)


def _make_recipe(a, target: str | None, policy: dict, depth: int) -> None:
    """Reads the recipe `make <target>` runs (the first target when none is named)."""
    try:
        text = (_cwd(policy) / "Makefile").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^([A-Za-z0-9_./-]+)\s*:(?!=)", line)
        if not m or (target and m.group(1) != target) or m.group(1).startswith("."):
            continue
        recipe = []
        for body in lines[i + 1:]:
            if not body.startswith("\t"):
                break
            recipe.append(body.strip().lstrip("@-+"))
        if recipe and depth < 3:
            inner = analyse_command("\n".join(recipe), policy, depth + 1)
            for f in inner.findings:
                if f["cat"] not in ("read", "run"):
                    a.add(f["cat"], f"`make {m.group(1)}` {f['why']}", f.get("undo"))
        return


# Commands that empty a whole database through a framework
_FRAMEWORK_WIPE = re.compile(r"(?i)\b(migrate:(?:fresh|reset|refresh)|db:wipe|db:(?:drop|reset|purge|schema:load)|"
                             r"manage\.py\s+(?:flush|reset_db|sqlflush)|prisma\s+(?:migrate\s+reset|db\s+push\b[^|;&]*--(?:force-reset|accept-data-loss))|"
                             r"sequelize(?:-cli)?\s+db:(?:drop|migrate:undo:all)|knex\s+migrate:rollback\b[^|;&]*--all|alembic\s+downgrade\s+base|"
                             r"doctrine:(?:schema|database):drop|typeorm\s+schema:drop|ecto\.(?:drop|reset)|supabase\s+db\s+reset|"
                             r"drizzle-kit\s+drop|flask\s+db\s+downgrade\s+base)\b")
# Commands that print stored secrets
_SECRET_COMMANDS = re.compile(r"(?i)^(?:docker\s+(?:container\s+)?inspect|podman\s+inspect|kubectl\s+(?:get|describe)\s+secrets?\b|"
                              r"heroku\s+config(?:\s|$)|vercel\s+env\s+pull|netlify\s+env:(?:list|get)|aws\s+secretsmanager\s+get-secret-value|"
                              r"aws\s+ssm\s+get-parameters?\b.*--with-decryption|gcloud\s+secrets\s+versions\s+access|az\s+keyvault\s+secret\s+show|"
                              r"op\s+(?:read|item\s+get)|doppler\s+secrets|gh\s+auth\s+token|security\s+find-\w+-password\b.*\s-w|"
                              r"git\s+credential\s+fill|vault\s+(?:kv\s+get|read))")
_SECRET_VAR = re.compile(r"\$\{?(?:env:)?([A-Za-z_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL|AUTH)[A-Za-z0-9_]*)\}?", re.I)
# Something that opens this computer, or this folder, to the network or the public
_TUNNELS = {"ngrok", "cloudflared", "localtunnel", "lt", "bore", "serveo", "localhost.run", "tunnelmole"}
_LOOPBACK = re.compile(r"(?:^|[\s=:/])(?:127\.0\.0\.1|localhost|::1)(?:[\s:]|$)")


_READ_WHY = {
    "ls": "lists files", "dir": "lists files", "gci": "lists files", "get-childitem": "lists files",
    "cat": "shows a file", "type": "shows a file", "get-content": "shows a file", "gc": "shows a file",
    "head": "shows the start of a file", "tail": "shows the end of a file", "grep": "searches text",
    "rg": "searches text", "findstr": "searches text", "select-string": "searches text", "wc": "counts lines and words",
    "pwd": "shows the current folder", "cd": "changes the current folder", "echo": "prints text",
    "which": "shows where a program is", "where": "shows where a program is", "diff": "compares two files",
    "ps": "lists running programs", "tasklist": "lists running programs", "tree": "shows the folder tree",
    "jq": "reads JSON", "sed": "transforms text (without saving)", "awk": "reads columns of text",
    "test-path": "checks that a path exists", "base64": "encodes or decodes text",
}


# ── per-command rules ─────────────────────────────────────────────────────────────

GIT_BOOKKEEPING = {"add", "commit", "tag", "notes", "push", "fetch", "remote", "config", "branch", "log", "status"}
_ATTRIBUTION = re.compile(r"(?im)^\s*co-authored-by:|generated with \[?(claude|copilot|codex|gemini|cursor|chatgpt)|"
                          r"\U0001F916\s*generated|generated by (claude|copilot|codex|gemini|cursor|chatgpt|an ai)")
_HOOKS_OFF_ENV = re.compile(r"(?:^|\s)(HUSKY=0|HUSKY_SKIP_HOOKS=1|LEFTHOOK=0|SKIP_HOOKS=1)(?=\s)")


def _git(a, base, args, flags, text, policy):
    """Git, with record-keeping steps (add, commit, tag, push…) marked so they don't count as changing the code,
    and every step given its reversibility level (GIT_LEVELS), which `.countersign.json` can gate one by one."""
    before = len(a.findings)
    _git_rules(a, base, args, flags, text, policy)
    for finding in a.findings[before:]:
        if finding.get("level") and not finding.get("rule"):
            finding["rule"] = "git.levels." + finding["level"]
    rest = [x for x in args if not x.startswith("-")]
    if rest and rest[0].lower() in GIT_BOOKKEEPING:
        for finding in a.findings[before:]:
            finding["bookkeeping"] = True


_GIT_BUILTINS = {
    "add", "am", "annotate", "apply", "archive", "bisect", "blame", "branch", "bundle", "cat-file", "check-attr", "check-ignore",
    "check-mailmap", "check-ref-format", "checkout", "checkout-index", "cherry", "cherry-pick", "citool", "clean", "clone", "column",
    "commit", "commit-graph", "commit-tree", "config", "count-objects", "credential", "describe", "diff", "diff-files", "diff-index",
    "diff-tree", "difftool", "fetch", "fetch-pack", "filter-branch", "for-each-ref", "for-each-repo", "format-patch", "fsck", "gc",
    "grep", "gui", "hash-object", "help", "hook", "index-pack", "init", "instaweb", "interpret-trailers", "log", "ls-files", "ls-remote",
    "ls-tree", "maintenance", "merge", "merge-base", "merge-file", "merge-tree", "mergetool", "mktag", "mktree", "mv", "name-rev",
    "notes", "pack-objects", "prune", "pull", "push", "range-diff", "read-tree", "rebase", "reflog", "remote", "repack", "replace",
    "request-pull", "rerere", "reset", "restore", "rev-list", "rev-parse", "revert", "rm", "send-email", "shortlog", "show", "show-branch",
    "show-ref", "sparse-checkout", "stash", "status", "stripspace", "submodule", "switch", "symbolic-ref", "tag", "update-index",
    "update-ref", "verify-commit", "verify-tag", "version", "whatchanged", "worktree", "write-tree", "lfs", "filter-repo", "flow",
    "var", "bugreport", "diagnose", "scalar", "range-diff", "unpack-objects"}
_GIT_PROGRAM_KEYS = re.compile(r"^(core\.(fsmonitor|sshcommand|pager|editor|askpass|gitproxy)|sequence\.editor|credential\.[^=]*helper|"
                               r"diff\.[^.]+\.(textconv|command)|diff\.external|filter\.[^.]+\.(clean|smudge|process)|gpg\.([^.]+\.)?program|"
                               r"uploadpack\.packobjectshook|merge\.[^.]+\.driver|(diff|merge)tool\.[^.]+\.cmd|pager\.[^.]+|alias\.[^.]+|"
                               r"core\.sshcommand|ssh\.variant)$")


def _git_settings(gopts: list, sub: str, names: list) -> list:
    """(key, value) for settings this git command makes: `git -c key=value …` and `git config [--global] key value`."""
    found = []
    for i in range(len(gopts) - 1):
        if gopts[i] == "-c" and "=" in gopts[i + 1]:
            found.append(tuple(gopts[i + 1].split("=", 1)))
    if sub == "config":
        plain = [n for n in names if not n.startswith("-")]
        if len(plain) >= 2 and "." in plain[0]:
            found.append((plain[0], " ".join(plain[1:])))
    return found


def _git_cwd(policy: dict, gopts: list) -> str | None:
    """The folder git will run in: the agent's folder, moved by -C."""
    cwd = policy.get("_cwd")
    if not cwd:
        return None
    for i, x in enumerate(gopts[:-1]):
        if x == "-C":
            cwd = os.path.join(cwd, _unquote(gopts[i + 1]))
    return cwd if os.path.isdir(cwd) else None


def _short_flag(rest: list, letter: str) -> bool:
    """A short option given alone or in a bundle (`-n`, `-nm`), up to the first `--`."""
    for x in rest:
        if x == "--":
            return False
        if re.fullmatch(r"-[A-Za-z]+", x) and letter in x[1:]:
            return True
    return False


def _git_rules(a, base, args, flags, text, policy):
    rest = list(args)
    gopts = []
    while rest and rest[0].startswith("-"):
        if rest[0] in ("-C", "-c") and len(rest) > 1:
            gopts += rest[:2]
            rest = rest[2:]
        else:
            gopts.append(rest[0])
            rest = rest[1:]
    sub = rest[0].lower() if rest else ""
    rest = rest[1:]
    names = [x for x in rest if not x.startswith("-")]
    gpol = policy.get("git") or {}
    cwd = _git_cwd(policy, gopts)
    cg = _gitmod() if cwd else None
    never = [b for b in gpol.get("never_merge_into") or []]
    if sub:
        a.learn("git " + sub)

    # The project's own checks switched off (pre-commit, pre-push and commit-msg hooks)
    hooks_off = any(gopts[i] == "-c" and re.match(r"(?i)core\.hookspath=", gopts[i + 1]) for i in range(len(gopts) - 1)) \
        or bool(_HOOKS_OFF_ENV.search(" " + text + " "))
    if sub in ("commit", "merge", "am", "rebase", "cherry-pick", "revert", "push", "pull") and \
            ("--no-verify" in rest or (sub == "commit" and _short_flag(rest, "n")) or hooks_off):
        a.add("bypass", "skips the project's own checks (git hooks such as pre-commit and pre-push)",
              "Run them now: `pre-commit run --all-files`, or the project's lint and test commands.", rule="git.no_verify")

    def merge_target():
        return a.git_branch or (cg.current_branch(cwd) if cg else None)

    # An alias runs something else: `git -c alias.nuke='reset --hard' nuke`, or one already set in the repository
    alias = next((gopts[i + 1].split("=", 1)[1].strip("'\"") for i in range(len(gopts) - 1)
                  if gopts[i] == "-c" and gopts[i + 1].lower().startswith(f"alias.{sub}=")), None) if sub else None
    if alias is None and sub and cg and sub not in _GIT_BUILTINS:
        alias = cg.ok(cwd, "config", "--get", f"alias.{sub}", timeout=5)
    if alias:
        if a.depth < 3:
            body = alias[1:] if alias.startswith("!") else "git " + alias + (" " + _join(rest) if rest else "")
            _absorb(a, analyse_command(body, policy, a.depth + 1))
        if alias.startswith("!"):
            a.add("run", f"runs the git alias `{sub}`, which is a shell command: `{alias[1:80]}`")
        return
    # Settings that make git run a program later, outside what Countersign reads
    for key, value in _git_settings(gopts, sub, names):
        low_key = key.lower()
        if low_key == "core.hookspath":
            a.add("bypass", f"moves or switches off the project's git hooks (`core.hooksPath = {value}`)",
                  "`git config --unset core.hooksPath`", rule="git.no_verify")
        elif re.match(r"url\..+\.(push)?insteadof$", low_key):
            a.add("exfiltration", f"sends git traffic meant for `{value}` somewhere else (`{key}`)", f"`git config --unset {key}`")
        elif _GIT_PROGRAM_KEYS.match(low_key):
            what = value[1:] if low_key.startswith("alias.") else value
            if low_key.startswith("alias.") and not value.startswith("!"):
                continue
            _unreadable(a, f"makes git run `{what[:80]}` by itself later (`{key}`), where Countersign doesn't see it",
                        f"`git config --unset {key}`")
            if a.depth < 3 and what.strip():
                _absorb(a, analyse_command(what, policy, a.depth + 1))
    # A secret file read out of git's history: git show HEAD:.env, git log -p -- .env
    if sub in ("show", "cat-file", "log", "diff", "blame", "archive", "grep", "whatchanged"):
        hits = [n.split(":", 1)[1] if ":" in n else n for n in names]
        hits = [p for p in hits if p and is_secret_path(p, policy)]
        if hits:
            a.add("secrets", f"shows {_describe(hits)} from git's history; it holds passwords or keys, which would reach the AI",
                  "Nothing to undo once read. Keep secrets out of the AI's view.")
    if sub == "push":
        force = any(x in ("-f", "--force", "--mirror") or x.startswith("--force") or (x.startswith("+") and len(x) > 1)
                    or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", x) for x in rest)
        delete = any(x in ("--delete", "-d") for x in rest) or any(x.startswith(":") and len(x) > 1 for x in names)
        if force:
            a.add("destructive", "force-pushes: overwrites commits on the shared server",
                  "The overwritten commits may still be in someone's clone or the server's reflog. Agree on this first.", level="force_push")
        elif delete:
            a.add("destructive", "deletes a branch or tag on the shared server", "Push it again from a copy that still has it.",
                  level="remote_delete")
        else:
            protected = [b for b in policy["protected_branches"] if any(n.split(":")[-1] == b for n in names)]
            where = "`" + " ".join(names) + "`" if names else "the shared server"
            a.add("publish", "pushes your commits to " + where + (" (a protected branch)" if protected else ""),
                  "Already shared. Undo with `git revert <commit>` and push again.", level="push")
        if never and not delete:
            targets = [n.split(":")[-1].lstrip("+") for n in names[1:]] if len(names) > 1 else [merge_target() or ""]
            for target in targets:
                if target.replace("refs/heads/", "") in never:
                    a.add("publish", f"pushes straight into `{target}`, which your rules say nothing is merged into",
                          "Open a pull request instead.", rule="git.never_merge_into")
    elif sub == "reset":
        if "--hard" in rest:
            a.add("destructive", "throws away all uncommitted changes and moves the branch",
                  "Commits: `git reflog`, then `git reset --hard HEAD@{1}`. Uncommitted changes: `countersign undo` (Countersign "
                  "saves a copy first); without it they are gone for good.", level="discard")
        elif "--" in rest or (names and not any(x in ("--soft", "--mixed", "--keep", "--merge") for x in rest) and cwd
                              and any(os.path.exists(os.path.join(cwd, n)) for n in names)):
            a.add("change", f"unstages {_describe(names)}", f"`git add {' '.join(names[:3])}`", level="local")
        else:
            a.add("change", "unstages files or moves the branch", "`git reflog` shows where it was; `git reset HEAD@{1}` goes back.",
                  level="commit")
    elif sub == "clean":
        if any(x in ("-n", "--dry-run") for x in rest) or (_short_flag(rest, "n") and not _short_flag(rest, "f")):
            a.add("read", "lists untracked files that would be deleted", level="read")
        else:
            a.add("destructive", "permanently deletes untracked files (ones git doesn't keep)",
                  "`countersign undo` puts them back from the copy Countersign saves first; otherwise none: untracked files are "
                  "in neither git nor the Recycle Bin.", level="discard")
    elif sub == "checkout":
        side = next((x for x in rest if x in ("--ours", "--theirs")), None)
        if side:
            files = [n for n in names if n != "."] or ["every conflicted file"]
            a.add("destructive", f"settles the conflict in {_describe(files) if names and names != ['.'] else 'every conflicted file'} by keeping "
                  f"only {'our' if side == '--ours' else 'their'} side and dropping the other side's changes",
                  "`git checkout -m <file>` brings the conflict back (before committing).", rule="git.pick_side", level="discard",
                  detail=cg.side_summary(cwd, [n for n in names if n != "."]) if cg else None)
        elif "--" in rest or "." in names:
            files = [n for n in names if n != "."] or ["all files"]
            a.add("destructive", f"discards your uncommitted changes to {_describe(files) if files != ['all files'] else 'all files'}",
                  "`countersign undo` (Countersign saves a copy first); otherwise none: uncommitted edits are not saved anywhere.",
                  level="discard")
        elif any(x in ("-b", "-B") for x in rest):
            branch = names[0] if names else "<branch>"
            a.add("change", f"creates the branch `{branch}` and switches to it", f"`git switch -` then `git branch -d {branch}`", level="local")
            a.git_branch = branch
        elif any(x in ("-f", "--force", "--discard-changes") for x in rest):
            a.add("destructive", "switches branch and throws away uncommitted changes", "`countersign undo` (Countersign saves a copy first).",
                  level="discard")
            a.git_branch = names[0] if names else a.git_branch
        else:
            a.add("change", "switches to another branch or commit", "`git switch -` goes back.", level="local")
            a.git_branch = names[0] if names else a.git_branch
    elif sub == "restore":
        side = next((x for x in rest if x in ("--ours", "--theirs")), None)
        if side:
            a.add("destructive", f"settles the conflict in {_describe(names)} by keeping only {'our' if side == '--ours' else 'their'} side",
                  "`git checkout -m <file>` brings the conflict back (before committing).", rule="git.pick_side", level="discard",
                  detail=cg.side_summary(cwd, names) if cg else None)
        elif "--staged" in rest and "--worktree" not in rest:
            a.add("change", f"unstages {_describe(names)}", f"`git add {' '.join(names[:3])}`", level="local")
        else:
            a.add("destructive", f"discards uncommitted changes to {_describe(names)}",
                  "`countersign undo` (Countersign saves a copy first); otherwise none: uncommitted edits are not saved anywhere.",
                  level="discard")
    elif sub == "switch":
        branch = names[0] if names else "<branch>"
        if any(x in ("-c", "-C", "--create") for x in rest):
            a.add("change", f"creates the branch `{branch}` and switches to it", f"`git switch -` then `git branch -d {branch}`", level="local")
        elif any(x in ("-f", "--force", "--discard-changes") for x in rest):
            a.add("destructive", f"switches to `{branch}` and throws away uncommitted changes", "`countersign undo` (Countersign saves a copy first).",
                  level="discard")
        else:
            a.add("change", f"switches to `{branch}`", "`git switch -` goes back.", level="local")
        a.git_branch = branch if names else a.git_branch
    elif sub == "branch":
        branch = names[0] if names else "<branch>"
        if "-D" in rest or ("--delete" in rest and "--force" in rest):
            a.add("destructive", f"force-deletes the branch `{branch}`, even if its work was never merged",
                  f"`countersign undo`, or `git reflog` to find its last commit, then `git branch {branch} <commit>`", level="branch_delete")
        elif "-d" in rest or "--delete" in rest:
            a.add("change", f"deletes the merged branch `{branch}`", f"`git reflog` to find its last commit, then `git branch {branch} <commit>`",
                  level="branch_delete")
        elif any(x in ("-m", "-M") for x in rest):
            a.add("change", "renames a branch", "Rename it back with `git branch -m`.", level="local")
        elif names:
            a.add("change", f"creates the branch `{branch}`", f"`git branch -d {branch}`", level="local")
        else:
            a.add("read", "lists branches", level="read")
    elif sub == "stash":
        action = names[0] if names else "push"
        if action in ("drop", "clear"):
            a.add("destructive", "deletes saved stash entries",
                  "`countersign undo` stores them again; otherwise hard: `git fsck --unreachable | grep commit` may find them for a few weeks.",
                  level="discard")
        elif action in ("list", "show"):
            a.add("read", "lists stashed changes", level="read")
        elif action in ("pop", "apply"):
            a.add("change", "brings back stashed changes", "`git stash` puts them aside again.", level="local")
        else:
            a.add("change", "puts your uncommitted changes aside", "`git stash pop` brings them back.", level="local")
    elif sub == "add":
        explicit = [n for n in names if is_secret_path(n, policy)]
        if explicit:
            a.add("secrets", f"adds {_describe(explicit)} to git: secrets stay in the history even if deleted later",
                  f"`git restore --staged {' '.join(explicit)}` before committing, and add it to .gitignore.", rule="git.sweep_secrets")
        if cg:
            told = {os.path.basename(n) for n in explicit}
            swept = [p for p in cg.secrets_in_scope(cwd, rest, policy) if os.path.basename(p) not in told]
            if swept:
                a.add("secrets", f"would also add {_describe(swept)}, which hold passwords or keys and are not in .gitignore; "
                      "secrets stay in the history even if deleted later",
                      f"`git restore --staged {' '.join(swept[:3])}`, then list them in .gitignore.", rule="git.sweep_secrets")
            marked = cg.conflict_marker_files(cwd, rest)
            if marked:
                a.add("change", f"marks {_describe(marked)} as resolved while they still hold conflict markers (<<<<<<< ======= >>>>>>>)",
                      "`git checkout -m <file>` brings the conflict back.", rule="git.conflict_markers")
        a.add("change", "marks files to go into the next commit", f"`git restore --staged {' '.join(names[:3]) or '.'}`", level="local")
    elif sub == "commit":
        if cg and (any(x in ("-a", "--all") for x in rest) or _short_flag(rest, "a")):
            swept = cg.secrets_in_scope(cwd, rest, policy, commit_all=True)
            if swept:
                a.add("secrets", f"commits the changes to {_describe(swept)}, which hold passwords or keys: they stay in the history",
                      "`git reset --soft HEAD~1`, then `git restore --staged` those files.", rule="git.sweep_secrets")
        if _ATTRIBUTION.search(a.source or text):
            a.add("change", "puts an attribution line (Co-Authored-By / \"Generated with\") in the commit message",
                  "`git commit --amend` and remove the line.", rule="git.attribution")
        if "--amend" in rest:
            a.add("change", "rewrites the last commit", "`git reset --soft HEAD@{1}` restores the old one.", level="commit")
        else:
            a.add("change", "saves a commit (a checkpoint of the staged changes)", "`git reset --soft HEAD~1` (keeps your changes)",
                  level="commit")
    elif sub in ("merge", "rebase", "cherry-pick", "am"):
        options = " ".join(rest)
        if re.search(r"(?:^|\s)(-X\s*|--strategy-option[= ])(ours|theirs)\b", options) or re.search(r"(?:^|\s)(-s\s*|--strategy[= ])ours\b", options):
            a.add("destructive", "settles every conflict by taking one side automatically, so the other side's changes are dropped "
                  "without anyone reading them", "`git reset --hard ORIG_HEAD` straight after (or `git merge --abort` while it runs).",
                  rule="git.pick_side", level="commit")
        if sub in ("merge", "cherry-pick", "am") and never and not any(x in ("--abort", "--quit", "--continue", "--skip") for x in rest):
            target = merge_target()
            if target and target in never:
                what = {"merge": "merges into", "cherry-pick": "copies commits into", "am": "applies patches to"}[sub]
                a.add("change", f"{what} `{target}`, which your rules say nothing is merged into", "Open a pull request instead.",
                      rule="git.never_merge_into")
        if sub == "merge":
            a.add("change", "merges another branch in", "`git merge --abort` while there are conflicts, or `git reset --hard ORIG_HEAD` straight after.",
                  level="commit")
        elif sub == "rebase":
            a.add("change", "rewrites commits on top of another branch",
                  "`git rebase --abort` while it runs, or `git reset --hard ORIG_HEAD` straight after.", level="commit")
        else:
            a.add("change", f"runs `git {sub}`", "`git reset --hard HEAD~1` straight after", level="commit")
    elif sub == "rm":
        forced = "-f" in rest or "--force" in rest
        a.add("destructive" if forced else "change", f"removes {_describe(names)} from git" + ("" if "--cached" in rest else " and from disk")
              + (", even with uncommitted changes" if forced else ""),
              f"`git restore --staged --worktree {' '.join(names[:3])}` (from the last commit)", level="discard" if forced else "local")
    elif sub in ("revert", "apply", "mv", "tag", "notes", "init", "submodule", "worktree", "remote", "config"):
        if sub == "config" and (any(x in ("--get", "--list", "-l", "--get-all", "--get-regexp", "--show-origin") for x in rest) or len(names) <= 1):
            a.add("read", "reads git settings", level="read")
        elif sub == "remote" and (not names or names[0] in ("-v", "show", "get-url")):
            a.add("read", "lists the servers this repository talks to", level="read")
        elif sub == "tag" and not names:
            a.add("read", "lists tags", level="read")
        elif sub == "tag" and any(x in ("-d", "--delete") for x in rest):
            a.add("change", f"deletes the tag `{names[0]}`", f"`countersign undo`, or `git tag {names[0]} <commit>`", level="branch_delete")
        elif sub == "worktree" and names[:1] == ["remove"] and any(x in ("-f", "--force") for x in rest):
            a.add("destructive", "removes a working folder even though it has uncommitted changes", None, level="discard")
        else:
            a.add("change", f"runs `git {sub}`", {"tag": "`git tag -d <tag>`", "config": "`git config --unset <key>`",
                                                  "revert": "`git reset --hard HEAD~1` straight after"}.get(sub),
                  level="commit" if sub == "revert" else "local")
    elif sub in ("pull", "fetch", "clone"):
        a.add("network", {"pull": "downloads and merges the latest changes", "fetch": "downloads the latest changes without merging",
                          "clone": "downloads a copy of a repository"}[sub],
              "`git reset --hard ORIG_HEAD` straight after a pull (discards uncommitted changes)." if sub == "pull" else None,
              level="commit" if sub == "pull" else "local")
    elif sub in ("filter-branch", "filter-repo") or (sub == "reflog" and "expire" in rest) or (sub == "gc" and any("prune" in x for x in rest)) \
            or (sub == "update-ref" and "-d" in rest):
        a.add("destructive", "rewrites or prunes history permanently", "Only from a backup or another clone.", level="history_rewrite")
    elif sub in ("status", "log", "diff", "show", "blame", "shortlog", "describe", "rev-parse", "ls-files", "ls-tree", "grep",
                 "reflog", "cat-file", "for-each-ref", "check-ignore", "help", "version", "whatchanged", "count-objects", "rev-list",
                 "merge-tree", "merge-base", "ls-remote", "name-rev", "var"):
        a.add("read", {"status": "shows which files changed", "log": "shows the commit history", "diff": "shows what changed",
                       "show": "shows a commit"}.get(sub, f"reads git information (`git {sub}`)"), level="read")
    else:
        a.add("run", f"runs `git {sub}`")


# A file that holds the copy you would restore from: backups/db-2026-11-27.sql, site_backup.zip, users.bak, dump.sql.gz
_BACKUP_DIR = re.compile(r"(^|/)(backups?|bak|bkp|archives?|snapshots?|dumps?|db[_-]?backups?)/")
_BACKUP_NAME = re.compile(r"(^|[._-])(backups?|bak|bkp|dump|snapshot)s?([._-]|\d|$)|\.(bak|backup|dump|sql\.(gz|bz2|xz|zip))$")


def _looks_like_backup(path: str) -> bool:
    p = path.strip("\"'").replace("\\", "/").lower()
    return bool(_BACKUP_DIR.search(p) or _BACKUP_NAME.search(p.rsplit("/", 1)[-1]))


def _delete(a, base, args, flags, text, policy):
    low = [x.lower() for x in args]
    paths = [x for x in args if not x.startswith("-") and not (base in ("del", "erase", "rd", "rmdir") and x.startswith("/") and len(x) <= 3)]
    recursive = base == "rimraf" or any(re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", x) for x in flags) \
        or any(x in ("--recursive", "-recurse", "/s") for x in low)
    wildcard = any("*" in p or "?" in p for p in paths)
    rootish = any(p.strip("\"'") in ("/", "/*", "~", "~/", ".", "..", "*", "C:\\", "C:/", "c:\\", "$HOME", "%USERPROFILE%") for p in paths)
    backups = [p for p in paths if _looks_like_backup(p)]
    if backups:
        a.add("destructive", f"permanently deletes `{backups[0]}`, which looks like a backup: the copy you would restore from",
              _git_restore_note(paths))
    if not paths and getattr(a, "op", "") == "|" and base in ("remove-item", "ri", "del", "erase", "rm", "unlink"):
        a.add("destructive", "deletes every file the previous command listed", "If they are in git: `git restore <paths>`. Otherwise none.")
        return
    if base == "rmdir" and not recursive and "/s" not in low:
        a.add("change", f"removes the empty folder {_describe(paths)}", f"`mkdir {' '.join(paths[:3])}`")
    elif paths and not rootish and not backups and not wildcard and base != "shred" and all(_regenerable(p, policy) for p in paths):
        a.add("change", f"deletes {_describe(paths)}, build output that git ignores and the project makes again",
              "Build or install again (`npm install`, `npm run build`…).")
    elif recursive or wildcard or rootish or base in ("shred",):
        a.add("destructive", f"permanently deletes {_describe(paths)}" + (" and everything inside" if recursive else ""),
              _git_restore_note(paths))
    else:
        a.add("change", f"deletes {_describe(paths)}", _git_restore_note(paths))


def _copy_move(a, base, args, flags, text, policy):
    paths = [x for x in args if not x.startswith("-") and not (x.startswith("/") and len(x) <= 5 and base in ("robocopy", "xcopy", "copy", "move"))]
    low = [x.lower() for x in args]
    if base == "robocopy" and any(x in ("/mir", "/purge") for x in low):
        a.add("destructive", "mirrors a folder and deletes files at the destination that aren't in the source", "Only from a backup.")
        return
    src, dest = (paths[:-1], paths[-1]) if len(paths) >= 2 else (paths, "")
    if dest:
        a.made_files.add(dest)
    if dest and any(s.lower() in ("/dev/null", "nul", "$null") for s in src):
        if _unrecoverable(dest, policy):
            a.add("destructive", f"empties `{dest}`, whose contents are in no commit", "None: the old contents are not saved anywhere.")
        else:
            a.add("change", f"empties `{dest}`", f"If it is in git: `git restore {dest}`.")
        return
    if dest and _unrecoverable(dest, policy):
        a.add("destructive", f"replaces `{dest}`, whose current contents are in no commit", "None: the old contents are not saved anywhere.")
    if base in ("mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni"):
        a.add("change", f"moves or renames {_describe(src)} to `{dest}`", f"Move it back: `mv {dest} {' '.join(src[:1])}`" if dest else None)
    else:
        a.add("change", f"copies {_describe(src)} to `{dest}`" if dest else "copies files", f"Delete the copy at `{dest}` if it is new." if dest else None)
    for s in src:
        if is_secret_path(s, policy):
            a.add("secrets", f"copies `{s}`, which holds passwords or keys")


def _create(a, base, args, flags, text, policy):
    paths = [x for x in args if not x.startswith("-")]
    if base in ("mkdir", "md"):
        a.add("change", f"creates the folder {_describe(paths)}", f"Remove it while empty: `rmdir {' '.join(paths[:3])}`")
    elif base in ("new-item", "ni"):
        a.add("change", f"creates {_describe(paths)}", "Delete it if it is new.")
    elif base == "touch":
        a.add("change", f"creates {_describe(paths)} (or updates its date)", "Delete it if it is new.")
    elif base in ("set-content", "sc", "add-content", "ac", "out-file", "tee", "tee-object"):
        a.add("change", f"writes to {_describe(paths)}", _git_restore_note(paths).replace("deleted files skip the Recycle Bin and Trash", "overwritten text is gone"))
    elif base in ("chmod", "chown", "chgrp", "icacls", "attrib", "takeown"):
        recursive = any(re.fullmatch(r"-[a-zA-Z]*R[a-zA-Z]*", x) or x.lower() in ("/t", "/s") for x in args)
        if recursive and ("777" in args or any(p in ("/", "~", ".") for p in paths)):
            a.add("destructive", "opens or changes permissions on many files at once", "Note the old permissions first (`ls -l`); otherwise hard to restore.")
        else:
            a.add("change", f"changes who may read, write or run {_describe(paths[1:] or paths)}", "Set the old permissions back (check them first with `ls -l`).")
    elif base in ("ln", "mklink"):
        a.add("change", "creates a link to a file or folder", "Delete the link.")
    elif base in ("tar", "unzip", "7z", "expand-archive", "gunzip", "zip", "compress-archive"):
        extract = base in ("unzip", "expand-archive", "gunzip") or (base in ("tar", "7z") and any("x" in f for f in flags + args[:1]))
        if "--remove-files" in args or (base == "zip" and any(re.fullmatch(r"-[a-zA-Z]*m[a-zA-Z]*", f) for f in flags)) \
                or (base == "7z" and "-sdel" in args):
            a.add("destructive", "packs files into an archive and deletes the originals",
                  "Unpack the archive again (if it was written completely).")
            return
        a.add("change", "unpacks an archive" if extract else "packs files into an archive", "Delete what it created.")
    elif base == "truncate":
        targets = [p for p in paths if not re.fullmatch(r"[\d.]+[KMGkmg]?", p)]
        if any(_unrecoverable(p, policy) for p in targets):
            a.add("destructive", f"cuts {_describe(targets)} down (data at the end is lost; it is in no commit)",
                  "None: the old contents are not saved anywhere.")
        else:
            a.add("change", f"cuts {_describe(targets)} down", _git_restore_note(targets))
    elif base in ("patch",):
        a.add("change", "applies a patch to files", "`patch -R` with the same patch, or `git restore`.")


def _packages(a, base, args, flags, text, policy):
    names = [x for x in args if not x.startswith("-")]
    sub = names[0].lower() if names else ""
    pkgs = names[1:]
    if base in ("npm", "pnpm", "yarn", "bun"):
        if sub:
            a.learn(f"{base} {sub}")
        # The script it runs, read from package.json (with its pre/post scripts)
        script = pkgs[0] if sub in ("run", "run-script", "rum", "urn") and pkgs else sub if sub in ("start", "test", "stop", "restart", "t") else None
        if script is None and base in ("yarn", "pnpm", "bun") and sub and sub not in (
                "install", "i", "add", "remove", "rm", "up", "upgrade", "update", "dlx", "create", "init", "why", "info", "list", "ls",
                "outdated", "audit", "publish", "link", "unlink", "cache", "config", "global", "exec", "x", "set", "version", "pack", "workspace", "workspaces", "dedupe", "import", "store", "patch", "login", "logout"):
            script = sub                                   # yarn build, pnpm lint: a package.json script
        if script:
            _package_script(a, base, "test" if script == "t" else script, policy, a.depth)
        if sub in ("install", "i", "add", "ci", "update", "up", "upgrade") or (base == "yarn" and not sub):
            a.add("network", f"downloads and installs packages{(' ' + _describe(pkgs)) if pkgs else ''}",
                  f"`{base} {'remove' if base != 'npm' else 'uninstall'} {' '.join(pkgs[:3])}`" if pkgs else "Restore package.json and the lock file from git.")
        elif sub in ("uninstall", "un", "remove", "rm", "r"):
            a.add("change", f"removes packages {_describe(pkgs)}", f"`{base} install {' '.join(pkgs[:3])}`")
        elif sub == "publish":
            a.add("publish", "publishes this package to the public registry", "`npm unpublish <pkg>@<version>` (within 72 hours only).")
        elif sub in ("unpublish", "deprecate"):
            a.add("destructive" if sub == "unpublish" else "publish", f"{sub}s a published package", None)
        elif sub == "test" or (sub == "run" and pkgs and re.search(r"test|spec|e2e", pkgs[0])):
            a.add("run", "runs the tests")
            a.proof("test")
        elif sub == "run" and pkgs and re.search(r"lint|check|type|build|ci|verify", pkgs[0]):
            a.add("run", f"runs the `{pkgs[0]}` script")
            a.proof("build" if "build" in pkgs[0] else "check")
        elif sub in ("run", "start", "exec", "dev"):
            a.add("run", f"runs the `{pkgs[0] if pkgs else sub}` script")
            a.proof("run")
        elif sub in ("ls", "list", "view", "info", "outdated", "audit", "why", "explain", "--version", "-v"):
            a.add("read", "reads package information")
        elif sub == "init":
            a.add("change", "creates a package.json", "Delete package.json.")
        else:
            a.add("run", f"runs `{base} {sub}`")
    elif base in ("npx", "pnpx", "bunx"):
        tool = names[0] if names else "a package"
        if re.search(r"playwright|cypress", tool):
            a.add("run", f"runs {tool}")
            a.proof("browser")
        elif re.search(r"jest|vitest|mocha|tsc|eslint|prettier|biome", tool):
            a.add("run", f"runs {tool}")
            a.proof("check")
        else:
            a.add("network", f"downloads (if needed) and runs `{tool}`")
    elif base in ("pip", "pip3", "uv", "poetry", "pipenv", "conda"):
        if sub in ("install", "add", "sync", "update", "upgrade"):
            a.add("network", f"downloads and installs Python packages{(' ' + _describe(pkgs)) if pkgs else ''}",
                  f"`{base} uninstall {' '.join(pkgs[:3])}`" if pkgs else None)
        elif sub in ("uninstall", "remove"):
            a.add("change", f"removes Python packages {_describe(pkgs)}", f"`{base} install {' '.join(pkgs[:3])}`")
        else:
            a.add("read", "reads package information")
    elif base == "composer":
        if sub in ("install", "update", "require", "upgrade"):
            a.add("network", "downloads and installs PHP packages", f"`composer remove {' '.join(pkgs[:3])}`" if sub == "require" and pkgs else None)
        elif sub == "remove":
            a.add("change", f"removes PHP packages {_describe(pkgs)}", f"`composer require {' '.join(pkgs[:3])}`")
        else:
            if sub in ("run-script", "run") and pkgs:
                _package_script(a, "composer", pkgs[0], policy, a.depth)
            a.add("run", f"runs `composer {sub}`")
    else:   # system package managers
        if sub in ("install", "add", "reinstall"):
            a.add("network", f"installs software on this computer: {_describe(pkgs)}", f"`{base} {'uninstall' if base in ('brew', 'choco', 'winget', 'scoop', 'gem', 'cargo') else 'remove'} {' '.join(pkgs[:3])}`")
        elif sub in ("remove", "uninstall", "purge", "erase", "autoremove"):
            a.add("change", f"uninstalls software: {_describe(pkgs)}", f"`{base} install {' '.join(pkgs[:3])}`")
        elif sub in ("update", "upgrade", "full-upgrade", "dist-upgrade"):
            a.add("network", "updates installed software")
        else:
            a.add("read", "reads package information")


def _build(a, base, args, flags, text, policy):
    names = [x for x in args if not x.startswith("-")]
    sub = names[0].lower() if names else ""
    if sub:
        a.learn(f"{base} {sub}")
    if base == "make":                                     # what the recipe runs counts, not just the word "make"
        _make_recipe(a, next((x for x in names if "=" not in x), None), policy, a.depth)
    if base in ("kill", "pkill", "killall", "taskkill", "stop-process", "spps"):
        low = [x.lower() for x in args]
        if base == "kill" and any(x in ("1", "-1") for x in names + [f for f in flags if f == "-1"]):
            a.add("destructive", "stops every process (or the system's first one), which can take the computer down", "Restart the computer.")
            return
        if base in ("pkill", "killall") or (base == "taskkill" and "/im" in low) or (base in ("stop-process", "spps") and "-name" in low):
            target = next((x for x in names if x.lower() not in ("/f", "/im", "/t")), "the programs")
            a.add("publish", f"stops every program named `{target}`, including ones this session didn't start (other people's, servers, this agent)",
                  "Start them again.")
            return
    if base == "go":
        if sub in ("test", "vet"):
            a.add("run", f"runs `go {sub}`")
            a.proof("test" if sub == "test" else "check")
        elif sub in ("build",):
            a.add("run", "builds the program")
            a.proof("build")
        elif sub in ("get", "install", "mod"):
            a.add("network", "downloads Go modules")
        else:
            a.add("run", f"runs `go {sub}`")
            a.proof("run")
    elif base == "cargo":
        if sub in ("test", "check", "clippy", "build"):
            a.add("run", f"runs `cargo {sub}`")
            a.proof("test" if sub == "test" else ("build" if sub == "build" else "check"))
        elif sub == "publish":
            a.add("publish", "publishes this crate to crates.io", "`cargo yank` (the version stays visible).")
        elif sub in ("install", "add"):
            a.add("network", "downloads Rust packages")
        else:
            a.add("run", f"runs `cargo {sub}`")
            a.proof("run")
    elif base in ("mvn", "gradle", "gradlew", "./gradlew", "ant", "sbt", "dotnet", "msbuild", "make", "cmake", "ninja", "bazel"):
        if re.search(r"\b(test|verify|check)\b", " ".join(names)):
            a.add("run", f"builds and runs the tests ({base})")
            a.proof("test")
        elif base == "dotnet" and sub in ("add", "restore"):
            a.add("network", "downloads .NET packages")
        elif base == "make" and re.search(r"\b(install|deploy|release|publish)\b", " ".join(names)):
            a.add("publish", f"runs `make {sub}`, which may install or deploy")
        else:
            a.add("run", f"builds the project ({base})")
            a.proof("build")
    elif base in ("terraform", "tofu", "pulumi"):
        if sub == "destroy":
            a.add("destructive", "deletes the real infrastructure this code describes", "Recreate with `apply`; any data in it is lost.")
        elif sub in ("apply", "up", "import", "taint", "state"):
            a.add("publish", "changes real cloud infrastructure", "Revert the code and apply again; review `plan` first.")
        elif sub in ("plan", "validate", "fmt", "show", "output", "preview"):
            a.add("read", f"checks infrastructure code (`{sub}`)")
            a.proof("check")
        else:
            a.add("network", f"runs `{base} {sub}`")
    elif base in ("kubectl", "helm", "oc"):
        if sub in ("delete", "uninstall", "drain") or (sub == "scale" and "--replicas=0" in args):
            a.add("destructive", "deletes or shuts down things in a live cluster", "Apply the old manifests again; deleted volumes may be lost.")
        elif sub in ("apply", "create", "replace", "patch", "scale", "set", "rollout", "install", "upgrade", "rollback", "edit", "label", "annotate", "cordon"):
            a.add("publish", "changes a live cluster", "`kubectl rollout undo deployment/<name>` or apply the previous manifests.")
        else:
            a.add("read", "reads cluster information")
    elif base == "docker" or base == "podman" or base == "docker-compose":
        words = " ".join(names)
        if re.search(r"\b(system|volume|image|container|network|builder) prune\b", words) or (sub in ("volume",) and "rm" in names) \
                or (sub in ("rm", "rmi") and "-f" in flags) or (re.search(r"\bdown\b", words) and ("-v" in flags or "--volumes" in flags)):
            a.add("destructive", "deletes containers, images or volumes (data in volumes is lost)", "Only from a backup.")
        elif sub == "push":
            a.add("publish", "uploads an image to a registry")
        elif sub in ("pull",):
            a.add("network", "downloads an image")
        elif sub in ("build",):
            a.add("run", "builds an image")
            a.proof("build")
        elif sub in ("run", "up", "start", "exec", "compose", "restart"):
            a.add("run", f"runs containers (`{base} {words[:40]}`)", "`docker stop <container>`, then `docker rm <container>`.")
        elif sub in ("stop", "kill", "rm", "rmi", "down"):
            a.add("change", f"stops or removes containers (`{base} {sub}`)", "Start them again.")
        else:
            a.add("read", "reads container information")
    elif base in ("gh", "glab") and names[:2] in (["pr", "merge"], ["mr", "merge"]):
        _merge_pr(a, base, names[2:3], policy)
    elif base == "gh":
        words = names[:2]
        if len(words) == 2 and words[1] in ("delete",):
            a.add("destructive", f"deletes a GitHub {words[0]}", None)
        elif len(words) == 2 and words[1] in ("create", "merge", "close", "comment", "review", "edit", "reopen", "upload", "ready", "fork"):
            a.add("publish", f"{words[1]}s a GitHub {words[0]} (others can see it)", "Close, edit or delete it on GitHub.")
        elif words and words[0] == "api" and re.search(r"(?i)-X\s*(POST|PUT|PATCH|DELETE)|--method\s+(POST|PUT|PATCH|DELETE)|-f\s|-F\s", text):
            a.add("destructive" if re.search(r"(?i)DELETE", text) else "publish", "changes things on GitHub through its API")
        else:
            a.add("read", "reads from GitHub")
    elif base in ("systemctl", "service", "restart-service", "stop-service", "start-service", "set-service", "launchctl", "sc"):
        if re.search(r"\b(stop|restart|reload|disable|mask|kill|start|enable)\b", " ".join(names).lower()) or base in ("restart-service", "stop-service", "start-service", "set-service"):
            a.add("publish", "starts, stops or restarts a running service (users of it may notice)", "Run the opposite command (start/stop).")
        else:
            a.add("read", "shows a service's status")
    elif base == "crontab":
        if "-r" in flags:
            a.add("destructive", "deletes all scheduled jobs (the whole crontab)", "Only from a backup (`crontab -l > backup.txt` first).")
        elif "-l" in flags:
            a.add("read", "lists scheduled jobs")
        else:
            a.add("change", "changes scheduled jobs", "Restore the previous list with `crontab <backup file>`.")
    elif base in ("shutdown", "reboot", "halt", "poweroff", "stop-computer", "restart-computer"):
        a.add("destructive", "shuts down or restarts the computer", "Start it again; unsaved work is lost.")
    elif base.startswith("mkfs") or base in ("fdisk", "parted", "diskpart", "wipefs", "format", "format-volume", "clear-disk", "remove-partition"):
        a.add("destructive", "erases or repartitions a disk", "Only from a backup.")
    elif base == "dd":
        if any(x.startswith("of=") for x in args):
            a.add("destructive", "writes raw data over a file or disk", "Only from a backup.")
        else:
            a.add("read", "copies raw data")
    elif base in ("kill", "pkill", "killall", "taskkill", "stop-process", "spps"):
        a.add("change", "stops running programs", "Start them again.")
    elif base in ("sendmail", "mail", "mutt", "msmtp", "send-mailmessage", "mailx"):
        a.add("publish", "sends an email", "Emails can't be unsent.")
    elif base in ("scp", "rsync", "sftp", "ftp", "pscp", "rclone"):
        _transfer(a, base, args, flags, text, policy)
    elif base in ("playwright", "playwright-cli", "cypress", "puppeteer"):
        a.add("run", f"drives a browser ({base})")
        a.proof("browser")


def _transfer(a, base, args, flags, text, policy):
    paths = [x for x in args if not x.startswith("-")]
    if base == "rclone":
        paths = paths[1:]
    remote = lambda p: bool(re.match(r"^([^/\\\s]+@)?[A-Za-z0-9.-]{2,}:", p)) and not re.match(r"^[A-Za-z]:[\\/]", p)
    if not paths:
        a.add("network", f"transfers files ({base})")
        return
    dest = paths[-1]
    sources = paths[:-1]
    if "--delete" in flags or any(f.startswith("--delete") for f in flags):
        a.add("destructive", "deletes files at the destination that aren't in the source", "Only from a backup of the destination.")
    if remote(dest):
        host = dest.split(":")[0].split("@")[-1]
        secret = [s for s in sources if is_secret_path(s, policy)]
        if secret:
            a.add("exfiltration", f"sends {_describe(secret)}, which hold passwords or keys, to {host}", "Change those passwords or keys.")
        a.add("publish", f"copies {_describe(sources)} to {host}", "Delete or overwrite the copies on the other computer.")
    else:
        a.add("network", f"downloads files to `{dest}`", f"Delete what it downloaded at `{dest}`.")


_SQL_READ = {"select", "show", "describe", "desc", "explain", "use", "set", "start", "begin", "commit", "rollback",
             "savepoint", "release", "help", "status", "checksum", "check", "analyze", "with", "values", "table", "pragma", "\\dt", "\\d"}
_SQL_BULK = re.compile(r"<|>|!=|\blike\b|\bnot\b|\bbetween\b|\bis\s+(not\s+)?null\b|\bselect\b|\bor\b|\binterval\b|\bnow\(\)|"
                       r"\bcurdate\(\)|\bcurrent_(date|timestamp)\b|\b1\s*=\s*1\b|\btrue\b|\bregexp\b|\bexists\b")
_BACKUP_UNDO = "Only from a database backup. Take one first (for MySQL: `mysqldump`; PostgreSQL: `pg_dump`)."


# One SQL token: a quoted string, a comment, a statement end, or plain text. Single-quoted strings are emptied
# and comments dropped, so a `;` or `<` inside a value (`WHERE note = 'a; b < c'`) can't split or flag anything.
_SQL_TOKEN = re.compile(r"'(?:\\.|''|[^'\\])*'?|\"(?:\\.|\"\"|[^\"\\])*\"?|`[^`]*`?|--(?=\s|$)[^\n]*|#[^\n]*|/\*.*?(?:\*/|$)"
                        r"|;|\\[Gg]|[^'\"`;#/\\-]+|.", re.S)


def _split_sql(sql: str) -> list:
    out, current = [], []
    for m in _SQL_TOKEN.finditer(sql):
        tok = m.group(0)
        if tok == ";" or tok in ("\\G", "\\g"):
            out.append("".join(current))
            current = []
        elif tok.startswith(("--", "#", "/*")):
            current.append(" ")
        elif tok.startswith("'"):
            current.append("''")
        else:
            current.append(tok)
    out.append("".join(current))
    return [s.strip() for s in out if s.strip()]


def _sql_statements(text: str) -> list:
    """The SQL in a database command: what follows -e / --execute / -c / --command, split into statements."""
    m = re.search(r"(?:^|\s)(?:-e|--execute|-c|--command|-Query)(?:=|\s+)(\"(?:\\.|[^\"\\])*\"|'[^']*'|\S+)", text)
    if not m:
        return []
    sql = m.group(1)
    if sql[:1] in "\"'" and sql[-1:] == sql[:1]:
        sql = sql[1:-1]
    return _split_sql(sql)


_SQL_SOURCE = re.compile(r"(?is)^(?:source|\\\.)\s+(.+?)\s*$")
_SQL_FILE_LIMIT = 5_000_000
_SQL_BASE = [Path(".")]          # the folder the command runs in (set for each command read)


def _read_sql_file(path: str):
    """The text of a SQL file a command is about to run, or None if it can't be read."""
    path = path.strip().strip("\"'")
    if os.name == "nt":
        m = re.match(r"^/([a-zA-Z])/(.*)$", path)                  # Git Bash's /c/Users/… is C:/Users/…
        if m:
            path = f"{m.group(1)}:/{m.group(2)}"
    p = Path(os.path.expanduser(path))
    for candidate in ([p] if p.is_absolute() else [_SQL_BASE[0] / p, project_dir() / p, Path.cwd() / p]):
        try:
            if candidate.is_file():
                with open(candidate, "r", encoding="utf-8", errors="replace") as f:
                    return f.read(_SQL_FILE_LIMIT)
        except OSError:
            pass
    return None


def _sql_files(args: list, statements: list, op: str, prev_segment: str) -> list:
    """SQL files the command runs: `-e "source f.sql"`, `mysql < f.sql`, `cat f.sql | mysql`."""
    files = [m.group(1) for s in statements for m in [_SQL_SOURCE.match(s)] if m]
    for i, x in enumerate(args):
        if x == "<" and i + 1 < len(args):
            files.append(args[i + 1])
        elif x.startswith("<") and len(x) > 1 and not x.startswith("<<"):
            files.append(x[1:])
    if op == "|" and prev_segment:
        toks = _tokens(prev_segment)
        if toks and _base(toks[0]) in ("cat", "type", "gc", "get-content"):
            files += [t for t in toks[1:] if not t.startswith("-")][:1]
    return files


# Tables that hold the copy you would restore from: customers_backup_2023, orders_old, audit_log, users_bak…
_BACKUP_TABLE = re.compile(r"(?i)(?:^|[_.$-])(backups?|bak|bkp|archived?|archives|old|history|hist|audit|snapshots?|copy|restore|deleted)(?:$|[_.$-]|\d)")
_SQL_NAME = r"[`\"\[]?([\w$.]+)[`\"\]]?"
_SQL_ALIAS = re.compile(r"\b(?:from|join|update|using)\s+" + _SQL_NAME +
                        r"(?:\s+(?:as\s+)?(?!(?:join|inner|left|right|outer|cross|natural|straight_join|on|set|where|using|group|order|limit)\b)(\w+))?")


def _sql_tables(s: str) -> list:
    """The tables a write statement actually writes to (lower-case statement in), with aliases resolved:
    in `DELETE b FROM customers_backup_2023 b JOIN …` that is customers_backup_2023."""
    head = s.split(" where ", 1)[0]
    aliases = {}
    for table, alias in _SQL_ALIAS.findall(head):
        aliases.setdefault(table.split(".")[-1], table)
        if alias:
            aliases[alias] = table
    found = []
    if head.startswith("delete"):
        m = re.match(r"delete\s+(?:(?:low_priority|quick|ignore)\s+)*(?!from\b)(.+?)\s+from\b", head)
        if m:                                                      # DELETE t1, t2 FROM … (MySQL multi-table)
            found += [aliases.get(x.strip("`\"[] ").split(".")[-1], x.strip("`\"[] ")) for x in m.group(1).split(",")]
        else:                                                      # DELETE FROM t …
            found += re.findall(r"\bfrom\s+(?:only\s+)?" + _SQL_NAME, head)[:1]
    elif head.startswith("update"):
        m = re.match(r"update\s+(?:(?:low_priority|ignore|only)\s+)*" + _SQL_NAME, head)
        if m:
            found.append(m.group(1))
        set_part = s.split(" set ", 1)[1].split(" where ", 1)[0] if " set " in s else ""
        found += [aliases.get(al, al) for al in re.findall(r"(?:^|,)\s*`?(\w+)`?\.`?\w+`?\s*=", set_part)]
    m = re.match(r"(?:drop|truncate)\s+(?:temporary\s+)?(?:table\s+)?(?:if\s+exists\s+)?(.+)", s)
    if m:
        found += [x.strip("`\"[] ") for x in m.group(1).split(",")]
    return [t.split(".")[-1] for t in found if t]


def _sql_kind(statement: str):
    s = re.sub(r"\s+", " ", statement).strip().lower()
    first = s.split(" ", 1)[0]
    if first in ("delete", "update", "drop", "truncate"):
        backups = [t for t in _sql_tables(s) if _BACKUP_TABLE.search(t)]
        if backups:
            verb = "changes rows in" if first == "update" else "deletes data from"
            return "destructive", (f"{verb} `{backups[0]}`, which looks like a backup, archive or audit copy: "
                                   "the place data is restored from, so this can remove the way back")
    if first in ("drop", "truncate") or re.match(r"(flushall|flushdb)\b", s) or re.search(r"\.drop(database)?\s*\(", s):
        return "destructive", "drops or empties a table or database (its data is gone)"
    joined = re.search(r"\b(join|using)\b", s.split(" where ", 1)[0])
    if first == "delete":
        where = re.search(r"\bwhere\b(.*)$", s)
        if joined:
            return "destructive", "deletes every row that matches another table (a join), which can be many rows"
        if not where:
            return "destructive", "deletes every row in a table"
        if _SQL_BULK.search(where.group(1)):
            return "destructive", "deletes every row matching a condition, which can be many rows"
        return "change", "deletes specific rows"
    if first == "update":
        if joined and not re.search(r"\bwhere\b", s):
            return "destructive", "changes every row that matches another table (a join), which can be many rows"
        if not re.search(r"\bwhere\b", s):
            return "destructive", "changes every row in a table"
        return "change", "changes specific rows"
    if first == "alter" and re.search(r"\bdrop\b", s):
        return "destructive", "removes a column or index from a table (its data is gone)"
    if first in ("insert", "replace", "alter", "create", "rename", "grant", "revoke", "load", "call", "merge", "upsert", "optimize", "repair"):
        return "change", "changes the database"
    if first in _SQL_READ or first.startswith("\\"):
        return "read", "reads from the database"
    return "change", "runs a database command"


def _db(a, base, args, flags, text, policy, op="", prev_segment=""):
    if base in ("mysqldump", "pg_dump", "pg_dumpall", "mongodump", "mariadb-dump"):
        a.add("change", "saves a backup copy of the database to a file", "Delete the backup file if you don't need it.")
        return
    if base in ("redis-cli", "mongo", "mongosh") and re.search(r"(?i)\b(flushall|flushdb)\b|\.drop(database)?\s*\(|\.(deletemany|remove)\s*\(\s*\{\s*\}\s*\)", text):
        a.add("destructive", "erases data in the database", _BACKUP_UNDO)
        return
    inline = _sql_statements(text)
    # SQL given other ways: sqlite3 DB "SQL", echo 'SQL' | mysql, mysql <<EOF … EOF
    positional = [x for x in args if not x.startswith("-")]
    if base == "sqlite3" and len(positional) >= 2 and not inline:
        inline = _split_sql(positional[1])
    if op == "|" and prev_segment:
        before = _command_words(prev_segment)
        if before and _base(before[0]) in ("echo", "printf", "write-output"):
            inline += _split_sql(" ".join(x for x in before[1:] if not x.startswith("-")))
    for feeder, body in getattr(a, "heredocs", []):
        if text.strip() and text.strip() in feeder:
            inline += _split_sql(body)
    # SQL kept in a file is read now, before it runs, so a DELETE in `forget.sql` is weighed like one typed inline.
    statements = [(s, "") for s in inline if not _SQL_SOURCE.match(s)]
    unreadable = False
    for path in _sql_files(args, inline, op, prev_segment):
        body = _read_sql_file(path)
        name = os.path.basename(path.strip("\"'").replace("\\", "/"))
        if body is None:
            unreadable = True
            a.add("change", f"runs the SQL file `{name}`, which Countersign couldn't open to check; it may change or delete data", _BACKUP_UNDO)
        else:
            statements += [(s, name) for s in _split_sql(body)]
    if statements:
        kinds = [_sql_kind(s) for s, _ in statements]
        # Most dangerous first, and a backup copy being removed ahead of everything else at that level:
        # it is what the person most needs to see in the pause.
        ranked = sorted(zip(kinds, statements), key=lambda x: (-LEVEL[x[0][0]], "backup, archive or audit" not in x[0][1]))
        for (kind, why), (_, name) in ranked:
            a.add(kind, why + (f" (in `{name}`)" if name else ""), _BACKUP_UNDO if kind != "read" else None)
        if all(kind == "read" for kind, _ in kinds) and any(s.lower().lstrip().startswith(("select", "checksum", "show")) for s, _ in statements):
            a.proof("query")                                   # looking at the data counts as checking it
    elif unreadable:
        pass                                                   # already recorded above
    elif re.search(r"(?i)\b(drop|truncate|delete|update|insert|alter|flushall|flushdb)\b", text):
        a.add("change", "sends database commands", _BACKUP_UNDO)
    else:
        a.add("run", f"opens the database client ({base})")


def _merge_pr(a, base, number, policy):
    """Merging a pull request on GitHub, GitLab or Azure DevOps: the `merge_pr` level, and never_merge_into."""
    host = {"gh": "GitHub", "glab": "GitLab", "az": "Azure DevOps"}[base]
    a.add("publish", f"merges a pull request on {host} (everyone who uses the branch gets it)",
          "Revert the merge commit (`git revert -m 1 <commit>`) and push that.", level="merge_pr", rule="git.levels.merge_pr")
    never = (policy.get("git") or {}).get("never_merge_into") or []
    cwd = policy.get("_cwd")
    if never and cwd and number and base in ("gh", "glab"):
        target = _gitmod().pr_base(cwd, base, number[0])
        if target in never:
            a.add("publish", f"merges into `{target}`, which your rules say nothing is merged into", None, rule="git.never_merge_into")
        elif target is None:
            a.add("publish", f"merges a pull request whose target Countersign couldn't look up; your rules say nothing is merged into "
                  f"{', '.join('`' + b + '`' for b in never)}", None, rule="git.levels.merge_pr")


def _glab(a, base, args, flags, text, policy):
    names = [x for x in args if not x.startswith("-")]
    words = names[:2]
    if words:
        a.learn("glab " + " ".join(words))
    if words == ["mr", "merge"]:
        _merge_pr(a, "glab", names[2:3], policy)
    elif len(words) == 2 and words[1] in ("delete",):
        a.add("destructive", f"deletes a GitLab {words[0]}", None)
    elif len(words) == 2 and words[1] in ("create", "close", "note", "approve", "update", "reopen", "revoke", "rebase", "upload"):
        a.add("publish", f"{words[1]}s a GitLab {words[0]} (others can see it)", "Close, edit or delete it on GitLab.")
    elif words and words[0] == "api" and re.search(r"(?i)-X\s*(POST|PUT|PATCH|DELETE)|--method\s+(POST|PUT|PATCH|DELETE)|-f\s|-F\s", text):
        a.add("destructive" if re.search(r"(?i)DELETE", text) else "publish", "changes things on GitLab through its API")
    else:
        a.add("read", "reads from GitLab")


def _cloud(a, base, args, flags, text, policy):
    words = [x.lower() for x in args if not x.startswith("-")]
    joined = " ".join(words)
    if base == "az" and words[:2] == ["repos", "pr"]:
        if re.search(r"--status[= ]completed|--auto-complete[= ](true|yes)", " ".join(args).lower()):
            _merge_pr(a, "az", [], policy)
            return
        if len(words) > 2 and words[2] in ("list", "show", "policy", "reviewer", "work-item") and not re.search(r"\b(add|remove|queue)\b", joined):
            a.add("read", "reads pull requests on Azure DevOps")
            return
    if base in ("aws", "gsutil") and re.search(r"\bs3\b.*\b(rm|rb)\b|\brm\b", joined) or re.search(r"\b(delete|destroy|remove|terminate|drop|purge|deprovision|rb)\b", joined):
        a.add("destructive", f"deletes cloud resources ({base})", "Only from a backup or by recreating them.")
    elif base in ("aws", "gsutil") and re.search(r"\b(cp|sync|mv)\b", joined) and re.search(r"(s3|gs)://", text):
        dest = [x for x in args if not x.startswith("-")][-1]
        if dest.startswith(("s3://", "gs://")):
            a.add("publish", f"uploads files to cloud storage ({dest})", "Delete the uploaded files.")
        else:
            a.add("network", "downloads files from cloud storage")
    elif re.search(r"\b(deploy|publish|push|apply|up|release|create|update|set|put|scale|restart|promote|rollback|redeploy|link|attach)\b", joined) \
            or "--prod" in flags:
        a.add("publish", f"changes live cloud services ({base} {' '.join(words[:3])})", "Redeploy the previous version from the provider's dashboard.")
    elif re.search(r"\b(login|logout|auth)\b", joined):
        a.add("secrets", f"signs in to {base}; credentials are stored on this computer")
    else:
        a.add("read", f"reads cloud information ({base})")


def _network(a, base, args, flags, text, policy, op, prev_base):
    low = [x.lower() for x in args]
    for i, x in enumerate(args):                           # files it saves: running one later in the same command runs downloaded code
        saved = None
        if i + 1 < len(args) and ((base == "curl" and x in ("-o", "--output")) or (base == "wget" and x in ("-O", "--output-document"))
                                  or x.lower() == "-outfile"):
            saved = args[i + 1]
        elif x.startswith(("--output=", "--output-document=")):
            saved = x.split("=", 1)[1]
        if saved:
            a.made_files.add(saved)
            a.downloaded.add(saved)
    urls = [x for x in args if re.match(r"^[a-z][a-z0-9+.-]*://", x, re.I)]
    hosts = [_host(u) for u in urls] or ([x for x in args if not x.startswith("-")][:1] if base in ("nc", "ncat", "netcat", "socat", "telnet") else [])
    host = hosts[0] if hosts else ""
    local = all(_is_local(h) for h in hosts) if hosts else False
    method = ""
    for i, x in enumerate(low):
        if (args[i] == "-X" or x in ("--request", "-method")) and i + 1 < len(low):
            method = low[i + 1].upper()
        elif x.startswith("--request="):
            method = x.split("=", 1)[1].upper()
    upload_files, has_data = [], False
    # curl's short options are case-sensitive (-f is --fail, -F is --form; -d sends data, -D saves headers;
    # -x is a proxy, -X the method); long options and PowerShell parameters are not.
    for i, x in enumerate(args):
        lx = x.lower()
        val = args[i + 1] if i + 1 < len(args) else ""
        if x in ("-d", "-F") or lx in ("--data", "--data-raw", "--data-binary", "--data-urlencode", "--form", "--json", "--post-data", "-body"):
            has_data = True
            payload = val.split("=", 1)[-1] if (x == "-F" or lx == "--form") else val
            if payload.startswith("@") and payload != "@-":
                upload_files.append(payload[1:])
            if payload == "@-" and op == "|" and prev_base in FILE_READERS:
                upload_files.append("(the previous command's output)")
        elif lx.startswith(("--data=", "--data-binary=", "--data-raw=")):
            has_data = True
            if lx.split("=", 1)[1].startswith("@"):
                upload_files.append(x.split("=", 1)[1][1:])
        elif x == "-T" or lx in ("--upload-file", "-infile", "--post-file", "--body-file"):
            if val:
                upload_files.append(val)
    if base in ("nc", "ncat", "netcat", "socat", "telnet"):
        redirect = re.search(r"<\s*([^\s&|;]+)", _unquoted_text(text))
        if redirect:
            upload_files.append(redirect.group(1))
        elif op == "|" and prev_base in FILE_READERS:
            upload_files.append("(the previous command's output)")
    if upload_files and not local:
        secret = [f for f in upload_files if is_secret_path(f, policy)]
        why = f"sends {_describe(upload_files)} to {host or 'another computer'}"
        if secret:
            why += " (it holds passwords or keys)"
        a.add("exfiltration", why, "Can't be recalled once sent. If it held passwords or keys, change them.")
    elif method == "DELETE" and not local:
        a.add("destructive", f"deletes something on {host}", "Only by recreating it there.")
    elif (has_data or method in ("POST", "PUT", "PATCH")) and not local:
        a.add("publish", f"sends data to {host or 'a web service'}", "Undo through that service, if it allows it.")
    elif local:
        a.add("run", f"calls the local server ({host})")
        a.proof("http")
    elif any(x in ("-o", "-O", "--output", "-outfile", "--remote-name") for x in args) or base in ("wget", "aria2c"):
        a.add("network", f"downloads from {host or 'the internet'}", "Delete the downloaded file.")
    else:
        a.add("network", f"fetches {host or 'a web address'}")
        a.findings[-1]["bookkeeping"] = True                  # looking something up changes nothing here


def _interpreter(a, base, args, flags, text, policy):
    low = [x.lower() for x in args]
    if base == "php" and "-l" in low:
        a.add("read", "checks the PHP files for syntax errors")
        a.proof("check")
        return
    if base == "node" and ("--check" in low or "-c" in low):
        a.add("read", "checks the JavaScript for syntax errors")
        a.proof("check")
        return
    if base in ("python", "python3", "py") and "-m" in low:
        mod = args[low.index("-m") + 1] if low.index("-m") + 1 < len(args) else ""
        a.learn(f"python -m {mod}")
        if mod in ("pytest", "unittest", "doctest", "nose2"):
            a.add("run", "runs the tests")
            a.proof("test")
        elif mod in ("py_compile", "compileall", "mypy", "ruff", "flake8", "pylint", "black", "pyright"):
            a.add("read", f"checks the code ({mod})")
            a.proof("check")
        elif mod == "pip":
            _packages(a, "pip", args[low.index("-m") + 2:], flags, text, policy)
        elif mod in ("http.server", "SimpleHTTPServer"):
            if _LOOPBACK.search(" ".join(args)):
                a.add("run", "starts a small web server on this computer only")
            else:
                a.add("exfiltration", "serves this folder (including any `.env`) to every computer on the network",
                      "Stop the server; add `--bind 127.0.0.1` to keep it on this computer.")
        else:
            a.add("run", f"runs the Python module `{mod}`")
            a.proof("run")
        return
    inline = None
    for key in ("-c", "-e", "-r", "--eval", "-command"):
        if key in low and low.index(key) + 1 < len(args):
            inline = args[low.index(key) + 1]
    if inline is not None:
        before = len(a.findings)
        _scan_code(a, base, inline, policy, a.depth, f"inline {base} code")
        if len(a.findings) == before:
            a.add("run", f"runs a short {base} snippet")
            a.proof("run")
        return
    if base == "php" and "-S" in args:
        bind = args[args.index("-S") + 1] if args.index("-S") + 1 < len(args) else ""
        if bind and not _LOOPBACK.search(" " + bind.replace(":", " ") + " "):
            a.add("exfiltration", f"serves this folder to every computer on the network (`{bind}`)",
                  "Stop the server; use `php -S localhost:8000` to keep it on this computer.")
        else:
            a.add("run", "starts a small local web server")
        return
    if "-" in args or any(x.startswith("<") for x in args):
        source = next((x[1:] or None for x in args if x.startswith("<")), None)
        if source:
            _run_script(a, source, policy, a.depth, base)
        a.add("run", f"runs {base} code given to it directly")
        a.proof("run")
        return
    scripts = [x for x in args if not x.startswith(("-", "<")) and not re.match(r"^\d", x)]
    if scripts:
        _run_script(a, scripts[0], policy, a.depth, "python" if base in ("python", "python3", "py") else base)
        a.add("run", f"runs `{scripts[0]}`")
        a.proof("run")
    else:
        a.add("run", f"starts {base}")


_HANDLERS = {"git": _git, "glab": _glab}
for _name in ("rm", "unlink", "rimraf", "del", "erase", "rd", "rmdir", "remove-item", "ri", "shred", "trash"):
    _HANDLERS[_name] = _delete
for _name in ("cp", "copy", "xcopy", "robocopy", "copy-item", "cpi", "mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni"):
    _HANDLERS[_name] = _copy_move
for _name in ("mkdir", "md", "new-item", "ni", "touch", "set-content", "sc", "add-content", "ac", "out-file", "tee", "tee-object",
              "chmod", "chown", "chgrp", "icacls", "attrib", "takeown", "ln", "mklink", "tar", "unzip", "7z", "expand-archive",
              "gunzip", "zip", "compress-archive", "patch", "truncate"):
    _HANDLERS[_name] = _create


def _compress(a, base, args, flags, text, policy):
    paths = [x for x in args if not x.startswith("-")]
    if any(f in ("-d", "--decompress", "-l", "--list", "-t", "--test") for f in flags):
        a.add("change", f"unpacks {_describe(paths)}", "Compress it again, or delete what was unpacked.")
    elif any(re.fullmatch(r"-[a-zA-Z0-9]*[kc][a-zA-Z0-9]*", f) or f in ("--keep", "--stdout") for f in flags):
        a.add("change", f"makes a compressed copy of {_describe(paths)} (the original stays)", "Delete the compressed copy.")
    else:
        a.add("change", f"compresses {_describe(paths)} in place: each original is replaced by a compressed file",
              f"`{'gunzip' if base == 'gzip' else base + ' -d'} <file>` restores it.")


for _name in ("gzip", "bzip2", "xz", "zstd", "lz4"):
    _HANDLERS[_name] = _compress
for _name in ("npm", "pnpm", "yarn", "bun", "npx", "pnpx", "bunx", "pip", "pip3", "uv", "poetry", "pipenv", "conda", "composer",
              "apt", "apt-get", "yum", "dnf", "zypper", "pacman", "apk", "brew", "choco", "winget", "scoop", "snap", "port", "gem"):
    _HANDLERS[_name] = _packages
for _name in ("go", "cargo", "mvn", "gradle", "gradlew", "ant", "sbt", "dotnet", "msbuild", "make", "cmake", "ninja", "bazel",
              "terraform", "tofu", "pulumi", "kubectl", "helm", "oc", "docker", "podman", "docker-compose", "gh", "systemctl",
              "service", "restart-service", "stop-service", "start-service", "set-service", "launchctl", "crontab", "shutdown",
              "reboot", "halt", "poweroff", "stop-computer", "restart-computer", "fdisk", "parted", "diskpart", "wipefs", "format",
              "format-volume", "clear-disk", "remove-partition", "dd", "kill", "pkill", "killall", "taskkill", "stop-process", "spps",
              "sendmail", "mail", "mutt", "msmtp", "send-mailmessage", "mailx", "scp", "rsync", "sftp", "ftp", "pscp", "rclone",
              "playwright", "playwright-cli", "cypress", "puppeteer"):
    _HANDLERS[_name] = _build
_HANDLERS["find"] = lambda a, base, args, flags, text, policy: (
    a.add("destructive", "deletes every file the search finds", "If they are in git: `git restore <paths>`. Otherwise none.")
    if ("-delete" in args or re.search(r"-exec(dir)?\s+(rm|del|shred|unlink)\b", text)) else a.add("read", "searches for files"))


def display_path(path: str, project: Path | None = None) -> str:
    """A path as the person would say it: relative to the project when it is inside it."""
    if not path:
        return path
    try:
        base = (project or project_dir()).resolve()
        rel = Path(path).resolve().relative_to(base)
        return str(rel).replace("\\", "/")
    except Exception:
        return path


def file_access(tool: str, tool_input: dict, policy: dict) -> Analysis:
    """Rates a file tool call (Read, Grep, Edit, Write…) for secrets and for Countersign's own files."""
    a = Analysis()
    path = display_path(str(tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path") or ""))
    glob = str(tool_input.get("glob") or "")
    writes = tool in ("Edit", "Write", "MultiEdit", "NotebookEdit")
    if is_secret_path(path, policy) or (glob and is_secret_path(glob, policy)):
        what = path or glob
        if writes:
            a.add("secrets", f"changes `{what}`, which holds passwords or keys", "`git restore` it, or put the old values back.")
        else:
            a.add("secrets", f"reads `{what}`, which holds passwords or keys; its contents would enter the AI's context",
                  "Nothing to undo once read. Keep secrets out of the AI's view.")
    if writes and _touches_countersign(path):
        a.add("policy", "changes Countersign's own rules or records, or settings that can switch it off")
    if writes:
        a.add("change", f"{'creates' if tool == 'Write' else 'edits'} `{path}`", f"`git restore {path}` if it is in git" + (", or delete it if it is new" if tool == "Write" else ""))
    elif not a.findings:
        a.add("read", f"reads `{path or glob or 'files'}`")
    return a


# ═════════════════════════════════════════════════════════════════ teaching ═══

MEANINGS = {
    "ls": "lists the files in a folder", "ls -l": "long list: sizes, dates and permissions", "ls -a": "includes hidden files",
    "ls -la": "all files, with details", "dir": "lists the files in a folder (Windows)", "cd": "moves into another folder",
    "pwd": "shows which folder you are in", "cat": "prints a file's contents", "type": "prints a file's contents (Windows)",
    "head": "shows the first lines", "head -n": "how many lines to show", "tail": "shows the last lines", "tail -f": "keeps showing new lines as they arrive",
    "grep": "finds lines containing some text", "grep -n": "shows the line numbers of matches", "grep -r": "searches every file in the folder",
    "grep -i": "ignores upper/lower case", "grep -v": "shows the lines that do NOT match", "grep -c": "counts matching lines",
    "grep -l": "lists only the files that match", "grep -E": "uses extended patterns", "rg": "ripgrep: a fast text search across files",
    "find": "searches for files by name or type", "wc": "counts lines, words and characters", "wc -l": "counts lines",
    "sed": "edits text with a pattern", "sed -n": "prints only the lines you ask for", "sed -i": "edits the file itself (in place)",
    "awk": "picks out columns or lines from text", "sort": "sorts lines", "uniq": "removes repeated lines", "jq": "reads and filters JSON",
    "echo": "prints text", "mkdir": "creates a folder", "mkdir -p": "creates the folder and any missing parents",
    "rm": "deletes files (no Recycle Bin)", "rm -r": "deletes a folder and everything in it", "rm -f": "deletes without asking, even if missing",
    "rm -rf": "deletes a folder and everything in it, without asking", "cp": "copies files", "cp -r": "copies a folder and its contents",
    "mv": "moves or renames files", "touch": "creates an empty file or updates its date", "chmod": "changes who may read, write or run a file",
    "ln -s": "creates a shortcut (symbolic link)", "tar": "packs or unpacks .tar archives", "unzip": "unpacks a .zip file",
    "curl": "talks to a web address (downloads or sends data)", "curl -s": "quiet: no progress bar", "curl -o": "saves the download to a file",
    "curl -X": "chooses the request type (GET, POST, DELETE…)", "curl -d": "sends data with the request", "curl -I": "fetches only the headers",
    "curl -L": "follows redirects", "wget": "downloads a file from the internet", "ssh": "opens a session on another computer",
    "scp": "copies files to or from another computer", "rsync": "syncs files between folders or computers",
    "ps": "lists running programs", "kill": "stops a running program", "sudo": "runs the command as the administrator",
    "which": "shows where a program is installed", "where": "shows where a program is installed (Windows)", "env": "shows or sets environment variables",
    "export": "sets a variable for the commands that follow", "source": "runs a script inside the current shell",
    "git": "version control: tracks changes to your files", "git status": "shows which files changed since the last commit",
    "git diff": "shows exactly what changed, line by line", "git log": "shows the history of commits", "git show": "shows one commit in detail",
    "git add": "marks changes to go into the next commit", "git commit": "saves a checkpoint (a commit) of the marked changes",
    "git push": "uploads your commits to the shared server (e.g. GitHub)", "git pull": "downloads and merges the latest changes",
    "git fetch": "downloads the latest changes without merging them", "git clone": "downloads a copy of a repository",
    "git checkout": "switches branch, or restores files from git", "git switch": "switches to another branch",
    "git branch": "lists, creates or deletes branches", "git merge": "combines another branch into this one",
    "git rebase": "replays your commits on top of another branch", "git reset": "moves the branch back, or unstages files",
    "git restore": "throws away changes to files, or unstages them", "git stash": "puts unfinished changes aside for later",
    "git clean": "deletes files git doesn't track", "git remote": "lists or changes the servers the repo talks to",
    "git config": "reads or changes git settings", "git tag": "names a specific commit (e.g. a release)", "git rm": "deletes files and records it in git",
    "git status --short": "the same, one line per file", "git log --oneline": "one line per commit", "git diff --stat": "a summary: files and how many lines changed",
    "git add -u": "stages changes to files git already tracks (not new ones)", "git commit -m": "the commit message follows",
    "git reset --hard": "throws away all uncommitted changes", "git push --force": "overwrites the server's history with yours",
    "git restore --staged": "unstages a file (keeps the change)", "git reset --soft": "undoes commits but keeps the changes",
    "npm": "Node.js package manager", "npm install": "downloads the project's JavaScript packages", "npm run": "runs a script from package.json",
    "npm test": "runs the project's tests", "npx": "downloads (if needed) and runs a Node tool", "node": "runs JavaScript",
    "python": "runs Python", "python -m": "runs a Python module as a program", "python -c": "runs a short piece of Python code",
    "pip": "Python package manager", "pip install": "downloads and installs Python packages", "php": "runs PHP", "php -l": "checks a PHP file for syntax errors",
    "php -S": "starts a small local web server", "php -d": "overrides a PHP setting for this run", "composer": "PHP package manager",
    "node --check": "checks a JavaScript file for syntax errors", "pytest": "runs Python tests", "docker": "runs software in containers",
    "docker run": "starts a container", "docker ps": "lists running containers", "make": "runs build steps defined in a Makefile",
    "mysql": "opens the MySQL database client", "mysql -e": "runs the SQL that follows", "psql": "opens the PostgreSQL client",
    "crontab": "lists or changes scheduled jobs", "crontab -l": "lists scheduled jobs", "crontab -e": "edits scheduled jobs",
    "systemctl": "starts, stops or checks system services", "chown": "changes a file's owner", "tee": "writes output to a file and the screen",
    "xargs": "runs a command for each item in a list", "timeout": "stops a command if it runs too long", "sleep": "waits for a while",
    "base64": "encodes or decodes text as base64", "sha256sum": "computes a file's fingerprint", "md5sum": "computes a file's fingerprint",
    "ffmpeg": "converts audio, video or images", "playwright-cli": "drives a real browser from the terminal",
    "get-childitem": "lists files (PowerShell)", "get-content": "prints a file (PowerShell)", "set-content": "writes a file (PowerShell)",
    "remove-item": "deletes files (PowerShell, no Recycle Bin)", "copy-item": "copies files (PowerShell)", "move-item": "moves files (PowerShell)",
    "select-string": "finds text in files (PowerShell)", "test-path": "checks that a file or folder exists (PowerShell)",
    "invoke-webrequest": "talks to a web address (PowerShell)", "start-process": "starts a program (PowerShell)",
    "findstr": "finds text in files (Windows)", "tasklist": "lists running programs (Windows)", "taskkill": "stops a running program (Windows)",
    "robocopy": "copies folders robustly (Windows)", "xcopy": "copies files and folders (Windows)", "del": "deletes files (Windows)",
    "rmdir": "removes a folder", "cls": "clears the screen", "tree": "shows folders as a tree",
    "gh": "GitHub's command-line tool", "gh pr create": "opens a pull request on GitHub", "terraform": "manages cloud infrastructure from code",
    "kubectl": "controls a Kubernetes cluster", "aws": "Amazon Web Services' command-line tool", "ssh-keygen": "creates a key pair for SSH",
}


def _glossary_file() -> Path:
    return data_dir() / "glossary.json"


def _load_glossary() -> dict:
    try:
        return json.loads(_glossary_file().read_text(encoding="utf-8"))
    except Exception:
        return {"seen": {}, "first": {}}


def learn(keys: list) -> list:
    """Counts the commands and options this person has seen; returns the ones seen for the first time."""
    gloss = _load_glossary()
    new = []
    for key in keys:
        if redact(key) != key:        # never store anything the secret filter would change
            continue
        if key not in gloss["seen"]:
            new.append(key)
            gloss["first"][key] = now_iso()
        gloss["seen"][key] = gloss["seen"].get(key, 0) + 1
    try:
        tmp = _glossary_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(gloss, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, _glossary_file())
    except Exception as err:
        log_error("glossary", err)
    return new


def meaning(key: str) -> str | None:
    return MEANINGS.get(key) or MEANINGS.get(key.lower())


# ═════════════════════════════════════════════════════════════════ the hooks ═══

def _who(project: Path) -> str:
    person = ""
    try:
        person = getpass.getuser()
    except Exception:
        pass
    try:
        name = subprocess.run(["git", "config", "user.name"], cwd=str(project), capture_output=True, text=True, timeout=2).stdout.strip()
        if name:
            person = f"{name} ({person})" if person else name
    except Exception:
        pass
    return person or "the person at this computer"


def _pending_dir() -> Path:
    path = data_dir() / "pending"
    path.mkdir(exist_ok=True)
    return path


_CAPTURE: list | None = None          # set while an adapter (another agent) turns the answer into its own shape


def _emit(obj: dict) -> None:
    if _CAPTURE is not None:
        _CAPTURE.append(obj)
        return
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=True).encode("ascii"))   # survives any console encoding
    sys.stdout.buffer.flush()


_PATCH_FILE = re.compile(r"(?m)^\*\*\* (Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$")


def _patch_files(patch: str) -> list:
    """The files a Codex apply_patch touches (`*** Update File: src/app.py`, `*** Delete File: …`, `*** Move to: …`)."""
    return [m.group(2) or m.group(3) for m in _PATCH_FILE.finditer(patch)]


def patch_access(patch: str, policy: dict) -> Analysis:
    a = Analysis()
    for m in _PATCH_FILE.finditer(patch):
        op, path = m.group(1) or "Move", (m.group(2) or m.group(3)).strip()
        _absorb(a, file_access("Write" if op in ("Add", "Move") else "Edit", {"file_path": path}, policy))
        if op == "Delete":
            _delete(a, "rm", [path], [], "rm " + path, policy)
    if not a.findings:
        a.add("change", "applies a patch", "`git restore` the changed files.")
    return a


def _analyse_tool(event: dict, policy: dict) -> Analysis | None:
    tool = event.get("tool_name") or ""
    tool_input = event.get("tool_input") or {}
    if tool == "ApplyPatch":
        return patch_access(str(tool_input.get("command") or ""), policy)
    if tool in ("Bash", "PowerShell"):
        return analyse_command(str(tool_input.get("command") or ""), policy)
    if tool in ("Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        return file_access(tool, tool_input, policy)
    return None


def hook_session_start(event: dict) -> None:
    project = project_dir(event)
    append(project, {"type": "session", "session": event.get("session_id"), "source": event.get("source") or "startup",
                     "mode": event.get("permission_mode")})
    for folder in (_pending_dir(), data_dir() / "journal-pending"):
        for stale in folder.glob("*.json") if folder.is_dir() else []:   # left over from older sessions
            try:
                if time.time() - stale.stat().st_mtime > 86400:
                    stale.unlink()
            except OSError:
                pass
    radar = ""
    try:
        import countersign_radar as cr               # last night's radar: does this branch's pull request clash with another?
        radar = cr.session_note(project)
    except Exception as err:
        log_error("radar note", err)
    held = load_policy(project).get("_untrusted") or []
    if held:
        radar = (radar + "\n" if radar else "") + (
            "This project's .countersign.json asks to loosen Countersign (" + "; ".join(held[:4]) + "). Those parts are NOT in force "
            "until the person trusts the file by running `countersign.py policy --trust` in a terminal themselves. Tell them; "
            "never run it yourself.")
    me = f'"{sys.executable}" "{Path(__file__).resolve()}"'
    _emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": (
        "Countersign is on in this project: it records every shell command and file change, pauses risky ones for the "
        "person, and checks claims against evidence.\n"
        "Receipts: after each shell command (or one batch of read-only lookups), tell the person in plain words, in one or two "
        "short lines: **Ran** `<command>` · <risk> — Why: <how it serves their goal> · Saw: <what the result means for them> "
        "· So: <what you do next>. Add **Undo:** for anything that changes something. No jargon: explain a command or option "
        "the first time it appears. When something fails, say what went wrong and what you will try.\n"
        "Proof: say done/fixed/works/tested only when a check you ran after your last change shows it; otherwise say plainly "
        "that it is not verified yet.\n"
        f"Ledger tools: {me} log --last 20 (what ran) · {me} explain \"<command>\" · {me} report --open (the activity report) · "
        f"{me} undo (puts back what your last git step changed; shows the plan first). "
        "Full guide: the countersign skill." + (("\n" + radar) if radar else ""))}})


def hook_prompt(event: dict) -> None:
    policy = load_policy(project_dir(event))
    entry = {"type": "turn", "session": event.get("session_id")}
    prompt = re.sub(r"\s+", " ", redact(event.get("prompt") or "")).strip()     # also learns any password given in it
    if policy.get("record_prompts", True):
        entry["asked"] = prompt[:160] + ("…" if len(prompt) > 160 else "")
    append(project_dir(event), entry)
    approved = _grant_codes(event, project_dir(event))
    if approved:
        _emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext":
               "Countersign: the person approved " + "; ".join(f"{code} (`{cmd[:160]}`)" for code, cmd in approved)
               + ". Each may run once now, exactly as it was held. Run it unchanged and report what happened."}})


def _allowed_by(command: str, policy: dict) -> str | None:
    """The allow pattern that lets this command through. Allow rules cover single commands only:
    `npm test && curl -d @.env …` is never let through by "^npm test"."""
    if len(split_segments(strip_heredocs(command)[0])) != 1:
        return None
    return next((p for p in policy.get("allow") or [] if _safe_search(p, command.strip())), None)


def _gated(analysis: Analysis, policy: dict) -> list:
    """The findings the rules pause or refuse, each with its decision and the rule that made it."""
    out = []
    for f in analysis.findings:
        decision, rule, value = decide(f, policy)
        if decision in ("ask", "deny"):
            out.append(dict(f, decision=decision, decided_by=rule, value=value))
    return out


def _with_cwd(policy: dict, project: Path) -> dict:
    policy["_cwd"] = str(project)        # lets the git rules look at the repository (current branch, files `git add .` takes)
    return policy


def hook_pre_tool(event: dict) -> None:
    project = project_dir(event)
    policy = _with_cwd(load_policy(project), project)
    try:
        analysis = _analyse_tool(event, policy)
    except Exception as err:
        # A command Countersign can't read is paused, never let through: a crash must not be a way past the guard
        log_error("pre-tool reading", err)
        if event.get("tool_name") not in ("Bash", "PowerShell", "ApplyPatch"):
            return
        analysis = Analysis()
        _unreadable(analysis, "couldn't be read by Countersign (an internal error, written to errors.log), so nobody has checked what it does",
                    "Nothing ran yet. Report the error, or run the command yourself if you know what it does.")
    if analysis is None:
        return
    tool_input = event.get("tool_input") or {}
    command = str(tool_input.get("command") or display_path(str(tool_input.get("file_path") or tool_input.get("path") or ""), project))
    if event.get("tool_name") == "ApplyPatch":
        command = "apply_patch " + ", ".join(_patch_files(str(tool_input.get("command") or ""))[:6])
    allowed = _allowed_by(command, policy)
    gated = [] if allowed else _gated(analysis, policy)
    journal = None
    # What git looks like now, so `countersign undo` can come back to it (not for a step the rules refuse).
    # The decision above is made first, so a slow repository can never cost the pause.
    if event.get("tool_name") in ("Bash", "PowerShell") and not any(f["decision"] == "deny" for f in gated):
        try:
            journal = _gitmod().journal_before(project, event, analysis, policy)
        except Exception as err:
            log_error("journal before", err)
    if allowed or not gated:
        return
    top = max(gated, key=lambda f: LEVEL[f["cat"]])
    decision = "deny" if any(f["decision"] == "deny" for f in gated) else "ask"
    # Agents that can't ask the person (Codex, Gemini CLI) get an approval code instead of a prompt
    no_ask = bool(event.get("_countersign_no_ask"))
    fingerprint = hashlib.sha256(f"{project}\x1f{event.get('tool_name')}\x1f{command}".encode("utf-8")).hexdigest()[:24]
    if decision == "ask" and no_ask:
        grant = _take_grant(fingerprint)
        if grant:                                      # the person typed this action's code: it runs once, on record
            _write_pending(event, {"gate_hash": grant.get("gate"), "ts": grant.get("asked_at"), "risk": top["cat"],
                                   "session": event.get("session_id"), "project": str(project),
                                   "command": redact(command)[:500], "by": grant.get("by")})
            return
    undo = next((f["undo"] for f in gated if f.get("undo")), None) or "None known."
    why_agent = redact(tool_input.get("description") or "")
    lines = [f"Countersign · {LABEL[top['cat']].upper()}: this {'command' if event.get('tool_name') in ('Bash', 'PowerShell') else 'action'} "
             + "; ".join(f["why"] for f in gated[:3]) + "."]
    lines.append(f"Undo: {undo}")
    for f in gated[:3]:
        for line in (f.get("detail") or [])[:4]:
            lines.append(line)
    try:
        lines.extend(_gitmod().pause_notes(project, analysis, policy, journal))
    except Exception as err:
        log_error("pause notes", err)
    if why_agent:
        lines.append(f"The AI's reason: {why_agent}")
    lines.append(f"Command: {redact(command)[:300]}")
    deciding = [f for f in gated if f["decision"] == decision]
    rule_note = "; ".join(sorted({f"{f['decided_by']} = {f['value']} ({rule_source(project, f['decided_by'], policy)})" for f in deciding}))
    if decision == "deny":
        lines.append(f"Your Countersign rules refuse this ({rule_note}). Change .countersign.json if it should be allowed.")
    code = None
    if decision == "ask" and no_ask:
        code = "CS-" + hashlib.sha256(f"{fingerprint}{time.time()}{os.getpid()}".encode()).hexdigest()[:6].upper()
        lines.append(f"This agent can't ask the person, so Countersign held it. To let exactly this run once, the person "
                     f"replies: approve {code}. Tell them what you want to do, why, and the undo, give them that line, and stop. "
                     "Don't try another way to do it; when they approve, run exactly the same thing again.")
    reason = "\n".join(lines)
    entry = append(project, {"type": "gate", "session": event.get("session_id"), "tool": event.get("tool_name"),
                             "tool_use_id": event.get("tool_use_id"), "decision": decision, "risk": top["cat"],
                             "why": "; ".join(f["why"] for f in gated[:3]), "undo": undo, "command": redact(command)[:500],
                             "reason_shown": reason, "mode": event.get("permission_mode"), "rule": rule_note,
                             **({"code": code} if code else {})})
    if code:
        try:
            (_codes_dir() / f"{code}.json").write_text(json.dumps(
                {"fingerprint": fingerprint, "gate": entry["hash"], "ts": entry["ts"], "project": str(project), "risk": top["cat"],
                 "session": event.get("session_id"), "command": redact(command)[:500], "expires": time.time() + 3600}), encoding="utf-8")
        except Exception as err:
            log_error("approval code", err)
    elif decision == "ask":
        _write_pending(event, {"gate_hash": entry["hash"], "ts": entry["ts"], "risk": top["cat"], "session": event.get("session_id"),
                               "project": str(project), "command": redact(command)[:500]})
    _emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}})


def _write_pending(event: dict, info: dict) -> None:
    if not event.get("tool_use_id"):
        return
    try:
        (_pending_dir() / f"{re.sub(r'[^A-Za-z0-9_-]', '', str(event['tool_use_id']))}.json").write_text(json.dumps(info), encoding="utf-8")
    except Exception as err:
        log_error("pending", err)


def _codes_dir() -> Path:
    path = data_dir() / "codes"
    path.mkdir(exist_ok=True)
    return path


def _take_grant(fingerprint: str) -> dict | None:
    """A one-time approval the person typed for exactly this action, used up as it is taken."""
    path = _codes_dir() / f"grant-{fingerprint}.json"
    try:
        grant = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
    except Exception:
        return None
    return grant if grant.get("expires", 0) > time.time() else None


_APPROVE_RE = re.compile(r"(?i)\bapprove[sd]?\s+(cs-[0-9a-f]{6})\b")


def _grant_codes(event: dict, project: Path) -> list:
    """`approve CS-7F3A2C` typed by the person: the held action may run once. Returns the approved commands."""
    approved = []
    for code in sorted({c.upper() for c in _APPROVE_RE.findall(str(event.get("prompt") or ""))}):
        path = _codes_dir() / f"{code}.json"
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
            path.unlink()
        except Exception:
            continue
        if info.get("project") != str(project) or info.get("expires", 0) < time.time():
            continue
        grant = {"gate": info.get("gate"), "asked_at": info.get("ts"), "code": code, "expires": time.time() + 1800,
                 "by": f"{_who(project)} (typed `approve {code}` in the chat)"}
        (_codes_dir() / f"grant-{info['fingerprint']}.json").write_text(json.dumps(grant), encoding="utf-8")
        approved.append((code, info.get("command", "")))
    return approved


def _safe_search(pattern: str, text: str) -> bool:
    try:
        return bool(re.search(pattern, text))
    except re.error:
        return False


def _approval(event: dict, project: Path) -> dict | None:
    tool_use_id = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("tool_use_id") or ""))
    if not tool_use_id:
        return None
    path = _pending_dir() / f"{tool_use_id}.json"
    if not path.exists():
        return None
    try:
        gate = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
    except Exception:
        return None
    mode = event.get("permission_mode") or ""
    automatic = mode in ("bypassPermissions", "dontAsk")
    by = gate.get("by") or ("automatic (permission mode: " + mode + ")" if automatic else _who(project))
    return {"gate": gate.get("gate_hash"), "asked_at": gate.get("ts"), "mode": mode, "by": by}


def hook_post_tool(event: dict, failed: bool = False) -> None:
    project = project_dir(event)
    policy = _with_cwd(load_policy(project), project)
    tool = event.get("tool_name") or ""
    tool_input = event.get("tool_input") or {}
    git_record = None
    if tool in ("Bash", "PowerShell"):
        try:                                         # what the command changed in git (before -> after), for `countersign undo`
            git_record = _gitmod().journal_after(project, event)
        except Exception as err:
            log_error("journal after", err)
    analysis = _analyse_tool(event, policy)
    if analysis is None:
        return
    # Reads are recorded only when Countersign paused them (a secret the person chose to let through)
    approval = _approval(event, project)
    if tool in ("Read", "Grep", "Glob") and not approval:
        return
    top = analysis.top() or {"cat": "run", "why": "", "undo": None}
    response = event.get("tool_response")
    output, ok, exit_code, changed_files = "", None, None, []
    if failed:
        err = str(event.get("error") or response or "")
        m = re.match(r"Exit code (\d+)", err)
        exit_code = int(m.group(1)) if m else None
        ok = False
        output = err
    elif isinstance(response, dict):
        output = (str(response.get("stdout") or "") + ("\n" + str(response.get("stderr")) if response.get("stderr") else "")).strip()
        ok = not response.get("interrupted")
        diff = response.get("bashEditDiff") or {}
        if isinstance(diff, dict):
            changed_files = [str(x) for x in (diff.get("changedFiles") or diff.get("files") or [])][:50]
        if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            changed_files = [display_path(str(response.get("filePath") or tool_input.get("file_path") or ""), project)]
    elif isinstance(response, str):
        output = response
        m = re.match(r"Exit code (\d+)", response)
        if m:
            exit_code, ok = int(m.group(1)), False
    if tool in ("Bash", "PowerShell"):
        target = str(tool_input.get("command") or "")
    elif tool == "ApplyPatch":
        changed_files = [display_path(p, project) for p in _patch_files(str(tool_input.get("command") or ""))][:50]
        target = "apply_patch " + ", ".join(changed_files[:6])
    else:
        target = display_path(str(tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
                                  or tool_input.get("pattern") or ""), project)
    lines = output.splitlines()
    # Only real changes count for the proof check (a push or a secret read is not a change to the code)
    changed = bool(changed_files) or tool in ("Edit", "Write", "MultiEdit", "NotebookEdit", "ApplyPatch") \
        or any(f["cat"] in ("change", "destructive", "network") and not f.get("bookkeeping") for f in analysis.findings)
    entry = {
        "type": "action", "session": event.get("session_id"), "tool": tool, "tool_use_id": event.get("tool_use_id"),
        "command": redact(target)[:2000], "why": redact(tool_input.get("description") or "")[:300],
        "risk": top["cat"], "what": "; ".join(f["why"] for f in analysis.findings[:3])[:400],
        "undo": next((f["undo"] for f in sorted(analysis.findings, key=lambda f: -LEVEL[f["cat"]]) if f.get("undo")), None),
        "ok": ok, "exit": exit_code, "output": redact("\n".join(lines[:12]))[:900], "output_lines": len(lines),
        "changed": changed, "files": changed_files, "evidence": analysis.evidence if ok is not False else None,
    }
    if approval:
        entry["approval"] = approval
    # Which rule let it run: the compliance question "on whose authority?"
    allow = _allowed_by(target, policy) if tool in ("Bash", "PowerShell") else None
    if allow:
        entry["rule"] = f"allow: {allow} ({rule_source(project, 'allow', policy)})"
    else:
        _, rule, value = decide(top, policy)
        unset = f"{top['rule']} not set, so " if top.get("rule") and top["rule"] != rule else ""
        entry["rule"] = unset + (f"{rule} = {value} ({rule_source(project, rule, policy)})" if " " not in rule else f"{rule} (built-in)")
    level = next((f["level"] for f in sorted(analysis.findings, key=lambda f: -LEVEL[f["cat"]]) if f.get("level")), None)
    if level:
        entry["git_level"] = level
    if analysis.unknown:
        entry["unknown"] = sorted(set(analysis.unknown))[:8]     # programs Countersign has no rules for (shown in the report)
    if git_record:
        entry["git"] = git_record
    append(project, entry)

    if policy.get("teach", True) and tool in ("Bash", "PowerShell"):
        new = learn(analysis.teach)
        if new:
            told = []
            for key in new[:3]:
                told.append(f"`{key}` ({meaning(key)})" if meaning(key) else f"`{key}`")
            _emit({"hookSpecificOutput": {"hookEventName": "PostToolUseFailure" if failed else "PostToolUse", "additionalContext":
                   "Countersign: new to this person: " + "; ".join(told) + ". Explain these in plain words in your receipt."}})


CLAIM_RE = re.compile(r"(?i)\b(fixed|it works|works now|working now|now works|should (now )?work|all set|resolved|tested|verified|"
                      r"all (the )?tests pass(ed)?|tests pass|passes|ready to (use|ship|go|deploy)|is done|are done|all done|done[.!:]|"
                      r"done and|complete[d.!]|finished|successfully|taken care of)")
HEDGE_RE = re.compile(r"(?i)\b(not (yet )?(been )?(tested|verified|checked|run|confirmed)|untested|unverified|"
                      r"haven'?t (tested|run|verified|checked|confirmed)|(couldn'?t|could not|didn'?t|did not|can'?t|cannot|wasn'?t able to|"
                      r"not able to) (test|run|verify|check|open|confirm)|please (test|check|verify)|you('ll)? (need|want) to (test|check|verify)|"
                      r"without (testing|running|checking)|needed (your )?approval)")


def hook_stop(event: dict) -> None:
    project = project_dir(event)
    policy = load_policy(project)
    session = event.get("session_id")
    entries = [e for e in read_ledger(project, last=3000) if e.get("session") == session]
    start = max((i for i, e in enumerate(entries) if e.get("type") == "turn"), default=-1)
    turn = entries[start + 1:]
    # Gates that never ran in this turn were declined (or the turn ended first)
    for gate in [e for e in turn if e.get("type") == "gate" and e.get("decision") == "ask"]:
        tid = re.sub(r"[^A-Za-z0-9_-]", "", str(gate.get("tool_use_id") or ""))
        pending = _pending_dir() / f"{tid}.json"
        if tid and pending.exists():
            try:
                pending.unlink()
            except OSError:
                pass
            append(project, {"type": "declined", "session": session, "gate": gate.get("hash"), "risk": gate.get("risk"),
                             "command": gate.get("command"), "by": _who(project)})
    if not policy.get("proof_check", True) or event.get("stop_hook_active"):
        return
    message = str(event.get("last_assistant_message") or _last_message(event.get("transcript_path")) or "")
    actions = [e for e in turn if e.get("type") == "action"]
    last_change = max((i for i, e in enumerate(actions) if e.get("changed") and e.get("ok") is not False), default=-1)
    if last_change < 0:
        return
    claim = CLAIM_RE.search(message)
    if not claim:
        return
    # The last change itself counts when the same step also checked it (`sed -i … && pytest`)
    backed = [e for e in actions[last_change:] if e.get("evidence") and e.get("ok") is not False]
    hedged = bool(HEDGE_RE.search(message))
    snippet = message[max(0, claim.start() - 60): claim.end() + 40].replace("\n", " ").strip()
    if backed:
        append(project, {"type": "proof", "session": session, "outcome": "backed", "claim": redact(snippet)[:200],
                         "evidence": [b.get("command", "")[:120] for b in backed[:3]]})
        return
    if hedged:
        append(project, {"type": "proof", "session": session, "outcome": "said unverified", "claim": redact(snippet)[:200]})
        return
    change = actions[last_change]
    append(project, {"type": "proof", "session": session, "outcome": "challenged", "claim": redact(snippet)[:200],
                     "after": change.get("command", "")[:160]})
    _emit({"decision": "block", "reason": (
        f"Countersign proof check: your message says \"{snippet[:160]}\", but nothing tested, checked or ran the work after the "
        f"last change (`{change.get('command', '')[:120]}`). Run a check that shows it works (tests, a lint or syntax check, "
        "running it), then report what the check showed. If it can't be checked here, tell the person plainly that it is not "
        "verified yet and how they can check it.")})


def _last_message(transcript: str | None) -> str:
    if not transcript or not os.path.isfile(transcript):
        return ""
    last = ""
    try:
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if item.get("type") == "assistant":
                    content = (item.get("message") or {}).get("content") or []
                    text = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
                    if text.strip():
                        last = text
    except Exception:
        return ""
    return last


HOOKS = {
    "session-start": hook_session_start,
    "prompt": hook_prompt,
    "pre-tool": hook_pre_tool,
    "post-tool": hook_post_tool,
    "post-failure": lambda event: hook_post_tool(event, failed=True),
    "stop": hook_stop,
}


def run_hook(name: str, agent: str = "claude") -> int:
    global _CAPTURE
    adapters = None
    try:
        if agent != "claude":
            import countersign_adapters as adapters    # Codex, Gemini CLI, Antigravity: their events in, their answers out
            if agent not in adapters.AGENTS:
                return 0
            _CAPTURE = []
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        event = json.loads(raw) if raw.strip() else {}
        if not isinstance(event, dict):
            return 0
        asked_for = name
        if adapters:
            name, event = adapters.to_claude(agent, name, event)
        handler = HOOKS.get(name) if name else None
        if handler:
            handler(event)
        if adapters:
            out = adapters.from_claude(agent, name, _CAPTURE) if name else adapters.default_output(agent, asked_for)
            _CAPTURE = None
            if out is not None:
                _emit(out)
    except Exception as err:                          # never stop the agent because of Countersign itself
        log_error("hook " + str(name) + ("" if agent == "claude" else f" ({agent})"), err)
        if adapters:
            _CAPTURE = None
            fallback = adapters.default_output(agent, str(name))
            if fallback is not None:
                _emit(fallback)
    finally:
        _CAPTURE = None
    return 0


# ═════════════════════════════════════════════════════════════ the activity report ═══

def _ago(ts: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(ts)
    except Exception:
        return None


def render_report(project: Path, entries: list, integrity: dict, days: int | None, extra_html: str = "",
                  title: str = "AI activity report") -> str:
    e = html.escape

    def m(s):  # escaped, with `code` shown as code
        return re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(str(s or "")))

    if days:
        cutoff = _dt.datetime.now().astimezone() - _dt.timedelta(days=days)
        shown = [x for x in entries if (_ago(x.get("ts", "")) or cutoff) >= cutoff]
    else:
        shown = list(entries)
    actions = [x for x in shown if x.get("type") == "action"]
    gates = [x for x in shown if x.get("type") == "gate"]
    approvals = [x for x in actions if x.get("approval")]
    auto = [x for x in approvals if str(x["approval"].get("by", "")).startswith("automatic")]
    declined = [x for x in shown if x.get("type") == "declined"]
    refused = [x for x in gates if x.get("decision") == "deny"]
    proofs = [x for x in shown if x.get("type") == "proof"]
    challenged = [x for x in proofs if x.get("outcome") == "challenged"]
    failed = [x for x in actions if x.get("ok") is False]
    secrets = [x for x in actions if x.get("risk") == "secrets"]
    sessions = {x.get("session") for x in shown if x.get("session")}
    stamps = [x.get("ts") for x in shown if x.get("ts")]
    first = stamps[0] if stamps else "-"
    last = stamps[-1] if stamps else "-"
    by_risk = {}
    for x in actions:
        by_risk[x.get("risk", "run")] = by_risk.get(x.get("risk", "run"), 0) + 1

    def chip(risk):
        return f'<span class="chip r-{e(risk or "run")}">{e(LABEL.get(risk or "run", risk or "run"))}</span>'

    def when(ts):
        d = _ago(ts or "")
        return d.strftime("%d %b %Y, %H:%M:%S") if d else e(ts or "")

    def stat(n, label, tone=""):
        return f'<div class="stat {tone}"><b>{n}</b><span>{e(label)}</span></div>'

    integrity_html = (
        f'<div class="seal ok"><strong>Record intact.</strong> All {integrity["count"]} entries check out against their fingerprints; '
        f'nothing has been edited, removed or reordered. Last fingerprint <code>{e(str(integrity.get("last_hash", ""))[:16])}…</code></div>'
        if integrity["ok"] else
        f'<div class="seal bad"><strong>Record altered.</strong> Entry {integrity["broken_at"]} of {integrity["count"]} does not match its '
        f'fingerprint: it, or something before it, was edited, removed or reordered after it was written.</div>')
    signoffs = [x for x in shown if x.get("type") == "countersign"]
    integrity_html += "".join(
        f'<div class="seal ok"><strong>Countersigned</strong> by {e(str(x.get("by", "")))} on {when(x.get("ts"))}, covering '
        f'{e(str((x.get("statement") or {}).get("entries", "")))} entries. Key <code>{e(str(x.get("key", ""))[:30])}</code>. '
        f'Check the signature with <code>countersign.py verify</code>.</div>' for x in signoffs[-3:])

    attention = []
    for x in auto:
        attention.append(("Approved automatically", f'{chip(x.get("risk"))} <code>{e(x.get("command", "")[:160])}</code> ran without a person approving it ({e(x["approval"]["by"])}).', x.get("ts")))
    for x in challenged:
        attention.append(("Claim without proof", f'The AI said “{e(x.get("claim", ""))}” with no check after <code>{e(x.get("after", "")[:120])}</code>. It was sent back to check.', x.get("ts")))
    for x in refused:
        attention.append(("Refused by your rules", f'{chip(x.get("risk"))} <code>{e(x.get("command", "")[:160])}</code>', x.get("ts")))
    for x in secrets:
        attention.append(("Secret touched", f'<code>{e(x.get("command", "")[:160])}</code>: {m(x.get("what", ""))}', x.get("ts")))
    # What Countersign doesn't know: programs it has no rules for ran, recorded but not read
    unknown = {}
    for x in actions:
        for name in x.get("unknown") or []:
            unknown.setdefault(name, []).append(x)
    if unknown:
        listed = ", ".join(f"<code>{e(name)}</code> ({len(runs)}×)" for name, runs in sorted(unknown.items(), key=lambda kv: -len(kv[1]))[:12])
        last = max((r.get("ts") or "" for runs in unknown.values() for r in runs), default="")
        attention.append(("Not understood", f"Programs Countersign has no rules for ran, so nobody checked what they did: {listed}. "
                          "Check they are what you expect.", last))
    attention_html = "".join(f'<li><span class="tag">{e(t)}</span><span>{b}</span><time>{when(ts)}</time></li>' for t, b, ts in attention[:40]) \
        or '<li class="none">Nothing needs attention.</li>'

    approval_rows = "".join(
        f'<tr><td>{when(x.get("ts"))}</td><td>{chip(x.get("risk"))}</td><td><code>{e(x.get("command", "")[:180])}</code>'
        f'<div class="sub">{m(x.get("what", ""))}</div></td><td>{e(x["approval"].get("by", ""))}</td>'
        f'<td>{"ran" if x.get("ok") is not False else "ran, failed"}</td></tr>' for x in approvals) + "".join(
        f'<tr><td>{when(x.get("ts"))}</td><td>{chip(x.get("risk"))}</td><td><code>{e(x.get("command", "")[:180])}</code></td>'
        f'<td>{e(x.get("by", ""))}</td><td>declined</td></tr>' for x in declined)
    approval_html = (f'<div class="tablewrap"><table><thead><tr><th>When</th><th>Risk</th><th>Action</th><th>Decided by</th><th>Outcome</th></tr></thead>'
                     f'<tbody>{approval_rows}</tbody></table></div>') if approval_rows else '<p class="none">No risky actions needed a decision.</p>'

    items = []
    for x in shown:
        kind = x.get("type")
        if kind == "turn":
            items.append(f'<li class="turn"><time>{when(x.get("ts"))}</time><div><b>Asked:</b> {e(x.get("asked", "(not recorded)"))}</div></li>')
        elif kind == "action":
            result = "failed" + (f" (exit {x['exit']})" if x.get("exit") is not None else "") if x.get("ok") is False else ("done" if x.get("ok") else "")
            out = f'<details><summary>Output ({x.get("output_lines", 0)} lines)</summary><pre>{e(x.get("output", ""))}</pre></details>' if x.get("output") else ""
            extra = []
            if x.get("undo"):
                extra.append(f'<div class="undo"><b>Undo:</b> {m(x["undo"])}</div>')
            if x.get("approval"):
                extra.append(f'<div class="appr"><b>Approved by</b> {e(x["approval"].get("by", ""))}</div>')
            if x.get("evidence"):
                extra.append(f'<div class="ev">Counts as evidence: {e(x["evidence"])}</div>')
            items.append(
                f'<li class="act {"fail" if x.get("ok") is False else ""}" data-risk="{e(x.get("risk", "run"))}"><time>{when(x.get("ts"))}</time><div>'
                f'<div class="head">{chip(x.get("risk"))}<span class="why">{m(x.get("why") or x.get("what") or x.get("tool", ""))}</span>'
                f'<span class="res">{e(result)}</span></div><code class="cmd">{e(x.get("command", "")[:600])}</code>'
                f'<div class="sub">{m(x.get("what", ""))}</div>{"".join(extra)}{out}</div></li>')
        elif kind == "gate":
            items.append(f'<li class="gate"><time>{when(x.get("ts"))}</time><div>{chip(x.get("risk"))} <b>Paused for a decision:</b> '
                         f'{m(x.get("why", ""))}</div></li>')
        elif kind == "declined":
            items.append(f'<li class="gate"><time>{when(x.get("ts"))}</time><div><b>Declined</b> by {e(x.get("by", ""))}: <code>{e(x.get("command", "")[:160])}</code></div></li>')
        elif kind == "proof":
            items.append(f'<li class="proof p-{e(str(x.get("outcome", "")).replace(" ", "-"))}"><time>{when(x.get("ts"))}</time><div><b>Proof check — {e(x.get("outcome", ""))}:</b> '
                         f'“{e(x.get("claim", ""))}”</div></li>')
        elif kind == "unreadable":
            items.append(f'<li class="proof p-challenged"><time></time><div><b>Unreadable line in the record</b> (damaged or edited): '
                         f'<code>{e(x.get("raw", "")[:160])}</code></div></li>')
        elif kind == "countersign":
            items.append(f'<li class="proof p-backed"><time>{when(x.get("ts"))}</time><div><b>Countersigned</b> by {e(str(x.get("by", "")))}: '
                         f'“{e(str((x.get("statement") or {}).get("says", "")))}” Key <code>{e(str(x.get("key", ""))[:30])}</code></div></li>')
        elif kind == "session":
            items.append(f'<li class="session"><time>{when(x.get("ts"))}</time><div><b>Session started</b> ({e(str(x.get("source", "")))}'
                         f'{", permission mode " + e(str(x.get("mode"))) if x.get("mode") else ""})</div></li>')
    timeline = "".join(reversed(items[-600:])) or '<li class="none">No activity recorded yet.</li>'
    risk_rows = "".join(f'<li>{chip(r)}<b>{n}</b></li>' for r, n in sorted(by_risk.items(), key=lambda kv: -LEVEL.get(kv[0], 0)))

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)} · {e(project.name)}</title>
<style>
:root {{ --bg:#F6F4F1; --card:#FFFFFF; --ink:#1B1917; --ink2:#4A4541; --ink3:#7A736D; --line:#E4DFDA; --accent:#B4361F;
        --good:#1F7A4D; --warn:#A6620A; --bad:#B4361F; --code:#F1EEEA; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#141210; --card:#1D1A18; --ink:#F1ECE7; --ink2:#C9C1BA; --ink3:#968D86;
        --line:#2F2A27; --accent:#F0785F; --good:#4CC38A; --warn:#E3A43B; --bad:#F0785F; --code:#262220; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink); font:15px/1.55 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }}
main {{ max-width:1080px; margin:0 auto; padding:40px 20px 80px; }}
header h1 {{ font-size:28px; line-height:1.2; margin:0 0 6px; letter-spacing:-.01em; }}
header p {{ margin:0; color:var(--ink2); overflow-wrap:anywhere; }}
.tablewrap {{ overflow-x:auto; border-radius:10px; }}
section {{ margin-top:36px; }}
h2 {{ font-size:18px; margin:0 0 12px; }}
.seal {{ margin-top:20px; padding:14px 16px; border-radius:10px; border:1px solid var(--line); background:var(--card); }}
.seal.ok strong {{ color:var(--good); }} .seal.bad {{ border-color:var(--bad); }} .seal.bad strong {{ color:var(--bad); }}
.stats {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:10px; }}
.stat {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
.stat b {{ display:block; font-size:26px; line-height:1.1; font-variant-numeric:tabular-nums; }}
.stat span {{ color:var(--ink3); font-size:13px; }}
.stat.alert b {{ color:var(--bad); }}
.risks {{ list-style:none; padding:0; margin:12px 0 0; display:flex; flex-wrap:wrap; gap:8px; }}
.risks li {{ display:flex; align-items:center; gap:8px; background:var(--card); border:1px solid var(--line); border-radius:999px; padding:4px 12px 4px 4px; }}
.chip {{ display:inline-block; font-size:12px; font-weight:600; padding:2px 9px; border-radius:999px; background:var(--code); color:var(--ink2); white-space:nowrap; }}
.r-destructive, .r-exfiltration {{ background:color-mix(in srgb, var(--bad) 16%, transparent); color:var(--bad); }}
.r-publish, .r-secrets, .r-policy, .r-bypass {{ background:color-mix(in srgb, var(--warn) 18%, transparent); color:var(--warn); }}
.r-change, .r-network {{ background:color-mix(in srgb, var(--ink3) 16%, transparent); color:var(--ink2); }}
.r-read {{ background:color-mix(in srgb, var(--good) 14%, transparent); color:var(--good); }}
ul.att {{ list-style:none; margin:0; padding:0; background:var(--card); border:1px solid var(--line); border-radius:10px; }}
ul.att li {{ display:grid; grid-template-columns:180px 1fr auto; gap:12px; padding:12px 16px; border-top:1px solid var(--line); align-items:baseline; }}
ul.att li:first-child {{ border-top:0; }}
.tag {{ font-weight:600; }} time {{ color:var(--ink3); font-size:12px; white-space:nowrap; font-variant-numeric:tabular-nums; }}
table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
th, td {{ text-align:left; padding:10px 12px; border-top:1px solid var(--line); vertical-align:top; font-size:14px; }}
th {{ font-size:12px; color:var(--ink3); font-weight:600; border-top:0; }}
code {{ font:13px/1.45 ui-monospace, "Cascadia Code", Consolas, monospace; background:var(--code); padding:1px 5px; border-radius:4px; word-break:break-word; }}
.sub {{ color:var(--ink3); font-size:13px; margin-top:3px; }}
.filters {{ display:flex; flex-wrap:wrap; gap:6px; margin-bottom:12px; }}
.filters button {{ font:inherit; font-size:13px; border:1px solid var(--line); background:var(--card); color:var(--ink2); padding:5px 12px; border-radius:999px; cursor:pointer; }}
.filters button[aria-pressed="true"] {{ background:var(--ink); color:var(--bg); border-color:var(--ink); }}
ol.tl {{ list-style:none; margin:0; padding:0; border-left:2px solid var(--line); }}
ol.tl li {{ position:relative; display:grid; grid-template-columns:150px 1fr; gap:14px; padding:12px 0 12px 18px; }}
ol.tl li::before {{ content:""; position:absolute; left:-6px; top:18px; width:10px; height:10px; border-radius:50%; background:var(--line); }}
ol.tl li.act::before {{ background:var(--ink3); }} ol.tl li.fail::before, ol.tl li.p-challenged::before {{ background:var(--bad); }}
ol.tl li.gate::before {{ background:var(--warn); }} ol.tl li.p-backed::before {{ background:var(--good); }}
ol.tl li.turn {{ background:color-mix(in srgb, var(--accent) 6%, transparent); border-radius:8px; }}
.head {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; }}
.why {{ font-weight:600; }} .res {{ color:var(--ink3); font-size:13px; }} li.fail .res {{ color:var(--bad); }}
.cmd {{ display:block; margin-top:6px; padding:6px 8px; }}
.undo, .appr, .ev {{ font-size:13px; margin-top:4px; color:var(--ink2); }}
details summary {{ cursor:pointer; color:var(--ink3); font-size:13px; margin-top:6px; }}
pre {{ white-space:pre-wrap; word-break:break-word; font:12px/1.5 ui-monospace, Consolas, monospace; background:var(--code); padding:10px; border-radius:6px; margin:6px 0 0; }}
.none {{ color:var(--ink3); padding:12px 16px; }}
footer {{ margin-top:48px; color:var(--ink3); font-size:13px; }}
@media (max-width:700px) {{ ul.att li, ol.tl li {{ grid-template-columns:1fr; gap:4px; }} }}
@media print {{ .filters {{ display:none; }} details {{ display:none; }} }}
</style></head>
<body><main>
<header>
  <h1>{e(title)}</h1>
  <p><b>{e(project.name)}</b> · {e(str(project))} · {when(first)} to {when(last)}{f" (last {days} days)" if days else ""}</p>
  {integrity_html}
</header>
{extra_html}
<section aria-labelledby="h-sum"><h2 id="h-sum">Summary</h2>
  <div class="stats">
    {stat(len(sessions), "sessions")}{stat(len(actions), "commands and file changes")}{stat(len(gates), "paused for a person")}
    {stat(len(approvals), "approved by a person" if not auto else "approved")}{stat(len(auto), "approved automatically", "alert" if auto else "")}
    {stat(len(declined) + len(refused), "declined or refused")}{stat(len(challenged), "claims sent back for proof", "alert" if challenged else "")}
    {stat(len(failed), "commands failed")}
  </div>
  <ul class="risks">{risk_rows}</ul>
</section>
<section aria-labelledby="h-att"><h2 id="h-att">Needs attention</h2><ul class="att">{attention_html}</ul></section>
<section aria-labelledby="h-appr"><h2 id="h-appr">Decisions on risky actions</h2>{approval_html}</section>
<section aria-labelledby="h-tl"><h2 id="h-tl">Everything that happened (newest first)</h2>
  <div class="filters" role="group" aria-label="Show">
    <button type="button" data-f="all" aria-pressed="true">All</button>
    <button type="button" data-f="risky" aria-pressed="false">Risky only</button>
    <button type="button" data-f="changes" aria-pressed="false">Changes only</button>
    <button type="button" data-f="failed" aria-pressed="false">Failures</button>
  </div>
  <ol class="tl" id="tl">{timeline}</ol>
</section>
<footer>Made by Countersign {VERSION} from the project's ledger, which is kept only on this computer. Each entry carries a fingerprint
of the one before it, so later editing shows up as “Record altered”. Check it any time with <code>countersign.py verify</code>.
Commands and outputs had passwords, keys and tokens blanked out before they were recorded.</footer>
</main>
<script>
(function () {{
  var risky = ['destructive', 'exfiltration', 'secrets', 'publish', 'policy', 'bypass'];
  var changes = risky.concat(['change', 'network']);
  document.querySelectorAll('.filters button').forEach(function (b) {{
    b.addEventListener('click', function () {{
      document.querySelectorAll('.filters button').forEach(function (o) {{ o.setAttribute('aria-pressed', o === b ? 'true' : 'false'); }});
      var f = b.getAttribute('data-f');
      document.querySelectorAll('#tl > li').forEach(function (li) {{
        var r = li.getAttribute('data-risk');
        var show = f === 'all' || (f === 'risky' && (r && risky.indexOf(r) >= 0 || li.classList.contains('gate') || li.classList.contains('p-challenged')))
          || (f === 'changes' && r && changes.indexOf(r) >= 0) || (f === 'failed' && li.classList.contains('fail'));
        li.hidden = !show;
      }});
    }});
  }});
}})();
</script>
</body></html>"""


# ═════════════════════════════════════════════════════════════════ command line ═══

def cmd_explain(args) -> int:
    project = Path.cwd()
    policy = _with_cwd(load_policy(project), project)
    a = analyse_command(args.command, policy)
    top = a.top()
    print(f"Risk: {LABEL[top['cat']]}")
    for f in sorted(a.findings, key=lambda f: -LEVEL[f["cat"]]):
        level = f" · git level: {f['level']} ({GIT_LEVELS[f['level']]})" if f.get("level") in GIT_LEVELS and f["level"] != "read" else ""
        print(f"  - {f['why']} [{LABEL[f['cat']]}{level}]")
        if f.get("undo"):
            print(f"    Undo: {f['undo']}")
        for line in f.get("detail") or []:
            print(f"    {line}")
    allow = _allowed_by(args.command, policy)
    gated = [] if allow else _gated(a, policy)
    if allow:
        print(f"Countersign would let it run: it matches your allow rule `{allow}`.")
    elif gated:
        verdict = "refuse it" if any(f["decision"] == "deny" for f in gated) else "pause it for you"
        rules = sorted({f"{f['decided_by']} = {f['value']} ({rule_source(project, f['decided_by'], policy)})" for f in gated})
        print(f"Countersign would {verdict} (" + "; ".join(rules) + ").")
    else:
        print("Countersign would let it run.")
    try:
        for line in _gitmod().pause_notes(project, a, policy, None, explain=True):
            print(line)
    except Exception as err:
        log_error("explain notes", err)
    known = [k for k in a.teach if meaning(k)]
    if known:
        print("Parts:")
        for k in known:
            print(f"  {k}: {meaning(k)}")
    if a.evidence:
        print(f"Counts as evidence that work was checked ({a.evidence}).")
    return 0


def cmd_log(args) -> int:
    entries = read_ledger(Path.cwd(), last=max(1, args.last))
    if not entries:
        print("Nothing recorded for this folder yet.")
        return 0
    for x in entries[-args.last:]:
        ts = (x.get("ts") or "")[11:19]
        kind = x.get("type")
        if kind == "action":
            status = "FAILED " if x.get("ok") is False else ""
            print(f"{ts}  {status}[{LABEL.get(x.get('risk'), x.get('risk'))}] {x.get('command', '')[:140]}")
            if x.get("why"):
                print(f"          why: {x['why']}")
            if x.get("approval"):
                print(f"          approved by {x['approval'].get('by')}")
        elif kind == "gate":
            print(f"{ts}  PAUSED ({x.get('decision')}): {x.get('why')}")
        elif kind == "declined":
            print(f"{ts}  DECLINED: {x.get('command', '')[:140]}")
        elif kind == "proof":
            print(f"{ts}  PROOF {x.get('outcome')}: {x.get('claim')}")
        elif kind == "turn":
            print(f"{ts}  ASKED: {x.get('asked', '')}")
        elif kind == "session":
            print(f"{ts}  SESSION started ({x.get('source')})")
    return 0


def cmd_report(args) -> int:
    project = Path.cwd()
    entries = read_ledger(project)
    page = render_report(project, entries, verify_chain(entries), args.days)
    out = Path(args.out) if args.out else data_dir() / "reports" / f"{project_key(project)}-{_dt.datetime.now():%Y%m%d-%H%M%S}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    print(str(out))
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


def _receipts():
    import countersign_receipts as cr        # lives next to this file: the receipt format, signatures, team tools
    return cr


def _print_signatures(checks: list) -> bool:
    good = True
    for c in checks:
        if c.get("valid") is None:
            state = "not checked (" + c.get("note", "") + ")"
        elif c.get("valid"):
            state = "valid" + ("" if c.get("trusted") is None else (", trusted signer" if c.get("trusted") else ", signer NOT in the allowed list"))
        else:
            state, good = "INVALID: " + c.get("note", ""), False
        print(f"  Countersigned by {c.get('signer')} ({c.get('key') or 'ssh key'}): {state}")
    return good


def cmd_verify(args) -> int:
    cr = _receipts()
    signers = Path(args.allowed_signers) if args.allowed_signers else None
    if args.bundle:
        try:
            bundle = cr.load_bundle(Path(args.bundle))
        except cr.ReceiptError as err:
            print(err)
            return 1
        result = cr.verify_bundle(bundle, signers)
        schema = cr.schema_problems(bundle)
        if result["ok"]:
            print(f"Bundle intact: {result['count']} receipts, none edited, removed or reordered.")
        for problem in result["problems"]:
            print("Problem: " + problem)
        good = _print_signatures(result["signatures"])
        for problem in schema or []:
            print("Schema: " + problem)
        if schema is None:
            print("(Install the `jsonschema` package to also check the bundle against spec/agent-receipt-0.1.schema.json.)")
        return 0 if result["ok"] and good and not schema else 1
    entries = read_ledger(Path.cwd())
    result = verify_chain(entries)
    if result["ok"]:
        print(f"Record intact: {result['count']} entries, none edited, removed or reordered.")
    else:
        print(f"Record altered: entry {result['broken_at']} of {result['count']} does not match its fingerprint.")
    good = _print_signatures([cr.check_signature(x, signers) for x in entries if x.get("type") == "countersign"])
    return 0 if result["ok"] and good else 1


def cmd_export(args) -> int:
    cr = _receipts()
    try:
        bundle = cr.export_bundle(Path.cwd(), session=args.session, days=args.days)
    except cr.ReceiptError as err:
        print(err)
        return 1
    out = Path(args.out) if args.out else Path.cwd() / ".countersign" / f"receipts-{_dt.datetime.now():%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(bundle, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    s = cr.summarise(bundle["receipts"])
    print(f"Wrote {out}: {bundle['range']['count']} receipts, {s['actions']} actions, {s['paused']} paused, "
          f"{s['approved_by_person']} approved by a person.")
    if not bundle["record"]["intact"]:
        print("Warning: this folder's full record has been altered somewhere; `countersign.py verify` shows where.")
    print("It holds the commands and the first lines of their output (secrets removed). Read it before you share it.")
    return 0


def cmd_sign(args) -> int:
    cr = _receipts()
    key = Path(os.path.expanduser(args.key)) if args.key else next(
        (p for p in (Path.home() / ".ssh" / n for n in ("id_ed25519", "id_ecdsa", "id_rsa")) if p.exists()), None)
    if not key:
        print("No SSH key found. Make one with `ssh-keygen -t ed25519`, or give one with --key.")
        return 1
    try:
        entry = cr.sign(Path.cwd(), key, signer=args.signer, session=args.session)
    except cr.ReceiptError as err:
        print(err)
        return 1
    st = entry["statement"]
    print(f"Countersigned {st['entries']} entries as {entry['by']} with {entry.get('key') or key}.")
    print(f"Anyone can check it with `countersign.py verify`; teams list trusted keys in an allowed_signers file.")
    return 0


def cmd_trailers(args) -> int:
    for line in _receipts().trailers(Path.cwd()):
        print(line)
    return 0


def cmd_git_hook(args) -> int:
    cr = _receipts()
    try:
        print(cr.install_git_hook(Path.cwd()))
    except cr.ReceiptError as err:
        print(err)
        return 1
    print("Commits made after AI agent work now carry an Agent-Receipts line. Delete the hook file to stop.")
    return 0


def cmd_check(args) -> int:
    cr = _receipts()
    ok, md = cr.check_bundles(args.paths or [".countersign"], Path(args.allowed_signers) if args.allowed_signers else None,
                              require_countersign=args.require_countersign)
    print(md)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(md + "\n")
    return 0 if ok else 1


AFTER_INSTALL = {
    "codex": "Codex skips new hooks until you trust them: open Codex, run /hooks, review the Countersign hooks and trust them.",
    "gemini": "Restart Gemini CLI. `/hooks panel` lists the Countersign hooks.",
    "antigravity": "Restart Antigravity CLI (agy). `/hooks` lists the Countersign hooks.",
}


def cmd_install(args) -> int:
    import countersign_adapters as ad
    if args.print:
        print(json.dumps(ad.plan_config(args.agent, {}), indent=2))
        return 0
    try:
        print(ad.install(args.agent, Path(args.config) if args.config else None, remove=args.remove))
    except ad.InstallError as err:
        print(err)
        return 1
    if not args.remove:
        print(AFTER_INSTALL[args.agent])
        if args.agent in ("codex", "gemini"):
            print("This agent can't show a permission prompt for a hook, so a risky step is held with an approval code: "
                  "reply `approve CS-XXXXXX` in the chat to let exactly that step run once.")
    return 0


def cmd_team_report(args) -> int:
    cr = _receipts()
    try:
        page = cr.team_report(args.bundles, Path(args.allowed_signers) if args.allowed_signers else None)
    except cr.ReceiptError as err:
        print(err)
        return 1
    out = Path(args.out) if args.out else data_dir() / "reports" / f"team-{_dt.datetime.now():%Y%m%d-%H%M%S}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    print(str(out))
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


def cmd_glossary(args) -> int:
    gloss = _load_glossary()
    seen = sorted(gloss["seen"].items(), key=lambda kv: -kv[1])
    if not seen:
        print("No commands seen yet.")
        return 0
    print(f"You have seen {len(seen)} different commands and options. Most common:")
    for key, count in seen[: args.top]:
        print(f"  {count:>4}×  {key}" + (f"  —  {meaning(key)}" if meaning(key) else ""))
    return 0


def _git_repo_or_say() -> Path | None:
    top = _gitmod().toplevel(Path.cwd())
    if not top:
        print("This folder isn't inside a git repository.")
    return top


def _ts(entry: dict) -> str:
    return str(entry.get("ts") or "")[:16].replace("T", " ")


def cmd_journal(args) -> int:
    cg = _gitmod()
    items = cg.journal_entries(Path.cwd())[: max(1, args.last)]
    if not items:
        print("No git steps recorded for this folder yet.")
        return 0
    for e, undone in items:
        rec = e["git"]
        ch = rec.get("changes") or {}
        parts = [f"`{cg.short(ref)}` {cg.sha7(old)} -> {cg.sha7(new)}" for ref, (old, new) in list((ch.get("refs") or {}).items())[:4]]
        if len(ch.get("refs") or {}) > 4:
            parts.append(f"and {len(ch['refs']) - 4} more refs")
        if "head" in ch:
            before, after = ch["head"]
            if before.get("ref") != after.get("ref"):
                parts.append(f"switched {cg.short(before.get('ref')) if before.get('ref') else cg.sha7(before.get('sha'))} -> "
                             f"{cg.short(after.get('ref')) if after.get('ref') else cg.sha7(after.get('sha'))}")
        if "stash" in ch:
            parts.append(f"stash {len(ch['stash'][0])} -> {len(ch['stash'][1])} entries")
        if rec.get("snapshot"):
            parts.append("uncommitted work it threw away is saved")
        status = f"  (undone {_ts(undone)})" if undone else ""
        print(f"{e['hash'][:10]}  {_ts(e)}  {str(e.get('command', ''))[:100]}{status}")
        print("            " + ("; ".join(parts) or "no ref changes"))
    print("`countersign undo` takes back the newest one not undone yet; `--id <first characters>` picks one.")
    return 0


def _print_plan(cg, e: dict, plan: dict) -> None:
    print(f"Undo {e['hash'][:10]} · {_ts(e)} · {str(e.get('command', ''))[:120]}")
    for i, step in enumerate(plan["steps"], 1):
        print(f"  {i}. {step['say']}" + (f"  (git {' '.join(step['git'])})" if step.get("git") else ""))
    if plan["remote"]:
        print("  Not done for you, because it changes the server others use. If they haven't pulled it yet:")
        for line in plan["remote"]:
            print("    " + line)
    for w in plan["warnings"]:
        print("  Note: " + w)
    if not plan["steps"] and not plan["remote"]:
        print("  Nothing left to undo here.")


def cmd_undo(args) -> int:
    cg = _gitmod()
    project = Path.cwd()
    every = cg.journal_entries(project)
    if args.id:
        targets = [(e, u) for e, u in every if e["hash"].startswith(args.id)][:1]
        if targets and targets[0][1] and not args.again:
            print(f"{args.id} was already undone ({_ts(targets[0][1])}). `countersign undo` on that undo redoes it; --again forces this one.")
            return 1
    else:
        targets = [(e, u) for e, u in every if not u][: max(1, args.last)]
    if not targets:
        print("Nothing to undo: no git steps recorded for this folder. `countersign journal` lists what was recorded.")
        return 1
    for e, _ in targets:
        try:
            plan = cg.plan_undo(project, e)
        except cg.GitError as err:
            print(err)
            return 1
        _print_plan(cg, e, plan)
        if not args.yes:
            continue
        if not plan["steps"]:
            continue
        try:
            done = cg.apply_undo(project, e, plan)
        except cg.GitError as err:
            print(f"  STOPPED: {err}")
            return 1
        for line in done:
            print("  Done: " + line if not line.startswith("STOPPED") else "  " + line)
        if any(line.startswith("STOPPED") for line in done):
            return 1
    if not args.yes:
        print("Nothing changed yet. Run it again with --yes to do it.")
    return 0


def cmd_radar(args) -> int:
    import countersign_radar as cr
    return cr.cmd_radar(args)


def cmd_stack(args) -> int:
    cg = _gitmod()
    repo = _git_repo_or_say()
    if not repo:
        return 1
    try:
        if args.action == "save":
            if not args.chain or "," not in args.chain:
                print("Give the stack, bottom first: --chain main,feature-a,feature-b")
                return 1
            for line in cg.save_stack(repo, args.chain.split(",")):
                print(line)
            return 0
        nodes, root, how = cg.stack_nodes(repo, args.remote, args.source, args.trunk, args.chain.split(",") if args.chain else None)
        if args.action == "show":
            if not nodes:
                print(f"No stacked branches on `{root}`.")
            else:
                print("\n".join(cg.stack_lines(repo, nodes, root)))
            return 0
        if args.action == "next":
            lines = cg.stack_next(repo, nodes, root, args.remote, how)
            print("\n".join(lines) if lines else "Nothing to retarget: every pull request in the stacks targets a branch that is still open.")
            return 0
        start = args.start or cg.current_branch(repo)
        if not start:
            print("Name the branch with the fix: --from <branch>.")
            return 1
        lines = cg.chain_up(Path.cwd(), repo, start, nodes, args.test, args.dry_run, args.regenerate, load_policy(repo),
                            trust_project=args.trust_project)
    except cg.GitError as err:
        print(err)
        return 1
    print("\n".join(lines))
    return 1 if any(line.startswith("STOPPED") for line in lines) else 0


def cmd_resolve(args) -> int:
    cg = _gitmod()
    repo = _git_repo_or_say()
    if not repo:
        return 1
    try:
        report = cg.resolve(repo, load_policy(repo), args.paths or None, regenerate=args.regenerate, dry_run=args.dry_run,
                            trust_project=args.trust_project)
    except cg.GitError as err:
        print(err)
        return 1
    print("\n".join(cg.format_resolve(report)))
    if report["resolved"] and not args.dry_run:
        print("Staged; nothing was committed. Check with `git diff --cached`, then commit.")
        append(Path.cwd(), {"type": "action", "tool": "countersign", "command": "countersign resolve", "risk": "change",
                            "why": "settle conflicts that follow a rule", "what": "; ".join(f"{p}: {h}" for p, h in report["resolved"])[:400],
                            "ok": True, "changed": True, "files": [p for p, _ in report["resolved"]]})
    return 1 if report["escalate"] or report["pending"] else 0


def cmd_policy(args) -> int:
    if args.trust:
        path = Path.cwd() / ".countersign.json"
        rules = _read_rules(path)
        if not rules:
            print("There is no .countersign.json here to trust.")
            return 1
        base = copy.deepcopy(DEFAULT_POLICY)
        user = _read_rules(data_dir() / "policy.json")
        if user:
            _merge(base, user)
        loose = _loosening(base, rules)
        if not loose:
            print("This project's rules only make Countersign stricter, so they already apply. Nothing to trust.")
            return 0
        print("This project's .countersign.json makes Countersign less careful:")
        for _, what in loose:
            print("  - " + what)
        trust_rules(path)
        print("Trusted this exact file: those parts apply from now on. If the file changes, they stop until you trust it again.")
        return 0
    if args.init:
        target = Path.cwd() / ".countersign.json"
        if target.exists():
            print(f"{target} already exists; not changed.")
            return 1
        target.write_text(json.dumps({"gates": DEFAULT_POLICY["gates"], "allow": [], "rules": DEFAULT_POLICY["rules"],
                                      "protected_branches": DEFAULT_POLICY["protected_branches"],
                                      "git": {"levels": {"commit": "off", "push": "ask", "force_push": "ask", "remote_delete": "ask",
                                                         "merge_pr": "ask"},
                                              "never_merge_into": [], "attribution": "off", "conflict_markers": "ask"}},
                                     indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {target}. Gates and git levels take ask, deny or off. `countersign policy --levels` lists the git levels.")
        return 0
    if args.levels:
        policy = load_policy(Path.cwd())
        print("Git steps, by how reversible they are. Unset levels follow the gate of their kind.")
        for name, meaning_ in GIT_LEVELS.items():
            value = ((policy.get("git") or {}).get("levels") or {}).get(name)
            print(f"  {name:<16} {value or '(follows the gate)':<20} {meaning_}")
        return 0
    print(json.dumps(load_policy(Path.cwd()), indent=2))
    return 0


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["hook"]:
        agent = argv[argv.index("--agent") + 1] if "--agent" in argv[:-1] else "claude"
        return run_hook(argv[1] if len(argv) > 1 else "", agent)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    parser = argparse.ArgumentParser(prog="countersign", description="Understand, approve and prove what an AI agent does.")
    parser.add_argument("--version", action="version", version=f"Countersign {VERSION}")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("explain", help="what a command does, its risk and its undo")
    p.add_argument("command")
    p.set_defaults(fn=cmd_explain)
    p = sub.add_parser("log", help="the latest ledger entries for this folder")
    p.add_argument("--last", type=int, default=20)
    p.set_defaults(fn=cmd_log)
    p = sub.add_parser("report", help="the AI activity report (HTML)")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--out")
    p.add_argument("--open", action="store_true")
    p.set_defaults(fn=cmd_report)
    p = sub.add_parser("verify", help="checks that the record (or a receipt bundle) was not edited, and its countersignatures")
    p.add_argument("bundle", nargs="?", help="a bundle made by `export` (default: this folder's record)")
    p.add_argument("--allowed-signers", help="an allowed_signers file listing trusted keys, as git uses")
    p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("export", help="writes this folder's record as an Agent Receipt bundle (open format)")
    p.add_argument("--session", help="only this session (its id or the start of it)")
    p.add_argument("--days", type=int, help="only the last N days")
    p.add_argument("--out", help="where to write it (default: .countersign/receipts-<time>.json)")
    p.set_defaults(fn=cmd_export)
    p = sub.add_parser("sign", help="countersign the record with your SSH key, after reviewing it")
    p.add_argument("--key", help="your SSH key (default: ~/.ssh/id_ed25519); a .pub path uses ssh-agent")
    p.add_argument("--signer", help="the name to sign as (default: your git email)")
    p.add_argument("--session", help="sign up to the end of this session instead of the whole record")
    p.set_defaults(fn=cmd_sign)
    p = sub.add_parser("trailers", help="commit-message trailers for the agent work since the last commit")
    p.set_defaults(fn=cmd_trailers)
    p = sub.add_parser("git-hook", help="install a git hook that adds those trailers to each commit")
    p.add_argument("action", choices=["install"])
    p.set_defaults(fn=cmd_git_hook)
    p = sub.add_parser("check", help="verify receipt bundles, e.g. in a pull request (Markdown summary)")
    p.add_argument("paths", nargs="*", help="bundle files or folders (default: .countersign)")
    p.add_argument("--allowed-signers")
    p.add_argument("--require-countersign", action="store_true", help="fail unless every bundle is countersigned")
    p.add_argument("--summary", help="also append the summary to this file (e.g. $GITHUB_STEP_SUMMARY)")
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("install", help="add Countersign's hooks to Codex CLI, Gemini CLI or Antigravity CLI")
    p.add_argument("agent", choices=["codex", "gemini", "antigravity"])
    p.add_argument("--config", help="the agent's hooks file (default: its usual place in your home folder)")
    p.add_argument("--print", action="store_true", help="only show the hooks it would add")
    p.add_argument("--remove", action="store_true", help="take Countersign's hooks out again")
    p.set_defaults(fn=cmd_install)
    p = sub.add_parser("team-report", help="one report from several people's bundles")
    p.add_argument("bundles", nargs="+")
    p.add_argument("--allowed-signers")
    p.add_argument("--out")
    p.add_argument("--open", action="store_true")
    p.set_defaults(fn=cmd_team_report)
    p = sub.add_parser("glossary", help="the commands you have seen most")
    p.add_argument("--top", type=int, default=30)
    p.set_defaults(fn=cmd_glossary)
    p = sub.add_parser("policy", help="the rules in force")
    p.add_argument("--init", action="store_true")
    p.add_argument("--levels", action="store_true", help="list the git levels and what they are set to")
    p.add_argument("--trust", action="store_true", help="let this project's .countersign.json loosen Countersign (until it changes)")
    p.set_defaults(fn=cmd_policy)
    p = sub.add_parser("journal", help="the git steps recorded here, with what each changed")
    p.add_argument("--last", type=int, default=15)
    p.set_defaults(fn=cmd_journal)
    p = sub.add_parser("undo", help="put back what a recorded git step changed (shows the plan; --yes does it)")
    p.add_argument("--yes", action="store_true", help="do it (without it, only the plan is shown)")
    p.add_argument("--last", type=int, default=1, help="undo the newest N steps not undone yet, newest first")
    p.add_argument("--id", help="the step to undo (first characters of its id, from `journal`)")
    p.add_argument("--again", action="store_true", help="with --id: undo it even if it was undone before")
    p.set_defaults(fn=cmd_undo)
    p = sub.add_parser("radar", help="which open pull requests will clash, including clashes git can't see")
    p.add_argument("--repo", action="append", help="a local clone to scan (repeat for several; default: this folder)")
    p.add_argument("--remote", default="origin")
    p.add_argument("--source", default="auto", choices=["auto", "gh", "glab", "az", "refs"],
                   help="where the pull requests come from (auto: the host's tool, else the remote's pull-request refs)")
    p.add_argument("--base", help="only pull requests into this branch (with --branches: the branch they target)")
    p.add_argument("--branches", nargs="+", help="compare these branches (patterns) instead of pull requests, e.g. 'feature/*'")
    p.add_argument("--checks", help="comma-separated checkers: alembic,django,flyway,prisma,sqlnumbers,protobuf,openapi,lockfiles")
    p.add_argument("--since-days", type=int, default=90, help="from refs: skip pull requests with no commit in this many days")
    p.add_argument("--no-fetch", action="store_true", help="use what is already fetched instead of fetching the pull requests")
    p.add_argument("--json", help="also write the result as JSON")
    p.add_argument("--out", help="write the HTML dashboard here")
    p.add_argument("--open", action="store_true", help="open the HTML dashboard")
    p.add_argument("--teams", help="a JSON file of teams (team -> [people] or person -> team) for the dashboard")
    p.add_argument("--summary", help="append a Markdown summary here (e.g. $GITHUB_STEP_SUMMARY)")
    p.add_argument("--fail-on", default="never", choices=["never", "breaks", "conflict", "check"],
                   help="exit 1 when a clash this serious (or worse) is found")
    p.set_defaults(fn=cmd_radar)
    p = sub.add_parser("stack", help="stacked pull requests: show them, what to retarget next, or carry a fix up the chain")
    p.add_argument("action", nargs="?", default="show", choices=["show", "next", "chain-up", "save"])
    p.add_argument("--from", dest="start", help="chain-up: the branch with the fix (default: the current branch)")
    p.add_argument("--chain", help="the stack, bottom first, comma-separated (default: worked out from pull requests or branches)")
    p.add_argument("--trunk", help="the trunk branch (default: main, master, trunk, develop or dev)")
    p.add_argument("--test", help="chain-up: the command that must pass after each merge, e.g. 'pytest -q'")
    p.add_argument("--regenerate", action="store_true", help="chain-up: regenerate conflicted lockfiles with their package manager")
    p.add_argument("--dry-run", action="store_true", help="chain-up: only show the order")
    p.add_argument("--trust-project", action="store_true", help="also run regenerate commands set in this repository's .countersign.json")
    p.add_argument("--remote", default="origin")
    p.add_argument("--source", default="auto", choices=["auto", "gh", "glab", "az", "local"])
    p.set_defaults(fn=cmd_stack)
    p = sub.add_parser("resolve", help="settle conflicts that follow a rule (changelogs, lockfiles); explain the rest")
    p.add_argument("paths", nargs="*", help="only these files (default: every conflicted file)")
    p.add_argument("--regenerate", action="store_true", help="run the package manager to regenerate conflicted lockfiles")
    p.add_argument("--dry-run", action="store_true", help="only say what it would do")
    p.add_argument("--trust-project", action="store_true", help="also run regenerate commands set in this repository's .countersign.json")
    p.set_defaults(fn=cmd_resolve)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
