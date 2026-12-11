"""Antigravity CLI native transcript adapter for xsession."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

CLI_NAME = "antigravity"
DESCRIPTION = "Antigravity CLI native transcript adapter (transcript_full.jsonl / transcript.jsonl)"

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
_AMBIGUITY_WINDOW_SECONDS = 120


def _brain_dir() -> Path:
    override = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".gemini" / "antigravity-cli" / "brain").resolve()


def _preferred_log_for_conv(conv_dir: Path) -> Path | None:
    logs_dir = conv_dir / ".system_generated" / "logs"
    full_log = logs_dir / "transcript_full.jsonl"
    if full_log.exists():
        return full_log
    compact_log = logs_dir / "transcript.jsonl"
    if compact_log.exists():
        return compact_log
    return None


def detect_log(
    cwd: str,
    native_session_id: str | None = None,
) -> tuple[Path | None, str | None, str | None]:
    """Locate the Antigravity native transcript file.

    Returns (log_path, native_id, error_message).
    """
    _ = cwd  # Antigravity stores conversations flat by conversation-id.
    brain = _brain_dir()
    conv_id = native_session_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")

    if conv_id:
        log_file = _preferred_log_for_conv(brain / conv_id)
        if log_file is not None:
            return log_file, conv_id, None
        return None, None, f"Transcript not found for Antigravity conversation '{conv_id}' under {brain}"

    if not brain.exists():
        return None, None, f"Antigravity brain directory not found: {brain}"

    candidates: list[tuple[float, str, Path]] = []
    for child in brain.iterdir():
        if not child.is_dir():
            continue
        log_file = _preferred_log_for_conv(child)
        if log_file is None:
            continue
        try:
            mtime = log_file.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, child.name, log_file))

    if not candidates:
        return None, None, f"No Antigravity transcripts found under {brain}"

    candidates.sort(key=lambda item: item[0], reverse=True)
    if len(candidates) >= 2:
        now = time.time()
        first_mtime, first_id, _ = candidates[0]
        second_mtime, second_id, _ = candidates[1]
        if (now - second_mtime) <= _AMBIGUITY_WINDOW_SECONDS and (first_mtime - second_mtime) <= _AMBIGUITY_WINDOW_SECONDS:
            return (
                None,
                None,
                f"Multiple recently active Antigravity conversations ({first_id}, {second_id}); "
                "pass --native-id <conversation-id>",
            )

    _, chosen_id, chosen_path = candidates[0]
    return chosen_path, chosen_id, None


def _clean_user_content(raw: str) -> str:
    match = _USER_REQ_RE.search(raw)
    if match:
        return match.group(1).strip()
    return raw.strip()


def parse_turns(log_path: Path, native_id: str | None = None) -> list[dict[str, Any]]:
    """Parse Antigravity transcript JSONL into normalized xsession turns."""
    conv_id = native_id or log_path.parent.parent.parent.name
    turns: list[dict[str, Any]] = []

    with log_path.open("r", encoding="utf-8") as fh:
        for line_idx, raw_line in enumerate(fh):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            step_idx = rec.get("step_index", line_idx)
            source = str(rec.get("source", ""))
            rtype = str(rec.get("type", ""))
            ts = str(rec.get("created_at", ""))
            raw_content = str(rec.get("content", "") or "")
            tool_calls = rec.get("tool_calls") or []
            model = rec.get("model")

            meta: dict[str, Any] = {"type": rtype, "source": source}
            if model:
                meta["model"] = model
            if tool_calls:
                meta["tool_calls"] = tool_calls

            if rtype == "USER_INPUT" or source == "USER_EXPLICIT":
                role = "user"
                content = _clean_user_content(raw_content)
            elif rtype == "PLANNER_RESPONSE":
                role = "assistant"
                content = raw_content.strip()
                if not content and not tool_calls:
                    continue
            elif rtype == "GENERIC":
                role = "tool"
                content = raw_content.strip()
            elif rtype == "SYSTEM_MESSAGE" or source == "SYSTEM":
                role = "system"
                content = raw_content.strip()
            else:
                role = "system"
                content = raw_content.strip()

            turns.append(
                {
                    "turn_id": f"antigravity:{conv_id}:{step_idx}",
                    "ts": ts,
                    "cli": CLI_NAME,
                    "role": role,
                    "content": content,
                    "meta": meta,
                }
            )

    return turns
