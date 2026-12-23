"""Tests for Claude Code delegation using a synthetic CLAUDE_BIN executable."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

XSESSION_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.adapter_base import discover_adapters
from xsession.delegate import DELEGATE_DEPTH_ENV, delegate_task
from xsession.store import SessionStore, XSessionError

_CLAUDE_STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
with Path(os.environ["CLAUDE_STUB_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps({
        "args": args,
        "prompt": sys.stdin.read(),
        "cwd": os.getcwd(),
        "delegate_depth": os.environ.get("XSESSION_DELEGATE_DEPTH"),
    }) + "\\n")

def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)

def reply(*blocks, parent=None):
    emit("assistant", message={"model": "reported-model", "content": list(blocks)},
         parent_tool_use_id=parent)

def result(text, **fields):
    emit("result", **{"subtype": "success", "is_error": False, "result": text,
                      "permission_denials": [], **fields})

def tool(call_id, name, **arguments):
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}

print("unexpected banner")
print("[]")
emit("system", subtype="init", model="reported-model", session_id="temporary-session")
mode = os.environ.get("CLAUDE_STUB_MODE")
if mode == "idle":
    time.sleep(30)
elif mode == "api-error":
    result("API Error: provider unavailable", is_error=True)
elif mode == "failed":
    result(None, subtype="error_during_execution", is_error=True, errors=["first", "second"])
    sys.exit(4)
elif mode == "sandbox-missing":
    sys.exit("sandbox required but unavailable")
elif mode == "denied":
    denial = {"tool_name": "Write", "tool_use_id": "call_1", "tool_input": {}}
    result("", permission_denials=[denial, denial, {**denial, "tool_name": "Bash"}])
elif mode == "empty":
    result("")
elif mode == "background":
    result("Main answer.")
    result("Background follow-up.")
else:
    reply({"type": "thinking", "thinking": "internal"}, {"type": "text", "text": "Working on it."})
    reply(tool("call_1", "Bash", command="pwd"))
    emit("user", message={"content": [{"type": "tool_result", "content": "tool stdout"}]})
    reply(tool("call_2", "Agent", prompt="look"))
    reply(tool("call_3", "Read", file_path="nested"), parent="call_2")
    result("Final response.\\nSecond line.\\n")
    print("stub diagnostic", file=sys.stderr)
"""


class ClaudeCodeDelegateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(
            tempfile.TemporaryDirectory(prefix="xsession-claude-delegate-"))).resolve()
        self.cwd = self.temp / "project directory"
        self.cwd.mkdir()
        self.invocations = self.temp / "invocations.jsonl"
        stub = self.temp / "claude stub"
        stub.write_text(_CLAUDE_STUB, encoding="utf-8")
        stub.chmod(0o755)
        env = self.enterContext(patch.dict(os.environ, {
            "CLAUDE_BIN": str(stub),
            "CLAUDE_STUB_LOG": str(self.invocations),
            "CLAUDE_STUB_MODE": "",
        }))
        env.pop(DELEGATE_DEPTH_ENV, None)
        self.adapter = discover_adapters(XSESSION_ROOT / "adapters")["claude-code"]

    def read_invocations(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.invocations.read_text(encoding="utf-8").splitlines()
        ]

    def make_store(self) -> tuple[SessionStore, str]:
        store = SessionStore(root=self.temp / "store")
        store.adapters_dir.mkdir(parents=True)
        shutil.copy2(self.adapter.path, store.adapters_dir)
        created = store.create_session("delegation test", cwd=str(self.cwd), cli="codex")
        return store, created["id"]

    def run_mode(self, mode: str, **kwargs) -> dict:
        with patch.dict(os.environ, CLAUDE_STUB_MODE=mode):
            return self.adapter.run_delegate(prompt="Inspect", cwd=str(self.cwd), **kwargs)

    def test_read_only_run_uses_stdin_and_a_write_protected_sandbox(self) -> None:
        prompt = "--option-like input\nInspect the workspace."
        result = self.adapter.run_delegate(prompt=prompt, cwd=str(self.cwd))
        invocation, = self.read_invocations()
        args = invocation.pop("args")
        self.assertEqual(invocation, {
            "prompt": prompt, "cwd": str(self.cwd), "delegate_depth": "1",
        })
        settings = json.loads(args.pop(args.index("--settings") + 1))
        self.assertEqual(settings, {"sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "failIfUnavailable": True,
            "filesystem": {"denyWrite": [str(self.cwd)]},
        }})
        self.assertEqual(args, [
            "--print", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--permission-prompts", "none", "--permission-mode", "dontAsk", "--settings",
            "--disallowedTools", "Edit,Write,NotebookEdit",
        ])

        self.assertEqual(result["content"], "Final response.\nSecond line.")
        self.assertEqual(result["model"], "reported-model")
        self.assertEqual(result["tool_calls"], [
            {"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"command": "pwd"}},
            {"type": "tool_use", "id": "call_2", "name": "Agent", "input": {"prompt": "look"}},
        ])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stderr"], "stub diagnostic\n")
        self.assertFalse(result["timed_out"])
        self.assertIsInstance(result["elapsed_s"], float)
        self.assertTrue(result["ephemeral"])
        self.assertNotIn("error", result)

    def test_workspace_write_delegation_passes_overrides_and_saves_result(self) -> None:
        store, session_id = self.make_store()
        result = delegate_task(
            store, session_id, to_cli="claude-code", task="Update the notes",
            write=True, model="requested-model", effort="high",
        )
        invocation, = self.read_invocations()
        args = invocation["args"]
        self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(args[-4:], ["--model", "requested-model", "--effort", "high"])
        self.assertNotIn("--disallowedTools", args)
        sandbox = json.loads(args[args.index("--settings") + 1])["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertNotIn("filesystem", sandbox)
        self.assertIn("Update the notes", invocation["prompt"])
        self.assertEqual(result["model"], "reported-model")
        self.assertEqual(result["content"], "Final response.\nSecond line.")
        self.assertFalse(result["read_only"])
        self.assertTrue(result["ephemeral"])
        _, _, turns = store.read_turns(session_id)
        self.assertEqual([turn["role"] for turn in turns], ["user", "assistant"])
        self.assertEqual(turns[-1]["cli"], "claude-code")
        self.assertEqual(turns[-1]["meta"]["tool_calls"][0]["name"], "Bash")

    def test_error_result_fails_even_when_the_process_exits_cleanly(self) -> None:
        store, session_id = self.make_store()
        with patch.dict(os.environ, CLAUDE_STUB_MODE="api-error"):
            with self.assertRaisesRegex(XSessionError, "provider unavailable") as failed:
                delegate_task(store, session_id, to_cli="claude-code", task="Inspect")
        self.assertEqual(failed.exception.exit_code, 1)
        self.assertEqual(store.read_turns(session_id)[2], [])

    def test_failures_keep_exit_code_and_diagnostic(self) -> None:
        failed = self.run_mode("failed")
        self.assertEqual((failed["exit_code"], failed["error"]), (4, "first; second"))
        missing = self.run_mode("sandbox-missing")
        self.assertEqual((missing["exit_code"], missing["content"]), (1, ""))
        self.assertIn("sandbox required", missing["stderr"])

    def test_empty_reply_is_reported_instead_of_a_silent_success(self) -> None:
        denied = self.run_mode("denied")
        self.assertEqual(denied["exit_code"], 1)
        self.assertEqual(denied["error"],
                         "Claude Code headless mode denied permission(s): Write, Bash.")
        empty = self.run_mode("empty")
        self.assertEqual(empty["exit_code"], 1)
        self.assertIn("without a reply", empty["error"])

    def test_background_follow_up_does_not_replace_the_main_answer(self) -> None:
        self.assertEqual(self.run_mode("background")["content"],
                         "Main answer.\n\nBackground follow-up.")

    def test_missing_executable_returns_a_diagnostic(self) -> None:
        missing = self.temp / "missing-claude"
        with patch.dict(os.environ, CLAUDE_BIN=str(missing)):
            result = self.adapter.run_delegate(prompt="Inspect", cwd=str(self.cwd))
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["content"], "")
        self.assertIn(str(missing), result["stderr"])

    def test_idle_timeout_is_forwarded_to_managed_subprocess(self) -> None:
        result = self.run_mode("idle", idle_timeout=0.5)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["exit_code"], 124)
        self.assertLess(result["elapsed_s"], 5.0)


if __name__ == "__main__":
    unittest.main()
