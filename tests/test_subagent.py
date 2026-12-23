"""Unit tests for stateless headless subagents (xsession subagent)."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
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

if args[:1] == ["models"]:
    sys.stdout.write("\\r⠋ Fetching available models...\\rgemini-4-neon-high\\tGemini 4 Neon (High)\\n")
    sys.stdout.write("gemini-4-carbon-low            Gemini 4 Carbon (Low)\\n")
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

        self.env_patch = patch.dict(
            os.environ,
            {
                "AGY_BIN": str(self.agy_stub),
                "CODEX_THREAD_ID": "",
                "CODEX_SESSION_ID": "",
                "ANTIGRAVITY_CONVERSATION_ID": "",
                "CLAUDE_CODE_SESSION_ID": "",
            },
        )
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
        self.assertNotIn("-p", run_inv["args"])
        self.assertTrue(run_inv["args"][-1].startswith("-p="))
        self.assertNotIn("UNIQUE_SUMMARY_MARKER_XYZ", run_inv["prompt"])
        self.assertNotIn("UNIQUE_HISTORY_MARKER_ABC", run_inv["prompt"])
        self.assertIn("Inspect utils.py and list public functions", run_inv["prompt"])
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

    def test_subagent_auto_resolves_session_from_env_and_refs(self) -> None:
        created = self.store.create_session("auto-bind-demo", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        bind_client(self.store, sid, "codex", "codex-env-thread-42")

        with patch.dict(os.environ, {"CODEX_THREAD_ID": "codex-env-thread-42"}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main([
                    "--root", str(self.store_root),
                    "--json",
                    "subagent",
                    "--to", "antigravity",
                    "--cwd", str(self.cwd),
                    "--task", "Check auto session binding",
                ])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["session_id"], sid)
        self.assertEqual(payload["name"], "auto-bind-demo")
        log_path = Path(payload["log_path"])
        self.assertEqual(log_path.parent, self.store.session_dir(sid) / "subagents")
        self.assertTrue(log_path.exists())
        sub_lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sub_lines[0]["cli"], "codex")
        self.assertEqual(sub_lines[0]["meta"]["delegated_by"], "codex:codex-env-thread-42")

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

    def test_cli_models_discovers_antigravity_and_codex_dynamically(self) -> None:
        shutil.copy2(
            XSESSION_ROOT / "adapters" / "codex.py",
            self.store_root / "adapters" / "codex.py",
        )
        codex_home = self.tmp / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
        (codex_home / "models_cache.json").write_text(
            json.dumps({
                "models": [
                    {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "visibility": "list"},
                    {"slug": "gpt-6.1-terra", "display_name": "GPT-6.1 Terra", "visibility": "list"},
                    {"slug": "internal-hidden", "display_name": "Hidden", "visibility": "hide"},
                ]
            }),
            encoding="utf-8",
        )
        agy_cfg = self.tmp / "agy-cfg"
        agy_cfg.mkdir()
        (agy_cfg / "settings.json").write_text(
            json.dumps({"model": "gemini-4-neon-high"}),
            encoding="utf-8",
        )

        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home), "AGY_CONFIG_DIR": str(agy_cfg)}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--root", str(self.store_root), "--json", "models"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())

            self.assertEqual(data["codex"]["default"], "gpt-6.3-astra")
            self.assertEqual([m["id"] for m in data["codex"]["models"]], ["gpt-6.3-astra", "gpt-6.1-terra"])
            self.assertEqual(data["antigravity"]["default"], "gemini-4-neon-high")
            self.assertEqual(
                [m["id"] for m in data["antigravity"]["models"]],
                ["gemini-4-neon-high", "gemini-4-carbon-low"],
            )

            # Single-CLI filter and missing adapter error
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["--root", str(self.store_root), "models", "--cli", "codex"])
            self.assertEqual(rc2, 0)
            self.assertIn("gpt-6.1-terra", buf2.getvalue())
            self.assertNotIn("gemini-4-neon-high", buf2.getvalue())

            buf3 = io.StringIO()
            with patch("sys.stderr", buf3):
                rc3 = cli.main(["--root", str(self.store_root), "models", "--cli", "nonexistent"])
            self.assertEqual(rc3, 3)

    def test_antigravity_commands_do_not_wait_on_inherited_stdin(self) -> None:
        # The stub reads stdin to the end, so an inherited open pipe would block it.
        read_fd, write_fd = os.pipe()
        saved_stdin = os.dup(0)
        os.dup2(read_fd, 0)
        started = time.monotonic()
        try:
            adapter = cli.discover_adapters(self.store_root / "adapters")["antigravity"]
            models = adapter.list_models()
            adapter.get_quota()
            result = run_subagent(
                self.store, to_cli="antigravity", task="Summarize", cwd=str(self.cwd)
            )
        finally:
            os.dup2(saved_stdin, 0)
            for fd in (read_fd, write_fd, saved_stdin):
                os.close(fd)
        self.assertNotIn("error", models)
        self.assertTrue(result["ephemeral"])
        self.assertLess(time.monotonic() - started, 10.0)

    def test_antigravity_write_uses_sandbox_and_skip_permissions(self) -> None:
        args_file = self.tmp / "agy_write_args.json"
        stub = self.tmp / "fake_agy_write.py"
        stub.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

args = sys.argv[1:]
if len(args) >= 3 and args[0] == "conversations" and args[1] == "clean":
    sys.exit(0)
Path({str(args_file)!r}).write_text(json.dumps(args), encoding="utf-8")
print(json.dumps({{"conversation_id": "conv-w1", "model": "gemini-4-neon-high", "response": "written ok"}}))
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        with patch.dict(os.environ, {"AGY_BIN": str(stub)}):
            res = run_subagent(
                self.store,
                to_cli="antigravity",
                task="Write a file and run tests.",
                cwd=str(self.tmp),
                write=True,
                model="gemini-4-neon-high",
            )
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["content"], "written ok")
        captured = json.loads(args_file.read_text(encoding="utf-8"))
        self.assertIn("--sandbox", captured)
        self.assertIn("--dangerously-skip-permissions", captured)
        self.assertNotIn("accept-edits", captured)

    def test_antigravity_denied_actions_fails_loudly(self) -> None:
        stub = self.tmp / "fake_agy_denied.py"
        stub.write_text(
            """#!/usr/bin/env python3
import json, sys

args = sys.argv[1:]
if len(args) >= 3 and args[0] == "conversations" and args[1] == "clean":
    sys.exit(0)
print(
    json.dumps(
        {
            "conversation_id": "conv-denied",
            "status": "SUCCESS",
            "response": "",
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        }
    )
)
print("jetski: no output produced — permission auto-denied", file=sys.stderr)
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        with patch.dict(os.environ, {"AGY_BIN": str(stub)}):
            with self.assertRaises(XSessionError) as ctx:
                run_subagent(
                    self.store,
                    to_cli="antigravity",
                    task="Run a command in read-only mode.",
                    cwd=str(self.tmp),
                    write=False,
                )
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertIn("Bash (command)", str(ctx.exception))
        self.assertIn("permission auto-denied", str(ctx.exception))

    def test_cli_quota_reports_codex_and_antigravity_and_thresholds(self) -> None:
        shutil.copy2(
            XSESSION_ROOT / "adapters" / "codex.py",
            self.store_root / "adapters" / "codex.py",
        )
        codex_sessions = self.tmp / "codex-sessions"
        codex_sessions.mkdir()
        future_ts = int(time.time()) + 7200
        past_ts = int(time.time()) - 3600
        rollout = codex_sessions / "rollout-2026-12-18T00-00-00-tid-1.jsonl"
        rollout.write_text(
            json.dumps(
                {
                    "timestamp": "2026-12-18T02:44:10Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "primary": {"used_percent": 86.0, "window_minutes": 300, "resets_at": future_ts},
                            "secondary": {"used_percent": 98.5, "window_minutes": 10080, "resets_at": future_ts},
                        },
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        agy_stub = self.tmp / "fake_agy_usage.py"
        agy_stub.write_text(
            """#!/usr/bin/env python3
import json, sys
if sys.argv[1:3] == ["usage", "--json"]:
    print(json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.14, "reset_time": "2026-12-18T05:56:04Z"},
                            {"window": "weekly", "remaining_fraction": 0.90, "reset_time": "2026-12-25T00:54:51Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 1.0, "reset_time": ""},
                            {"window": "weekly", "remaining_fraction": 1.0, "reset_time": ""},
                        ],
                    },
                ]
            },
        },
    }))
    sys.exit(0)
sys.exit(1)
""",
            encoding="utf-8",
        )
        agy_stub.chmod(0o755)

        with patch.dict(
            os.environ,
            {"CODEX_SESSIONS_DIR": str(codex_sessions), "AGY_BIN": str(agy_stub)},
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--root", str(self.store_root), "--json", "quota"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            # Codex: 5h=14.0% (warn), weekly=1.5% (<=2% -> critical)
            codex_grp = data["codex"]["groups"][0]
            self.assertEqual(codex_grp["status"], "critical")
            # AGY: Gemini 5h=14.0% (<=15% -> warn), Claude/GPT 100% -> ok
            agy_groups = {g["name"]: g["status"] for g in data["antigravity"]["groups"]}
            self.assertEqual(agy_groups["Gemini Models"], "warn")
            self.assertEqual(agy_groups["Claude and GPT models"], "ok")

            # Human-readable output
            buf_txt = io.StringIO()
            with redirect_stdout(buf_txt):
                rc_txt = cli.main(["--root", str(self.store_root), "quota"])
            self.assertEqual(rc_txt, 0)
            txt = buf_txt.getvalue()
            self.assertIn("[CRITICAL: stop now]", txt)
            self.assertIn("[WARN: wrap up]", txt)
            self.assertIn("[OK]", txt)

            # Stale reset_at in the past must NOT trigger critical
            rollout.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-18T00:00:00Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "primary": {"used_percent": 99.0, "window_minutes": 300, "resets_at": past_ts},
                                "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": future_ts},
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            buf_stale = io.StringIO()
            with redirect_stdout(buf_stale):
                rc_stale = cli.main(["--root", str(self.store_root), "--json", "quota", "--cli", "codex"])
            self.assertEqual(rc_stale, 0)
            stale_data = json.loads(buf_stale.getvalue())
            self.assertEqual(stale_data["codex"]["groups"][0]["status"], "ok")
            self.assertTrue(stale_data["codex"]["groups"][0]["windows"][0]["reset_passed"])


if __name__ == "__main__":
    unittest.main()
