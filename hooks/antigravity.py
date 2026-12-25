#!/usr/bin/env python3
"""Antigravity CLI lifecycle hook for xsession live sync (PreInvocation=pull, Stop=push)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent.parent / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from xsession.store import SessionStore  # noqa: E402
from xsession.sync import pull_client, push_client, request_save_after_compaction  # noqa: E402


def handle_payload(payload: dict, store: SessionStore | None = None) -> dict:
    """Process an Antigravity hook stdin payload and return a protojson response dict."""
    event = str(payload.get("hookEventName", ""))
    conv_id = str(payload.get("conversationId", "") or "").strip()
    if not conv_id:
        return {}

    st = store or SessionStore()
    if event == "PreInvocation":
        res = pull_client(st, cli="antigravity", native_id=conv_id)
        text = str(res.get("text", "") or "").strip()
        if text:
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": text,
                        }
                    }
                ]
            }
        return {}

    if event == "Stop":
        cwd = str(payload.get("cwd", "") or "")
        transcript_path = str(payload.get("transcriptPath", "") or "")
        log_path = None
        if transcript_path:
            tp = Path(transcript_path).expanduser()
            full_sibling = tp.parent / "transcript_full.jsonl"
            if full_sibling.exists():
                log_path = str(full_sibling)
            elif tp.exists():
                log_path = str(tp)
        push_client(st, cli="antigravity", native_id=conv_id, cwd=cwd, log_path=log_path)
        # Only extend a turn that completed normally, and never one that a hook already extended.
        if payload.get("continuationActive") or payload.get("terminationReason") != "NO_TOOL_CALL":
            return {}
        request = request_save_after_compaction(
            st, cli="antigravity", native_id=conv_id, log_path=log_path
        )
        return {"decision": "continue", "reason": request} if request else {}

    return {}


def main() -> int:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
        response = handle_payload(payload)
        print(json.dumps(response, ensure_ascii=False))
    except Exception:
        # Fail open so a hook error never blocks the user's conversation.
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
