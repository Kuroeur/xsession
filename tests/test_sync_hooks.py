"""Unit tests for Git-style live sync (refs.json, push, pull, rewind, status, unmount) and Antigravity hook."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

XSESSION_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.cli import main as cli_main  # noqa: E402
from xsession.store import SessionStore, parse_summary_slots  # noqa: E402
from xsession.sync import (  # noqa: E402
    bind_client,
    client_status,
    pull_client,
    push_client,
    unmount_client,
)


def _load_agy_hook():
    spec = importlib.util.spec_from_file_location(
        "xsession_hook_antigravity",
        XSESSION_ROOT / "hooks" / "antigravity.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LiveSyncAndHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xsession-sync-test-"))
        self.store_root = self.tmp / "store"
        (self.store_root / "adapters").mkdir(parents=True)
        shutil.copy2(
            XSESSION_ROOT / "adapters" / "antigravity.py",
            self.store_root / "adapters" / "antigravity.py",
        )
        shutil.copy2(
            XSESSION_ROOT / "adapters" / "codex.py",
            self.store_root / "adapters" / "codex.py",
        )
        self.store = SessionStore(root=self.store_root)
        self.cwd = self.tmp / "workspace"
        self.cwd.mkdir()

        # Synthetic Antigravity brain dir
        self.brain = self.tmp / "brain"
        self.conv_id = "conv-agy-1"
        self.agy_log = self.brain / self.conv_id / ".system_generated" / "logs" / "transcript_full.jsonl"
        self.agy_log.parent.mkdir(parents=True)

        # Synthetic Codex sessions dir
        self.codex_sessions = self.tmp / "codex_sessions"
        self.codex_thread = "019b0000-0000-7000-8000-000000000099"
        self.codex_log = (
            self.codex_sessions / "2026" / "12" / "11" / f"rollout-2026-12-11T10-00-00-{self.codex_thread}.jsonl"
        )
        self.codex_log.parent.mkdir(parents=True)

        self.env_patch = patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_BRAIN_DIR": str(self.brain),
                "CODEX_SESSIONS_DIR": str(self.codex_sessions),
            },
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_agy_steps(self, steps: list[dict]) -> None:
        self.agy_log.write_text(
            "\n".join(json.dumps(s) for s in steps) + "\n",
            encoding="utf-8",
        )

    def _write_codex_rows(self, rows: list[dict]) -> None:
        header = {
            "timestamp": "2026-12-11T10:00:00Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {"id": self.codex_thread, "cwd": str(self.cwd)},
        }
        self.codex_log.write_text(
            "\n".join(json.dumps(r) for r in [header, *rows]) + "\n",
            encoding="utf-8",
        )

    def test_two_client_push_pull_and_tool_filtering(self) -> None:
        created = self.store.create_session("pair-session", cwd=str(self.cwd), cli="antigravity")
        sid = created["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", self.codex_thread)

        # Codex writes user + tool output + assistant
        self._write_codex_rows(
            [
                {
                    "timestamp": "2026-12-11T10:01:00Z",
                    "ordinal": 1,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Set batch size to 64"}],
                    },
                },
                {
                    "timestamp": "2026-12-11T10:01:02Z",
                    "ordinal": 2,
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "c1",
                        "output": "HUGE_RAW_TOOL_LOG_50KB",
                    },
                },
                {
                    "timestamp": "2026-12-11T10:01:05Z",
                    "ordinal": 3,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Updated batch size to 64 and tests pass."}],
                    },
                },
            ]
        )

        pushed = push_client(self.store, "codex", self.codex_thread, cwd=str(self.cwd))
        self.assertEqual(pushed["added"], 3)
        self.assertEqual(pushed["rewound"], 0)

        # Codex pulling should see nothing (own turns filtered out)
        codex_pull = pull_client(self.store, "codex", self.codex_thread)
        self.assertEqual(codex_pull["count"], 0)
        self.assertEqual(codex_pull["text"], "")

        # Status on Antigravity should show behind_lines == 3
        st = client_status(self.store, "antigravity", self.conv_id)
        self.assertTrue(st["mounted"])
        self.assertEqual(st["behind_lines"], 3)
        self.assertEqual(len(st["active_clients"]), 2)

        # Antigravity pulls: gets user + assistant, skips raw tool output (which still exists in transcript.jsonl)
        agy_pull = pull_client(self.store, "antigravity", self.conv_id)
        self.assertEqual(agy_pull["count"], 2)
        self.assertIn("[xsession pull | pair-session", agy_pull["text"])
        self.assertIn("Set batch size to 64", agy_pull["text"])
        self.assertIn("Updated batch size to 64", agy_pull["text"])
        self.assertNotIn("HUGE_RAW_TOOL_LOG_50KB", agy_pull["text"])

        # Raw tool output is still preserved losslessly on disk
        _, _, all_turns = self.store.read_turns(sid)
        self.assertTrue(any("HUGE_RAW_TOOL_LOG_50KB" in t.get("content", "") for t in all_turns))

        # Second pull on Antigravity returns empty
        agy_pull2 = pull_client(self.store, "antigravity", self.conv_id)
        self.assertEqual(agy_pull2["count"], 0)

        # Unmount detaches cleanly
        um = unmount_client(self.store, "antigravity", self.conv_id)
        self.assertTrue(um["unmounted"])
        self.assertFalse(client_status(self.store, "antigravity", self.conv_id)["mounted"])

    def test_rewind_truncation_and_peer_notice(self) -> None:
        created = self.store.create_session("rewind-session", cwd=str(self.cwd), cli="antigravity")
        sid = created["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", self.codex_thread)

        # Antigravity pushes 2 steps
        self._write_agy_steps(
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T10:00:00Z",
                    "content": "<USER_REQUEST>\nFirst prompt\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T10:00:05Z",
                    "content": "Wrong answer to be rewound",
                },
            ]
        )
        p1 = push_client(self.store, "antigravity", self.conv_id)
        self.assertEqual(p1["added"], 2)

        # Codex pulls and sees both
        c1 = pull_client(self.store, "codex", self.codex_thread)
        self.assertIn("Wrong answer to be rewound", c1["text"])

        # Antigravity rewinds step 1 and writes a corrected step 1
        self._write_agy_steps(
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T10:00:00Z",
                    "content": "<USER_REQUEST>\nFirst prompt\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T10:01:00Z",
                    "content": "Corrected answer after rewind",
                },
            ]
        )
        p2 = push_client(self.store, "antigravity", self.conv_id)
        self.assertEqual(p2["rewound"], 1)
        self.assertEqual(p2["added"], 1)

        # Disk transcript no longer contains the rewound wrong answer
        _, _, turns = self.store.read_turns(sid)
        self.assertFalse(any("Wrong answer to be rewound" in t.get("content", "") for t in turns))
        self.assertTrue(any("Corrected answer after rewind" in t.get("content", "") for t in turns))

        # Codex's next pull receives the rewind notice + corrected answer
        c2 = pull_client(self.store, "codex", self.codex_thread)
        self.assertIn("rewound 1 turn(s)", c2["text"])
        self.assertIn("Corrected answer after rewind", c2["text"])

    def test_antigravity_append_only_rewind_discards_old_branch(self) -> None:
        created = self.store.create_session("agy-append-rewind", cwd=str(self.cwd), cli="antigravity")
        sid = created["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)

        # Initial timeline: steps 0, 1, 2, 3
        initial_steps = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-12T16:00:00Z",
                "content": "<USER_REQUEST>\nBase prompt\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-12T16:11:00Z",
                "content": "<USER_REQUEST>\nOld rewound question\n</USER_REQUEST>",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-12T16:11:05Z",
                "content": "Old rewound reply",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-12T16:11:10Z",
                "content": "Old trailing step 3",
            },
        ]
        self._write_agy_steps(initial_steps)
        p1 = push_client(self.store, "antigravity", self.conv_id)
        self.assertEqual(p1["added"], 4)

        # Antigravity appends new steps 1 & 2 WITHOUT deleting old lines 1, 2, 3 from disk
        appended_after_rewind = initial_steps + [
            {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-12T16:18:00Z",
                "content": "<USER_REQUEST>\nNew replacement question\n</USER_REQUEST>",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-12T16:18:05Z",
                "content": "New replacement reply",
            },
        ]
        self._write_agy_steps(appended_after_rewind)
        p2 = push_client(self.store, "antigravity", self.conv_id)
        self.assertEqual(p2["rewound"], 3)
        self.assertEqual(p2["added"], 2)

        _, _, turns = self.store.read_turns(sid)
        contents = [t.get("content", "") for t in turns]
        self.assertIn("Base prompt", contents)
        self.assertIn("New replacement question", contents)
        self.assertIn("New replacement reply", contents)
        self.assertNotIn("Old rewound question", contents)
        self.assertNotIn("Old rewound reply", contents)
        self.assertNotIn("Old trailing step 3", contents)
        # Ensure step 1 & 2 appear only once (no duplicate turn_ids)
        tids = [t.get("turn_id") for t in turns if t.get("role") != "system"]
        self.assertEqual(len(tids), len(set(tids)))

    def test_pull_lazy_peer_sync_catches_aborted_turn_without_stop_push(self) -> None:
        created = self.store.create_session("lazy-peer", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", self.codex_thread)

        # Codex writes a user prompt + tool step (NO final assistant reply, NO Stop push!)
        self._write_codex_rows(
            [
                {
                    "timestamp": "2026-12-13T07:00:00Z",
                    "ordinal": 1,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Run long benchmark"}],
                    },
                },
                {
                    "timestamp": "2026-12-13T07:00:10Z",
                    "ordinal": 2,
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call_b1",
                        "output": "benchmark step 1 output",
                    },
                },
            ]
        )

        # Antigravity pulls directly without Codex ever calling push_client
        pulled = pull_client(self.store, "antigravity", self.conv_id)
        self.assertIn("Run long benchmark", pulled["text"])
        self.assertIn("codex recorded 1 tool step(s) without a final reply yet", pulled["text"])
        # Raw tool output is captured in transcript.jsonl on disk
        _, _, all_turns = self.store.read_turns(sid)
        self.assertEqual(len(all_turns), 2)
        self.assertTrue(any("benchmark step 1 output" in t.get("content", "") for t in all_turns))

        # Codex's own head_line was NOT falsely advanced past future AGY turns
        self.assertEqual(client_status(self.store, "codex", self.codex_thread)["head_line"], 0)

        # Second pull with unchanged Codex log returns empty (mtime:size skip)
        pulled2 = pull_client(self.store, "antigravity", self.conv_id)
        self.assertEqual(pulled2["count"], 0)
        self.assertEqual(pulled2["text"], "")

    def test_pull_max_chars_truncation(self) -> None:
        created = self.store.create_session("cap-session", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        bind_client(self.store, sid, "codex", self.codex_thread)
        bind_client(self.store, sid, "antigravity", self.conv_id)

        self._write_codex_rows(
            [
                {
                    "timestamp": "2026-12-11T10:01:00Z",
                    "ordinal": 1,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "OLD_" + ("A" * 500)}],
                    },
                },
                {
                    "timestamp": "2026-12-11T10:02:00Z",
                    "ordinal": 2,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "NEW_SHORT_REPLY"}],
                    },
                },
            ]
        )
        push_client(self.store, "codex", self.codex_thread)
        pulled = pull_client(self.store, "antigravity", self.conv_id, max_chars=260)
        self.assertTrue(pulled["truncated"])
        self.assertIn("NEW_SHORT_REPLY", pulled["text"])
        self.assertIn("older synced turns omitted", pulled["text"])

    def test_antigravity_hook_contract(self) -> None:
        hook_mod = _load_agy_hook()
        # Unmounted conversation returns {}
        self.assertEqual(
            hook_mod.handle_payload(
                {"hookEventName": "PreInvocation", "conversationId": "unmounted-conv"},
                store=self.store,
            ),
            {},
        )

        # Mount both clients
        created = self.store.create_session("hook-session", cwd=str(self.cwd), cli="antigravity")
        sid = created["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", self.codex_thread)

        # Antigravity Stop hook pushes its transcript
        self._write_agy_steps(
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T10:00:00Z",
                    "content": "<USER_REQUEST>\nHello from AGY\n</USER_REQUEST>",
                }
            ]
        )
        stop_resp = hook_mod.handle_payload(
            {
                "hookEventName": "Stop",
                "conversationId": self.conv_id,
                "cwd": str(self.cwd),
                "transcriptPath": str(self.agy_log),
            },
            store=self.store,
        )
        self.assertEqual(stop_resp, {})

        # Codex pushes a reply; Antigravity PreInvocation hook injects it
        self._write_codex_rows(
            [
                {
                    "timestamp": "2026-12-11T10:05:00Z",
                    "ordinal": 1,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Reply from Codex"}],
                    },
                }
            ]
        )
        push_client(self.store, "codex", self.codex_thread)

        pre_resp = hook_mod.handle_payload(
            {"hookEventName": "PreInvocation", "conversationId": self.conv_id},
            store=self.store,
        )
        self.assertIn("injectSteps", pre_resp)
        injected = pre_resp["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Reply from Codex", injected)

    def test_unmount_removes_summary_slot_and_mount_returns_unsaved_turns(self) -> None:
        created = self.store.create_session("handoff-session", cwd=str(self.cwd), cli="antigravity")
        sid = created["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", self.codex_thread)

        # Antigravity writes turn 1 and saves (records summary_saved_at_line = 2)
        self._write_agy_steps(
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-25T08:00:00Z",
                    "content": "<USER_REQUEST>\nInitial AGY question\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-25T08:00:05Z",
                    "content": "Initial AGY answer",
                },
            ]
        )
        saved_agy = self.store.save_session(
            query=sid,
            summary_text="# handoff-session\n\n## Goal\nAGY summary at line 2.\n",
            cli="antigravity",
            cwd=str(self.cwd),
            native_id=self.conv_id,
        )
        self.assertEqual(saved_agy["summary_saved_at_line"], 2)

        # Up-to-date mount returns no unsaved turns
        fresh_mount = self.store.mount_session(sid, cwd=str(self.cwd), cli="claude-code", native_id="cc-new")
        self.assertEqual(fresh_mount["unsaved_turns"]["count"], 0)
        self.assertEqual(fresh_mount["unsaved_turns"]["text"], "")

        # Codex writes additional turns WITHOUT saving (not even pushed yet)
        self._write_codex_rows(
            [
                {
                    "timestamp": "2026-12-25T08:10:00Z",
                    "ordinal": 1,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Unsaved Codex task"}],
                    },
                },
                {
                    "timestamp": "2026-12-25T08:10:02Z",
                    "ordinal": 2,
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "c_raw",
                        "output": "NOISY_TOOL_OUTPUT_SKIP",
                    },
                },
                {
                    "timestamp": "2026-12-25T08:10:05Z",
                    "ordinal": 3,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Finished unsaved Codex work"}],
                    },
                },
            ]
        )

        # New client mounts via CLI: lazily syncs Codex first AND receives unsaved turns
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--root",
                    str(self.store_root),
                    "mount",
                    sid,
                    "--cli",
                    "claude-code",
                    "--native-id",
                    "cc-new",
                    "--cwd",
                    str(self.cwd),
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        mounted_json = json.loads(buf.getvalue())
        unsaved = mounted_json["unsaved_turns"]
        self.assertEqual(unsaved["since_line"], 2)
        self.assertEqual(unsaved["total_lines"], 5)
        self.assertEqual(unsaved["count"], 2)
        self.assertIn("Unsaved Codex task", unsaved["text"])
        self.assertIn("Finished unsaved Codex work", unsaved["text"])
        self.assertNotIn("NOISY_TOOL_OUTPUT_SKIP", unsaved["text"])
        # Because mount already bound cc-new at head_line=5, immediate pull returns empty (no duplication)
        self.assertEqual(pull_client(self.store, "claude-code", "cc-new")["count"], 0)

        # Same client (codex) re-mounting does NOT get its own unsaved turns echoed back
        codex_remount = self.store.mount_session(
            sid, cwd=str(self.cwd), cli="codex", native_id=self.codex_thread
        )
        self.assertEqual(codex_remount["unsaved_turns"]["count"], 0)
        self.assertEqual(codex_remount["unsaved_turns"]["text"], "")

        # Human-readable CLI mount output shows both summary slot and Recent Unsaved Turns section
        text_buf = io.StringIO()
        with redirect_stdout(text_buf):
            rc_text = cli_main(
                [
                    "--root",
                    str(self.store_root),
                    "mount",
                    sid,
                    "--cli",
                    "claude-code",
                    "--native-id",
                    "cc-preview",
                    "--cwd",
                    str(self.cwd),
                ]
            )
        self.assertEqual(rc_text, 0)
        mount_text = text_buf.getvalue()
        self.assertIn("Session Slot", mount_text)
        self.assertIn("=== Recent Unsaved Turns (since last save, lines 3-5) ===", mount_text)
        self.assertIn("Finished unsaved Codex work", mount_text)
        unmount_client(self.store, "claude-code", "cc-preview")

        # Codex saves its own slot at line 5 -> both AGY and Codex slots exist
        self.store.save_session(
            query=sid,
            summary_text="# handoff-session\n\n## Goal\nCodex summary at line 5.\n",
            cli="codex",
            cwd=str(self.cwd),
            native_id=self.codex_thread,
        )
        summary_path = self.store.session_dir(sid) / "summary.md"
        self.assertEqual(
            set(parse_summary_slots(summary_path.read_text(encoding="utf-8")).keys()),
            {f"antigravity:{self.conv_id}", f"codex:{self.codex_thread}"},
        )

        # Unmounting Codex removes BOTH its ref and its summary slot, rolling summary_saved_at_line back to AGY's line 2
        um_codex = unmount_client(self.store, "codex", self.codex_thread)
        self.assertTrue(um_codex["unmounted"])
        self.assertTrue(um_codex["summary_slot_removed"])
        self.assertEqual(um_codex["remaining_summary_slots"], 1)
        self.assertEqual(
            list(parse_summary_slots(summary_path.read_text(encoding="utf-8")).keys()),
            [f"antigravity:{self.conv_id}"],
        )
        # Another brand-new client mounting now sees AGY's slot AND Codex's lines 3..5 as unsaved!
        mount_after_codex_um = self.store.mount_session(
            sid, cwd=str(self.cwd), cli="claude-code", native_id="cc-third"
        )
        self.assertEqual(mount_after_codex_um["unsaved_turns"]["since_line"], 2)
        self.assertIn("Finished unsaved Codex work", mount_after_codex_um["unsaved_turns"]["text"])

        # Unmounting the last client with a summary slot (AGY) empties summary.md and resets saved_at_line=0,
        # while transcript.jsonl remains intact and feeds a subsequent mount.
        um_agy = unmount_client(self.store, "antigravity", self.conv_id)
        self.assertTrue(um_agy["unmounted"])
        self.assertTrue(um_agy["summary_slot_removed"])
        self.assertEqual(um_agy["remaining_summary_slots"], 0)
        self.assertEqual(summary_path.read_text(encoding="utf-8"), "")
        mount_after_all_um = self.store.mount_session(
            sid, cwd=str(self.cwd), cli="claude-code", native_id="cc-fourth"
        )
        self.assertEqual(mount_after_all_um["unsaved_turns"]["since_line"], 0)
        self.assertIn("Initial AGY question", mount_after_all_um["unsaved_turns"]["text"])
        self.assertIn("Finished unsaved Codex work", mount_after_all_um["unsaved_turns"]["text"])

    def _add_turns(self, sid: str, client: str, *contents: str, ts: str = "2026-12-25T08:00:00Z") -> None:
        """Append synthetic user turns for one client directly to transcript.jsonl."""
        path = self.store.session_dir(sid) / "transcript.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            for content in contents:
                fh.write(json.dumps({
                    "turn_id": f"{client}:{content}",
                    "ts": ts,
                    "cli": client.split(":")[0],
                    "client": client,
                    "role": "user",
                    "content": content,
                    "meta": {},
                }) + "\n")

    def _save(self, sid: str, client: str, body: str = "Summary") -> dict:
        cli, native_id = client.split(":")
        return self.store.save_session(
            sid, body, cli=cli, cwd=str(self.cwd), native_id=native_id, summary_only=True
        )

    def _unsaved(self, sid: str, client: str = "claude-code:new") -> dict:
        cli, native_id = client.split(":")
        mounted = self.store.mount_session(sid, cwd=str(self.cwd), cli=cli, native_id=native_id)
        return mounted["unsaved_turns"]

    def test_mount_compares_each_turn_with_its_own_clients_save(self) -> None:
        sid = self.store.create_session("three-clis", cwd=str(self.cwd), cli="codex")["id"]
        for client in ("codex:c", "antigravity:a", "claude-code:k"):
            bind_client(self.store, sid, *client.split(":"))
        self._add_turns(sid, "codex:c", "codex-saved")
        self._save(sid, "codex:c")
        self._add_turns(sid, "antigravity:a", "agy-never-saved")
        self._add_turns(sid, "codex:c", "codex-after-its-save")
        self._add_turns(sid, "antigravity:delegate-1", "old-delegate")
        self._add_turns(sid, "codex:retired", "old-unmounted")
        self._add_turns(sid, "claude-code:k", "claude-saved")
        self._save(sid, "claude-code:k")

        # Claude Code's later save must not hide what the other two never saved, and turns
        # without a mounted owner stay covered by the latest save.
        unsaved = self._unsaved(sid)
        self.assertEqual(
            unsaved["text"], "USER (antigravity): agy-never-saved\n\nUSER (codex): codex-after-its-save"
        )
        self.assertEqual(unsaved["since_line"], 1)
        self.assertEqual(
            self._unsaved(sid, "antigravity:a")["text"], "USER (codex): codex-after-its-save"
        )

        self._add_turns(sid, "antigravity:delegate-2", "new-delegate")
        self.assertIn("new-delegate", self._unsaved(sid)["text"])
        self._save(sid, "codex:c")
        self._save(sid, "antigravity:a")
        self.assertEqual((self._unsaved(sid)["count"], self._unsaved(sid)["behind_lines"]), (0, 0))

    def test_mount_after_format_transition_keeps_old_summary_coverage(self) -> None:
        for has_saved_line in (False, True):
            with self.subTest(has_saved_line=has_saved_line):
                name = f"transition-{has_saved_line}"
                sid = self.store.create_session(name, cwd=str(self.cwd), cli="codex")["id"]
                sdir = self.store.session_dir(sid)
                for client in ("codex:c", "antigravity:a"):
                    bind_client(self.store, sid, *client.split(":"))
                self._add_turns(sid, "codex:c", "covered-by-old-summary", ts="2026-12-19T12:00:00Z")
                self._add_turns(sid, "codex:c", "after-old-summary", ts="2026-12-21T12:00:00Z")
                (sdir / "summary.md").write_text("# Old\n\n## Goal\nOld format.\n", encoding="utf-8")
                os.utime(sdir / "summary.md", (1797724800, 1797724800))  # 2026-12-20T00:00:00Z
                meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
                del meta["summary_saved_at_line"]
                if has_saved_line:
                    meta["summary_saved_at_line"] = 1
                (sdir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

                self._save(sid, "antigravity:a")
                self.assertEqual(self._unsaved(sid)["text"], "USER (codex): after-old-summary")

    def test_rewind_moves_every_saved_line(self) -> None:
        sid = self.store.create_session("rewind-saves", cwd=str(self.cwd), cli="codex")["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", "c")

        def steps(*contents: str) -> None:
            self._write_agy_steps([
                {
                    "step_index": index,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": f"2026-12-25T08:00:0{index}Z",
                    "content": content,
                }
                for index, content in enumerate(contents)
            ])

        steps("agy-kept", "agy-rewound-1", "agy-rewound-2")
        push_client(self.store, "antigravity", self.conv_id)
        self._add_turns(sid, "codex:c", "codex-saved")
        self._save(sid, "codex:c", "Codex body")
        self._add_turns(sid, "codex:c", "codex-unsaved-1", "codex-unsaved-2")
        self._save(sid, f"antigravity:{self.conv_id}", "Antigravity body")

        steps("agy-kept")
        self.assertEqual(push_client(self.store, "antigravity", self.conv_id)["rewound"], 2)
        summary = (self.store.session_dir(sid) / "summary.md").read_text(encoding="utf-8")
        slots = parse_summary_slots(summary)
        self.assertEqual(slots["codex:c"]["saved_at_line"], 2)
        self.assertEqual(slots[f"antigravity:{self.conv_id}"]["saved_at_line"], 4)
        self.assertEqual(slots["codex:c"]["body"], "Codex body")
        text = self._unsaved(sid)["text"]
        self.assertNotIn("codex-saved", text)
        self.assertIn("codex-unsaved-1", text)
        self.assertIn("codex-unsaved-2", text)

    def test_rewind_keeps_unread_turns_for_a_peer_that_is_behind(self) -> None:
        sid = self.store.create_session("rewind-behind", cwd=str(self.cwd), cli="codex")["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)

        def steps(count: int) -> None:
            self._write_agy_steps([
                {
                    "step_index": index,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": f"2026-12-25T08:00:0{index}Z",
                    "content": f"agy-{index}",
                }
                for index in range(count)
            ])

        steps(3)
        push_client(self.store, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", "c")  # Codex has read three lines.
        bind_client(self.store, sid, "claude-code", "k")
        self._add_turns(sid, "claude-code:k", "unread-1", "unread-2", "unread-3")

        steps(1)
        self.assertEqual(push_client(self.store, "antigravity", self.conv_id)["rewound"], 2)
        pulled = pull_client(self.store, "codex", "c")
        self.assertEqual(pulled["count"], 4)
        for expected in ("unread-1", "unread-2", "unread-3", "rewound 2 turn(s)"):
            self.assertIn(expected, pulled["text"])
        self.assertNotIn("agy-0", pulled["text"])

    def _agy_replies(self, *contents: str) -> None:
        self._write_agy_steps([
            {
                "step_index": index,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": f"2026-12-25T08:00:0{index}Z",
                "content": content,
            }
            for index, content in enumerate(contents)
        ])
        push_client(self.store, "antigravity", self.conv_id)

    def test_push_keeps_turns_that_a_peer_added_in_the_meantime(self) -> None:
        sid = self.store.create_session("both-working", cwd=str(self.cwd), cli="codex")["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", "c")

        # Codex finishes while Antigravity is still working on its own reply.
        self._add_turns(sid, "codex:c", "codex-result")
        self._agy_replies("agy-result")
        self.assertEqual(client_status(self.store, "antigravity", self.conv_id)["behind_lines"], 1)

        pulled = pull_client(self.store, "antigravity", self.conv_id)["text"]
        self.assertIn("codex-result", pulled)
        self.assertNotIn("agy-result", pulled)
        self.assertFalse(pull_client(self.store, "antigravity", self.conv_id)["text"])

        # Its own later replies are never unread for it.
        self._agy_replies("agy-result", "agy-result-2")
        self.assertEqual(client_status(self.store, "antigravity", self.conv_id)["behind_lines"], 0)
        self.assertFalse(pull_client(self.store, "antigravity", self.conv_id)["text"])

    def test_own_rewind_keeps_turns_that_a_peer_added_in_the_meantime(self) -> None:
        sid = self.store.create_session("rewind-while-behind", cwd=str(self.cwd), cli="codex")["id"]
        bind_client(self.store, sid, "antigravity", self.conv_id)
        bind_client(self.store, sid, "codex", "c")
        self._agy_replies("agy-kept", "agy-rewound-1", "agy-rewound-2")
        self.assertFalse(pull_client(self.store, "antigravity", self.conv_id)["text"])

        self._add_turns(sid, "codex:c", "codex-unread-1", "codex-unread-2")
        self._agy_replies("agy-kept", "agy-new")
        pulled = pull_client(self.store, "antigravity", self.conv_id)["text"]
        self.assertIn("codex-unread-1", pulled)
        self.assertIn("codex-unread-2", pulled)
        self.assertNotIn("agy-", pulled)
        self.assertNotIn("rewound", pulled)
        self.assertFalse(pull_client(self.store, "antigravity", self.conv_id)["text"])

    def test_trimmed_pull_points_to_the_summary_that_covers_omitted_turns(self) -> None:
        sid = self.store.create_session("pointer", cwd=str(self.cwd), cli="codex")["id"]
        for client in ("codex:c", "antigravity:a", "claude-code:k"):
            bind_client(self.store, sid, *client.split(":"))
        pointer = "saved its summary"

        def pull(max_chars: int = 250) -> str:
            return pull_client(self.store, "claude-code", "k", max_chars=max_chars)["text"]

        # Trimmed without a newer save, and saved without trimming: nothing to point to.
        self._add_turns(sid, "codex:c", "codex-long-1 " + "A" * 300, "codex-last-1")
        text = pull()
        self.assertIn("older synced turns omitted", text)
        self.assertNotIn(pointer, text)
        self._add_turns(sid, "codex:c", "codex-short")
        self._save(sid, "codex:c")
        self.assertNotIn(pointer, pull())

        # Codex saved after the omitted turn. Antigravity saved too, but nothing of it was omitted.
        self._add_turns(sid, "codex:c", "codex-long-2 " + "A" * 300)
        self._save(sid, "codex:c")
        self._add_turns(sid, "antigravity:a", "agy-last")
        self._save(sid, "antigravity:a")
        text = pull()
        self.assertNotIn("codex-long-2", text)
        self.assertIn("USER (antigravity): agy-last", text)
        self.assertEqual(text.count(pointer), 1)
        self.assertIn("'codex:c'", text)
        self.assertIn(str(self.store.session_dir(sid) / "summary.md"), text)
        self.assertEqual(pull(), "")

        # A save from before the omitted turns does not cover them.
        self._add_turns(sid, "codex:c", "codex-long-3 " + "A" * 300, "codex-last-3")
        self.assertNotIn(pointer, pull())

    def test_mount_legacy_session_without_saved_line_uses_summary_mtime(self) -> None:
        created = self.store.create_session("legacy-mtime", cwd=str(self.cwd), cli="codex")
        sid = created["id"]
        sdir = self.store.session_dir(sid)

        # Write a legacy summary.md dated 2026-12-20T00:00:00Z and strip summary_saved_at_line from meta.json
        summary_path = sdir / "summary.md"
        summary_path.write_text("# legacy-mtime\n\n## Goal\nOld legacy summary.\n", encoding="utf-8")
        ts_2026_12_20 = 1797724800  # 2026-12-20T00:00:00Z
        os.utime(summary_path, (ts_2026_12_20, ts_2026_12_20))
        meta_path = sdir / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.pop("summary_saved_at_line", None)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        # Write one older turn (before summary mtime) and one newer turn (after summary mtime)
        tpath = sdir / "transcript.jsonl"
        tpath.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "turn_id": "codex:t1:1",
                            "ts": "2026-12-19T12:00:00.000Z",
                            "cli": "codex",
                            "client": "codex:t1",
                            "role": "user",
                            "content": "Already summarized earlier turn",
                        }
                    ),
                    json.dumps(
                        {
                            "turn_id": "codex:t1:2",
                            "ts": "2026-12-20T00:00:00.500Z",
                            "cli": "codex",
                            "client": "codex:t1",
                            "role": "assistant",
                            "content": "Newer subsecond unsaved turn",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        mounted = self.store.mount_session(sid, cwd=str(self.cwd), cli="antigravity", native_id="agy-new")
        self.assertEqual(mounted["unsaved_turns"]["since_line"], 1)
        self.assertNotIn("Already summarized earlier turn", mounted["unsaved_turns"]["text"])
        self.assertIn("Newer subsecond unsaved turn", mounted["unsaved_turns"]["text"])


if __name__ == "__main__":
    unittest.main()
