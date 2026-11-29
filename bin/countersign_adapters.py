"""Countersign for other agents: OpenAI Codex CLI, Gemini CLI and Google Antigravity CLI.

Each agent sends its hook events in its own shape. An adapter turns them into the shape Countersign's engine
already understands (Claude Code's), and turns the engine's answer back into the agent's own. The engine
itself (what is risky, the ledger, secrets, the proof check) is the same for every agent.

  Agent          Events used                                          Can the agent ask the person?
  codex          SessionStart UserPromptSubmit PreToolUse PostToolUse Stop   no ("ask" is not supported)
  gemini         SessionStart BeforeAgent BeforeTool AfterTool AfterAgent    no (allow or deny only)
  antigravity    SessionStart PreToolUse PostToolUse Stop                    yes (decision "ask")

Where an agent can't ask, a pause becomes a refusal with an approval code (CS-7F3A2C). The person approves by
typing `approve CS-7F3A2C` in the chat; exactly that action may then run once, and the record says who
approved it and how. A typed message is something the agent itself can't produce.

Sources (checked 2026-11-29): Codex https://learn.chatgpt.com/docs/hooks · Gemini CLI
https://geminicli.com/docs/hooks/reference/ · Antigravity https://antigravity.google/docs/hooks
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

import countersign as cs

AGENTS = ("codex", "gemini", "antigravity")


def _id(*parts) -> str:
    return "x" + hashlib.sha1("\x1f".join(json.dumps(p, sort_keys=True, default=str) for p in parts).encode("utf-8")).hexdigest()[:23]


def _command_text(command) -> str:
    if isinstance(command, (list, tuple)):
        try:
            return shlex.join([str(x) for x in command])
        except Exception:
            return " ".join(str(x) for x in command)
    return str(command or "")


_EXIT = re.compile(r"(?im)^\s*(?:exit code|exit_code|process exited with code)\s*[:=]?\s*(-?\d+)")


def _response(raw) -> tuple:
    """(output text, exit code or None) from whatever an agent reports after a tool ran."""
    if isinstance(raw, dict):
        text = "\n".join(str(raw.get(k)) for k in ("stdout", "output", "aggregated_output", "formatted_output", "llmContent", "stderr")
                         if isinstance(raw.get(k), str) and raw.get(k))
        if not text and isinstance(raw.get("llmContent"), list):
            text = "\n".join(str(p.get("text", "")) for p in raw["llmContent"] if isinstance(p, dict))
        code = next((raw.get(k) for k in ("exit_code", "exitCode") if isinstance(raw.get(k), int)), None)
        if code is None:
            m = _EXIT.search(text)
            code = int(m.group(1)) if m else None
        if raw.get("error") and code is None:
            code = 1
        return text, code
    text = "" if raw is None else str(raw)
    m = _EXIT.search(text)
    return text, (int(m.group(1)) if m else None)


# ═══════════════════════════════════════════════════════════════════ into the engine ══

def _codex_tool(name: str, args: dict):
    if name in ("Bash", "exec_command", "shell", "local_shell", "container.exec"):
        return "Bash", {"command": _command_text(args.get("command") or args.get("cmd")), "description": str(args.get("description") or "")}
    if name == "apply_patch":
        return "ApplyPatch", {"command": str(args.get("command") or args.get("patch") or args.get("input") or "")}
    return None, {}


def _gemini_tool(name: str, args: dict):
    if name == "run_shell_command":
        return "Bash", {"command": str(args.get("command") or ""), "description": str(args.get("description") or "")}
    if name == "write_file":
        return "Write", {"file_path": str(args.get("file_path") or "")}
    if name == "replace":
        return "Edit", {"file_path": str(args.get("file_path") or "")}
    if name == "read_file":
        return "Read", {"file_path": str(args.get("file_path") or "")}
    if name == "read_many_files":
        patterns = [str(p) for p in (args.get("include") or args.get("paths") or [])]
        secret = next((p for p in patterns if cs.is_secret_path(p, cs.load_policy(cs.project_dir()))), None)
        return ("Read", {"file_path": secret}) if secret else ("Glob", {"glob": patterns[0] if patterns else ""})
    if name == "glob":
        return "Glob", {"glob": str(args.get("pattern") or ""), "path": str(args.get("dir_path") or "")}
    if name in ("grep_search", "search_file_content"):
        return "Grep", {"pattern": str(args.get("pattern") or ""), "path": str(args.get("dir_path") or ""),
                        "glob": str(args.get("include_pattern") or args.get("include") or "")}
    return None, {}


def _antigravity_tool(name: str, args: dict):
    if name == "run_command":
        return "Bash", {"command": str(args.get("CommandLine") or ""), "description": ""}
    if name == "write_to_file":
        return "Write", {"file_path": str(args.get("TargetFile") or "")}
    if name in ("replace_file_content", "multi_replace_file_content", "edit_file"):
        return "Edit", {"file_path": str(args.get("TargetFile") or args.get("TargetFilePath") or "")}
    if name == "view_file":
        return "Read", {"file_path": str(args.get("AbsolutePath") or "")}
    if name == "grep_search":
        return "Grep", {"pattern": str(args.get("Query") or ""), "path": str(args.get("SearchPath") or "")}
    if name == "find_by_name":
        return "Glob", {"glob": str(args.get("Pattern") or ""), "path": str(args.get("SearchDirectory") or "")}
    return None, {}


def to_claude(agent: str, hook: str, raw: dict):
    """(hook name, event) in the engine's shape, or (None, None) to do nothing."""
    if agent == "antigravity":
        workspaces = raw.get("workspacePaths") or []
        event = {"session_id": raw.get("conversationId"), "cwd": workspaces[0] if workspaces else os.getcwd(),
                 "transcript_path": raw.get("transcriptPath"), "permission_mode": "default", "source": "startup"}
        call = raw.get("toolCall") or {}
        name, args = str(call.get("name") or ""), call.get("args") or {}
        if hook in ("pre-tool", "post-tool"):
            tool, tool_input = _antigravity_tool(name, args if isinstance(args, dict) else {})
            if not tool:
                return None, None
            event.update(tool_name=tool, tool_input=tool_input, tool_use_id=f"{raw.get('conversationId')}-{raw.get('stepIdx')}")
            if hook == "post-tool":
                if raw.get("error"):
                    return "post-failure", dict(event, error=str(raw["error"]))
                event["tool_response"] = {"stdout": "", "stderr": "", "interrupted": False}
        if hook == "stop":
            event["stop_hook_active"] = False
        os.environ.setdefault("CLAUDE_PROJECT_DIR", event["cwd"])
        return hook, event

    event = dict(raw)
    event.setdefault("permission_mode", "default")
    event["_countersign_no_ask"] = True                       # neither Codex nor Gemini CLI can ask the person
    if agent == "gemini":
        os.environ.setdefault("CLAUDE_PROJECT_DIR", os.environ.get("GEMINI_PROJECT_DIR") or str(raw.get("cwd") or os.getcwd()))
        if hook == "stop":
            event["last_assistant_message"] = raw.get("prompt_response") or ""
    if hook in ("pre-tool", "post-tool"):
        args = raw.get("tool_input") if isinstance(raw.get("tool_input"), dict) else {}
        tool, tool_input = (_codex_tool if agent == "codex" else _gemini_tool)(str(raw.get("tool_name") or ""), args)
        if not tool:
            return None, None
        event.update(tool_name=tool, tool_input=tool_input)
        if not event.get("tool_use_id"):                       # Gemini CLI sends no id: pair before/after by the call itself
            event["tool_use_id"] = _id(raw.get("session_id"), raw.get("tool_name"), args)
        if hook == "post-tool":
            text, code = _response(raw.get("tool_response"))
            if code not in (None, 0):
                return "post-failure", dict(event, error=f"Exit code {code}\n{text}")
            event["tool_response"] = {"stdout": text, "stderr": "", "interrupted": False}
    return hook, event


# ═══════════════════════════════════════════════════════════════ out of the engine ══

def from_claude(agent: str, hook: str, outputs: list):
    """The engine's answer (Claude Code shape) in the agent's own shape. None means print nothing."""
    spec = next((o.get("hookSpecificOutput") for o in outputs if isinstance(o.get("hookSpecificOutput"), dict)), {}) or {}
    decision = spec.get("permissionDecision")
    reason = spec.get("permissionDecisionReason") or ""
    context = spec.get("additionalContext") or ""
    block = next((o for o in outputs if o.get("decision") == "block"), None)

    if agent == "antigravity":
        if hook == "pre-tool":
            return {"decision": decision, "reason": reason} if decision in ("ask", "deny") else {"decision": "allow"}
        if hook == "stop":
            return {"decision": "continue", "reason": block["reason"]} if block else {"decision": "stop"}
        if hook == "session-start" and context:
            return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
        return {}

    if agent == "codex":
        if hook == "pre-tool" and decision in ("ask", "deny"):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}
        if hook == "stop":
            return {"decision": "block", "reason": block["reason"]} if block else None
        names = {"session-start": "SessionStart", "prompt": "UserPromptSubmit", "post-tool": "PostToolUse", "post-failure": "PostToolUse"}
        return {"hookSpecificOutput": {"hookEventName": names[hook], "additionalContext": context}} if context and hook in names else None

    if agent == "gemini":
        if hook == "pre-tool" and decision in ("ask", "deny"):
            return {"decision": "deny", "reason": reason}
        if hook == "stop":
            return {"decision": "deny", "reason": block["reason"]} if block else None
        names = {"session-start": "SessionStart", "prompt": "BeforeAgent", "post-tool": "AfterTool", "post-failure": "AfterTool"}
        return {"hookSpecificOutput": {"hookEventName": names[hook], "additionalContext": context}} if context and hook in names else None
    return None


def default_output(agent: str, hook: str):
    """What to print when something went wrong: never in the agent's way."""
    if agent == "antigravity":
        return {"decision": "allow"} if hook == "pre-tool" else ({"decision": "stop"} if hook == "stop" else {})
    return None


# ══════════════════════════════════════════════════════════════════════ install ══

TOOLS = {
    "codex": "Bash|exec_command|shell|local_shell|apply_patch",
    "gemini": "run_shell_command|write_file|replace|read_file|read_many_files|glob|grep_search|search_file_content",
    "antigravity": "run_command|write_to_file|replace_file_content|multi_replace_file_content|view_file|grep_search|find_by_name",
}
EVENTS = {
    "codex": {"SessionStart": "session-start", "UserPromptSubmit": "prompt", "PreToolUse": "pre-tool", "PostToolUse": "post-tool", "Stop": "stop"},
    "gemini": {"SessionStart": "session-start", "BeforeAgent": "prompt", "BeforeTool": "pre-tool", "AfterTool": "post-tool", "AfterAgent": "stop"},
    "antigravity": {"SessionStart": "session-start", "PreToolUse": "pre-tool", "PostToolUse": "post-tool", "Stop": "stop"},
}
TOOL_EVENTS = {"PreToolUse", "PostToolUse", "BeforeTool", "AfterTool"}


def config_path(agent: str) -> Path:
    home = Path.home()
    if agent == "codex":
        return Path(os.environ.get("CODEX_HOME") or home / ".codex") / "hooks.json"
    if agent == "gemini":
        return home / ".gemini" / "settings.json"
    return home / ".gemini" / "config" / "hooks.json"


def _launcher() -> str:
    """How to start this Python from any shell (sh, cmd, PowerShell): a bare name on PATH when it is this one."""
    exe = Path(sys.executable)
    for name in ("python3", "python", exe.name):
        found = shutil.which(name)
        if found and Path(found).resolve() == exe.resolve():
            return name
    return f'"{exe}"'                       # Windows: put Python on PATH for shells that need a bare command name


def hook_command(agent: str, hook: str) -> str:
    return f'{_launcher()} "{(cs.ROOT / "bin" / "countersign.py").as_posix()}" hook {hook} --agent {agent}'


def _ours(entry) -> bool:
    return "countersign.py" in json.dumps(entry) and "--agent" in json.dumps(entry)


def _without_ours(groups: list) -> list:
    return [g for g in groups if not _ours(g)]


def plan_config(agent: str, current: dict) -> dict:
    """The agent's config with Countersign's hooks added (any earlier Countersign entries replaced)."""
    data = json.loads(json.dumps(current or {}))
    if agent == "antigravity":
        data.pop("countersign", None)
        block = {"enabled": True}
        for event, hook in EVENTS[agent].items():
            handler = {"type": "command", "command": hook_command(agent, hook), "timeout": 15}
            block[event] = [{"matcher": TOOLS[agent], "hooks": [handler]}] if event in TOOL_EVENTS else [handler]
        data["countersign"] = block
        return data
    hooks = data.setdefault("hooks", {})
    for event, hook in EVENTS[agent].items():
        handler = {"type": "command", "command": hook_command(agent, hook)}
        handler.update({"timeout": 15} if agent == "codex" else {"name": f"countersign-{hook}", "timeout": 15000})
        if agent == "codex":
            handler["statusMessage"] = "Countersign"
        group = {"hooks": [handler]}
        if event in TOOL_EVENTS:
            group = {"matcher": TOOLS[agent], **group}
        hooks[event] = _without_ours(hooks.get(event) or []) + [group]
    return data


def remove_config(agent: str, current: dict) -> dict:
    data = json.loads(json.dumps(current or {}))
    if agent == "antigravity":
        data.pop("countersign", None)
        return data
    hooks = data.get("hooks") or {}
    for event in list(hooks):
        kept = _without_ours(hooks[event] or [])
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event)
    return data


class InstallError(Exception):
    """A problem the person can act on; the CLI prints the message as is."""


def _read(path: Path, agent: str) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise InstallError(f"{path} isn't plain JSON ({err.msg} at line {err.lineno}), so Countersign won't rewrite it. "
                           f"`countersign.py install {agent} --print` shows the hooks to add by hand.")
    if not isinstance(data, dict):
        raise InstallError(f"{path} doesn't hold a JSON object; not changed.")
    return data


def install(agent: str, path: Path | None = None, remove: bool = False) -> str:
    path = path or config_path(agent)
    current = _read(path, agent)
    new = remove_config(agent, current) if remove else plan_config(agent, current)
    if new == current:
        return f"Nothing to change in {path}."
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{_dt.datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".countersign-tmp")
    tmp.write_text(json.dumps(new, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return f"{'Removed Countersign from' if remove else 'Added Countersign to'} {path}" + (f" (backup: {backup.name})" if current else "")
