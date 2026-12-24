#!/usr/bin/env python3
"""Make the zip a Chrome Web Store or Edge Add-ons listing needs: only the files the extension runs, in
browser/dist/countersign-browser-<version>.zip. It refuses if keys.js is out of date."""
import json
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
SHIP = ["manifest.json", "popup.html", "popup.js", "options.html", "options.js", "ui.css", "src", "icons"]


def main() -> int:
    check = subprocess.run([sys.executable, str(HERE / "tools" / "build_keys.py"), "--check"], capture_output=True, text=True)
    if check.returncode:
        print(check.stdout.strip())
        return 1
    version = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))["version"]
    out = HERE / "dist" / f"countersign-browser-{version}.zip"
    out.parent.mkdir(exist_ok=True)
    files = []
    for item in SHIP:
        p = HERE / item
        files += sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(f, f.relative_to(HERE).as_posix())
    print(f"wrote {out.relative_to(HERE.parent)} ({len(files)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
