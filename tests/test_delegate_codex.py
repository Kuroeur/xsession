"""Tests for Codex delegation using a synthetic CODEX_BIN executable."""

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

_CODEX_STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
with Path(os.environ["CODEX_STUB_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps({
        "args": args,
        "prompt": sys.stdin.read(),
        "cwd": os.getcwd(),
        "delegate_depth": os.environ.get("XSESSION_DELEGATE_DEPTH"),
    }) + "\\n")

if args[:1] != ["exec"] or args[-1:] != ["-"]:
    sys.exit("unexpected Codex invocation")
if "--ephemeral" not in args:
    (Path(os.environ["CODEX_HOME"]) / "sessions" / "temporary.jsonl").touch()

mode = os.environ.get("CODEX_STUB_MODE")
if mode == "idle":
    time.sleep(30)
elif mode == "failed":
    print(json.dumps({
        "type": "item.completed",
        "item": {"type": "agent_message", "phase": "commentary", "text": "Starting."},
    }))
    print(json.dumps({"type": "turn.failed", "error": {"message": "provider unavailable"}}))
    sys.exit(4)

def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}))

print("unexpected banner")
print("[]")
thread = {"thread_id": "temporary-thread"}
if mode == "reports-model":
    thread["model"] = "reported-model"
emit("thread.started", **thread)
emit("turn.started")
emit("item.completed", item={"type": "reasoning", "text": "internal summary"})
emit("item.completed", item={
    "type": "agent_message", "phase": "commentary", "text": "Working on it.",
})
call = {"id": "item_1", "type": "command_execution", "command": "pwd"}
emit("item.started", item={**call, "status": "in_progress"})
emit("item.completed", item={
    **call, "status": "completed", "exit_code": 0, "aggregated_output": "tool stdout",
})
emit("item.completed", item={
    "id": "item_2", "type": "mcp_tool_call", "server": "example", "tool": "lookup",
    "arguments": {"key": "sample"}, "status": "completed", "result": {"content": []},
})
emit("item.completed", item={"type": "agent_message", "text": "Final response.\\nSecond line."})
emit("item.completed", item={
    "type": "agent_message", "phase": "commentary", "text": "Trailing commentary.",
})
emit("turn.completed", usage={})
print("stub diagnostic", file=sys.stderr)
"""


class CodexDelegateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xsession-codex-delegate-")))
        self.cwd = self.temp / "project directory"
        self.cwd.mkdir()
        self.invocations = self.temp / "invocations.jsonl"
        codex_home = self.temp / "codex-home"
        self.sessions = codex_home / "sessions"
        self.sessions.mkdir(parents=True)
        self.existing_session = self.sessions / "existing.jsonl"
        self.existing_session.write_text("existing session\n", encoding="utf-8")

        stub = self.temp / "codex stub"
        stub.write_text(_CODEX_STUB, encoding="utf-8")
        stub.chmod(0o755)
        env = self.enterContext(patch.dict(os.environ, {
            "CODEX_BIN": str(stub),
            "CODEX_HOME": str(codex_home),
            "CODEX_STUB_LOG": str(self.invocations),
            "CODEX_STUB_MODE": "",
        }))
        env.pop(DELEGATE_DEPTH_ENV, None)
        self.adapter = discover_adapters(XSESSION_ROOT / "adapters")["codex"]

    def read_invocations(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.invocations.read_text(encoding="utf-8").splitlines()
        ]

    def test_read_only_run_uses_stdin_and_leaves_native_history_alone(self) -> None:
        prompt = "--option-like input\nInspect the workspace."
        result = self.adapter.run_delegate(prompt=prompt, cwd=str(self.cwd))
        self.assertEqual(self.read_invocations(), [{
            "args": [
                "exec", "--ephemeral", "--json", "--sandbox", "read-only",
                "--skip-git-repo-check", "-",
            ],
            "prompt": prompt,
            "cwd": str(self.cwd),
            "delegate_depth": "1",
        }])

        self.assertEqual(result["content"], "Final response.\nSecond line.")
        self.assertEqual(result["model"], "")
        self.assertEqual(result["tool_calls"], [
            {
                "id": "item_1", "type": "command_execution", "name": "command_execution",
                "command": "pwd", "status": "completed", "exit_code": 0,
            },
            {
                "id": "item_2", "type": "mcp_tool_call", "name": "lookup",
                "server": "example", "arguments": {"key": "sample"}, "status": "completed",
            },
        ])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stderr"], "stub diagnostic\n")
        self.assertFalse(result["timed_out"])
        self.assertIsInstance(result["elapsed_s"], float)
        self.assertTrue(result["ephemeral"])
        self.assertEqual(list(self.sessions.iterdir()), [self.existing_session])
        self.assertEqual(self.existing_session.read_text(encoding="utf-8"), "existing session\n")

    def test_workspace_write_delegation_passes_overrides_and_saves_result(self) -> None:
        store = SessionStore(root=self.temp / "store")
        store.adapters_dir.mkdir(parents=True)
        shutil.copy2(self.adapter.path, store.adapters_dir)
        created = store.create_session("delegation test", cwd=str(self.cwd), cli="antigravity")

        result = delegate_task(
            store, created["id"], to_cli="codex", task="Update the notes",
            write=True, model="requested-model", effort="high",
        )
        invocation, = self.read_invocations()
        self.assertEqual(invocation["args"], [
            "exec", "--ephemeral", "--json", "--sandbox", "workspace-write",
            "--skip-git-repo-check", "--model", "requested-model",
            "--config", 'model_reasoning_effort="high"', "-",
        ])
        self.assertIn("Update the notes", invocation["prompt"])
        self.assertEqual(result["model"], "requested-model")
        self.assertEqual(result["content"], "Final response.\nSecond line.")
        self.assertFalse(result["read_only"])
        self.assertTrue(result["ephemeral"])
        _, _, turns = store.read_turns(created["id"])
        self.assertEqual([turn["role"] for turn in turns], ["user", "assistant"])
        self.assertEqual(turns[-1]["meta"]["tool_calls"][1]["name"], "lookup")

    def test_reported_model_takes_precedence_when_present(self) -> None:
        with patch.dict(os.environ, CODEX_STUB_MODE="reports-model"):
            result = self.adapter.run_delegate(
                prompt="Inspect", cwd=str(self.cwd), model="requested-model",
            )
        self.assertEqual(result["model"], "reported-model")

    def test_native_failure_surfaces_json_diagnostic_and_ignores_commentary(self) -> None:
        store = SessionStore(root=self.temp / "store")
        store.adapters_dir.mkdir(parents=True)
        shutil.copy2(self.adapter.path, store.adapters_dir)
        created = store.create_session("failed delegation", cwd=str(self.cwd), cli="antigravity")

        with patch.dict(os.environ, CODEX_STUB_MODE="failed"):
            with self.assertRaisesRegex(XSessionError, "provider unavailable") as failed:
                delegate_task(store, created["id"], to_cli="codex", task="Inspect")
        self.assertEqual(failed.exception.exit_code, 4)
        _, _, turns = store.read_turns(created["id"])
        self.assertEqual(turns, [])

    def test_missing_executable_returns_a_diagnostic(self) -> None:
        missing = self.temp / "missing-codex"
        with patch.dict(os.environ, CODEX_BIN=str(missing)):
            result = self.adapter.run_delegate(prompt="Inspect", cwd=str(self.cwd))
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["content"], "")
        self.assertIn(str(missing), result["stderr"])
        self.assertFalse(result["timed_out"])

    def test_idle_timeout_is_forwarded_to_managed_subprocess(self) -> None:
        with patch.dict(os.environ, CODEX_STUB_MODE="idle"):
            result = self.adapter.run_delegate(
                prompt="Inspect", cwd=str(self.cwd), idle_timeout=0.5,
            )
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["exit_code"], 124)
        self.assertLess(result["elapsed_s"], 5.0)
        self.assertTrue(result["ephemeral"])


if __name__ == "__main__":
    unittest.main()
