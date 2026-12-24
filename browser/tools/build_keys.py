#!/usr/bin/env python3
"""Make browser/src/keys.js from bin/countersign_knowledge.json: the `key_formats` list (so the plugin and the browser
extension look for the same keys) and the `id_labels` words (what marks a number as an Aadhaar, card, passport or
other ID number). Run it after changing either; `--check` only says whether keys.js is up to date (the tests use it).
A list that is missing, empty or doesn't compile stops the build, so the extension never ships without it."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE = ROOT / "bin" / "countersign_knowledge.json"
OUT = ROOT / "browser" / "src" / "keys.js"

# Every label list the extension's detector reads (browser/src/detect.js)
LABEL_LISTS = ("aadhaar", "virtual_id", "card", "passport", "voter_id", "driving_license", "bank_account", "number_words")


def no_inline_flags(pattern: str, where: str) -> None:
    if "(?" in pattern.replace("(?:", "").replace("(?=", "").replace("(?!", "").replace("(?<", ""):
        raise SystemExit(f"{where}: inline flags don't work in JavaScript")


def key_formats(data: dict) -> list:
    formats = []
    for f in data["key_formats"]["formats"]:
        re.compile(f["pattern"])        # a pattern Python can't read would be wrong in the plugin too
        no_inline_flags(f["pattern"], f["what"])
        flags = str(f.get("flags", ""))
        if set(flags) - set("i"):
            raise SystemExit(f"{f['what']}: only the `i` flag is shared by both languages")
        if f.get("hide", "match") not in ("match", "block", "password"):
            raise SystemExit(f"{f['what']}: `hide` is match, block or password")
        formats.append({"what": f["what"], "pattern": f["pattern"], "flags": flags, "browserOnly": bool(f.get("browser_only")),
                        "hide": f.get("hide", "match")})
    return formats


def id_labels(data: dict) -> dict:
    labels = data.get("id_labels")
    if not isinstance(labels, dict):
        raise SystemExit("id_labels is missing from bin/countersign_knowledge.json")
    near = labels.get("near")
    if not isinstance(near, int) or isinstance(near, bool) or not 8 <= near <= 200:
        raise SystemExit("id_labels.near must be a whole number of characters from 8 to 200")
    out = {"near": near}
    for name in LABEL_LISTS:
        words = labels.get(name)
        if not isinstance(words, list) or not words or not all(isinstance(w, str) and w.strip() for w in words):
            raise SystemExit(f"id_labels.{name} must be a list of one or more patterns")
        for w in words:
            try:
                re.compile(w, re.IGNORECASE)
            except re.error as err:
                raise SystemExit(f"id_labels.{name}: {w!r} doesn't compile: {err}")
            no_inline_flags(w, f"id_labels.{name}")
        out[name] = words
    unknown = set(labels) - set(LABEL_LISTS) - {"near", "_about"}
    if unknown:
        raise SystemExit("id_labels has lists the extension doesn't read: " + ", ".join(sorted(unknown)))
    return out


def render() -> str:
    data = json.loads(KNOWLEDGE.read_text(encoding="utf-8"))
    known = {"keyFormats": key_formats(data), "idLabels": id_labels(data)}
    body = json.dumps(known, indent=2, ensure_ascii=False)
    return ("// Made from bin/countersign_knowledge.json (key_formats and id_labels) by browser/tools/build_keys.py.\n"
            "// Don't edit by hand: change the knowledge file and run the script again.\n"
            "(function (root) {\n"
            "  'use strict';\n"
            f"  const KNOWN = {body.replace(chr(10), chr(10) + '  ')};\n"
            "  if (typeof module === 'object' && module.exports) module.exports = KNOWN;\n"
            "  else root.CountersignKeys = KNOWN;\n"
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
