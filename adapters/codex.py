"""Codex CLI native rollout adapter for xsession."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Generator, Iterable, Iterator
from contextlib import closing
from operator import attrgetter
from pathlib import Path
from typing import Any, NamedTuple

CLI_NAME = "codex"
DESCRIPTION = "Codex CLI native transcript adapter (rollout JSONL)"

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_ROLLOUT_SUFFIX = re.compile(rf"-(?P<thread>{_UUID})(?:_(?P<segment>{_UUID}))?$", re.I)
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


class _Rollout(NamedTuple):
    path: Path
    thread_id: str | None
    segment_id: str | None
    cwd: str | None
    started_at: str
    mtime: float


def _sessions_dir() -> Path:
    override = os.environ.get("CODEX_SESSIONS_DIR")
    if override:
        return Path(override).expanduser().resolve()
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return (codex_home / "sessions").resolve()


def _records(log_path: Path) -> Generator[tuple[int, dict[str, Any], dict[str, Any]], None, None]:
    with log_path.open("rb") as stream:
        for line_number, line in enumerate(stream, start=1):
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict) and isinstance(payload := record.get("payload"), dict):
                yield line_number, record, payload


def _read_rollout(path: Path) -> _Rollout:
    with closing(_records(path)) as records:
        first = next(records, None)
    header = {}
    started_at = ""
    if first is not None and first[1].get("type") == "session_meta":
        header = first[2]
        timestamp = first[1].get("timestamp")
        if isinstance(timestamp, str):
            started_at = timestamp

    filename = _ROLLOUT_SUFFIX.search(path.stem)
    thread_id = header.get("id")
    if not isinstance(thread_id, str) or not thread_id:
        thread_id = filename["thread"] if filename else None
    segment_id = filename["segment"] if filename else None
    cwd = header.get("cwd")
    return _Rollout(
        path, thread_id.lower() if thread_id else None, segment_id,
        cwd if isinstance(cwd, str) and cwd else None, started_at, path.stat().st_mtime,
    )


def _rollouts(paths: Iterable[Path]) -> Iterator[_Rollout]:
    for path in paths:
        try:
            if path.is_file():
                yield _read_rollout(path)
        except OSError:
            continue


def _matches_cwd(rollout: _Rollout, wanted_cwd: Path) -> bool:
    try:
        return rollout.cwd is not None and Path(rollout.cwd).resolve() == wanted_cwd
    except (OSError, RuntimeError, ValueError):
        return False


def detect_log(
    cwd: str,
    native_session_id: str | None = None,
) -> tuple[Path | None, str | None, str | None]:
    """Locate the latest active segment of a Codex thread."""
    root = _sessions_dir()
    if not root.is_dir():
        return None, None, f"Codex sessions directory not found: {root}"

    requested_id = (
        native_session_id
        or os.environ.get("CODEX_THREAD_ID")
        or os.environ.get("CODEX_SESSION_ID")
    )
    if requested_id:
        requested_id = requested_id.lower()
    wanted_cwd = Path(cwd).expanduser().resolve() if cwd and not requested_id else None
    latest_by_thread: dict[str, _Rollout] = {}
    activity_order = attrgetter("mtime", "started_at", "path")
    for rollout in _rollouts(root.rglob("rollout-*.jsonl")):
        thread_id = rollout.thread_id
        if thread_id is None or (requested_id and thread_id != requested_id):
            continue
        previous = latest_by_thread.get(thread_id)
        if previous is None or activity_order(rollout) > activity_order(previous):
            latest_by_thread[thread_id] = rollout

    candidates = sorted(
        (rollout for rollout in latest_by_thread.values()
         if wanted_cwd is None or _matches_cwd(rollout, wanted_cwd)),
        key=activity_order,
        reverse=True,
    )
    if not candidates:
        if requested_id:
            return None, None, f"Codex rollout not found for thread '{requested_id}' under {root}"
        location = f" for cwd '{wanted_cwd}'" if wanted_cwd is not None else ""
        return None, None, f"No Codex rollouts found{location} under {root}"

    newest = candidates[0]
    if len(candidates) > 1 and newest.mtime - candidates[1].mtime <= _AMBIGUITY_WINDOW_SECONDS:
        return (
            None,
            None,
            f"Multiple recently active Codex sessions found "
            f"({newest.thread_id}, {candidates[1].thread_id}); pass --native-id or --log-path",
        )
    return newest.path, newest.thread_id, None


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


def _thread_rollouts(anchor: _Rollout) -> list[_Rollout]:
    if anchor.thread_id is None:
        return [anchor]

    root = _sessions_dir()
    directory = anchor.path.parent
    if anchor.path.is_relative_to(root):
        paths = root.rglob("rollout-*.jsonl")
    elif re.fullmatch(r"\d{4}/\d{2}/\d{2}", "/".join(directory.parts[-3:])):
        # An explicit --log-path can refer to another Codex sessions tree.
        paths = directory.parents[2].rglob("rollout-*.jsonl")
    else:
        paths = directory.glob("rollout-*.jsonl")

    rollouts = [anchor]
    rollouts.extend(
        rollout for rollout in _rollouts(paths)
        if rollout.path != anchor.path and rollout.thread_id == anchor.thread_id
    )
    return sorted(rollouts, key=lambda rollout: (rollout.started_at, rollout.path))


def parse_turns(log_path: Path, native_id: str | None = None) -> list[dict[str, Any]]:
    """Parse all available segments of a Codex thread in rollout start order."""
    anchor = _read_rollout(log_path.resolve())
    thread_id = native_id.lower() if native_id else anchor.thread_id or log_path.stem
    rollouts = _thread_rollouts(anchor) if thread_id == anchor.thread_id else [anchor]

    turns: list[dict[str, Any]] = []
    has_base_rollout = False
    for rollout in rollouts:
        segment_id = rollout.segment_id
        if segment_id is None:
            if has_base_rollout:
                segment_id = rollout.path.stem
            has_base_rollout = True
        prefix = f"{CLI_NAME}:{thread_id}:"
        if segment_id:
            # Continued rollouts can reuse ordinals from older segments.
            prefix += f"{segment_id}/"
        turns.extend(_parse_rollout(rollout.path, prefix))
    return turns


def _parse_rollout(log_path: Path, turn_id_prefix: str) -> Iterator[dict[str, Any]]:
    model = None
    for line_number, record, payload in _records(log_path):
        record_type = record.get("type")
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

        if role == "assistant" and isinstance(model, str) and model:
            meta["model"] = model
        ordinal = record.get("ordinal")
        sequence = str(ordinal) if type(ordinal) is int else f"line-{line_number}"
        yield {
            "turn_id": f"{turn_id_prefix}{sequence}",
            "ts": record.get("timestamp") or "",
            "cli": CLI_NAME,
            "role": role,
            "content": content,
            "meta": meta,
        }
