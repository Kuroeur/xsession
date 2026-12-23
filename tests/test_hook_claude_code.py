"""Tests for the Claude Code lifecycle hook's JSON input and output."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

XSESSION_ROOT = Path(__file__).resolve().parent.parent
HOOK = XSESSION_ROOT / "hooks" / "claude_code.py"
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.store import SessionStore
from xsession.sync import bind_client

SESSION_ID = "5e550000-0000-4000-8000-000000000001"
PEER_ID = "5e550000-0000-4000-8000-000000000002"


class ClaudeCodeHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = SessionStore(root=self.temp / "store")
        self.enterContext(patch.dict(os.environ, XSESSION_HOME=str(self.store.root)))
        spec = importlib.util.spec_from_file_location("xsession_hook_claude_code", HOOK)
        self.hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hook)

    def call_main(self, raw: str) -> dict:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(raw)), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(self.hook.main(), 0)
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def run_hook(self, payload: dict) -> dict:
        completed = subprocess.run(
            [str(HOOK)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=self.temp,
            timeout=10,
            check=True,
        )
        self.assertEqual(completed.stderr, "")
        return json.loads(completed.stdout)

    def test_unmounted_hooks_emit_empty_json(self) -> None:
        for event in ("UserPromptSubmit", "Stop"):
            with self.subTest(event=event):
                self.assertEqual(self.run_hook({
                    "hook_event_name": event,
                    "session_id": SESSION_ID,
                    "cwd": str(self.temp),
                    "transcript_path": None,
                }), {})

    def test_stop_forwards_native_session_and_transcript_path(self) -> None:
        workspace = str(self.temp / "test workspace")
        transcript = str(self.temp / "test session.jsonl")
        with patch("xsession.sync.push_client") as push, patch("xsession.sync.pull_client") as pull:
            for path in (transcript, None):
                with self.subTest(transcript_path=path):
                    result = self.call_main(json.dumps({
                        "hook_event_name": "Stop",
                        "session_id": SESSION_ID,
                        "prompt_id": "a-different-id",
                        "stop_hook_active": False,
                        "cwd": workspace,
                        "transcript_path": path,
                    }))
                    self.assertEqual(result, {})
                    args, kwargs = push.call_args
                    self.assertEqual(args[0].root, self.store.root)
                    self.assertEqual(kwargs, {
                        "cli": "claude-code",
                        "native_id": SESSION_ID,
                        "cwd": workspace,
                        "log_path": path,
                    })
        self.assertEqual(push.call_count, 2)
        pull.assert_not_called()

    def test_mounted_peer_stop_pushes_and_prompt_injects_once(self) -> None:
        self.store.adapters_dir.mkdir(parents=True)
        shutil.copy2(XSESSION_ROOT / "adapters" / "claude_code.py", self.store.adapters_dir)
        created = self.store.create_session("claude hook test", cwd=str(self.temp), cli="claude-code")
        for native_id in (SESSION_ID, PEER_ID):
            bind_client(self.store, created["id"], "claude-code", native_id)

        text = "The peer synced a turn with café."
        transcript = self.temp / f"{PEER_ID}.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant",
            "uuid": "a1",
            "parentUuid": None,
            "timestamp": "2026-12-11T03:00:01Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        }) + "\n", encoding="utf-8")

        self.assertEqual(self.run_hook({
            "hook_event_name": "Stop",
            "session_id": PEER_ID,
            "cwd": str(self.temp),
            "transcript_path": str(transcript),
        }), {})
        _, _, turns = self.store.read_turns(created["id"])
        self.assertEqual([turn["content"] for turn in turns], [text])

        prompt = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": SESSION_ID,
            "cwd": str(self.temp),
            "transcript_path": None,
            "prompt": "What did the peer do?",
        }
        output = self.run_hook(prompt)
        self.assertEqual(set(output), {"hookSpecificOutput"})
        self.assertEqual(output["hookSpecificOutput"], {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": (
                f"[xsession pull | claude hook test ({created['id'][:12]})]\n\n"
                f"ASSISTANT (claude-code): {text}"
            ),
        })
        self.assertEqual(self.run_hook(prompt), {})

    def test_invalid_and_unsupported_input_is_a_noop(self) -> None:
        with patch("xsession.sync.push_client") as push, patch("xsession.sync.pull_client") as pull:
            for raw in (
                "",
                "{",
                "[]",
                '{"hook_event_name":"Stop","session_id":null}',
                '{"hook_event_name":"UserPromptSubmit","session_id":" "}',
                json.dumps({"hook_event_name": "SessionStart", "session_id": SESSION_ID}),
            ):
                with self.subTest(raw=raw):
                    self.assertEqual(self.call_main(raw), {})
        push.assert_not_called()
        pull.assert_not_called()

    def test_sync_errors_fail_open(self) -> None:
        for event, function in (("UserPromptSubmit", "pull_client"), ("Stop", "push_client")):
            with self.subTest(event=event), patch(f"xsession.sync.{function}", side_effect=OSError):
                self.assertEqual(self.call_main(json.dumps({
                    "hook_event_name": event,
                    "session_id": SESSION_ID,
                })), {})


if __name__ == "__main__":
    unittest.main()
