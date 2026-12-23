"""Tests for Codex CLI rollout discovery and transcript capture."""

from __future__ import annotations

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

from xsession.adapter_base import discover_adapters
from xsession.store import SessionStore
from xsession.sync import bind_client, push_client

THREAD = "019b0000-0000-7000-8000-000000000001"
OTHER_THREAD = "019b0000-0000-7000-8000-000000000002"
THIRD_THREAD = "019b0000-0000-7000-8000-000000000003"
SEGMENT_2 = "019b0000-0000-7000-8000-000000000004"
SEGMENT_3 = "019b0000-0000-7000-8000-000000000005"
TIMESTAMP = "2026-12-11T03:00:00.123Z"


def record(kind, ordinal=None, **payload):
    row = {"timestamp": TIMESTAMP, "type": kind, "payload": payload}
    if ordinal is not None:
        row["ordinal"] = ordinal
    return row


def message(role, text, ordinal=None):
    block_type = "output_text" if role == "assistant" else "input_text"
    return record(
        "response_item", ordinal, type="message", role=role,
        content=[{"type": block_type, "text": text}],
    )


class CodexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xsession-codex-")))
        self.sessions = self.temp / "sessions"
        self.sessions.mkdir()
        self.cwd = self.temp / "workspace"
        self.cwd.mkdir()
        env = self.enterContext(patch.dict(os.environ, CODEX_SESSIONS_DIR=str(self.sessions)))
        for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_HOME"):
            env.pop(key, None)
        self.adapter = discover_adapters(XSESSION_ROOT / "adapters")["codex"]

    def write_rollout(self, thread, *rows, cwd=None, mtime=None, day=11, segment=None,
                      session_id=None, history_base=None):
        log_dir = self.sessions / "2026" / "12" / f"{day:02}"
        log_dir.mkdir(parents=True, exist_ok=True)
        suffix = f"_{segment}" if segment else ""
        path = log_dir / f"rollout-2026-12-{day:02}T03-00-00-{thread}{suffix}.jsonl"
        header = record("session_meta", 0, id=thread, cwd=str(cwd or self.cwd),
                        session_id=session_id or thread)
        header["timestamp"] = f"2026-12-{day:02}T03:00:00.000Z"
        if history_base:
            base_segment, end_ordinal = history_base
            header["ordinal"] = end_ordinal
            header["payload"]["history_base"] = {
                "thread_id": base_segment, "end_ordinal_exclusive": end_ordinal,
            }
        self.append_records(path, header, *rows)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def append_records(self, path, *rows):
        with path.open("a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    def test_explicit_id_precedes_environment_and_cwd(self):
        path = self.write_rollout(THREAD, cwd=self.temp / "different-workspace")
        self.write_rollout(OTHER_THREAD)
        with patch.dict(os.environ, CODEX_THREAD_ID=OTHER_THREAD):
            self.assertEqual(
                self.adapter.detect_log(str(self.cwd), THREAD), (path, THREAD, None),
            )
            self.assertEqual(
                self.adapter.detect_log(str(self.cwd), THREAD.upper()), (path, THREAD, None),
            )
            found, thread, error = self.adapter.detect_log(str(self.cwd), THIRD_THREAD)
        self.assertIsNone(found)
        self.assertIsNone(thread)
        self.assertIn("not found", error)

    def test_native_environment_ids(self):
        path = self.write_rollout(THREAD)
        other = self.write_rollout(OTHER_THREAD)
        with patch.dict(os.environ, CODEX_THREAD_ID=THREAD, CODEX_SESSION_ID=OTHER_THREAD):
            self.assertEqual(self.adapter.detect_log(""), (path, THREAD, None))
        with patch.dict(os.environ, CODEX_SESSION_ID=OTHER_THREAD):
            self.assertEqual(self.adapter.detect_log(""), (other, OTHER_THREAD, None))
        with patch.dict(os.environ, CODEX_THREAD_ID=THIRD_THREAD):
            self.assertIsNone(self.adapter.detect_log(str(self.cwd))[0])

    def test_sessions_directory_override_and_codex_home(self):
        path = self.write_rollout(THREAD)
        with patch.dict(os.environ, CODEX_HOME=str(self.temp / "invalid-home")):
            self.assertEqual(self.adapter.detect_log("", THREAD), (path, THREAD, None))
        with patch.dict(os.environ, CODEX_HOME=str(self.temp), CODEX_SESSIONS_DIR=""):
            self.assertEqual(self.adapter.detect_log("", THREAD), (path, THREAD, None))

    def test_heuristic_filters_by_cwd_and_uses_newest_mtime(self):
        path = self.write_rollout(THREAD, mtime=1_000)
        self.write_rollout(OTHER_THREAD, mtime=879)
        other_cwd = self.temp / "different-workspace"
        other = self.write_rollout(THIRD_THREAD, cwd=other_cwd, mtime=1_005)
        alias = self.temp / "workspace-link"
        alias.symlink_to(self.cwd, target_is_directory=True)
        self.assertEqual(self.adapter.detect_log(str(alias)), (path, THREAD, None))
        self.assertEqual(self.adapter.detect_log(str(other_cwd)), (other, THIRD_THREAD, None))
        self.assertIsNone(self.adapter.detect_log(str(self.temp / "unrelated"))[0])

    def test_heuristic_rejects_ambiguity_at_inclusive_boundary(self):
        self.write_rollout(THREAD, mtime=1_000)
        path = self.write_rollout(OTHER_THREAD, mtime=1_000)
        for mtime in (1_000, 1_120):
            with self.subTest(mtime=mtime):
                os.utime(path, (mtime, mtime))
                found, thread, error = self.adapter.detect_log(str(self.cwd))
                self.assertIsNone(found)
                self.assertIsNone(thread)
                self.assertIn("Multiple recently active Codex sessions found", error)
                self.assertIn("pass --native-id or --log-path", error)

    def test_detect_log_groups_segments_before_checking_distinct_threads(self):
        self.write_rollout(THREAD, mtime=1_000)
        latest = self.write_rollout(THREAD, day=12, segment=SEGMENT_2, mtime=1_001)
        other = self.write_rollout(OTHER_THREAD, mtime=880, session_id=THREAD)
        self.assertEqual(self.adapter.detect_log(str(self.cwd)), (latest, THREAD, None))
        self.assertEqual(self.adapter.detect_log("", THREAD), (latest, THREAD, None))
        with patch.dict(os.environ, CODEX_THREAD_ID=THREAD):
            self.assertEqual(self.adapter.detect_log(""), (latest, THREAD, None))
        os.utime(other, (1_001, 1_001))
        path, thread, error = self.adapter.detect_log(str(self.cwd))
        self.assertIsNone(path)
        self.assertIsNone(thread)
        self.assertIn("Multiple recently active Codex sessions found", error)
        self.assertIn(OTHER_THREAD, error)

    def test_heuristic_uses_workspace_of_latest_segment(self):
        self.write_rollout(THREAD, mtime=1_000)
        moved_cwd = self.temp / "different-workspace"
        latest = self.write_rollout(
            THREAD, day=12, segment=SEGMENT_2, mtime=1_002, cwd=moved_cwd,
        )
        other = self.write_rollout(OTHER_THREAD, mtime=1_001)
        self.assertEqual(self.adapter.detect_log(str(self.cwd)), (other, OTHER_THREAD, None))
        self.assertEqual(self.adapter.detect_log(str(moved_cwd)), (latest, THREAD, None))
        self.assertEqual(self.adapter.detect_log(str(self.cwd), THREAD), (latest, THREAD, None))

    def test_thread_is_detected_when_only_continuations_are_present(self):
        first = self.write_rollout(THREAD, message("user", "First", 3),
                                   segment=SEGMENT_2, mtime=1_000)
        second = self.write_rollout(THREAD, message("assistant", "Second", 3),
                                    day=12, segment=SEGMENT_3, mtime=1_001)
        self.assertEqual(self.adapter.detect_log("", THREAD), (second, THREAD, None))
        turns = self.adapter.parse_turns(first)
        self.assertEqual([turn["content"] for turn in turns], ["First", "Second"])
        self.assertEqual(len({turn["turn_id"] for turn in turns}), 2)

    def test_parse_rollovers_in_start_order_and_preserve_ids_on_append(self):
        first = self.write_rollout(
            THREAD, message("user", "One", 3), message("assistant", "Two"), mtime=1_000,
        )
        before = self.adapter.parse_turns(first)
        self.assertEqual([turn["turn_id"] for turn in before],
                         [f"codex:{THREAD}:3", f"codex:{THREAD}:line-3"])
        latest = self.write_rollout(
            THREAD, message("user", "Three", 3), message("assistant", "Four"),
            day=12, segment=SEGMENT_2, mtime=900,
        )
        turns = self.adapter.parse_turns(latest)
        self.assertEqual(turns, self.adapter.parse_turns(first, THREAD))
        self.assertEqual(turns[:2], before)
        self.assertEqual([turn["content"] for turn in turns], ["One", "Two", "Three", "Four"])
        self.assertEqual(len({turn["turn_id"] for turn in turns}), 4)
        self.append_records(latest, message("assistant", "Five", 4))
        grown = self.adapter.parse_turns(latest)
        self.assertEqual(grown[:-1], turns)
        self.assertEqual(grown[-1]["content"], "Five")

    def test_rewind_discards_superseded_turns_and_preserves_ids(self):
        first = self.write_rollout(
            THREAD, message("user", "One", 1), message("assistant", "Two", 2),
            message("user", "Discarded prompt", 3), message("assistant", "Discarded reply", 4),
        )
        before = self.adapter.parse_turns(first)
        self.assertEqual(len(before), 4)
        latest = self.write_rollout(
            THREAD, message("user", "Edited prompt", 4), message("assistant", "New reply", 5),
            day=12, segment=SEGMENT_2, history_base=(THREAD, 3),
        )
        turns = self.adapter.parse_turns(latest)
        self.assertEqual(turns, self.adapter.parse_turns(first, THREAD))
        self.assertEqual([turn["content"] for turn in turns],
                         ["One", "Two", "Edited prompt", "New reply"])
        self.assertEqual(turns[:2], before[:2])
        self.assertEqual([turn["turn_id"] for turn in turns[2:]],
                         [f"codex:{THREAD}:{SEGMENT_2}/{ordinal}" for ordinal in (4, 5)])

    def test_repeated_rewinds_follow_segment_chain(self):
        self.write_rollout(THREAD, message("user", "One", 1), message("user", "Discarded A", 2))
        self.write_rollout(THREAD, message("user", "Two", 3), message("user", "Discarded B", 4),
                           day=12, segment=SEGMENT_2, history_base=(THREAD, 2))
        latest = self.write_rollout(THREAD, message("user", "Three", 5),
                                    day=13, segment=SEGMENT_3, history_base=(SEGMENT_2, 4))
        self.assertEqual([turn["content"] for turn in self.adapter.parse_turns(latest)],
                         ["One", "Two", "Three"])

    def test_rewind_past_an_earlier_segment_drops_that_segment(self):
        self.write_rollout(THREAD, message("user", "One", 1), message("user", "Discarded A", 2),
                           message("user", "Discarded B", 3))
        self.write_rollout(THREAD, message("user", "Discarded C", 4),
                           day=12, segment=SEGMENT_2, history_base=(THREAD, 3))
        latest = self.write_rollout(THREAD, message("user", "Two", 3),
                                    day=13, segment=SEGMENT_3, history_base=(THREAD, 2))
        self.assertEqual([turn["content"] for turn in self.adapter.parse_turns(latest)],
                         ["One", "Two"])

    def test_rewind_with_missing_base_segment_keeps_earlier_history(self):
        self.write_rollout(THREAD, message("user", "One", 1), message("user", "Two", 2),
                           message("user", "Discarded", 9))
        latest = self.write_rollout(THREAD, message("user", "Three", 7),
                                    day=13, segment=SEGMENT_3, history_base=(SEGMENT_2, 6))
        self.assertEqual([turn["content"] for turn in self.adapter.parse_turns(latest)],
                         ["One", "Two", "Three"])

    def test_push_removes_rewound_turns_from_transcript(self):
        self.write_rollout(THREAD, message("user", "One", 1), message("user", "Discarded", 2))
        store_root = self.temp / "store"
        adapter_dir = store_root / "adapters"
        adapter_dir.mkdir(parents=True)
        shutil.copy2(XSESSION_ROOT / "adapters" / "codex.py", adapter_dir)
        store = SessionStore(root=store_root)
        session_id = store.create_session("codex-rewind", cwd=str(self.cwd), cli="codex")["id"]
        bind_client(store, session_id, "codex", THREAD)
        results = [push_client(store, "codex", THREAD)]
        self.write_rollout(THREAD, message("user", "Edited", 3),
                           day=12, segment=SEGMENT_2, history_base=(THREAD, 2))
        results += [push_client(store, "codex", THREAD) for _ in range(2)]
        self.assertEqual([(result["added"], result["rewound"]) for result in results],
                         [(2, 0), (1, 1), (0, 0)])
        _, _, turns = store.read_turns(session_id)
        self.assertEqual([turn["content"] for turn in turns if turn["role"] == "user"],
                         ["One", "Edited"])

    def test_parse_explicit_path_outside_configured_session_root(self):
        first = self.write_rollout(THREAD, message("user", "First", 1))
        second = self.write_rollout(THREAD, message("assistant", "Second", 1),
                                    day=12, segment=SEGMENT_2)
        with patch.dict(os.environ, CODEX_SESSIONS_DIR=str(self.temp / "elsewhere")):
            turns = self.adapter.parse_turns(first)
            self.assertEqual(turns, self.adapter.parse_turns(second))
        self.assertEqual([turn["content"] for turn in turns], ["First", "Second"])

    def test_normalizes_text_context_and_tool_records(self):
        path = self.write_rollout(
            THREAD,
            message("developer", "Keep the answer brief.", 1),
            record("event_msg", 2, type="user_message", message="Read the file."),
            message("user", "Read the file.", 3),
            record("turn_context", 4, model="test-model", cwd=str(self.cwd)),
            record("response_item", 5, type="function_call", name="read",
                   call_id="call_1", arguments='{"path":"notes.txt"}'),
            record("response_item", 6, type="function_call_output",
                   call_id="call_1", output="first output"),
            record("response_item", 7, type="custom_tool_call", name="exec",
                   call_id="call_2", input="run"),
            record("response_item", 8, type="custom_tool_call_output", call_id="call_2",
                   output=[{"type": "input_text", "text": "line 1"},
                           {"type": "input_image", "image_url": "ignored"},
                           {"type": "input_text", "text": "line 2"}]),
            record("event_msg", 9, type="agent_message", message="Done."),
            message("assistant", "Done.", 10),
        )
        turns = self.adapter.parse_turns(path)
        self.assertEqual(
            [turn["turn_id"] for turn in turns],
            [f"codex:{THREAD}:{ordinal}" for ordinal in (1, 3, 5, 6, 7, 8, 10)],
        )
        self.assertEqual([turn["role"] for turn in turns],
                         ["system", "user", "assistant", "tool", "assistant", "tool", "assistant"])
        self.assertEqual([turn["content"] for turn in turns],
                         ["Keep the answer brief.", "Read the file.", "", "first output",
                          "", "line 1\nline 2", "Done."])
        self.assertTrue(all(turn["ts"] == TIMESTAMP and turn["cli"] == "codex" for turn in turns))
        self.assertEqual(turns[2]["meta"]["tool_calls"], [{
            "type": "function_call", "name": "read", "call_id": "call_1",
            "arguments": '{"path":"notes.txt"}',
        }])
        self.assertEqual(turns[4]["meta"]["tool_calls"][0]["input"], "run")
        self.assertEqual(turns[3]["meta"]["call_id"], "call_1")
        self.assertEqual(turns[5]["meta"]["call_id"], "call_2")
        self.assertEqual(turns[6]["meta"], {"tool_calls": [], "model": "test-model"})

    def test_line_ids_stay_stable_when_older_rollout_grows(self):
        path = self.write_rollout(THREAD, message("user", "One"))
        with path.open("a", encoding="utf-8") as stream:
            stream.write('null\n{"type":')
        before = self.adapter.parse_turns(path)
        self.assertEqual([turn["turn_id"] for turn in before], [f"codex:{THREAD}:line-2"])
        with path.open("a", encoding="utf-8") as stream:
            stream.write('"event_msg","payload":{"type":"task_started"}}\n')
        self.append_records(path, message("assistant", "Two"))
        after = self.adapter.parse_turns(path)
        self.assertEqual(after[:-1], before)
        self.assertEqual(after[-1]["turn_id"], f"codex:{THREAD}:line-5")

    def test_save_session_deduplicates_after_append_and_explicit_log_path(self):
        path = self.write_rollout(THREAD, message("user", "Hello", 1))
        store_root = self.temp / "store"
        adapter_dir = store_root / "adapters"
        adapter_dir.mkdir(parents=True)
        shutil.copy2(XSESSION_ROOT / "adapters" / "codex.py", adapter_dir)
        store = SessionStore(root=store_root)
        created = store.create_session("codex-test", cwd=str(self.cwd), cli="codex")
        save_args = {
            "query": created["id"], "summary_text": "# Codex test",
            "cwd": str(self.cwd), "cli": "codex",
        }

        with patch.dict(os.environ, CODEX_THREAD_ID=THREAD):
            first = store.save_session(**save_args, base_hash=created["base_hash"])
        repeat = store.save_session(
            **save_args, log_path=str(path), base_hash=first["base_hash"],
        )
        self.append_records(path, message("assistant", "Hi!", 2))
        appended = store.save_session(
            **save_args, native_id=THREAD, base_hash=repeat["base_hash"],
        )
        continuation = self.write_rollout(THREAD, message("user", "Again", 1),
                                          day=12, segment=SEGMENT_2)
        resumed = store.save_session(
            **save_args, native_id=THREAD, base_hash=appended["base_hash"],
        )
        replay = store.save_session(
            **save_args, log_path=str(path), base_hash=resumed["base_hash"],
        )

        self.assertEqual(
            [result["added_turns"] for result in (first, repeat, appended, resumed, replay)],
            [1, 0, 1, 1, 0],
        )
        self.assertEqual(replay["total_turns"], 3)
        self.assertEqual(resumed["transcript_source"], str(continuation))
        _, _, turns = store.read_turns(created["id"])
        self.assertEqual([turn["content"] for turn in turns], ["Hello", "Hi!", "Again"])


if __name__ == "__main__":
    unittest.main()
