"""Unit tests for same-session cross-CLI delegation (xsession delegate) and Antigravity run_delegate."""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

XSESSION_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.delegate import DELEGATE_DEPTH_ENV, delegate_task, run_managed_subprocess  # noqa: E402
from xsession.store import SessionStore, XSessionError  # noqa: E402
from xsession.sync import bind_client, client_status, pull_client  # noqa: E402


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

        # The caller already got the reply directly, so its pull sees 0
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

    def test_caller_still_pulls_what_a_peer_added_while_the_task_ran(self) -> None:
        sid = self.store.create_session("delegate-while-peer-works", cwd=str(self.cwd), cli="codex")["id"]
        bind_client(self.store, sid, "codex", "codex-caller-1")
        bind_client(self.store, sid, "claude-code", "claude-peer-1")
        transcript = self.store.session_dir(sid) / "transcript.jsonl"

        def run_while_peer_replies(*args, **kwargs):
            peer_turn = {
                "turn_id": "claude-code:claude-peer-1:1", "ts": "2026-12-26T00:00:00Z", "cli": "claude-code",
                "client": "claude-code:claude-peer-1", "role": "assistant", "content": "Peer finished its part",
            }
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(peer_turn) + "\n")
            return run_managed_subprocess(*args, **kwargs)

        with patch("xsession.delegate.run_managed_subprocess", side_effect=run_while_peer_replies):
            delegate_task(
                self.store, sid, to_cli="antigravity", task="Review sync.py", cwd=str(self.cwd),
                from_cli="codex", from_native_id="codex-caller-1",
            )

        self.assertEqual(client_status(self.store, "codex", "codex-caller-1")["behind_lines"], 1)
        pulled = pull_client(self.store, "codex", "codex-caller-1")
        self.assertEqual(pulled["count"], 1)
        self.assertIn("Peer finished its part", pulled["text"])
        self.assertEqual(pull_client(self.store, "codex", "codex-caller-1")["count"], 0)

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

    def test_antigravity_stream_json_parsing_and_denied_actions(self) -> None:
        args_file = self.tmp / "stream_args.json"
        clean_log = self.tmp / "stream_clean.jsonl"
        stub = self.tmp / "stream-agy.py"
        stub.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["conversations", "clean"]:
    with open({str(clean_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")
    sys.exit(0)

Path({str(args_file)!r}).write_text(json.dumps(args), encoding="utf-8")
if os.environ.get("FAKE_STREAM_DENIED") == "1":
    print(json.dumps({{"event": "init", "conversation_id": "conv-sd-1", "init": {{"model": "gemini-4-hydrogen-low"}}}}))
    print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-sd-1", "status": "SUCCESS", "response": "", "denied_actions": [{{"action": "command", "display_name": "Bash"}}]}}}}) )
    sys.stderr.write("permission auto-denied\\n")
    sys.exit(0)

print(json.dumps({{"event": "init", "conversation_id": "conv-s-1", "init": {{"model": "gemini-4-hydrogen-low"}}}}))
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-s-1", "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {{"name": "run_command", "parameters": {{"CommandLine": "echo hi"}}}}}}}}))
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-s-1", "step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {{"name": "run_command", "parameters": {{"CommandLine": "echo hi"}}, "output": "hi"}}}}}}))
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-s-1", "step_index": 3, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "DONE"}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-s-1", "status": "SUCCESS", "response": "DONE\\n"}}}}))
""",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

        created = self.store.create_session("stream-test", cwd=str(self.cwd), cli="codex")
        with patch.dict(os.environ, {"AGY_BIN": str(stub)}):
            res = delegate_task(
                self.store,
                created["id"],
                to_cli="antigravity",
                task="Run echo hi",
                cwd=str(self.cwd),
            )
        captured_args = json.loads(args_file.read_text(encoding="utf-8"))
        idx = captured_args.index("--output-format")
        self.assertEqual(captured_args[idx + 1], "stream-json")
        self.assertEqual(res["model"], "gemini-4-hydrogen-low")
        self.assertEqual(res["content"], "DONE")
        self.assertTrue(res["ephemeral"])
        _, _, turns = self.store.read_turns(created["id"])
        self.assertEqual(len(turns[1]["meta"]["tool_calls"]), 1)
        self.assertEqual(turns[1]["meta"]["tool_calls"][0]["name"], "run_command")

        with patch.dict(os.environ, {"AGY_BIN": str(stub), "FAKE_STREAM_DENIED": "1"}):
            with self.assertRaises(XSessionError) as ctx:
                delegate_task(
                    self.store,
                    created["id"],
                    to_cli="antigravity",
                    task="Trigger denial",
                    cwd=str(self.cwd),
                )
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertIn("Bash (command)", str(ctx.exception))
        clean_calls = [json.loads(line) for line in clean_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(clean_calls[0], ["conversations", "clean", "--yes", "conv-s-1"])
        self.assertEqual(clean_calls[1], ["conversations", "clean", "--yes", "conv-sd-1"])

    def test_antigravity_idle_timeout_and_sigterm_clean_up_conversation(self) -> None:
        clean_log = self.tmp / "interrupt_clean.jsonl"
        ready_file = self.tmp / "stub_ready"
        stub = self.tmp / "slow-stream-agy.py"
        stub.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["conversations", "clean"]:
    with open({str(clean_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")
    sys.exit(0)

cid = os.environ.get("FAKE_CID", "temp-timeout-conv")
print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
if os.environ.get("FAKE_READY_FILE"):
    Path(os.environ["FAKE_READY_FILE"]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
""",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

        # Case 1: idle timeout after init still cleans temp-timeout-conv
        created = self.store.create_session("timeout-clean", cwd=str(self.cwd), cli="codex")
        with patch.dict(os.environ, {"AGY_BIN": str(stub), "FAKE_CID": "temp-timeout-conv"}):
            with self.assertRaises(XSessionError) as ctx:
                delegate_task(
                    self.store,
                    created["id"],
                    to_cli="antigravity",
                    task="Slow task",
                    cwd=str(self.cwd),
                    idle_timeout=0.5,
                )
        self.assertEqual(ctx.exception.exit_code, 124)

        # Case 2: external SIGTERM terminates child and runs finally cleanup (exit 143)
        runner = (
            "import importlib.util, sys\n"
            f"sys.path.insert(0, {str(XSESSION_ROOT / 'lib')!r})\n"
            f"spec = importlib.util.spec_from_file_location('agy_adp', {str(XSESSION_ROOT / 'adapters' / 'antigravity.py')!r})\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            f"mod.run_delegate(prompt='Slow task', cwd={str(self.cwd)!r}, idle_timeout=0.0)\n"
        )
        child_env = os.environ.copy()
        child_env["AGY_BIN"] = str(stub)
        child_env["FAKE_CID"] = "temp-sigterm-conv"
        child_env["FAKE_READY_FILE"] = str(ready_file)
        proc = subprocess.Popen([sys.executable, "-c", runner], env=child_env)
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready_file.exists(), "stub never emitted init event")
        # Wait briefly so run_managed_subprocess reads the flushed init line.
        time.sleep(0.15)
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10.0)
        self.assertEqual(rc, 143)

        clean_calls = [json.loads(line) for line in clean_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            clean_calls,
            [
                ["conversations", "clean", "--yes", "temp-timeout-conv"],
                ["conversations", "clean", "--yes", "temp-sigterm-conv"],
            ],
        )


if __name__ == "__main__":
    unittest.main()
