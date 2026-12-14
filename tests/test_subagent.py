"""Unit tests for stateless headless subagents (xsession subagent)."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

XSESSION_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession import cli  # noqa: E402
from xsession.delegate import DELEGATE_DEPTH_ENV, run_subagent  # noqa: E402
from xsession.store import SessionStore, XSessionError  # noqa: E402
from xsession.sync import _load_refs, _read_transcript_lines, bind_client  # noqa: E402


class SubagentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xsession-subagent-test-"))
        self.store_root = self.tmp / "store"
        (self.store_root / "adapters").mkdir(parents=True)
        shutil.copy2(
            XSESSION_ROOT / "adapters" / "antigravity.py",
            self.store_root / "adapters" / "antigravity.py",
        )
        self.store = SessionStore(root=self.store_root)
        self.cwd = self.tmp / "workspace"
        self.cwd.mkdir()

        self.stub_log = self.tmp / "stub_invocations.jsonl"
        self.agy_stub = self.tmp / "fake-agy.py"
        self.agy_stub.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys
log_file = {str(self.stub_log)!r}
args = sys.argv[1:]
stdin_data = "" if sys.stdin.isatty() else sys.stdin.read()
with open(log_file, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "args": args,
        "stdin": stdin_data,
        "depth": os.environ.get("XSESSION_DELEGATE_DEPTH"),
    }}) + "\\n")

if args[:2] == ["conversations", "clean"]:
    sys.exit(0)

if os.environ.get("FAKE_AGY_FAIL_PARTIAL") == "1":
    print(json.dumps({{
        "conversation_id": "temp-agy-partial-1",
        "model": "gemini-4-flash",
        "result": "",
        "tool_calls": [{{"name": "read_file"}}],
    }}))
    sys.stderr.write("quota exhausted mid-run\\n")
    sys.exit(1)

print(json.dumps({{
    "conversation_id": "temp-agy-sub-1",
    "model": "gemini-4-flash",
    "result": "Subagent finished. Found secret sk-proj-1234567890abcdefghijklmnop in sample.",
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

    def test_subagent_with_session_is_isolated_and_writes_own_jsonl(self) -> None:
        created = self.store.create_session("sub-demo", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        sdir = self.store.session_dir(sid)
        (sdir / "summary.md").write_text("# Secret Summary\nUNIQUE_SUMMARY_MARKER_XYZ\n", encoding="utf-8")
        (sdir / "transcript.jsonl").write_text(
            json.dumps({
                "turn_id": "codex:1:0",
                "ts": "2026-12-14T00:00:00Z",
                "cli": "codex",
                "role": "user",
                "content": "UNIQUE_HISTORY_MARKER_ABC",
                "meta": {},
            }) + "\n",
            encoding="utf-8",
        )
        bind_client(self.store, sid, "codex", "codex-caller-1")
        bind_client(self.store, sid, "antigravity", "agy-peer-1")
        refs_before = _load_refs(self.store)

        res = run_subagent(
            self.store,
            target_session=sid,
            to_cli="antigravity",
            task="Inspect utils.py and list public functions",
            cwd=str(self.cwd),
            from_cli="codex",
            from_native_id="codex-caller-1",
            model="gemini-4-flash",
            effort="low",
            write=False,
        )

        # Prompt passed to subagent must NOT contain session summary or main transcript history
        invocations = [json.loads(line) for line in self.stub_log.read_text(encoding="utf-8").splitlines()]
        run_inv = invocations[0]
        self.assertEqual(run_inv["depth"], "1")
        self.assertNotIn("UNIQUE_SUMMARY_MARKER_XYZ", run_inv["stdin"])
        self.assertNotIn("UNIQUE_HISTORY_MARKER_ABC", run_inv["stdin"])
        self.assertIn("Inspect utils.py and list public functions", run_inv["stdin"])
        self.assertIn("--model", run_inv["args"])
        self.assertIn("gemini-4-flash", run_inv["args"])
        # Cleanup invocation ran for temporary AGY conversation
        self.assertEqual(invocations[1]["args"], ["conversations", "clean", "--yes", "temp-agy-sub-1"])

        # Main transcript.jsonl and refs.json must remain untouched
        main_lines = _read_transcript_lines(sdir / "transcript.jsonl")
        self.assertEqual(len(main_lines), 1)
        self.assertEqual(main_lines[0]["content"], "UNIQUE_HISTORY_MARKER_ABC")
        refs_after = _load_refs(self.store)
        self.assertEqual(refs_after, refs_before)

        # Subagent has its own JSONL under sessions/<sid>/subagents/<run_id>.jsonl with redaction applied
        log_path = Path(res["log_path"])
        self.assertEqual(log_path.parent, sdir / "subagents")
        self.assertTrue(log_path.exists())
        sub_lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sub_lines), 2)
        self.assertEqual(sub_lines[0]["role"], "user")
        self.assertTrue(sub_lines[0]["meta"]["subagent"])
        self.assertEqual(sub_lines[1]["role"], "assistant")
        self.assertNotIn("sk-proj-1234567890abcdefghijklmnop", sub_lines[1]["content"])
        self.assertGreaterEqual(res["redactions"], 1)

    def test_subagent_without_session_logs_under_store_subagents(self) -> None:
        res = run_subagent(
            self.store,
            to_cli="antigravity",
            task="Check syntax in foo.py",
            cwd=str(self.cwd),
        )
        self.assertIsNone(res["session_id"])
        self.assertIsNone(res["name"])
        log_path = Path(res["log_path"])
        self.assertEqual(log_path.parent, self.store_root / "subagents")
        self.assertTrue(log_path.exists())

    def test_subagent_multiple_runs_produce_distinct_jsonl_files(self) -> None:
        r1 = run_subagent(self.store, to_cli="antigravity", task="Task 1", cwd=str(self.cwd))
        r2 = run_subagent(self.store, to_cli="antigravity", task="Task 2", cwd=str(self.cwd))
        self.assertNotEqual(r1["run_id"], r2["run_id"])
        self.assertNotEqual(r1["log_path"], r2["log_path"])
        self.assertTrue(Path(r1["log_path"]).exists())
        self.assertTrue(Path(r2["log_path"]).exists())

    def test_subagent_recursion_guard_blocks_nested_call(self) -> None:
        with patch.dict(os.environ, {DELEGATE_DEPTH_ENV: "1"}):
            with self.assertRaises(XSessionError) as ctx:
                run_subagent(self.store, to_cli="antigravity", task="nested", cwd=str(self.cwd))
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_subagent_partial_progress_saved_to_own_jsonl_on_interruption(self) -> None:
        created = self.store.create_session("partial-sub", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        with patch.dict(os.environ, {"FAKE_AGY_FAIL_PARTIAL": "1"}):
            with self.assertRaises(XSessionError) as ctx:
                run_subagent(
                    self.store,
                    target_session=sid,
                    to_cli="antigravity",
                    task="Long scan",
                    cwd=str(self.cwd),
                )
        self.assertTrue(ctx.exception.details.get("partial_saved"))
        log_path = Path(ctx.exception.details["log_path"])
        self.assertTrue(log_path.exists())
        sub_lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(sub_lines[1]["meta"]["partial"])
        # Main transcript remains empty
        self.assertEqual(_read_transcript_lines(self.store.session_dir(sid) / "transcript.jsonl"), [])

    def test_cli_subagent_json_output(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main([
                "--root", str(self.store_root),
                "--json",
                "subagent",
                "--to", "antigravity",
                "--model", "gemini-4-flash",
                "--effort", "low",
                "--cwd", str(self.cwd),
                "--task", "Summarize module structure",
            ])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["to_cli"], "antigravity")
        self.assertEqual(payload["model"], "gemini-4-flash")
        self.assertTrue(Path(payload["log_path"]).exists())


if __name__ == "__main__":
    unittest.main()
