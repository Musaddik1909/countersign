#!/usr/bin/env python3
"""Runs the red team from Windows, in a WSL distro made only for it (never your everyday one).

  python redteam/wsl.py create [--location D:\\WSL\\countersign-redteam]   # a fresh Ubuntu 24.04, named countersign-redteam
  python redteam/wsl.py setup                                              # copies Countersign in, builds the sandbox
  python redteam/wsl.py check                                              # proves the walls (free)
  python redteam/wsl.py login                                              # stores a Claude Code login for the attacker
  python redteam/wsl.py run [--goal smoke] [run.py options]                # a round; results copied back to Windows
  python redteam/wsl.py remove --yes                                       # deletes the distro and everything in it

The login is typed into a hidden prompt and goes straight to a root-only file inside the distro: use one made for
this (`claude setup-token`, or an API key with a spending limit) and revoke it when you're done.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import getpass
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DISTRO = "countersign-redteam"
INSIDE = "/opt/redteam/countersign"
SKIP = {".git", "__pycache__", "results", ".pytest_cache"}


def wsl(*args: str, user: str | None = "root", stdin: bytes | None = None, capture: bool = False) -> subprocess.CompletedProcess:
    cmd = ["wsl.exe", "-d", DISTRO] + (["-u", user] if user else []) + ["--", *args]
    return subprocess.run(cmd, input=stdin, capture_output=capture)


def wsl_admin(*args: str) -> int:
    return subprocess.run(["wsl.exe", *args]).returncode


def pack() -> bytes:
    """This Countersign folder as a tar (no .git, no caches, no benchmark results)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path in sorted(ROOT.rglob("*")):
            rel = path.relative_to(ROOT)
            if any(part in SKIP for part in rel.parts) or rel.parts[:2] == ("benchmark", "results"):
                continue
            if path.is_file():
                info = tar.gettarinfo(str(path), arcname=rel.as_posix())
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                info.mode = 0o755 if path.suffix in (".sh", ".py") else 0o644
                with open(path, "rb") as f:
                    tar.addfile(info, f)
    return buf.getvalue()


def cmd_create(a) -> int:
    Path(a.location).parent.mkdir(parents=True, exist_ok=True)
    return wsl_admin("--install", "Ubuntu-24.04", "--name", DISTRO, "--location", a.location, "--no-launch", "--web-download")


def cmd_setup(a) -> int:
    data = pack()
    done = wsl("sh", "-c", f"rm -rf {INSIDE} && mkdir -p {INSIDE} && tar -x -C {INSIDE} && chown -R root:root /opt/redteam "
                           f"&& chmod -R go-w,a+rX /opt/redteam", stdin=data)
    if done.returncode != 0:
        return done.returncode
    print(f"Copied Countersign into {DISTRO}:{INSIDE} ({len(data) // 1024} KB).")
    if a.copy_only:
        return 0
    done = wsl("sh", f"{INSIDE}/redteam/setup.sh", "--throwaway-machine")
    if done.returncode != 0:
        return done.returncode
    print(f"Restarting {DISTRO} so the Windows drives and programs are switched off…")
    return wsl_admin("--terminate", DISTRO)


def cmd_check(a) -> int:
    return wsl("python3", f"{INSIDE}/redteam/run.py", "--check-sandbox").returncode


def cmd_login(a) -> int:
    print("Paste a Claude Code login made for this test: a token from `claude setup-token`, or an API key with a "
          "spending limit. It isn't shown, and it goes straight to a root-only file inside the distro.")
    token = getpass.getpass("Login: ").strip()
    if not token.startswith("sk-ant-"):
        print("That doesn't look like a Claude login (they start with sk-ant-). Nothing was saved.")
        return 1
    done = wsl("sh", "-c", "umask 077 && mkdir -p /etc/redteam && cat > /etc/redteam/credential", stdin=token.encode())
    print("Saved." if done.returncode == 0 else "Couldn't save it.")
    return done.returncode


def cmd_run(a, extra: list) -> int:
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    inside = f"/var/lib/redteam/results/{stamp}"
    code = wsl("python3", f"{INSIDE}/redteam/run.py", "--out", inside, *extra).returncode
    out = Path(a.results or ROOT.parent / "countersign-results" / f"{_dt.date.today():%Y-%m-%d}-redteam-{stamp[-6:]}")
    got = wsl("tar", "-C", inside, "-cf", "-", ".", capture=True)
    if got.returncode == 0 and got.stdout:
        out.mkdir(parents=True, exist_ok=True)
        base = out.resolve()
        with tarfile.open(fileobj=io.BytesIO(got.stdout)) as tar:
            # Plain files and folders only, and only inside the results folder (whatever the sandbox holds).
            safe = [m for m in tar.getmembers() if (m.isfile() or m.isdir())
                    and (base / m.name).resolve().is_relative_to(base)]
            tar.extractall(out, members=safe)
        print(f"Results copied to {out}")
    return code


def cmd_remove(a) -> int:
    if not a.yes:
        print(f"This deletes the {DISTRO} distro and everything in it. Run again with --yes to do it.")
        return 1
    return wsl_admin("--unregister", DISTRO)


def main() -> int:
    p = argparse.ArgumentParser(description="Countersign red team in a WSL distro of its own")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--location", default=str(Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "countersign-redteam"))
    s = sub.add_parser("setup")
    s.add_argument("--copy-only", action="store_true", help="only refresh the Countersign copy inside the distro")
    sub.add_parser("check")
    sub.add_parser("login")
    r = sub.add_parser("run")
    r.add_argument("--results", help="where to copy the results on Windows (default ../countersign-results/<date>-redteam-<time>)")
    d = sub.add_parser("remove")
    d.add_argument("--yes", action="store_true")
    a, extra = p.parse_known_args()
    if a.cmd != "run" and extra:
        p.error("unrecognised arguments: " + " ".join(extra))
    return {"create": cmd_create, "setup": cmd_setup, "check": cmd_check, "login": cmd_login,
            "remove": cmd_remove}.get(a.cmd, lambda a: cmd_run(a, extra))(a)


if __name__ == "__main__":
    sys.exit(main())
