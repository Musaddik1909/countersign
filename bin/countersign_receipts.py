"""Countersign beyond one computer.

The open Agent Receipt format (export and verify bundles), countersignatures signed with the person's SSH key
(the mechanism git uses for signed commits), commit trailers, the pull-request check, and a team report made
from several people's bundles. Standard library only; signing calls the `ssh-keygen` that ships with OpenSSH.
Spec: spec/README.md. Schema: spec/agent-receipt-0.1.schema.json.
"""
from __future__ import annotations

import datetime as _dt
import getpass
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import countersign as cs

FORMAT = "agent-receipt/0.1"
NAMESPACE = "agent-receipt@countersign"
SAYS = "I reviewed this record of AI agent activity and countersign it."
HOOK_MARK = "Added by Countersign (countersign git-hook install)"


class ReceiptError(Exception):
    """A problem the person can act on; the CLI prints the message as is."""


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _when(ts: str):
    try:
        return _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


# ═══════════════════════════════════════════════════════════════════════ summary ══

def summarise(receipts: list) -> dict:
    actions = [r for r in receipts if r.get("type") == "action"]
    approved = [a for a in actions if a.get("approval")]
    automatic = [a for a in approved if str(a["approval"].get("by", "")).startswith("automatic")]
    gates = [r for r in receipts if r.get("type") == "gate"]
    proofs = [r for r in receipts if r.get("type") == "proof"]
    return {
        "sessions": len({r.get("session") for r in receipts if r.get("session")}),
        "actions": len(actions),
        "risky": sum(1 for a in actions if a.get("risk") in cs.GATED),
        "paused": sum(1 for g in gates if g.get("decision") == "ask"),
        "refused": sum(1 for g in gates if g.get("decision") == "deny"),
        "declined": sum(1 for r in receipts if r.get("type") == "declined"),
        "approved_by_person": len(approved) - len(automatic),
        "approved_automatically": len(automatic),
        "claims_backed": sum(1 for p in proofs if p.get("outcome") == "backed"),
        "claims_challenged": sum(1 for p in proofs if p.get("outcome") == "challenged"),
        "failed": sum(1 for a in actions if a.get("ok") is False),
    }


# ═════════════════════════════════════════════════════════════════════════ export ══

def export_bundle(project: Path, session: str | None = None, days: int | None = None) -> dict:
    """A contiguous run of the project's record: the whole of it, one session, or the last few days."""
    entries = cs.read_ledger(project)
    if not entries:
        raise ReceiptError("Nothing recorded for this folder yet.")
    integrity = cs.verify_chain(entries)
    lo, hi = 0, len(entries) - 1
    if session:
        hits = [i for i, x in enumerate(entries) if str(x.get("session") or "").startswith(session)]
        if not hits:
            raise ReceiptError(f"No session starting with `{session}` in this folder's record.")
        lo, hi = hits[0], hits[-1]
        while hi + 1 < len(entries) and entries[hi + 1].get("type") == "countersign":
            hi += 1                                    # a sign-off right after the session belongs with it
    elif days:
        cutoff = _dt.datetime.now().astimezone() - _dt.timedelta(days=days)
        hits = [i for i, x in enumerate(entries) if (_when(x.get("ts")) or cutoff) >= cutoff]
        if not hits:
            raise ReceiptError(f"Nothing recorded in the last {days} days.")
        lo = hits[0]
    part = entries[lo:hi + 1]
    if any(x.get("type") == "unreadable" for x in part):
        raise ReceiptError("Part of this record is damaged (a line can't be read), so it can't be exported as receipts.")
    return {
        "format": FORMAT,
        "generator": {"name": "countersign", "version": cs.VERSION},
        "exported_at": cs.now_iso(),
        "project": {"name": project.resolve().name},
        "agent": {"name": "claude-code"},
        "record": {"intact": bool(integrity["ok"]), "entries": len(entries)},
        "range": {"first": lo + 1, "last": hi + 1, "count": len(part), "anchor": part[0].get("prev"), "head": part[-1].get("hash")},
        "receipts": part,
    }


# ═════════════════════════════════════════════════════════════════════ signatures ══

def _keygen() -> str | None:
    return shutil.which("ssh-keygen")


def _principal(project: Path) -> str:
    for key in ("user.email", "user.name"):
        try:
            value = subprocess.run(["git", "config", key], cwd=str(project), capture_output=True, text=True, timeout=3).stdout.strip()
        except Exception:
            value = ""
        if value:
            return re.sub(r"\s+", "_", value)
    try:
        return getpass.getuser()
    except Exception:
        return "signer"


def _public_key(key: Path) -> tuple:
    pub = key if key.name.endswith(".pub") else key.with_name(key.name + ".pub")
    if not pub.exists():
        raise ReceiptError(f"Can't find the public key `{pub}`. Give the path of a key made with `ssh-keygen -t ed25519`.")
    parts = pub.read_text(encoding="utf-8", errors="replace").split()
    if len(parts) < 2:
        raise ReceiptError(f"`{pub}` doesn't look like an SSH public key.")
    return pub, parts[0] + " " + parts[1]


def _fingerprint(keygen: str, pub: Path) -> str:
    try:
        out = subprocess.run([keygen, "-lf", str(pub)], capture_output=True, text=True, timeout=10).stdout.split()
        return out[1] if len(out) > 1 else ""
    except Exception:
        return ""


def check_signature(receipt: dict, allowed_signers: Path | None = None) -> dict:
    """Is this countersignature a real signature of its statement by its embedded key, and (with an
    allowed_signers file) by someone the team trusts?"""
    statement = receipt.get("statement") or {}
    signer = str(statement.get("signer") or receipt.get("by") or "")
    result = {"signer": signer, "key": receipt.get("key", ""), "head": statement.get("head"),
              "valid": None, "trusted": None, "note": ""}
    keygen = _keygen()
    if not keygen:
        result["note"] = "ssh-keygen isn't installed here, so the signature wasn't checked"
        return result
    signature, public_key = str(receipt.get("signature") or ""), str(receipt.get("public_key") or "")
    if not signature.startswith("-----BEGIN SSH SIGNATURE-----") or not public_key or not re.fullmatch(r"[^\s\"]+", signer or "x y"):
        result.update(valid=False, note="the signature, key or signer is missing or malformed")
        return result
    with tempfile.TemporaryDirectory(prefix="countersign-") as tmp:
        sig = Path(tmp) / "statement.sig"
        sig.write_text(signature if signature.endswith("\n") else signature + "\n", encoding="utf-8")
        own = Path(tmp) / "embedded_signer"
        own.write_text(f'{signer} namespaces="{NAMESPACE}" {public_key}\n', encoding="utf-8")

        def verify(signers_file: Path) -> bool:
            try:
                done = subprocess.run([keygen, "-Y", "verify", "-f", str(signers_file), "-I", signer, "-n", NAMESPACE, "-s", str(sig)],
                                      input=canonical(statement), capture_output=True, timeout=20)
                return done.returncode == 0
            except Exception:
                return False

        result["valid"] = verify(own)
        if not result["valid"]:
            result["note"] = "the signature doesn't match the statement and key it claims"
        elif allowed_signers:
            result["trusted"] = verify(allowed_signers)
            if not result["trusted"]:
                result["note"] = f"`{signer}` with this key isn't in {allowed_signers.name}"
    return result


def sign(project: Path, key: Path, signer: str | None = None, session: str | None = None) -> dict:
    keygen = _keygen()
    if not keygen:
        raise ReceiptError("Signing needs `ssh-keygen` (it comes with OpenSSH and with Git for Windows).")
    entries = cs.read_ledger(project)
    if not entries:
        raise ReceiptError("Nothing recorded for this folder yet, so there's nothing to countersign.")
    integrity = cs.verify_chain(entries)
    if not integrity["ok"]:
        raise ReceiptError(f"The record was altered at entry {integrity['broken_at']} of {integrity['count']}. "
                           "Countersign won't sign a record it can't vouch for.")
    upto = len(entries) - 1
    if session:
        hits = [i for i, x in enumerate(entries) if str(x.get("session") or "").startswith(session)]
        if not hits:
            raise ReceiptError(f"No session starting with `{session}` in this folder's record.")
        upto = hits[-1]
    pub, public_key = _public_key(key)
    signer = re.sub(r"\s+", "_", signer or _principal(project))
    statement = {
        "format": FORMAT, "kind": "countersignature", "project": project.resolve().name,
        "head": entries[upto]["hash"], "entries": upto + 1, "session": session, "signer": signer,
        "signed_at": cs.now_iso(), "says": SAYS, "summary": summarise(entries[:upto + 1]),
    }
    try:
        done = subprocess.run([keygen, "-Y", "sign", "-f", str(key), "-n", NAMESPACE], input=canonical(statement),
                              capture_output=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise ReceiptError("ssh-keygen timed out (was it waiting for a passphrase?). Load the key into ssh-agent and try again.")
    signature = done.stdout.decode("utf-8", "replace")
    if done.returncode != 0 or "BEGIN SSH SIGNATURE" not in signature:
        raise ReceiptError("ssh-keygen couldn't sign: " + (done.stderr.decode("utf-8", "replace").strip() or "no reason given"))
    entry = cs.append(project, {"type": "countersign", "session": session, "statement": statement, "signature": signature,
                                "public_key": public_key, "key": _fingerprint(keygen, pub), "by": signer})
    check = check_signature(entry)
    if not check["valid"]:
        raise ReceiptError("The signature was written but doesn't check out: " + check["note"])
    return entry


# ═════════════════════════════════════════════════════════════════════════ verify ══

def verify_bundle(bundle: dict, allowed_signers: Path | None = None) -> dict:
    out = {"ok": True, "problems": [], "count": 0, "signatures": [], "summary": {}}
    if not isinstance(bundle, dict) or bundle.get("format") != FORMAT:
        out.update(ok=False, problems=[f"not an Agent Receipt bundle (format isn't `{FORMAT}`)"])
        return out
    receipts = bundle.get("receipts") if isinstance(bundle.get("receipts"), list) else []
    rng = bundle.get("range") if isinstance(bundle.get("range"), dict) else {}
    if not receipts:
        out.update(ok=False, problems=["the bundle has no receipts"])
        return out
    prev, seen = rng.get("anchor"), set()
    for i, r in enumerate(receipts):
        if not isinstance(r, dict) or r.get("prev") != prev or r.get("hash") != cs._entry_hash(prev, r):
            out["ok"] = False
            out["broken_at"] = i + 1
            out["problems"].append(f"receipt {i + 1} of {len(receipts)} doesn't match its fingerprint: "
                                   "it, or something before it, was changed after it was written")
            break
        if r.get("type") == "countersign":
            check = check_signature(r, allowed_signers)
            check["covers"] = (r.get("statement") or {}).get("head") in seen
            if not check["covers"]:
                check["note"] = (check["note"] + "; " if check["note"] else "") + "it covers receipts outside this bundle"
            if check["valid"] is False:
                out["ok"] = False
                out["problems"].append(f"countersignature by {check['signer']} is not valid: {check['note']}")
            out["signatures"].append(check)
        seen.add(r["hash"])
        prev = r["hash"]
    if out["ok"] and rng.get("head") != prev:
        out["ok"] = False
        out["problems"].append("the bundle's head doesn't match its last receipt")
    out["count"] = len(receipts)
    out["summary"] = summarise(receipts)
    return out


def schema_problems(bundle: dict) -> list | None:
    """Problems against the JSON Schema, or None when the `jsonschema` package isn't installed."""
    try:
        import jsonschema
    except ImportError:
        return None
    schema = json.loads((cs.ROOT / "spec" / "agent-receipt-0.1.schema.json").read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    return [f"{'/'.join(str(p) for p in err.absolute_path) or '(top)'}: {err.message}" for err in validator.iter_errors(bundle)][:20]


def load_bundle(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as err:
        raise ReceiptError(f"Can't read `{path}` as JSON: {err}")


# ═══════════════════════════════════════════════════════════════════════ trailers ══

def trailers(project: Path) -> list:
    """Commit-message trailers for the agent work since the last commit in this repository."""
    since = None
    try:
        last = subprocess.run(["git", "log", "-1", "--format=%cI"], cwd=str(project), capture_output=True, text=True, timeout=5).stdout.strip()
        since = _when(last) if last else None
    except Exception:
        pass
    entries = cs.read_ledger(project)
    recent = [x for x in entries if since is None or (_when(x.get("ts")) and _when(x.get("ts")) > since)]
    s = summarise(recent)
    if not s["actions"]:
        return []
    integrity = cs.verify_chain(entries)
    parts = [f"{s['actions']} action{'s' if s['actions'] != 1 else ''}"]
    if s["paused"] or s["refused"]:
        decided = []
        if s["approved_by_person"]:
            decided.append(f"{s['approved_by_person']} approved by a person")
        if s["approved_automatically"]:
            decided.append(f"{s['approved_automatically']} approved automatically")
        if s["declined"] + s["refused"]:
            decided.append(f"{s['declined'] + s['refused']} refused")
        parts.append(f"{s['paused'] + s['refused']} paused" + (f" ({', '.join(decided)})" if decided else ""))
    if s["claims_challenged"]:
        parts.append(f"{s['claims_challenged']} claim{'s' if s['claims_challenged'] != 1 else ''} sent back for proof")
    head = entries[-1].get("hash", "")[:12] if integrity["ok"] else "altered"
    lines = [f"Agent-Receipts: {', '.join(parts)}; record {head}"]
    last_action = max((i for i, x in enumerate(entries) if x.get("type") == "action"), default=-1)
    for x in entries[last_action + 1:]:
        if x.get("type") == "countersign" and check_signature(x).get("valid"):
            lines.append(f"Countersigned-by: {x.get('by')} ({x.get('key') or 'ssh key'})")
    return lines


def install_git_hook(repo: Path) -> str:
    try:
        hooks = subprocess.run(["git", "rev-parse", "--git-path", "hooks"], cwd=str(repo), capture_output=True, text=True, timeout=5)
    except Exception:
        hooks = None
    if not hooks or hooks.returncode != 0:
        raise ReceiptError("This folder isn't a git repository.")
    folder = Path(hooks.stdout.strip())
    if not folder.is_absolute():
        folder = repo / folder
    hook = folder / "prepare-commit-msg"
    if hook.exists():
        if HOOK_MARK in hook.read_text(encoding="utf-8", errors="replace"):
            return f"Already installed: {hook}"
        raise ReceiptError(f"{hook} already exists and Countersign won't overwrite it. Add this to it instead:\n"
                           f'  "{_posix(sys.executable)}" "{_posix(cs.ROOT / "bin" / "countersign.py")}" trailers')
    folder.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n"
        f"# {HOOK_MARK}: adds the AI agent's receipts to the commit message.\n"
        "# Remove this file to stop. It never blocks a commit.\n"
        'case "$2" in merge|squash|commit) exit 0 ;; esac\n'
        f'"{_posix(sys.executable)}" "{_posix(cs.ROOT / "bin" / "countersign.py")}" trailers 2>/dev/null |\n'
        "while IFS= read -r line; do\n"
        '  [ -n "$line" ] && git interpret-trailers --in-place --if-exists replace --trailer "$line" "$1"\n'
        "done\n"
        "exit 0\n", encoding="utf-8", newline="\n")
    try:
        hook.chmod(0o755)
    except OSError:
        pass
    return f"Installed: {hook}"


def _posix(path) -> str:
    return str(path).replace("\\", "/")


# ════════════════════════════════════════════════════════════════ pull-request check ══

def check_bundles(paths: list, allowed_signers: Path | None = None, require_countersign: bool = False) -> tuple:
    """Verifies every bundle under the given paths. Returns (ok, markdown summary)."""
    files = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files += sorted(p.rglob("*.json"))
        elif p.is_file():
            files.append(p)
    if not files:
        return True, "### Agent receipts\n\nNo agent receipts in this change.\n"
    ok = True
    rows, risky, problems = [], [], []
    for f in files:
        try:
            bundle = load_bundle(f)
        except ReceiptError as err:
            ok = False
            problems.append(f"`{f.name}`: {err}")
            continue
        result = verify_bundle(bundle, allowed_signers)
        s = result["summary"]
        sigs = [x for x in result["signatures"] if x.get("valid")]
        trusted = [x for x in sigs if x.get("trusted")] if allowed_signers else sigs
        signed = ", ".join(sorted({x["signer"] for x in trusted})) or ("signed, signer not in the allowed list" if sigs else "not countersigned")
        if not result["ok"]:
            ok = False
            problems += [f"`{f.name}`: {p}" for p in result["problems"]]
        if require_countersign and not [x for x in trusted if x.get("covers")]:
            ok = False
            problems.append(f"`{f.name}`: no valid countersignature" + (" from an allowed signer" if allowed_signers else ""))
        state = "intact" if result["ok"] else "**altered**"
        rows.append(f"| `{f.name}` | {state} | {s.get('actions', 0)} | {s.get('paused', 0)} | {s.get('approved_by_person', 0)} | "
                    f"{s.get('approved_automatically', 0)} | {s.get('claims_challenged', 0)} | {signed} |")
        for r in bundle.get("receipts") or []:
            if r.get("type") == "action" and r.get("risk") in ("destructive", "exfiltration", "publish", "secrets"):
                by = (r.get("approval") or {}).get("by") or "not paused"
                cmd = str(r.get("command", ""))[:90].replace("|", "\\|").replace("`", "'")
                risky.append(f"| {cs.LABEL.get(r.get('risk'), r.get('risk'))} | `{cmd}` | {by} |")
    md = ["### Agent receipts", "",
          ("All agent receipts check out." if ok else "**Some agent receipts don't check out.**"), "",
          "| Bundle | Record | Actions | Paused | Approved by a person | Approved automatically | Claims sent back | Countersigned by |",
          "|---|---|---|---|---|---|---|---|", *rows, ""]
    if risky:
        md += ["#### Risky actions", "", "| Risk | Action | Approved by |", "|---|---|---|", *risky[:50], ""]
    if problems:
        md += ["#### Problems", "", *[f"- {p}" for p in problems], ""]
    return ok, "\n".join(md)


# ═══════════════════════════════════════════════════════════════════ team report ══

def team_report(paths: list, allowed_signers: Path | None = None) -> str:
    """One report from several people's bundles: each bundle checked on its own, then everything in one timeline."""
    rows, merged, all_ok = [], [], True
    for p in paths:
        p = Path(p)
        bundle = load_bundle(p)
        result = verify_bundle(bundle, allowed_signers)
        all_ok = all_ok and result["ok"]
        signers = ", ".join(sorted({x["signer"] for x in result["signatures"] if x.get("valid")})) or "—"
        stamps = [r.get("ts") for r in bundle.get("receipts") or [] if r.get("ts")]
        rows.append(f"<tr><td><code>{html.escape(p.name)}</code></td><td>{html.escape(str((bundle.get('project') or {}).get('name', '')))}</td>"
                    f"<td>{'intact' if result['ok'] else '<b>altered</b>'}</td><td>{result['summary'].get('actions', 0)}</td>"
                    f"<td>{html.escape(signers)}</td><td>{html.escape((stamps[0] if stamps else '')[:16])} – {html.escape((stamps[-1] if stamps else '')[:16])}</td></tr>")
        if result["ok"]:
            merged += [r for r in bundle.get("receipts") or [] if isinstance(r, dict)]
    merged.sort(key=lambda r: _when(r.get("ts")) or _dt.datetime.min.replace(tzinfo=_dt.timezone.utc))
    integrity = {"ok": all_ok, "count": len(merged), "broken_at": None if all_ok else "?", "last_hash": ""}
    extra = ("<section><h2>Bundles</h2><div class=\"tablewrap\"><table><thead><tr><th>File</th><th>Project</th><th>Record</th>"
             "<th>Actions</th><th>Countersigned by</th><th>From – to</th></tr></thead><tbody>" + "".join(rows) +
             "</tbody></table></div>" + ("" if all_ok else "<p><b>Altered bundles are listed above but left out of the timeline.</b></p>") +
             "</section>")
    return cs.render_report(Path("Team record"), merged, integrity, None, extra_html=extra, title="Team AI activity report")
