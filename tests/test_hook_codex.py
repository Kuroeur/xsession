"""Tests for the Codex lifecycle hook's JSON input and output."""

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
HOOK = XSESSION_ROOT / "hooks" / "codex.py"
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.store import SessionStore
from xsession.sync import bind_client

THREAD_ID = "019b0000-0000-7000-8000-000000000001"
PEER_ID = "019b0000-0000-7000-8000-000000000002"


class CodexHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = SessionStore(root=self.temp / "store")
        self.enterContext(patch.dict(os.environ, XSESSION_HOME=str(self.store.root)))
        spec = importlib.util.spec_from_file_location("xsession_hook_codex", HOOK)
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
                    "session_id": THREAD_ID,
                    "cwd": str(self.temp),
                    "transcript_path": None,
                }), {})

    def test_stop_forwards_native_thread_and_transcript_path(self) -> None:
        workspace = str(self.temp / "test workspace")
        transcript = str(self.temp / "test rollout.jsonl")
        with patch("xsession.sync.push_client") as push, patch("xsession.sync.pull_client") as pull:
            for path in (transcript, None):
                with self.subTest(transcript_path=path):
                    result = self.call_main(json.dumps({
                        "hook_event_name": "Stop",
                        "session_id": THREAD_ID,
                        "turn_id": "a-different-id",
                        "cwd": workspace,
                        "transcript_path": path,
                    }))
                    self.assertEqual(result, {})
                    args, kwargs = push.call_args
                    self.assertEqual(args[0].root, self.store.root)
                    self.assertEqual(kwargs, {
                        "cli": "codex",
                        "native_id": THREAD_ID,
                        "cwd": workspace,
                        "log_path": path,
                    })
        self.assertEqual(push.call_count, 2)
        pull.assert_not_called()

    def test_mounted_peer_stop_pushes_and_prompt_injects_once(self) -> None:
        self.store.adapters_dir.mkdir(parents=True)
        shutil.copy2(XSESSION_ROOT / "adapters" / "codex.py", self.store.adapters_dir)
        created = self.store.create_session("codex hook test", cwd=str(self.temp), cli="codex")
        for native_id in (THREAD_ID, PEER_ID):
            bind_client(self.store, created["id"], "codex", native_id)

        text = "The peer synced a turn with café."
        transcript = self.temp / "peer rollout.jsonl"
        transcript.write_text("\n".join(map(json.dumps, (
            {
                "timestamp": "2026-12-11T03:00:00Z",
                "type": "session_meta",
                "payload": {"id": PEER_ID, "cwd": str(self.temp)},
            },
            {
                "timestamp": "2026-12-11T03:00:01Z",
                "ordinal": 1,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                },
            },
        ))) + "\n", encoding="utf-8")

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
            "session_id": THREAD_ID,
            "cwd": str(self.temp),
            "transcript_path": None,
            "prompt": "What did the peer do?",
        }
        output = self.run_hook(prompt)
        self.assertEqual(set(output), {"hookSpecificOutput"})
        self.assertEqual(output["hookSpecificOutput"], {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": (
                f"[xsession pull | codex hook test ({created['id'][:12]})]\n\n"
                f"ASSISTANT (codex): {text}"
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
                json.dumps({"hook_event_name": "SessionStart", "session_id": THREAD_ID}),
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
                    "session_id": THREAD_ID,
                })), {})


if __name__ == "__main__":
    unittest.main()
