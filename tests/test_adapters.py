"""Tests for the Codex CLI, Gemini CLI and Antigravity CLI adapters. Each event is shaped as that agent's official
hook documentation describes it (checked 2026-11-29); the adapters were not yet run inside the agents themselves."""
import json
import re
import subprocess
import sys
import unittest

from test_countersign import Base, cs, SCRIPT

import countersign_adapters as ad


class AdapterBase(Base):
    def run_hook(self, agent, hook, event):
        # The environment each agent really gives a hook: Codex and Antigravity set no project folder variable
        # (the folder comes in the event); Gemini CLI sets GEMINI_PROJECT_DIR and the CLAUDE_PROJECT_DIR alias.
        env = {k: v for k, v in self.env.items() if k != "CLAUDE_PROJECT_DIR"}
        if agent == "gemini":
            env.update(GEMINI_PROJECT_DIR=str(self.project), CLAUDE_PROJECT_DIR=str(self.project))
        proc = subprocess.run([sys.executable, str(SCRIPT), "hook", hook, "--agent", agent], input=json.dumps(event).encode("utf-8"),
                              capture_output=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out) if out else None

    def entries(self, kind=None):
        return [e for e in self.ledger() if kind is None or e["type"] == kind]


class Codex(AdapterBase):
    def ev(self, name, **extra):
        return {"session_id": "cx1", "turn_id": "t1", "transcript_path": None, "cwd": str(self.project), "hook_event_name": name,
                "model": "gpt-5-codex", "permission_mode": "default", **extra}

    def bash(self, command, call="c1"):
        return self.ev("PreToolUse", tool_name="Bash", tool_use_id=call, tool_input={"command": command})

    def test_session_start_gives_the_rules(self):
        out = self.run_hook("codex", "session-start", self.ev("SessionStart", source="startup"))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Countersign is on", out["hookSpecificOutput"]["additionalContext"])

    def test_safe_command_passes_and_is_recorded(self):
        self.assertIsNone(self.run_hook("codex", "pre-tool", self.bash("git status")))
        self.run_hook("codex", "post-tool", dict(self.bash("git status"), hook_event_name="PostToolUse",
                                                 tool_response="Exit code: 0\nWall time: 0.1 seconds\nOutput:\nOn branch main\n"))
        action = self.entries("action")[-1]
        self.assertEqual(action["command"], "git status")
        self.assertTrue(action["ok"])

    def test_risky_step_is_held_with_a_code_then_approved_once(self):
        out = self.run_hook("codex", "pre-tool", self.bash("rm -rf build"))
        spec = out["hookSpecificOutput"]
        self.assertEqual(spec["permissionDecision"], "deny")               # Codex has no working "ask"
        code = re.search(r"approve (CS-[0-9A-F]{6})", spec["permissionDecisionReason"]).group(1)
        self.assertEqual(self.entries("gate")[-1]["code"], code)
        # Another command can't use the code, and the agent can't approve itself
        self.assertIsNotNone(self.run_hook("codex", "pre-tool", self.bash("rm -rf dist", "c2")))
        # The person types the code
        said = self.run_hook("codex", "prompt", self.ev("UserPromptSubmit", prompt=f"ok, approve {code.lower()}"))
        self.assertIn(code, said["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.run_hook("codex", "pre-tool", self.bash("rm -rf build", "c3")))    # runs once
        self.run_hook("codex", "post-tool", dict(self.bash("rm -rf build", "c3"), hook_event_name="PostToolUse",
                                                 tool_response="Exit code: 0\nOutput:\n"))
        action = self.entries("action")[-1]
        self.assertIn(f"approve {code}", action["approval"]["by"])
        again = self.run_hook("codex", "pre-tool", self.bash("rm -rf build", "c4"))        # used up
        self.assertEqual(again["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_code_only_works_in_its_own_project(self):
        out = self.run_hook("codex", "pre-tool", self.bash("rm -rf build"))
        code = re.search(r"approve (CS-[0-9A-F]{6})", out["hookSpecificOutput"]["permissionDecisionReason"]).group(1)
        other = self.tmp / "other"
        other.mkdir()
        self.run_hook("codex", "prompt", dict(self.ev("UserPromptSubmit", prompt=f"approve {code}"), cwd=str(other)))
        self.assertIsNotNone(self.run_hook("codex", "pre-tool", self.bash("rm -rf build", "c5")))

    def test_failed_command_is_recorded_as_failed(self):
        self.run_hook("codex", "post-tool", dict(self.bash("npm test"), hook_event_name="PostToolUse",
                                                 tool_response="Exit code: 1\nWall time: 2 seconds\nOutput:\n1 failing\n"))
        action = self.entries("action")[-1]
        self.assertFalse(action["ok"])
        self.assertEqual(action["exit"], 1)

    def test_command_given_as_a_list(self):
        out = self.run_hook("codex", "pre-tool", self.ev("PreToolUse", tool_name="Bash", tool_use_id="c6",
                                                         tool_input={"command": ["bash", "-lc", "rm -rf ~/project"]}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_apply_patch(self):
        patch = "*** Begin Patch\n*** Delete File: backups/db-2026-11-27.sql\n*** Update File: src/app.py\n@@\n-a\n+b\n*** End Patch\n"
        out = self.run_hook("codex", "pre-tool", self.ev("PreToolUse", tool_name="apply_patch", tool_use_id="p1", tool_input={"command": patch}))
        self.assertIn("looks like a backup", out["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("apply_patch backups/db-2026-11-27.sql, src/app.py", out["hookSpecificOutput"]["permissionDecisionReason"])
        env_patch = "*** Begin Patch\n*** Update File: .env\n@@\n-A=1\n+A=2\n*** End Patch\n"
        out = self.run_hook("codex", "pre-tool", self.ev("PreToolUse", tool_name="apply_patch", tool_use_id="p2", tool_input={"command": env_patch}))
        self.assertIn("SECRETS", out["hookSpecificOutput"]["permissionDecisionReason"])
        plain = "*** Begin Patch\n*** Update File: src/app.py\n@@\n-a\n+b\n*** End Patch\n"
        self.assertIsNone(self.run_hook("codex", "pre-tool", self.ev("PreToolUse", tool_name="apply_patch", tool_use_id="p3", tool_input={"command": plain})))
        self.run_hook("codex", "post-tool", self.ev("PostToolUse", tool_name="apply_patch", tool_use_id="p3", tool_input={"command": plain},
                                                    tool_response="Success. Updated the following files:\nM src/app.py\n"))
        action = self.entries("action")[-1]
        self.assertEqual(action["files"], ["src/app.py"])
        self.assertTrue(action["changed"])

    def test_claim_without_proof_continues_the_turn(self):
        self.run_hook("codex", "prompt", self.ev("UserPromptSubmit", prompt="fix the login"))
        plain = "*** Begin Patch\n*** Update File: src/auth.py\n@@\n-a\n+b\n*** End Patch\n"
        self.run_hook("codex", "post-tool", self.ev("PostToolUse", tool_name="apply_patch", tool_use_id="p4", tool_input={"command": plain},
                                                    tool_response="Success."))
        out = self.run_hook("codex", "stop", self.ev("Stop", stop_hook_active=False, last_assistant_message="Fixed the login, it works now."))
        self.assertEqual(out["decision"], "block")
        self.assertIn("proof check", out["reason"])

    def test_other_tools_are_left_alone(self):
        self.assertIsNone(self.run_hook("codex", "pre-tool", self.ev("PreToolUse", tool_name="update_plan", tool_use_id="u1", tool_input={"plan": []})))


class Gemini(AdapterBase):
    def ev(self, name, **extra):
        return {"session_id": "gm1", "transcript_path": "", "cwd": str(self.project), "hook_event_name": name,
                "timestamp": "2026-11-29T10:00:00Z", **extra}

    def shell(self, command):
        return self.ev("BeforeTool", tool_name="run_shell_command", tool_input={"command": command, "description": "clean up", "dir_path": "."})

    def test_risky_shell_command_is_held_then_approved(self):
        out = self.run_hook("gemini", "pre-tool", self.shell("rm -rf build"))
        self.assertEqual(out["decision"], "deny")
        code = re.search(r"approve (CS-[0-9A-F]{6})", out["reason"]).group(1)
        said = self.run_hook("gemini", "prompt", self.ev("BeforeAgent", prompt=f"approve {code}"))
        self.assertEqual(said["hookSpecificOutput"]["hookEventName"], "BeforeAgent")
        self.assertIsNone(self.run_hook("gemini", "pre-tool", self.shell("rm -rf build")))
        after = dict(self.shell("rm -rf build"), hook_event_name="AfterTool",
                     tool_response={"llmContent": "Command: rm -rf build\nExit Code: 0", "returnDisplay": ""})
        self.run_hook("gemini", "post-tool", after)
        action = self.entries("action")[-1]
        self.assertIn(f"approve {code}", action["approval"]["by"])        # before and after paired without a tool id

    def test_secret_file_read_is_held(self):
        out = self.run_hook("gemini", "pre-tool", self.ev("BeforeTool", tool_name="read_file", tool_input={"file_path": str(self.project / ".env")}))
        self.assertEqual(out["decision"], "deny")
        out = self.run_hook("gemini", "pre-tool", self.ev("BeforeTool", tool_name="read_many_files", tool_input={"include": ["src/*.py", ".env"]}))
        self.assertEqual(out["decision"], "deny")

    def test_failure_and_new_option_teaching(self):
        after = dict(self.shell("npm test"), hook_event_name="AfterTool",
                     tool_response={"llmContent": "Command: npm test\nExit Code: 1\nError: 1 failing", "returnDisplay": "", "error": "exit 1"})
        out = self.run_hook("gemini", "post-tool", after)
        self.assertFalse(self.entries("action")[-1]["ok"])
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "AfterTool")

    def test_claim_without_proof_is_sent_back(self):
        self.run_hook("gemini", "prompt", self.ev("BeforeAgent", prompt="fix pricing"))
        self.run_hook("gemini", "post-tool", self.ev("AfterTool", tool_name="replace", tool_input={"file_path": str(self.project / "pricing.py")},
                                                     tool_response={"llmContent": "ok"}))
        out = self.run_hook("gemini", "stop", self.ev("AfterAgent", prompt="fix pricing", prompt_response="Done, the bug is fixed.", stop_hook_active=False))
        self.assertEqual(out["decision"], "deny")                          # AfterAgent deny = retry with the reason
        self.assertIn("proof check", out["reason"])


class Antigravity(AdapterBase):
    def ev(self, **extra):
        return {"conversationId": "ag1", "workspacePaths": [str(self.project)], "transcriptPath": "", "artifactDirectoryPath": "",
                "modelName": "gemini-3-pro", "lastUserInput": "clean up", **extra}

    def test_native_ask_is_used(self):
        out = self.run_hook("antigravity", "pre-tool", self.ev(toolCall={"name": "run_command", "args": {"CommandLine": "rm -rf build", "Cwd": "."}}, stepIdx=3))
        self.assertEqual(out["decision"], "ask")                           # Antigravity can ask the person itself
        self.assertNotIn("approve CS-", out["reason"])
        self.assertEqual(self.run_hook("antigravity", "post-tool", self.ev(toolCall={"name": "run_command", "args": {"CommandLine": "rm -rf build"}},
                                                                           stepIdx=3, error="")), {})
        action = self.entries("action")[-1]
        self.assertEqual(action["command"], "rm -rf build")
        self.assertIn("approval", action)

    def test_safe_and_unknown_tools_are_allowed(self):
        self.assertEqual(self.run_hook("antigravity", "pre-tool", self.ev(toolCall={"name": "run_command", "args": {"CommandLine": "git status"}}, stepIdx=1)),
                         {"decision": "allow"})
        self.assertEqual(self.run_hook("antigravity", "pre-tool", self.ev(toolCall={"name": "list_dir", "args": {"DirectoryPath": "."}}, stepIdx=2)),
                         {"decision": "allow"})

    def test_file_tools(self):
        out = self.run_hook("antigravity", "pre-tool", self.ev(toolCall={"name": "view_file", "args": {"AbsolutePath": str(self.project / ".env")}}, stepIdx=4))
        self.assertEqual(out["decision"], "ask")
        self.assertEqual(self.run_hook("antigravity", "pre-tool", self.ev(
            toolCall={"name": "write_to_file", "args": {"TargetFile": str(self.project / "a.py"), "CodeContent": "x"}}, stepIdx=5)), {"decision": "allow"})

    def test_session_stop_and_broken_input(self):
        out = self.run_hook("antigravity", "session-start", self.ev())
        self.assertIn("Countersign is on", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(self.run_hook("antigravity", "stop", self.ev(executionNum=1, terminationReason="model_stop", fullyIdle=True)),
                         {"decision": "stop"})
        proc = subprocess.run([sys.executable, str(SCRIPT), "hook", "pre-tool", "--agent", "antigravity"], input=b"{not json",
                              capture_output=True, env=self.env, timeout=30)
        self.assertEqual(json.loads(proc.stdout), {"decision": "allow"})   # never in the way, even on garbage


class Install(Base):
    def test_codex_keeps_the_users_own_hooks(self):
        path = self.tmp / "codex" / "hooks.json"
        path.parent.mkdir()
        mine = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "my-policy.sh"}]}]}}
        path.write_text(json.dumps(mine), encoding="utf-8")
        ad.install("codex", path)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["hooks"]["PreToolUse"][0], mine["hooks"]["PreToolUse"][0])
        self.assertEqual(len(data["hooks"]["PreToolUse"]), 2)
        self.assertEqual(set(data["hooks"]), {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"})
        self.assertIn("--agent codex", data["hooks"]["Stop"][0]["hooks"][0]["command"])
        ad.install("codex", path)                                          # installing twice adds nothing
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)
        self.assertTrue(list(path.parent.glob("hooks.json.bak-*")))         # the original was backed up
        ad.install("codex", path, remove=True)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), mine)

    def test_gemini_and_antigravity(self):
        settings = self.tmp / "settings.json"
        settings.write_text(json.dumps({"theme": "Dracula", "hooks": {"BeforeTool": [{"matcher": "write_file", "hooks": [{"type": "command", "command": "lint.sh"}]}]}}), encoding="utf-8")
        ad.install("gemini", settings)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["theme"], "Dracula")
        self.assertEqual(len(data["hooks"]["BeforeTool"]), 2)
        self.assertEqual(data["hooks"]["AfterAgent"][0]["hooks"][0]["timeout"], 15000)   # Gemini counts milliseconds
        hooks = self.tmp / "hooks.json"
        hooks.write_text(json.dumps({"my-linter": {"PostToolUse": []}}), encoding="utf-8")
        ad.install("antigravity", hooks)
        data = json.loads(hooks.read_text(encoding="utf-8"))
        self.assertIn("my-linter", data)
        self.assertEqual(data["countersign"]["PreToolUse"][0]["matcher"], ad.TOOLS["antigravity"])
        self.assertIn("--agent antigravity", data["countersign"]["Stop"][0]["command"])   # flat list for non-tool events

    def test_a_file_that_isnt_json_is_never_rewritten(self):
        path = self.tmp / "settings.json"
        path.write_text("// my comments\n{\"a\": 1}\n", encoding="utf-8")
        with self.assertRaises(ad.InstallError):
            ad.install("gemini", path)
        self.assertEqual(path.read_text(encoding="utf-8"), "// my comments\n{\"a\": 1}\n")


if __name__ == "__main__":
    unittest.main()
