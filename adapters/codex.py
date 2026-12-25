"""Codex CLI native rollout adapter for xsession."""

from __future__ import annotations

import json
import os
import re
import time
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

_EXEC_TOOL_TYPES = {
    "collab_tool_call",
    "command_execution",
    "file_change",
    "mcp_tool_call",
    "tool_call",
    "web_search",
}


class _Rollout(NamedTuple):
    path: Path
    thread_id: str | None
    segment_id: str | None
    cwd: str | None
    started_at: str
    mtime: float
    history_base: tuple[str, int] | None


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


def _history_base(header: dict[str, Any]) -> tuple[str, int] | None:
    """Return the segment a rollout branches from and the first ordinal it discards."""
    base = header.get("history_base")
    if not isinstance(base, dict):
        return None
    segment_id, end_ordinal = base.get("thread_id"), base.get("end_ordinal_exclusive")
    if not isinstance(segment_id, str) or type(end_ordinal) is not int:
        return None
    return segment_id.lower(), end_ordinal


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
        _history_base(header),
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


def _active_segments(rollouts: list[_Rollout]) -> dict[Path, int | None]:
    """Map each rollout on the active timeline to its exclusive ordinal limit.

    Codex rewinds by starting a segment whose history_base cuts off the end of an older
    segment, which stays on disk. Walk back from the newest segment to find what is still
    active. A segment without a usable history_base continues the previous one.
    """
    by_segment: dict[str, int] = {}
    for index, rollout in enumerate(rollouts):
        by_segment.setdefault((rollout.segment_id or rollout.thread_id or "").lower(), index)

    active: dict[Path, int | None] = {}
    index, limit = len(rollouts) - 1, None
    while index >= 0 and rollouts[index].path not in active:
        rollout = rollouts[index]
        active[rollout.path] = limit
        index -= 1
        if rollout.history_base is None:
            limit = None
            continue
        base_segment, end_ordinal = rollout.history_base
        limit = end_ordinal if limit is None else min(limit, end_ordinal)
        index = by_segment.get(base_segment, index)
    return active


def parse_turns(log_path: Path, native_id: str | None = None) -> list[dict[str, Any]]:
    """Parse the active timeline of a Codex thread in rollout start order."""
    anchor = _read_rollout(log_path.resolve())
    thread_id = native_id.lower() if native_id else anchor.thread_id or log_path.stem
    rollouts = _thread_rollouts(anchor) if thread_id == anchor.thread_id else [anchor]

    active = _active_segments(rollouts)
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
        if rollout.path in active:
            turns.extend(_parse_rollout(rollout.path, prefix, active[rollout.path]))
    return turns


def _parse_rollout(
    log_path: Path, turn_id_prefix: str, end_ordinal: int | None = None,
) -> Iterator[dict[str, Any]]:
    model = None
    for line_number, record, payload in _records(log_path):
        ordinal = record.get("ordinal")
        if end_ordinal is not None and type(ordinal) is int and ordinal >= end_ordinal:
            break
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
        sequence = str(ordinal) if type(ordinal) is int else f"line-{line_number}"
        yield {
            "turn_id": f"{turn_id_prefix}{sequence}",
            "ts": record.get("timestamp") or "",
            "cli": CLI_NAME,
            "role": role,
            "content": content,
            "meta": meta,
        }


def last_compaction(log_path: Path, native_id: str | None = None) -> str:
    """Return the time of the newest compaction, or an empty string."""
    latest = ""
    for rollout in _thread_rollouts(_read_rollout(log_path.resolve())):
        with rollout.path.open("rb") as stream:
            for line in stream:
                if b'"compacted"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(record, dict) and record.get("type") == "compacted":
                    latest = max(latest, str(record.get("timestamp") or ""))
    return latest


def _parse_exec_output(stdout: str) -> tuple[str, str, list[dict[str, Any]], str]:
    """Extract the reply, model when reported, tool calls, and JSONL error."""
    content = ""
    model = ""
    error = ""
    tool_calls: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

        reported_model = event.get("model")
        if isinstance(reported_model, str) and reported_model:
            model = reported_model

        event_type = event.get("type")
        if event_type in ("error", "turn.failed"):
            details = event if event_type == "error" else event.get("error")
            if isinstance(details, dict) and isinstance(message := details.get("message"), str):
                error = message

        item = event.get("item")
        if event_type != "item.completed" or not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "agent_message":
            text = item.get("text")
            if item.get("phase") != "commentary" and isinstance(text, str) and text.strip():
                content = text.strip()
        elif isinstance(item_type, str) and item_type in _EXEC_TOOL_TYPES:
            call = {
                key: item[key]
                for key in ("id", "type", "server", "command", "arguments", "query", "status", "exit_code")
                if key in item
            }
            call["name"] = item.get("tool") or item_type
            tool_calls.append(call)

    return content, model, tool_calls, error


def run_delegate(
    *,
    prompt: str,
    cwd: str,
    model: str | None = None,
    effort: str | None = None,
    read_only: bool = True,
    idle_timeout: float = 0.0,
) -> dict[str, Any]:
    """Run a delegated task without persisting a native Codex session."""
    from xsession.delegate import run_managed_subprocess

    cmd = [
        os.environ.get("CODEX_BIN") or "codex",
        "exec",
        "--ephemeral",
        "--json",
        "--sandbox",
        "read-only" if read_only else "workspace-write",
        "--skip-git-repo-check",
    ]
    if model is not None:
        cmd.extend(["--model", model])
    if effort is not None:
        cmd.extend(["--config", f"model_reasoning_effort={json.dumps(effort, ensure_ascii=False)}"])
    cmd.append("-")

    try:
        process = run_managed_subprocess(
            cmd,
            cwd=cwd,
            stdin_text=prompt,
            idle_timeout=idle_timeout,
            label=CLI_NAME,
        )
    except OSError as exc:
        return {
            "content": "",
            "model": "",
            "tool_calls": [],
            "exit_code": 1,
            "timed_out": False,
            "stderr": str(exc),
            "elapsed_s": 0.0,
            "ephemeral": True,
        }

    content, actual_model, tool_calls, error = _parse_exec_output(process["stdout"])
    exit_code = process["exit_code"]
    if not actual_model and exit_code == 0:
        actual_model = model or ""
    result = {
        "content": content,
        "model": actual_model,
        "tool_calls": tool_calls,
        "exit_code": exit_code,
        "timed_out": process["timed_out"],
        "stderr": process["stderr"],
        "elapsed_s": process["elapsed_s"],
        "ephemeral": True,
    }
    if exit_code != 0 and error:
        result["error"] = error
    return result


def _read_default_model(codex_home: Path) -> str:
    config_path = codex_home / "config.toml"
    if not config_path.exists():
        return ""
    try:
        import tomllib

        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        val = data.get("model")
        return val.strip() if isinstance(val, str) else ""
    except Exception:
        try:
            text = config_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        match = re.search(r'^\s*model\s*=\s*"([^"]+)"', text, re.MULTILINE)
        return match.group(1).strip() if match else ""


def list_models() -> dict[str, Any]:
    """Dynamically discover available Codex model IDs from local models_cache.json."""
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    default_model = _read_default_model(codex_home)
    cache_path = codex_home / "models_cache.json"
    if not cache_path.exists():
        return {
            "models": [],
            "default": default_model,
            "source": str(cache_path),
            "error": f"Codex models cache not found: {cache_path}",
        }

    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "models": [],
            "default": default_model,
            "source": str(cache_path),
            "error": str(exc),
        }

    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data.get("models", []):
        if not isinstance(item, dict) or item.get("visibility") == "hide":
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug.strip() or slug in seen:
            continue
        seen.add(slug)
        display_name = item.get("display_name")
        models.append(
            {
                "id": slug.strip(),
                "name": display_name.strip() if isinstance(display_name, str) else slug.strip(),
            }
        )

    return {
        "models": models,
        "default": default_model,
        "source": str(cache_path),
    }


def _read_tail_lines(path: Path, max_bytes: int = 524288) -> list[str]:
    """Read up to the last max_bytes of a text file and return lines."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            chunk = fh.read()
    except OSError:
        return []
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # Drop partial first line after mid-file seek
    return lines


def _format_unix_utc(ts_val: Any) -> tuple[str, bool]:
    """Convert Unix seconds to ISO-8601 UTC string and whether it has passed."""
    if not isinstance(ts_val, (int, float)) or ts_val <= 0:
        return "", False
    import datetime

    dt = datetime.datetime.fromtimestamp(float(ts_val), tz=datetime.timezone.utc)
    iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return iso, float(ts_val) <= time.time()


def get_quota() -> dict[str, Any]:
    """Read the latest Codex 5h and weekly rate_limits snapshot from local rollout logs."""
    sessions_dir = _sessions_dir()
    if not sessions_dir.exists():
        return {
            "groups": [],
            "source": str(sessions_dir),
            "error": f"Codex sessions directory not found: {sessions_dir}",
        }

    candidates: list[tuple[float, Path]] = []
    for path in sessions_dir.rglob("rollout-*.jsonl"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, path))

    if not candidates:
        return {
            "groups": [],
            "source": str(sessions_dir),
            "error": f"No Codex rollout logs found under {sessions_dir}",
        }

    candidates.sort(key=lambda item: item[0], reverse=True)
    # Prefer the current thread's newest rollout if set in env, then fall back to newest overall.
    env_tid = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")
    ordered_paths: list[Path] = []
    if env_tid:
        ordered_paths.extend(p for _, p in candidates if env_tid in p.name)
    for _, p in candidates[:12]:
        if p not in ordered_paths:
            ordered_paths.append(p)

    for log_path in ordered_paths:
        for raw_line in reversed(_read_tail_lines(log_path)):
            if "rate_limits" not in raw_line:
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            payload = rec.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            rl = payload.get("rate_limits")
            if not isinstance(rl, dict):
                continue

            windows: list[dict[str, Any]] = []
            for key, default_label in (("primary", "5h"), ("secondary", "weekly")):
                bucket = rl.get(key)
                if not isinstance(bucket, dict):
                    continue
                used = bucket.get("used_percent")
                if not isinstance(used, (int, float)):
                    continue
                win_mins = bucket.get("window_minutes")
                if win_mins == 300:
                    wlabel = "5h"
                elif win_mins == 10080:
                    wlabel = "weekly"
                else:
                    wlabel = default_label
                reset_iso, reset_passed = _format_unix_utc(bucket.get("resets_at"))
                rem = round(max(0.0, min(100.0, 100.0 - float(used))), 1)
                windows.append(
                    {
                        "window": wlabel,
                        "remaining_pct": rem,
                        "reset_at": reset_iso,
                        "reset_passed": reset_passed,
                    }
                )
            if windows:
                return {
                    "groups": [{"name": "Codex", "windows": windows}],
                    "source": str(log_path),
                    "updated_at": str(rec.get("timestamp") or ""),
                }

    return {
        "groups": [],
        "source": str(sessions_dir),
        "error": "No rate_limits snapshot found in recent Codex rollout logs.",
    }
