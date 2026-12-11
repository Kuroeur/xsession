"""Codex CLI native rollout adapter for xsession."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Generator
from contextlib import closing
from pathlib import Path
from typing import Any

CLI_NAME = "codex"
DESCRIPTION = "Codex CLI native transcript adapter (rollout JSONL)"

_THREAD_SUFFIX = re.compile(r"-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$", re.I)
_AMBIGUITY_WINDOW_SECONDS = 120
_MESSAGE_ROLES = {
    "user": "user",
    "assistant": "assistant",
    "developer": "system",
    "system": "system",
    "tool": "tool",
}
_TOOL_CALL_TYPES = {
    "function_call",
    "custom_tool_call",
    "local_shell_call",
    "web_search_call",
    "image_generation_call",
}
_TOOL_OUTPUT_TYPES = {"function_call_output", "custom_tool_call_output"}


def _sessions_dir() -> Path:
    override = os.environ.get("CODEX_SESSIONS_DIR")
    if override:
        return Path(override).expanduser().resolve()
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return (codex_home / "sessions").resolve()


def _filename_thread_id(path: Path) -> str | None:
    match = _THREAD_SUFFIX.search(path.stem)
    return match[1].lower() if match else None


def _records(log_path: Path) -> Generator[tuple[int, dict[str, Any], dict[str, Any]], None, None]:
    with log_path.open("rb") as stream:
        for line_number, line in enumerate(stream, start=1):
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict) and isinstance(payload := record.get("payload"), dict):
                yield line_number, record, payload


def _session_meta(log_path: Path) -> dict[str, Any]:
    # Codex writes the session header as the first record in a rollout.
    with closing(_records(log_path)) as records:
        first = next(records, None)
    if first is not None and first[1].get("type") == "session_meta":
        return first[2]
    return {}


def detect_log(
    cwd: str,
    native_session_id: str | None = None,
) -> tuple[Path | None, str | None, str | None]:
    """Locate the active Codex rollout and return its thread ID."""
    root = _sessions_dir()
    if not root.is_dir():
        return None, None, f"Codex sessions directory not found: {root}"

    thread_id = (
        native_session_id
        or os.environ.get("CODEX_THREAD_ID")
        or os.environ.get("CODEX_SESSION_ID")
    )
    if thread_id:
        thread_id = thread_id.lower()
        matches = [
            path for path in root.rglob("rollout-*.jsonl")
            if _filename_thread_id(path) == thread_id and path.is_file()
        ]
        if len(matches) == 1:
            return matches[0], thread_id, None
        if matches:
            return None, None, f"Multiple Codex rollouts found for thread '{thread_id}'; pass --log-path"
        return None, None, f"Codex rollout not found for thread '{thread_id}' under {root}"

    wanted_cwd = Path(cwd).expanduser().resolve() if cwd else None
    candidates: list[tuple[float, Path, str]] = []
    for path in root.rglob("rollout-*.jsonl"):
        try:
            header = _session_meta(path)
            if not header:
                continue
            log_cwd = header.get("cwd")
            if wanted_cwd is not None and (
                not isinstance(log_cwd, str)
                or not log_cwd
                or Path(log_cwd).resolve() != wanted_cwd
            ):
                continue
            native_id = header.get("id") or _filename_thread_id(path)
            if isinstance(native_id, str) and native_id:
                candidates.append((path.stat().st_mtime, path, native_id))
        except (OSError, RuntimeError, ValueError):
            continue

    if not candidates:
        location = f" for cwd '{wanted_cwd}'" if wanted_cwd is not None else ""
        return None, None, f"No Codex rollouts found{location} under {root}"

    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    newest_mtime, newest_path, newest_id = candidates[0]
    if (
        len(candidates) > 1
        and newest_mtime - candidates[1][0] <= _AMBIGUITY_WINDOW_SECONDS
    ):
        second_id = candidates[1][2]
        return (
            None,
            None,
            f"Multiple recently active Codex sessions found ({newest_id}, {second_id}); "
            "pass --native-id or --log-path",
        )
    return newest_path, newest_id, None


def _text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return ""


def parse_turns(log_path: Path, native_id: str | None = None) -> list[dict[str, Any]]:
    """Normalize Codex response items into xsession transcript turns."""
    thread_id = native_id
    model = None
    turns: list[dict[str, Any]] = []
    for line_number, record, payload in _records(log_path):
        record_type = record.get("type")
        if record_type == "session_meta" and thread_id is None:
            header_id = payload.get("id")
            if isinstance(header_id, str) and header_id:
                thread_id = header_id
        if record_type == "turn_context":
            model = payload.get("model")
        # Event messages can mirror response items. Read the response items once.
        if record_type != "response_item":
            continue

        item_type = payload.get("type")
        if not isinstance(item_type, str):
            continue
        meta: dict[str, Any] = {"tool_calls": []}
        if item_type == "message":
            native_role = payload.get("role")
            role = _MESSAGE_ROLES.get(native_role) if isinstance(native_role, str) else None
            content = _text_content(payload.get("content"))
            if role is None or not content:
                continue
        elif item_type in _TOOL_CALL_TYPES:
            role, content = "assistant", ""
            meta["tool_calls"] = [{
                key: payload[key]
                for key in (
                    "type", "id", "call_id", "name", "namespace",
                    "arguments", "input", "action", "status",
                )
                if key in payload
            }]
        elif item_type in _TOOL_OUTPUT_TYPES:
            role, content = "tool", _text_content(payload.get("output"))
            if isinstance(payload.get("call_id"), str):
                meta["call_id"] = payload["call_id"]
        else:
            continue

        if thread_id is None:
            thread_id = _filename_thread_id(log_path) or log_path.stem
        if role == "assistant" and isinstance(model, str) and model:
            meta["model"] = model
        ordinal = record.get("ordinal")
        sequence = str(ordinal) if type(ordinal) is int else f"line-{line_number}"
        turns.append({
            "turn_id": f"{CLI_NAME}:{thread_id}:{sequence}",
            "ts": record.get("timestamp") or "",
            "cli": CLI_NAME,
            "role": role,
            "content": content,
            "meta": meta,
        })

    return turns
