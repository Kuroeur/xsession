"""Unit tests for same-session cross-CLI delegation (xsession delegate) and Antigravity run_delegate."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

XSESSION_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.delegate import DELEGATE_DEPTH_ENV, delegate_task, run_managed_subprocess  # noqa: E402
from xsession.store import SessionStore, XSessionError  # noqa: E402
from xsession.sync import bind_client, pull_client  # noqa: E402


class DelegateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xsession-delegate-test-"))
        self.store_root = self.tmp / "store"
        (self.store_root / "adapters").mkdir(parents=True)
        shutil.copy2(
            XSESSION_ROOT / "adapters" / "antigravity.py",
            self.store_root / "adapters" / "antigravity.py",
        )
        self.store = SessionStore(root=self.store_root)
        self.cwd = self.tmp / "workspace"
        self.cwd.mkdir()

        # Synthetic AGY stub executable
        self.stub_log = self.tmp / "stub_invocations.jsonl"
        self.agy_stub = self.tmp / "fake-agy.py"
        self.agy_stub.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys
log_file = {str(self.stub_log)!r}
args = sys.argv[1:]
prompt_arg = ""
for a in args:
    if a.startswith("-p="):
        prompt_arg = a[3:]
stdin_data = "" if sys.stdin.isatty() else sys.stdin.read()
with open(log_file, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "args": args,
        "prompt": prompt_arg,
        "stdin": stdin_data,
        "depth": os.environ.get("XSESSION_DELEGATE_DEPTH"),
    }}) + "\\n")

if args[:2] == ["conversations", "clean"]:
    sys.exit(0)

print(json.dumps({{
    "conversation_id": "temp-agy-conv-999",
    "model": "gemini-4-neon-medium",
    "result": "Reviewed code. Found key sk-proj-1234567890abcdefghijklmnop in logs.",
    "tool_calls": [{{"name": "read_file"}}],
}}))
""",
            encoding="utf-8",
        )
        self.agy_stub.chmod(self.agy_stub.stat().st_mode | stat.S_IEXEC)

        self.env_patch = patch.dict(os.environ, {"AGY_BIN": str(self.agy_stub)})
        self.env_patch.start()
        os.environ.pop(DELEGATE_DEPTH_ENV, None)

    def tearDown(self) -> None:
        self.env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_recursion_guard_blocks_nested_delegate(self) -> None:
        created = self.store.create_session("rec-test", cwd=str(self.cwd), cli="codex")
        with patch.dict(os.environ, {DELEGATE_DEPTH_ENV: "1"}):
            with self.assertRaises(XSessionError) as ctx:
                delegate_task(
                    self.store,
                    created["id"],
                    to_cli="antigravity",
                    task="nested call",
                    cwd=str(self.cwd),
                )
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_idle_timeout_terminates_quiet_subprocess(self) -> None:
        res = run_managed_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=str(self.cwd),
            idle_timeout=0.4,
            heartbeat_seconds=0.0,
            label="sleep-test",
        )
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["exit_code"], 124)
        self.assertLess(res["elapsed_s"], 5.0)

    def test_delegate_to_antigravity_end_to_end_and_cleanup(self) -> None:
        created = self.store.create_session("delegate-demo", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        # Caller (codex) and peer (antigravity) both mounted to same session
        bind_client(self.store, sid, "codex", "codex-caller-1")
        bind_client(self.store, sid, "antigravity", "agy-peer-1")

        res = delegate_task(
            self.store,
            sid,
            to_cli="antigravity",
            task="Review sync.py for edge cases",
            cwd=str(self.cwd),
            from_cli="codex",
            from_native_id="codex-caller-1",
            model="gemini-4-neon-medium",
            effort="high",
            write=False,
        )

        self.assertEqual(res["to_cli"], "antigravity")
        self.assertEqual(res["model"], "gemini-4-neon-medium")
        self.assertTrue(res["read_only"])
        self.assertTrue(res["ephemeral"])
        self.assertEqual(res["redactions"], 1)
        self.assertIn("[REDACTED:OPENAI_KEY]", res["content"])
        self.assertNotIn("sk-proj-", res["content"])

        # Verify stub was invoked twice: once for agy -p, once for conversations clean --yes temp-agy-conv-999
        invocations = [json.loads(line) for line in self.stub_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(invocations), 2)
        run_inv, clean_inv = invocations
        self.assertEqual(run_inv["depth"], "1")
        self.assertIn("--sandbox", run_inv["args"])
        self.assertIn("--dangerously-skip-permissions", run_inv["args"])
        self.assertNotIn("--mode", run_inv["args"])
        self.assertIn("Mode: READ-ONLY.", run_inv["prompt"])
        self.assertIn("--model", run_inv["args"])
        self.assertIn("--effort", run_inv["args"])
        self.assertNotIn("-p", run_inv["args"])
        self.assertTrue(run_inv["args"][-1].startswith("-p="))
        self.assertIn("Review sync.py for edge cases", run_inv["prompt"])
        self.assertEqual(clean_inv["args"], ["conversations", "clean", "--yes", "temp-agy-conv-999"])

        # Caller's head_line was advanced -> caller pull sees 0
        caller_pull = pull_client(self.store, "codex", "codex-caller-1")
        self.assertEqual(caller_pull["count"], 0)

        # Peer mounted on the same xsession pulls the delegated exchange
        peer_pull = pull_client(self.store, "antigravity", "agy-peer-1")
        self.assertEqual(peer_pull["count"], 2)
        self.assertIn("[delegated to antigravity] Review sync.py for edge cases", peer_pull["text"])
        self.assertIn("Reviewed code.", peer_pull["text"])

        # Verify write=True stays sandboxed while skipping interactive permission prompts
        delegate_task(
            self.store,
            sid,
            to_cli="antigravity",
            task="Fix typo",
            cwd=str(self.cwd),
            write=True,
        )
        invocations2 = [json.loads(line) for line in self.stub_log.read_text(encoding="utf-8").splitlines()]
        self.assertIn("--sandbox", invocations2[2]["args"])
        self.assertIn("--dangerously-skip-permissions", invocations2[2]["args"])
        self.assertNotIn("accept-edits", invocations2[2]["args"])

    def test_delegate_failure_preserves_partial_progress(self) -> None:
        fail_stub = self.tmp / "fail-agy.py"
        fail_stub.write_text(
            """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[:2] == ["conversations", "clean"]:
    sys.exit(0)
print(json.dumps({
    "conversation_id": "temp-fail-conv",
    "model": "gemini-4-neon-medium",
    "result": "",
    "tool_calls": [{"name": "read_file"}, {"name": "run_command"}],
}))
print("rate limit exceeded", file=sys.stderr)
sys.exit(1)
""",
            encoding="utf-8",
        )
        fail_stub.chmod(fail_stub.stat().st_mode | stat.S_IEXEC)

        created = self.store.create_session("partial-delegate", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        with patch.dict(os.environ, {"AGY_BIN": str(fail_stub)}):
            with self.assertRaises(XSessionError) as ctx:
                delegate_task(
                    self.store,
                    sid,
                    to_cli="antigravity",
                    task="Analyze logs",
                    cwd=str(self.cwd),
                )
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertTrue(ctx.exception.details.get("partial_saved"))
        self.assertEqual(ctx.exception.details.get("tool_calls"), 2)

        _, _, turns = self.store.read_turns(sid)
        self.assertEqual(len(turns), 2)
        self.assertTrue(turns[1]["meta"].get("partial"))
        self.assertIn("rate limit exceeded", turns[1]["content"])
        self.assertEqual(len(turns[1]["meta"].get("tool_calls", [])), 2)


if __name__ == "__main__":
    unittest.main()
