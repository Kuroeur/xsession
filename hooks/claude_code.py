#!/usr/bin/env python3
"""Pull xsession context before a Claude Code prompt and push turns at Stop."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def handle_payload(payload: dict) -> dict:
    """Dispatch a Claude Code lifecycle hook payload to xsession live sync."""
    event = payload.get("hook_event_name")
    native_id = payload.get("session_id")
    if event not in ("UserPromptSubmit", "Stop") or not isinstance(native_id, str):
        return {}
    native_id = native_id.strip()
    if not native_id:
        return {}

    from xsession.store import SessionStore
    from xsession.sync import pull_client, push_client, request_save_after_compaction

    store = SessionStore()
    if event == "Stop":
        # Claude Code can write its last message after this hook runs. The next push, or a
        # peer's pull, picks it up.
        push_client(
            store,
            cli="claude-code",
            native_id=native_id,
            cwd=payload.get("cwd") or None,
            log_path=payload.get("transcript_path") or None,
        )
        if payload.get("stop_hook_active"):
            return {}
        request = request_save_after_compaction(
            store,
            cli="claude-code",
            native_id=native_id,
            log_path=payload.get("transcript_path") or None,
        )
        return {"decision": "block", "reason": request} if request else {}

    result = pull_client(store, cli="claude-code", native_id=native_id)
    text = result.get("text")
    if not text:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": text,
        }
    }


def main() -> int:
    try:
        lib_dir = str(Path(__file__).resolve().parent.parent / "lib")
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)

        payload = json.load(sys.stdin)
        response = handle_payload(payload) if isinstance(payload, dict) else {}
        print(json.dumps(response))
    except Exception:
        # Fail open when a hook payload or xsession operation fails.
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
