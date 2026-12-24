#!/usr/bin/env python3
"""Make browser/src/keys.js from the `key_formats` list in bin/countersign_knowledge.json, so the plugin and the
browser extension look for the same keys. Run it after changing that list; `--check` only says whether keys.js is
up to date (the tests use it)."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE = ROOT / "bin" / "countersign_knowledge.json"
OUT = ROOT / "browser" / "src" / "keys.js"


def render() -> str:
    data = json.loads(KNOWLEDGE.read_text(encoding="utf-8"))
    formats = []
    for f in data["key_formats"]["formats"]:
        re.compile(f["pattern"])        # a pattern Python can't read would be wrong in the plugin too
        flags = str(f.get("flags", ""))
        if set(flags) - set("i"):
            raise SystemExit(f"{f['what']}: only the `i` flag is shared by both languages")
        if f.get("hide", "match") not in ("match", "block", "password"):
            raise SystemExit(f"{f['what']}: `hide` is match, block or password")
        formats.append({"what": f["what"], "pattern": f["pattern"], "flags": flags, "browserOnly": bool(f.get("browser_only")),
                        "hide": f.get("hide", "match")})
    body = json.dumps(formats, indent=2, ensure_ascii=False)
    return ("// Made from bin/countersign_knowledge.json (key_formats) by browser/tools/build_keys.py. Don't edit by hand:\n"
            "// change that list and run the script again.\n"
            "(function (root) {\n"
            "  'use strict';\n"
            f"  const KEY_FORMATS = {body.replace(chr(10), chr(10) + '  ')};\n"
            "  if (typeof module === 'object' && module.exports) module.exports = KEY_FORMATS;\n"
            "  else root.CountersignKeys = KEY_FORMATS;\n"
            "})(typeof globalThis !== 'undefined' ? globalThis : this);\n")


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != text:
            print("browser/src/keys.js is out of date: run python browser/tools/build_keys.py")
            return 1
        print("browser/src/keys.js is up to date")
        return 0
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
