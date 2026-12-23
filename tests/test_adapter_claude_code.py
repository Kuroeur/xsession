"""Tests for Claude Code session discovery and transcript capture."""

from __future__ import annotations

import json
import os
import re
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

SESSION = "5e550000-0000-4000-8000-000000000001"
OTHER_SESSION = "5e550000-0000-4000-8000-000000000002"
THIRD_SESSION = "5e550000-0000-4000-8000-000000000003"
TIMESTAMP = "2026-12-23T03:00:00.123Z"


def user(uuid, content, **extra):
    return {"type": "user", "uuid": uuid, "message": {"role": "user", "content": content}, **extra}


def assistant(uuid, *blocks, model="test-model", **extra):
    message = {"role": "assistant", "model": model, "content": list(blocks)}
    return {"type": "assistant", "uuid": uuid, "message": message, **extra}


def text(value):
    return {"type": "text", "text": value}


def tool_use(call_id, name="Bash"):
    return {"type": "tool_use", "id": call_id, "name": name, "input": {"command": "ls"}}


def tool_result(uuid, call_id, content, parent):
    block = {"type": "tool_result", "tool_use_id": call_id, "content": content}
    return user(uuid, [block], parentUuid=parent)


def queued(uuid, prompt, kind="human", mode="prompt", **extra):
    return {"type": "attachment", "uuid": uuid, **extra, "attachment": {
        "type": "queued_command", "prompt": prompt, "commandMode": mode, "origin": {"kind": kind},
    }}


def compact_boundary(uuid, logical_parent):
    return {"type": "system", "subtype": "compact_boundary", "uuid": uuid, "parentUuid": None,
            "logicalParentUuid": logical_parent, "content": "Conversation compacted"}


def contents(turns):
    return [turn["content"] for turn in turns]


class ClaudeCodeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(
            tempfile.TemporaryDirectory(prefix="xsession-claude-"))).resolve()
        self.projects = self.temp / "projects"
        self.projects.mkdir()
        self.cwd = self.temp / "workspace"
        self.cwd.mkdir()
        env = self.enterContext(patch.dict(os.environ, CLAUDE_PROJECTS_DIR=str(self.projects)))
        for key in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR"):
            env.pop(key, None)
        self.adapter = discover_adapters(XSESSION_ROOT / "adapters")["claude-code"]

    def write_log(self, session, *records, cwd=None, project=None, mtime=None):
        """Append records, linking each to the previous one unless it names a parent."""
        cwd = str(cwd or self.cwd)
        directory = self.projects / (project or re.sub(r"[^A-Za-z0-9]", "-", cwd))
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{session}.jsonl"
        parent = None
        if path.exists():
            parent = json.loads(path.read_text(encoding="utf-8").splitlines()[-1]).get("uuid")
        with path.open("a", encoding="utf-8") as stream:
            for record in records or (user("root", "Hello"),):
                row = {"parentUuid": parent, "isSidechain": False, "cwd": cwd,
                       "sessionId": session, "timestamp": TIMESTAMP, **record}
                stream.write(json.dumps(row) + "\n")
                parent = row.get("uuid", parent)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def make_store(self):
        store_root = self.temp / "store"
        (store_root / "adapters").mkdir(parents=True)
        shutil.copy2(XSESSION_ROOT / "adapters" / "claude_code.py", store_root / "adapters")
        return SessionStore(root=store_root)

    # detect_log

    def test_explicit_id_precedes_environment_and_cwd(self):
        path = self.write_log(SESSION, cwd=self.temp / "elsewhere")
        other = self.write_log(OTHER_SESSION)
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=OTHER_SESSION):
            self.assertEqual(self.adapter.detect_log(str(self.cwd), SESSION), (path, SESSION, None))
            self.assertEqual(self.adapter.detect_log("", SESSION.upper()), (path, SESSION, None))
            self.assertEqual(self.adapter.detect_log(""), (other, OTHER_SESSION, None))
            found, session, error = self.adapter.detect_log(str(self.cwd), THIRD_SESSION)
        self.assertIsNone(found)
        self.assertIsNone(session)
        self.assertIn("not found", error)

    def test_unknown_environment_id_does_not_fall_back_to_another_session(self):
        self.write_log(SESSION)
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=THIRD_SESSION):
            self.assertIsNone(self.adapter.detect_log(str(self.cwd))[0])

    def test_config_dir_and_missing_root(self):
        path = self.write_log(SESSION)
        with patch.dict(os.environ, CLAUDE_PROJECTS_DIR="", CLAUDE_CONFIG_DIR=str(self.temp)):
            self.assertEqual(self.adapter.detect_log("", SESSION), (path, SESSION, None))
        with patch.dict(os.environ, CLAUDE_PROJECTS_DIR=str(self.temp / "missing")):
            self.assertIn("directory not found", self.adapter.detect_log("")[2])

    def test_heuristic_filters_by_cwd_and_uses_newest_mtime(self):
        path = self.write_log(SESSION, mtime=1_000)
        self.write_log(OTHER_SESSION, mtime=879)
        self.write_log(THIRD_SESSION, cwd=self.temp / "elsewhere", mtime=1_005)
        alias = self.temp / "workspace-link"
        alias.symlink_to(self.cwd, target_is_directory=True)
        self.assertEqual(self.adapter.detect_log(str(self.cwd)), (path, SESSION, None))
        self.assertEqual(self.adapter.detect_log(str(alias)), (path, SESSION, None))
        self.assertIsNone(self.adapter.detect_log(str(self.temp / "unrelated"))[0])

    def test_heuristic_separates_directories_with_the_same_encoded_name(self):
        dashed = self.write_log(SESSION, cwd=self.temp / "a-b", mtime=1_000)
        nested = self.write_log(OTHER_SESSION, cwd=self.temp / "a" / "b", mtime=1_001)
        self.assertEqual(dashed.parent, nested.parent)
        self.assertEqual(self.adapter.detect_log(str(self.temp / "a-b")), (dashed, SESSION, None))
        self.assertEqual(self.adapter.detect_log(str(self.temp / "a" / "b")),
                         (nested, OTHER_SESSION, None))

    def test_heuristic_matches_truncated_project_names(self):
        cwd = self.temp / ("x" * 120) / ("y" * 120)
        encoded = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        path = self.write_log(SESSION, cwd=cwd, project=f"{encoded[:200]}-1a2b3c")
        self.assertEqual(self.adapter.detect_log(str(cwd)), (path, SESSION, None))

    def test_heuristic_rejects_ambiguity_at_inclusive_boundary(self):
        self.write_log(SESSION, mtime=1_000)
        path = self.write_log(OTHER_SESSION, mtime=1_000)
        for mtime in (1_000, 1_120):
            with self.subTest(mtime=mtime):
                os.utime(path, (mtime, mtime))
                found, session, error = self.adapter.detect_log(str(self.cwd))
                self.assertIsNone(found)
                self.assertIsNone(session)
                self.assertIn("Multiple recently active Claude Code sessions found", error)
                self.assertIn("pass --native-id or --log-path", error)

    def test_subagent_and_unrelated_files_are_not_sessions(self):
        path = self.write_log(SESSION, mtime=1_000)
        subagents = path.parent / SESSION / "subagents"
        subagents.mkdir(parents=True)
        for extra in (subagents / "agent-a1.jsonl", path.parent / "agent-b2.jsonl"):
            shutil.copy(path, extra)
            os.utime(extra, (1_001, 1_001))
        self.assertEqual(self.adapter.detect_log(str(self.cwd)), (path, SESSION, None))

    def test_same_session_in_two_projects_is_grouped_and_merged(self):
        old = self.write_log(SESSION, user("u1", "One"), assistant("a1", text("Two")), mtime=1_000)
        moved_cwd = self.temp / "moved"
        new = self.write_log(SESSION, user("u2", "Three", parentUuid="a1"),
                             cwd=moved_cwd, mtime=1_001)
        self.assertEqual(self.adapter.detect_log(str(moved_cwd)), (new, SESSION, None))
        self.assertEqual(self.adapter.detect_log("", SESSION), (new, SESSION, None))
        turns = self.adapter.parse_turns(new)
        self.assertEqual(contents(turns), ["One", "Two", "Three"])
        self.assertEqual(turns, self.adapter.parse_turns(old))

    # parse_turns

    def test_normalizes_messages_tools_and_metadata(self):
        path = self.write_log(
            SESSION,
            {"type": "permission-mode", "permissionMode": "default"},
            user("u1", "Read the file.", origin={"kind": "human"}),
            {"type": "attachment", "uuid": "x1", "attachment": {"type": "environment"}},
            assistant("a1", {"type": "thinking", "thinking": "private"}),
            assistant("a2", text("Reading.")),
            assistant("a3", tool_use("call_1", "Read")),
            tool_result("r1", "call_1", [text("line 1"), {"type": "image"}, text("line 2")], "a3"),
            user("u2", [text("See this"), {"type": "image", "source": {}}]),
            assistant("a4", text("Done.")),
        )
        turns = self.adapter.parse_turns(path)
        self.assertEqual([turn["turn_id"] for turn in turns],
                         [f"claude-code:{SESSION}:{uuid}"
                          for uuid in ("u1", "a2", "a3", "r1", "u2", "a4")])
        self.assertEqual([turn["role"] for turn in turns],
                         ["user", "assistant", "assistant", "tool", "user", "assistant"])
        self.assertEqual(contents(turns), ["Read the file.", "Reading.", "",
                                           "line 1\n[image]\nline 2", "See this\n[image]", "Done."])
        self.assertTrue(all(
            turn["ts"] == TIMESTAMP and turn["cli"] == "claude-code" for turn in turns))
        self.assertEqual(turns[2]["meta"], {"model": "test-model", "tool_calls": [{
            "type": "tool_use", "id": "call_1", "name": "Read", "input": {"command": "ls"}}]})
        self.assertEqual(turns[3]["meta"], {"tool_calls": [], "call_id": "call_1"})

    def test_separates_typed_prompts_from_generated_records(self):
        path = self.write_log(
            SESSION,
            user("m1", "<local-command-caveat>Caveat</local-command-caveat>", isMeta=True),
            user("c1", "<command-name>/xsession</command-name>\n"
                       "<command-message>xsession</command-message>\n"
                       "<command-args>mount demo</command-args>"),
            user("o1", "<local-command-stdout>Mounted</local-command-stdout>"),
            user("n1", "Task finished", origin={"kind": "task-notification"}),
            queued("q1", "Typed while busy"),
            queued("q2", [text("Queued block")]),
            queued("q3", "Background done", kind="task-notification", mode="task-notification"),
            assistant("e1", text("API Error"), model="<synthetic>"),
        )
        turns = self.adapter.parse_turns(path)
        self.assertEqual([turn["role"] for turn in turns],
                         ["system", "user", "system", "system", "user", "user", "system", "system"])
        self.assertEqual([turn["content"] for turn in turns if turn["role"] == "user"],
                         ["/xsession mount demo", "Typed while busy", "Queued block"])

    def test_parallel_tool_results_are_kept_while_a_turn_is_running(self):
        path = self.write_log(
            SESSION, user("u1", "Go"),
            assistant("a1", tool_use("call_1")), assistant("a2", tool_use("call_2")),
            tool_result("r1", "call_1", "first", "a1"),
        )
        running = self.adapter.parse_turns(path)
        self.assertEqual([turn["turn_id"].rsplit(":", 1)[1] for turn in running],
                         ["u1", "a1", "a2", "r1"])
        self.write_log(SESSION, tool_result("r2", "call_2", "second", "a2"),
                       assistant("a3", text("Done.")))
        finished = self.adapter.parse_turns(path)
        self.assertEqual(finished[:4], running)
        self.assertEqual(contents(finished[4:]), ["second", "Done."])

    def test_rewind_discards_the_abandoned_branch(self):
        path = self.write_log(
            SESSION, user("u1", "One"), assistant("a1", text("Two")),
            {"type": "attachment", "uuid": "x1", "attachment": {"type": "prompt_snapshot"}},
            user("u2", "Discarded prompt"), assistant("a2", tool_use("call_1")),
            tool_result("r1", "call_1", "Discarded result", "a2"),
            assistant("a3", text("Discarded reply")),
        )
        before = self.adapter.parse_turns(path)
        self.assertEqual(len(before), 6)
        self.write_log(SESSION, user("u3", "Edited", parentUuid="a1"), assistant("a4", text("New")))
        after = self.adapter.parse_turns(path)
        self.assertEqual(contents(after), ["One", "Two", "Edited", "New"])
        self.assertEqual(after[:2], before[:2])

    def test_rewind_to_the_first_prompt_starts_over(self):
        path = self.write_log(SESSION, user("u1", "Discarded"), assistant("a1", text("Discarded")),
                              user("u2", "Fresh start", parentUuid=None))
        self.assertEqual(contents(self.adapter.parse_turns(path)), ["Fresh start"])

    def test_compaction_keeps_the_full_history(self):
        path = self.write_log(
            SESSION, user("u1", "One"), assistant("a1", text("Two")),
            user("u2", "Discarded"), user("u3", "Three", parentUuid="a1"),
            compact_boundary("b1", "u3"),
            user("s1", "Summary of the session", isCompactSummary=True),
            user("u4", "Four"),
        )
        turns = self.adapter.parse_turns(path)
        self.assertEqual(contents(turns), ["One", "Two", "Three", "Conversation compacted",
                                           "Summary of the session", "Four"])
        self.assertEqual([turn["role"] for turn in turns],
                         ["user", "assistant", "user", "system", "system", "user"])

    def test_rewind_past_a_compaction_discards_it(self):
        path = self.write_log(
            SESSION, user("u1", "One"), assistant("a1", text("Two")), compact_boundary("b1", "a1"),
            user("s1", "Discarded summary", isCompactSummary=True), user("u2", "Discarded"),
            user("u3", "Three", parentUuid="a1"),
        )
        self.assertEqual(contents(self.adapter.parse_turns(path)), ["One", "Two", "Three"])

    def test_missing_parent_continues_from_the_previous_record(self):
        path = self.write_log(SESSION, user("u1", "One"),
                              assistant("a1", text("Two"), parentUuid="missing"),
                              compact_boundary("b1", None), user("u2", "Three"))
        self.assertEqual(contents(self.adapter.parse_turns(path)),
                         ["One", "Two", "Conversation compacted", "Three"])

    def test_repeated_record_after_compaction_does_not_hide_history(self):
        kept = assistant("a1", text("Two"))
        path = self.write_log(SESSION, user("u1", "One"), kept, compact_boundary("b1", "a1"),
                              user("s1", "Summary", isCompactSummary=True), kept,
                              user("u2", "Three"))
        self.assertEqual(contents(self.adapter.parse_turns(path)),
                         ["One", "Two", "Conversation compacted", "Summary", "Three"])

    def test_sidechains_are_skipped_except_in_a_subagent_log(self):
        path = self.write_log(SESSION, user("u1", "One"),
                              assistant("s1", text("Subagent"), isSidechain=True),
                              assistant("a1", text("Two"), parentUuid="u1"))
        self.assertEqual(contents(self.adapter.parse_turns(path)), ["One", "Two"])
        subagent = self.write_log("agent-a1", user("p1", "Task", isSidechain=True),
                                  assistant("s1", text("Subagent"), isSidechain=True))
        self.assertEqual(contents(self.adapter.parse_turns(subagent)), ["Task", "Subagent"])

    def test_partial_last_line_is_ignored_until_complete(self):
        path = self.write_log(SESSION, user("u1", "One"))
        before = self.adapter.parse_turns(path)
        row = json.dumps({**assistant("a1", text("Two")), "parentUuid": "u1"})
        with path.open("a", encoding="utf-8") as stream:
            stream.write(row[:40])
        self.assertEqual(self.adapter.parse_turns(path), before)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(row[40:] + "\n")
        self.assertEqual(contents(self.adapter.parse_turns(path)), ["One", "Two"])

    # Store integration

    def test_save_session_deduplicates_after_append(self):
        path = self.write_log(SESSION, user("u1", "Hello"))
        store = self.make_store()
        created = store.create_session("claude-test", cwd=str(self.cwd), cli="claude-code")
        args = {"query": created["id"], "summary_text": "# Claude test",
                "cwd": str(self.cwd), "cli": "claude-code"}
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=SESSION):
            first = store.save_session(**args, base_hash=created["base_hash"])
        repeat = store.save_session(**args, log_path=str(path), base_hash=first["base_hash"])
        self.write_log(SESSION, assistant("a1", text("Hi!")))
        appended = store.save_session(**args, native_id=SESSION, base_hash=repeat["base_hash"])
        self.assertEqual([result["added_turns"] for result in (first, repeat, appended)], [1, 0, 1])
        self.assertEqual(appended["transcript_source"], str(path))
        self.assertEqual(contents(store.read_turns(created["id"])[2]), ["Hello", "Hi!"])

    def test_push_removes_rewound_turns_from_transcript(self):
        self.write_log(SESSION, user("u1", "One"), user("u2", "Discarded"))
        store = self.make_store()
        session_id = store.create_session(
            "claude-rewind", cwd=str(self.cwd), cli="claude-code")["id"]
        bind_client(store, session_id, "claude-code", SESSION)
        results = [push_client(store, "claude-code", SESSION)]
        self.write_log(SESSION, user("u3", "Edited", parentUuid="u1"))
        results += [push_client(store, "claude-code", SESSION) for _ in range(2)]
        self.assertEqual([(result["added"], result["rewound"]) for result in results],
                         [(2, 0), (1, 1), (0, 0)])
        self.assertEqual([turn["content"] for turn in store.read_turns(session_id)[2]
                          if turn["role"] == "user"], ["One", "Edited"])


class ModelsAndQuotaTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(
            tempfile.TemporaryDirectory(prefix="xsession-claude-usage-")))
        self.catalogs = self.temp / "cache" / "model-catalog"
        self.catalogs.mkdir(parents=True)
        self.stub = self.temp / "claude stub"
        env = self.enterContext(patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(self.temp), "CLAUDE_BIN": str(self.stub),
        }))
        env.pop("ANTHROPIC_MODEL", None)
        self.adapter = discover_adapters(XSESSION_ROOT / "adapters")["claude-code"]

    def write_catalog(self, name, models, mtime=1000):
        path = self.catalogs / name
        path.write_text(json.dumps({"catalog": {"config": {"models": models}}}), encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def quota(self, *events, stderr="", exit_code=0):
        output = "".join(json.dumps(event) + "\n" for event in events)
        self.stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(self.temp / 'args.json')!r}).write_text(json.dumps(sys.argv[1:]))\n"
            f"print({output!r})\n"
            f"print({stderr!r}, file=sys.stderr)\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        self.stub.chmod(0o755)
        return self.adapter.get_quota()

    def test_models_come_from_the_newest_catalog(self):
        (self.temp / "settings.json").write_text('{"model": "opus"}', encoding="utf-8")
        self.write_catalog("old-account-cc.json", [{"id": "old-model"}])
        newest = self.write_catalog("account-cc.json", [
            {"id": "model-a", "name": "Model A", "badge": {"message": "New"}},
            {"id": "model-b", "name": "Model B", "billing": "usage_credits",
             "badge": {"message": "Requires usage credits"}},
            {"id": "model-c"},
            {"id": "model-a", "name": "Duplicate"},
            {"id": "retired", "name": "Retired", "disabled": True},
            "malformed", {"name": "No ID"},
        ], mtime=2000)
        self.write_catalog("account-cc.badges.json", [{"id": "badge-only"}], mtime=3000)
        self.assertEqual(self.adapter.list_models(), {
            "models": [
                {"id": "model-a", "name": "Model A"},
                {"id": "model-b", "name": "Model B - Requires usage credits"},
                {"id": "model-c", "name": "model-c"},
            ],
            "default": "opus",
            "source": str(newest),
        })
        with patch.dict(os.environ, ANTHROPIC_MODEL="model-b"):
            self.assertEqual(self.adapter.list_models()["default"], "model-b")

    def test_models_report_a_missing_or_unreadable_catalog(self):
        for content in (None, "not json", "[]", '{"catalog": {}}'):
            with self.subTest(content=content):
                if content is not None:
                    (self.catalogs / "account-cc.json").write_text(content, encoding="utf-8")
                result = self.adapter.list_models()
                self.assertEqual((result["models"], result["default"]), ([], ""))
                self.assertIn("No readable Claude Code model catalog", result["error"])

    def test_quota_reports_plan_and_scoped_limits(self):
        result = self.quota({"type": "system", "subtype": "init"}, {
            "type": "assistant",
            "usage_report": {"rate_limits": {"limits": [
                {"kind": "session", "percent": 11, "scope": None,
                 "resets_at": "2999-12-23T16:40:00+09:00"},
                {"kind": "weekly_all", "percent": 97.55, "scope": None,
                 "resets_at": "2001-01-01T00:00:00+00:00"},
                {"kind": "weekly_scoped", "percent": 120, "resets_at": None,
                 "scope": {"model": {"id": None, "display_name": "Model A"}, "surface": None}},
                {"kind": "weekly_scoped", "percent": None, "scope": None}, "malformed",
            ]}},
        }, {"type": "result", "result": "Current session: 11% used"})
        self.assertEqual(result, {
            "groups": [
                {"name": "claude-code", "windows": [
                    {"window": "5h", "remaining_pct": 89.0,
                     "reset_at": "2999-12-23T07:40:00Z", "reset_passed": False},
                    {"window": "weekly", "remaining_pct": 2.5,
                     "reset_at": "2001-01-01T00:00:00Z", "reset_passed": True},
                ]},
                {"name": "Model A", "windows": [
                    {"window": "weekly", "remaining_pct": 0.0,
                     "reset_at": "", "reset_passed": False},
                ]},
            ],
            "source": f"{self.stub} --print /usage",
        })
        args = json.loads((self.temp / "args.json").read_text(encoding="utf-8"))
        self.assertEqual(args[-1], "/usage")
        self.assertIn("--no-session-persistence", args)

    def test_quota_failures_return_a_diagnostic(self):
        failed = self.quota({"type": "result", "is_error": True, "result": "Not logged in"})
        self.assertEqual((failed["groups"], failed["error"]), ([], "Not logged in"))
        self.assertEqual(self.quota(stderr="bad option", exit_code=1)["error"], "bad option")
        no_plan = self.quota({"type": "assistant", "usage_report": {"rate_limits": None}})
        self.assertIn("no plan limits", no_plan["error"])
        self.stub.unlink()
        self.assertIn(str(self.stub), self.adapter.get_quota()["error"])


if __name__ == "__main__":
    unittest.main()
