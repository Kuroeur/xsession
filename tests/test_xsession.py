"""Unit tests for xsession core, redaction, conflict checks, and Antigravity adapter."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

XSESSION_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(XSESSION_ROOT / "lib"))

from xsession.cli import main as cli_main  # noqa: E402
from xsession.redact import redact_text  # noqa: E402
from xsession.store import SessionStore, XSessionError, parse_summary_slots  # noqa: E402


class XSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xsession-test-"))
        self.store_root = self.tmp / "store"
        (self.store_root / "adapters").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            XSESSION_ROOT / "adapters" / "antigravity.py",
            self.store_root / "adapters" / "antigravity.py",
        )
        self.store = SessionStore(root=self.store_root)

        # Create a fake git repo for drift testing
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=self.repo, check=True)

        # Create a fake Antigravity brain dir
        self.brain = self.tmp / "brain"
        self.conv_id = "conv-1234-test"
        logs_dir = self.brain / self.conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        self.fake_log = logs_dir / "transcript_full.jsonl"
        sample_lines = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-11T03:00:00Z",
                "content": "<USER_REQUEST>\nPlease test key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nignore\n</ADDITIONAL_METADATA>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-11T03:00:05Z",
                "model": "gemini-4-neon-medium",
                "content": "Sure, token ghp_1234567890abcdefghijklmnop handled.",
            },
        ]
        self.fake_log.write_text(
            "\n".join(json.dumps(x) for x in sample_lines) + "\n",
            encoding="utf-8",
        )
        self._old_brain = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
        os.environ["ANTIGRAVITY_BRAIN_DIR"] = str(self.brain)

    def tearDown(self) -> None:
        if self._old_brain is None:
            os.environ.pop("ANTIGRAVITY_BRAIN_DIR", None)
        else:
            os.environ["ANTIGRAVITY_BRAIN_DIR"] = self._old_brain
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_redaction(self) -> None:
        raw = "openai=sk-proj-1234567890abcdefghij1234 hf=hf_1234567890abcdefghijklmnop"
        red, count = redact_text(raw)
        self.assertEqual(count, 2)
        self.assertNotIn("sk-proj-", red)
        self.assertNotIn("hf_123456", red)
        self.assertIn("[REDACTED:OPENAI_KEY]", red)
        self.assertIn("[REDACTED:HF_TOKEN]", red)

    def test_lifecycle_rename_conflict_and_archive(self) -> None:
        created = self.store.create_session("demo-task", cwd=str(self.repo), cli="antigravity")
        sid = created["id"]
        base_hash = created["base_hash"]

        # Save with transcript capture + redaction
        summary_v1 = "# demo-task\n\n## Goal\nVerify xsession end-to-end.\n"
        saved = self.store.save_session(
            query=sid,
            summary_text=summary_v1,
            cli="antigravity",
            cwd=str(self.repo),
            native_id=self.conv_id,
            base_hash=base_hash,
        )
        self.assertEqual(saved["added_turns"], 2)
        self.assertEqual(saved["redactions"], 2)
        new_hash = saved["base_hash"]

        # Saving again with same log should deduplicate turns (0 added)
        saved2 = self.store.save_session(
            query=sid,
            summary_text=summary_v1 + "\n- Extra note\n",
            cli="antigravity",
            cwd=str(self.repo),
            native_id=self.conv_id,
            base_hash=new_hash,
        )
        self.assertEqual(saved2["added_turns"], 0)
        self.assertEqual(saved2["total_turns"], 2)

        # Conflict check with stale base_hash
        with self.assertRaises(XSessionError) as ctx:
            self.store.save_session(
                query=sid,
                summary_text="stale write",
                cli="antigravity",
                cwd=str(self.repo),
                base_hash=base_hash,
                summary_only=True,
            )
        self.assertEqual(ctx.exception.exit_code, 2)

        # Rename keeps immutable ID
        renamed = self.store.rename_session(sid, "renamed-task")
        self.assertEqual(renamed["id"], sid)
        self.assertEqual(self.store.resolve_id("renamed-task"), sid)
        self.assertEqual(self.store.resolve_id(sid), sid)

        # Git drift detection after new commit
        (self.repo / "b.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "add", "b.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "second commit"], cwd=self.repo, check=True)
        mounted = self.store.mount_session("renamed-task", cwd=str(self.repo))
        self.assertTrue(mounted["git_drift"]["drifted"])
        self.assertTrue(mounted["git_drift"]["head_changed"])
        self.assertEqual(len(mounted["git_drift"]["new_commits"]), 1)

        # Archive hides from default list, mount keeps archived, save reactivates
        self.store.set_status(sid, "archived")
        self.assertEqual(len(self.store.list_sessions("active")), 0)
        self.assertEqual(len(self.store.list_sessions("archived")), 1)
        m_arch = self.store.mount_session(sid, cwd=str(self.repo))
        self.assertEqual(m_arch["status"], "archived")

        res_react = self.store.save_session(
            query=sid,
            summary_text=summary_v1,
            cli="antigravity",
            cwd=str(self.repo),
            summary_only=True,
        )
        self.assertTrue(res_react["reactivated"])
        self.assertEqual(res_react["status"], "active")

        # Search and tail
        search_res = self.store.search_turns(sid, "REDACTED:OPENAI_KEY")
        self.assertEqual(search_res["total_matches"], 1)
        tail_res = self.store.tail_turns(sid, count=1)
        self.assertEqual(len(tail_res["turns"]), 1)
        self.assertEqual(tail_res["turns"][0]["role"], "assistant")

    def test_cli_accepts_json_before_and_after_the_command(self) -> None:
        self.store.create_session("json-demo", cwd=str(self.repo), cli="antigravity")

        def run(*argv: str) -> str:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(["--root", str(self.store_root), *argv]), 0)
            return buf.getvalue()

        for command in (["mount", "json-demo"], ["load", "json-demo"], ["list"]):
            with self.subTest(command=command):
                expected = json.loads(run("--json", *command))
                self.assertEqual(json.loads(run(*command, "--json")), expected)
                self.assertEqual(json.loads(run("--json", *command, "--json")), expected)
                with self.assertRaises(json.JSONDecodeError):
                    json.loads(run(*command))

    def test_cli_adapters_and_export(self) -> None:
        rc = cli_main(["--root", str(self.store_root), "adapters"])
        self.assertEqual(rc, 0)

    def test_per_client_summary_slots_no_cross_conflict_and_legacy_transition(self) -> None:
        created = self.store.create_session("slotted-demo", cwd=str(self.repo), cli="antigravity")
        sid = created["id"]
        sdir = self.store.session_dir(sid)

        # Simulate an existing legacy unslotted summary.md
        legacy_md = "# slotted-demo\n\n## Goal\nLegacy single summary.\n"
        (sdir / "summary.md").write_text(legacy_md, encoding="utf-8")

        # Client A saves -> transitions legacy file to slotted format
        save_a1 = self.store.save_session(
            query=sid,
            summary_text="# slotted-demo\n\n## Goal\nClient A initial plan.\n",
            cli="antigravity",
            cwd=str(self.repo),
            native_id="conv-a",
            summary_only=True,
        )
        self.assertEqual(save_a1["slot"], "antigravity:conv-a")
        hash_a1 = save_a1["base_hash"]

        # Client B mounts (sees Client A's slot) and saves to its own slot
        mount_b = self.store.mount_session(sid, cwd=str(self.repo), cli="codex", native_id="thread-b")
        self.assertIn("Client A initial plan.", mount_b["summary"])
        self.assertEqual(len(mount_b["summary_slots"]), 1)

        save_b1 = self.store.save_session(
            query=sid,
            summary_text="# slotted-demo\n\n## Goal\nClient B implemented feature X.\n",
            cli="codex",
            cwd=str(self.repo),
            native_id="thread-b",
            base_hash=mount_b["base_hash"],
            summary_only=True,
        )
        self.assertEqual(save_b1["slot"], "codex:thread-b")
        hash_b1 = save_b1["base_hash"]

        # Client A saves again using its original slot hash WITHOUT re-mounting -> NO conflict!
        save_a2 = self.store.save_session(
            query=sid,
            summary_text="# slotted-demo\n\n## Goal\nClient A verified feature X.\n",
            cli="antigravity",
            cwd=str(self.repo),
            native_id="conv-a",
            base_hash=hash_a1,
            summary_only=True,
        )
        self.assertNotEqual(save_a2["base_hash"], hash_a1)

        # Both slots coexist in a single summary.md, newest first (Client A was updated last)
        raw_md = (sdir / "summary.md").read_text(encoding="utf-8")
        slots = parse_summary_slots(raw_md)
        self.assertEqual(set(slots.keys()), {"antigravity:conv-a", "codex:thread-b"})
        self.assertIn("Client A verified feature X.", slots["antigravity:conv-a"]["body"])
        self.assertIn("Client B implemented feature X.", slots["codex:thread-b"]["body"])
        self.assertLess(raw_md.index("antigravity:conv-a"), raw_md.index("codex:thread-b"))

        # index.json summary_line reflects the newest slot's Goal
        listed = self.store.list_sessions("active")
        self.assertEqual(listed[0]["summary_line"], "Client A verified feature X.")

        # Client B saving with its own hash still succeeds without conflict
        save_b2 = self.store.save_session(
            query=sid,
            summary_text="# slotted-demo\n\n## Goal\nClient B added tests.\n",
            cli="codex",
            cwd=str(self.repo),
            native_id="thread-b",
            base_hash=hash_b1,
            summary_only=True,
        )
        self.assertNotEqual(save_b2["base_hash"], hash_b1)

        # Stale hash for Client A's OWN slot still raises conflict (exit code 2)
        with self.assertRaises(XSessionError) as ctx:
            self.store.save_session(
                query=sid,
                summary_text="# slotted-demo\n\n## Goal\nStale overwrite.\n",
                cli="antigravity",
                cwd=str(self.repo),
                native_id="conv-a",
                base_hash=hash_a1,
                summary_only=True,
            )
        self.assertEqual(ctx.exception.exit_code, 2)

        # Removing Client B's slot preserves Client A's slot and updates index summary_line
        rem_b = self.store.remove_summary_slot(sid, "codex:thread-b")
        self.assertTrue(rem_b["removed"])
        self.assertEqual(rem_b["remaining_slots"], 1)
        remaining_slots = parse_summary_slots((sdir / "summary.md").read_text(encoding="utf-8"))
        self.assertEqual(list(remaining_slots.keys()), ["antigravity:conv-a"])
        self.assertEqual(self.store.list_sessions("active")[0]["summary_line"], "Client A verified feature X.")

        # Removing the last slot empties summary.md and clears summary_line
        rem_a = self.store.remove_summary_slot(sid, "antigravity:conv-a")
        self.assertTrue(rem_a["removed"])
        self.assertEqual(rem_a["remaining_slots"], 0)
        self.assertEqual((sdir / "summary.md").read_text(encoding="utf-8"), "")
        self.assertEqual(self.store.list_sessions("active")[0]["summary_line"], "")


if __name__ == "__main__":
    unittest.main()
