"""Tests for the save request that turn-end hooks make after a compaction."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

XSESSION_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.store import SessionStore, parse_summary_slots, sha256_text  # noqa: E402
from xsession.sync import bind_client, unmount_client  # noqa: E402

NATIVE_ID = "01b00000-0000-7000-8000-000000000001"
CLIS = ("antigravity", "claude-code", "codex")
START = datetime.now(timezone.utc)


def at(minutes: int) -> str:
    """Return an ISO time relative to the test run, which is when tests mount and save."""
    return (START + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class SaveAfterCompactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.logs = {
            "antigravity": self.tmp / "brain" / NATIVE_ID / ".system_generated" / "logs" / "transcript_full.jsonl",
            "claude-code": self.tmp / "claude" / "projects" / "work" / f"{NATIVE_ID}.jsonl",
            "codex": self.tmp / "codex" / "2026" / "12" / "25" / f"rollout-2026-12-25T10-00-00-{NATIVE_ID}.jsonl",
        }
        for log in self.logs.values():
            log.parent.mkdir(parents=True)
        self.enterContext(patch.dict(
            os.environ,
            XSESSION_HOME=str(self.tmp / "store"),
            ANTIGRAVITY_BRAIN_DIR=str(self.tmp / "brain"),
            CLAUDE_CONFIG_DIR=str(self.tmp / "claude"),
            CODEX_SESSIONS_DIR=str(self.tmp / "codex"),
        ))
        self.store = SessionStore()
        self.store.adapters_dir.mkdir(parents=True)
        self.hooks = {}
        for cli in CLIS:
            name = cli.replace("-", "_")
            shutil.copy2(XSESSION_ROOT / "adapters" / f"{name}.py", self.store.adapters_dir)
            spec = importlib.util.spec_from_file_location(f"save_hook_{name}", XSESSION_ROOT / "hooks" / f"{name}.py")
            self.hooks[cli] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.hooks[cli])

    def new_session(self, cli: str, native_id: str = NATIVE_ID) -> str:
        sid = self.store.create_session(f"{cli} session", cwd=str(self.tmp), cli=cli)["id"]
        bind_client(self.store, sid, cli, native_id)
        return sid

    def write_log(self, cli: str, *compactions: str, extra: list[dict] | None = None) -> None:
        if cli == "antigravity":
            rows = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": at(-60), "content": "Hi"}]
            rows += [
                {"step_index": index, "source": "SYSTEM", "type": "CHECKPOINT", "created_at": time, "content": "Summary"}
                for index, time in enumerate(compactions, 1)
            ]
        elif cli == "claude-code":
            rows = [{
                "type": "user", "uuid": "u0", "parentUuid": None, "sessionId": NATIVE_ID,
                "timestamp": at(-60), "message": {"role": "user", "content": "Hi"},
            }]
            rows += [
                {
                    "type": "system", "subtype": "compact_boundary", "uuid": f"c{index}", "parentUuid": None,
                    "sessionId": NATIVE_ID, "timestamp": time, "content": "Conversation compacted",
                }
                for index, time in enumerate(compactions)
            ]
        else:
            rows = [{"timestamp": at(-60), "ordinal": 0, "type": "session_meta", "payload": {"id": NATIVE_ID, "cwd": str(self.tmp)}}]
            rows += [
                {"timestamp": time, "ordinal": index, "type": "compacted", "payload": {"message": ""}}
                for index, time in enumerate(compactions, 1)
            ]
        rows += extra or []
        self.logs[cli].write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def stop(self, cli: str, **fields) -> dict:
        payload = {"cwd": str(self.tmp)}
        if cli == "antigravity":
            payload |= {
                "hookEventName": "Stop", "conversationId": NATIVE_ID, "transcriptPath": str(self.logs[cli]),
                "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
            }
        else:
            payload |= {
                "hook_event_name": "Stop", "session_id": NATIVE_ID, "transcript_path": str(self.logs[cli]),
                "stop_hook_active": False,
            }
        return self.hooks[cli].handle_payload(payload | fields)

    def save(self, sid: str, cli: str, body: str = "# Saved", **kwargs) -> dict:
        return self.store.save_session(
            sid, summary_text=body, cwd=str(self.tmp), cli=cli, native_id=NATIVE_ID, summary_only=True, **kwargs
        )

    def assert_requested(self, cli: str, response: dict) -> str:
        self.assertEqual(response.get("decision"), "continue" if cli == "antigravity" else "block")
        self.assertIn("xsession save", response["reason"])
        return response["reason"]

    def test_each_compaction_is_requested_once(self) -> None:
        for cli in CLIS:
            with self.subTest(cli=cli):
                sid = self.new_session(cli)
                self.write_log(cli)
                self.assertEqual(self.stop(cli), {})
                self.write_log(cli, at(5))
                reason = self.assert_requested(cli, self.stop(cli))
                self.assertIn(sid, reason)
                self.assertIn(f"--cli {cli} --native-id {NATIVE_ID}", reason)
                self.assertEqual(self.stop(cli), {})
                self.write_log(cli, at(5), at(10))
                self.assert_requested(cli, self.stop(cli))

    def test_compactions_before_a_save_or_the_first_mount_are_skipped(self) -> None:
        for cli in CLIS:
            with self.subTest(cli=cli):
                sid = self.new_session(cli)
                self.write_log(cli, at(-5))
                self.assertEqual(self.stop(cli), {})
                # Without the mount time, only the save can explain the silence.
                refs_path = self.store.root / "refs.json"
                refs = json.loads(refs_path.read_text(encoding="utf-8"))
                del refs["clients"][f"{cli}:{NATIVE_ID}"]["compaction_seen_at"]
                refs_path.write_text(json.dumps(refs), encoding="utf-8")
                self.save(sid, cli)
                self.assertEqual(self.stop(cli), {})

    def test_mounting_again_keeps_a_pending_request(self) -> None:
        for cli in CLIS:
            with self.subTest(cli=cli):
                sid = self.new_session(cli)
                self.write_log(cli, at(5))
                bind_client(self.store, sid, cli, NATIVE_ID)
                self.assert_requested(cli, self.stop(cli))
                bind_client(self.store, sid, cli, NATIVE_ID)
                self.assertEqual(self.stop(cli), {})

    def test_extended_interrupted_and_unmounted_turns_are_left_alone(self) -> None:
        for cli in CLIS:
            with self.subTest(cli=cli):
                self.new_session(cli)
                self.write_log(cli, at(5))
                if cli == "antigravity":
                    for fields in ({"continuationActive": True}, {"terminationReason": "USER_CANCELED"}):
                        self.assertEqual(self.stop(cli, **fields), {})
                else:
                    self.assertEqual(self.stop(cli, stop_hook_active=True), {})
                self.assert_requested(cli, self.stop(cli))
                self.write_log(cli, at(5), at(10))
                unmount_client(self.store, cli, NATIVE_ID)
                self.assertEqual(self.stop(cli), {})

    def test_request_gives_a_hash_that_the_next_save_accepts(self) -> None:
        cli = "claude-code"
        sid = self.new_session(cli)
        self.save(sid, cli, "# First")
        self.write_log(cli, at(5))
        reason = self.assert_requested(cli, self.stop(cli))
        self.assertIn(f"'{cli}:{NATIVE_ID}' section", reason)
        base_hash = reason.split("--base-hash ")[1].split(")")[0]
        slots = parse_summary_slots((self.store.session_dir(sid) / "summary.md").read_text(encoding="utf-8"))
        self.assertEqual(base_hash, sha256_text(slots[f"{cli}:{NATIVE_ID}"]["body"]))
        self.save(sid, cli, "# Second", base_hash=base_hash)
        self.assertIn("# Second", (self.store.session_dir(sid) / "summary.md").read_text(encoding="utf-8"))

    def test_old_format_summary_is_read_in_full_before_it_is_replaced(self) -> None:
        cli = "codex"
        sid = self.new_session(cli)
        summary = self.store.session_dir(sid) / "summary.md"
        summary.write_text("# Old summary\n", encoding="utf-8")
        self.write_log(cli, at(5))
        reason = self.assert_requested(cli, self.stop(cli))
        self.assertIn(f"First read all of {summary}", reason)
        self.assertIn(sha256_text("# Old summary\n"), reason)
        self.save(sid, cli, "# New", base_hash=reason.split("--base-hash ")[1].split(")")[0])

    def test_quoted_and_broken_records_are_not_compactions(self) -> None:
        # Tool arguments can hold the same keys and values as a real compaction record.
        quoted = {"antigravity": {"type": "CHECKPOINT"}, "claude-code": {"subtype": "compact_boundary"}, "codex": {"type": "compacted"}}
        rows = {
            "antigravity": {
                "step_index": 9, "type": "PLANNER_RESPONSE", "created_at": at(5), "content": "",
                "tool_calls": [{"name": "write", "args": quoted["antigravity"]}],
            },
            "claude-code": {
                "type": "assistant", "uuid": "u9", "parentUuid": "u0", "sessionId": NATIVE_ID, "timestamp": at(5),
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t1", "name": "Write", "input": quoted["claude-code"]},
                ]},
            },
            "codex": {"timestamp": at(5), "ordinal": 9, "type": "event_msg", "payload": quoted["codex"]},
        }
        for cli in CLIS:
            with self.subTest(cli=cli):
                self.new_session(cli)
                self.write_log(cli, extra=[rows[cli]])
                with self.logs[cli].open("a", encoding="utf-8") as fh:
                    fh.write('{"type":"CHECKPOINT","subtype":"compact_boundary","x":"compacted"\n')
                self.assertEqual(self.stop(cli), {})


if __name__ == "__main__":
    unittest.main()
