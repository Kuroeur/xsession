"""Claude Code native transcript adapter for xsession.

Claude Code writes one append-only JSONL file per session at
``<config dir>/projects/<encoded launch directory>/<session id>.jsonl``. Conversation
records form a tree through ``uuid`` and ``parentUuid``:

- A rewind appends a new branch and leaves the abandoned one in the file.
- Compaction starts a new root whose ``logicalParentUuid`` names the earlier history.
- Results of parallel tool calls hang off their own call, beside the main chain.
- ``/branch`` and ``--fork-session`` write a separate file with its own session ID.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLI_NAME = "claude-code"
DESCRIPTION = "Claude Code native transcript adapter (projects/*/<session-id>.jsonl)"

_SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_AMBIGUITY_WINDOW_SECONDS = 120
_MAX_ENCODED_CWD = 200
_COMMAND_NAME = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>\s*(.*?)\s*</command-args>", re.S)
_COMMAND_PREFIXES = ("<command-name>", "<command-message>")
# Command output is stored in user records, although the user did not write it.
_OUTPUT_PREFIXES = (
    "<local-command-stdout>", "<local-command-stderr>", "<bash-stdout>", "<bash-stderr>",
)


def _config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def _projects_dir() -> Path:
    override = os.environ.get("CLAUDE_PROJECTS_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return (_config_dir() / "projects").resolve()


def _records(log_path: Path, containing: bytes = b"") -> Iterator[dict[str, Any]]:
    with log_path.open("rb") as stream:
        for line in stream:
            if containing not in line:
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict):
                yield record


def _matches_cwd(log_path: Path, wanted: set[str]) -> bool:
    """Check the project directory name, then confirm it, since the encoding is lossy."""
    project = log_path.parent.name
    for cwd in wanted:
        encoded = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        if project == encoded or (
            len(encoded) > _MAX_ENCODED_CWD
            and project.startswith(f"{encoded[:_MAX_ENCODED_CWD]}-")
        ):
            break
    else:
        return False
    try:
        return any(record.get("cwd") in wanted for record in _records(log_path))
    except OSError:
        return False


def detect_log(
    cwd: str,
    native_session_id: str | None = None,
) -> tuple[Path | None, str | None, str | None]:
    """Locate the native log of a Claude Code session."""
    root = _projects_dir()
    if not root.is_dir():
        return None, None, f"Claude Code projects directory not found: {root}"

    requested_id = native_session_id or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if requested_id:
        requested_id = requested_id.strip().lower()

    # A session can appear under more than one project directory. Keep its newest file.
    latest: dict[str, tuple[float, Path]] = {}
    for path in root.glob("*/*.jsonl"):
        session_id = path.stem.lower()
        if not _SESSION_ID.fullmatch(session_id) or (requested_id and session_id != requested_id):
            continue
        try:
            candidate = (path.stat().st_mtime, path)
        except OSError:
            continue
        if session_id not in latest or candidate > latest[session_id]:
            latest[session_id] = candidate

    if requested_id:
        if requested_id not in latest:
            return None, None, f"Claude Code session '{requested_id}' not found under {root}"
        return latest[requested_id][1], requested_id, None

    candidates = sorted(latest.values(), reverse=True)
    location = ""
    if cwd:
        path = Path(cwd).expanduser()
        wanted = {str(path.absolute()), str(path.resolve())}
        candidates = [item for item in candidates if _matches_cwd(item[1], wanted)]
        location = f" for cwd '{cwd}'"
    if not candidates:
        return None, None, f"No Claude Code sessions found{location} under {root}"

    newest_mtime, newest = candidates[0]
    if len(candidates) > 1 and newest_mtime - candidates[1][0] <= _AMBIGUITY_WINDOW_SECONDS:
        return (
            None,
            None,
            f"Multiple recently active Claude Code sessions found "
            f"({newest.stem}, {candidates[1][1].stem}); pass --native-id or --log-path",
        )
    return newest, newest.stem.lower(), None


def _session_files(log_path: Path) -> list[Path]:
    """Return every file of this session, oldest first."""
    projects = log_path.parent.parent
    if not _SESSION_ID.fullmatch(log_path.stem) or (
        projects != _projects_dir() and projects.name != "projects"
    ):
        return [log_path]
    dated = [(log_path.stat().st_mtime, log_path)]
    for path in projects.glob(f"*/{log_path.name}"):
        if path != log_path:
            try:
                dated.append((path.stat().st_mtime, path))
            except OSError:
                continue
    return [path for _, path in sorted(dated)]


def _blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _tool_calls(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {key: block[key] for key in ("type", "id", "name", "input") if key in block}
        for block in _blocks(record) if str(block.get("type")).endswith("tool_use")
    ]


def _attachment(record: dict[str, Any]) -> dict[str, Any]:
    attachment = record.get("attachment") if record.get("type") == "attachment" else None
    return attachment if isinstance(attachment, dict) else {}


def _is_compact_boundary(record: dict[str, Any]) -> bool:
    return record.get("type") == "system" and record.get("subtype") == "compact_boundary"


def _starts_branch(record: dict[str, Any]) -> bool:
    """Whether a record begins a prompt or a compaction, where a rewind can cut."""
    if record.get("type") == "user":
        return not record.get("sourceToolUseID") and not any(
            block.get("type") == "tool_result" for block in _blocks(record)
        )
    return _is_compact_boundary(record) or _attachment(record).get("type") == "queued_command"


def _active_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the records on the active timeline, in file order.

    The newest record and its ancestors are active. So is anything attached to them,
    such as parallel tool results, unless it belongs to a prompt that is not an
    ancestor: that prompt was rewound.
    """
    known = {record["uuid"] for record in records}
    parents: dict[str, list[str]] = {}
    unique: list[dict[str, Any]] = []
    previous = None
    for record in records:
        uuid = record["uuid"]
        if uuid not in parents:
            parents[uuid] = []
            unique.append(record)
        parent = record.get("parentUuid") or record.get("logicalParentUuid")
        if parent not in known and (parent or _is_compact_boundary(record)):
            # The link is lost. Continue from the record before it to keep the history.
            parent = previous
        if parent:
            parents[uuid].append(parent)
        previous = uuid

    ancestors: set[str] = set()
    pending = [records[-1]["uuid"]] if records else []
    while pending:
        uuid = pending.pop()
        if uuid not in ancestors:
            ancestors.add(uuid)
            pending.extend(parents[uuid])

    active: set[str] = set()
    for record in unique:
        uuid = record["uuid"]
        if uuid in ancestors or (
            not _starts_branch(record) and any(parent in active for parent in parents[uuid])
        ):
            active.add(uuid)
    return [record for record in unique if record["uuid"] in active]


def _text(content: Any) -> str:
    """Flatten message or tool result content to plain text."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif block_type == "tool_result":
            parts.append(_text(block.get("content")))
        elif block_type in ("image", "document"):
            parts.append(f"[{block_type}]")
    return "\n".join(part for part in parts if part)


def _prompt(content: Any, source: dict[str, Any]) -> tuple[str, str]:
    """Return the role and text of a prompt, separating typed text from generated text."""
    text = _text(content)
    stripped = text.lstrip()
    origin = source.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if (
        source.get("isMeta")
        or source.get("isCompactSummary")
        or kind not in (None, "human")
        or source.get("commandMode") == "task-notification"
        or stripped.startswith(_OUTPUT_PREFIXES)
    ):
        return "system", text
    if stripped.startswith(_COMMAND_PREFIXES) and (name := _COMMAND_NAME.search(text)):
        args = _COMMAND_ARGS.search(text)
        text = f"{name[1]} {args[1] if args else ''}".strip()
    return "user", text


def _normalize(record: dict[str, Any]) -> tuple[str, str, dict[str, Any]] | None:
    """Return the role, content and meta of a record, or None if it has no turn."""
    meta: dict[str, Any] = {"tool_calls": []}
    record_type = record.get("type")
    message = record.get("message")
    blocks = _blocks(record)

    if record_type == "user" and isinstance(message, dict):
        results = [block for block in blocks if block.get("type") == "tool_result"]
        if results:
            meta["call_id"] = results[0].get("tool_use_id")
            if any(block.get("is_error") for block in results):
                meta["is_error"] = True
            return "tool", _text(message.get("content")), meta
        role, content = _prompt(message.get("content"), record)
    elif record_type == "assistant" and isinstance(message, dict):
        role, content = "assistant", _text(message.get("content"))
        meta["tool_calls"] = _tool_calls(record)
        model = message.get("model")
        if model == "<synthetic>":
            role = "system"  # Claude Code wrote this itself, for example an API error.
        elif isinstance(model, str) and model:
            meta["model"] = model
    elif record_type == "system" and isinstance(record.get("content"), str):
        role, content = "system", record["content"]
    elif (attachment := _attachment(record)).get("type") == "queued_command":
        # A prompt typed while Claude was working is stored only as an attachment.
        role, content = _prompt(attachment.get("prompt"), attachment)
    else:
        return None

    if not content.strip() and not meta["tool_calls"]:
        return None
    return role, content, meta


def parse_turns(log_path: Path, native_id: str | None = None) -> list[dict[str, Any]]:
    """Parse the active timeline of a Claude Code session."""
    log_path = log_path.resolve()
    session_id = (native_id or log_path.stem).strip().lower()
    records = [
        record
        for path in _session_files(log_path)
        for record in _records(path)
        if isinstance(record.get("uuid"), str)
    ]
    # Subagent records are marked as sidechains. Read them only from a subagent's own log.
    records = [record for record in records if not record.get("isSidechain")] or records

    turns: list[dict[str, Any]] = []
    for record in _active_records(records):
        normalized = _normalize(record)
        if normalized is None:
            continue
        role, content, meta = normalized
        turns.append({
            "turn_id": f"{CLI_NAME}:{session_id}:{record['uuid']}",
            "ts": record.get("timestamp") or "",
            "cli": CLI_NAME,
            "role": role,
            "content": content,
            "meta": meta,
        })
    return turns


def last_compaction(log_path: Path, native_id: str | None = None) -> str:
    """Return the time of the newest compaction, or an empty string."""
    return max((
        str(record.get("timestamp") or "")
        for path in _session_files(log_path.resolve())
        for record in _records(path, containing=b'"compact_boundary"')
        if _is_compact_boundary(record) and not record.get("isSidechain")
    ), default="")


def _parse_print_output(stdout: str) -> tuple[str, str, list[dict[str, Any]], list[str], str]:
    """Extract the reply, model, tool calls, denied tools, and error from stream-json output."""
    replies: list[str] = []
    model = ""
    error = ""
    tool_calls: list[dict[str, Any]] = []
    denied: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

        event_type = event.get("type")
        if event_type == "system" and event.get("subtype") == "init":
            if isinstance(event.get("model"), str):
                model = event["model"]
        elif event_type == "assistant" and not event.get("parent_tool_use_id"):
            tool_calls.extend(_tool_calls(event))
        elif event_type == "result":
            text = event.get("result")
            text = text.strip() if isinstance(text, str) else ""
            if event.get("is_error"):
                # An API failure can still report subtype "success" with the error as its text.
                details = "; ".join(str(item) for item in event.get("errors") or [])
                error = text or details or str(event.get("subtype") or "unknown error")
            elif text:
                # Background work can start another turn, which reports its own result.
                replies.append(text)
            for denial in event.get("permission_denials") or []:
                name = denial.get("tool_name") if isinstance(denial, dict) else None
                if isinstance(name, str) and name not in denied:
                    denied.append(name)

    return "\n\n".join(replies), model, tool_calls, denied, error


def run_delegate(
    *,
    prompt: str,
    cwd: str,
    model: str | None = None,
    effort: str | None = None,
    read_only: bool = True,
    idle_timeout: float = 0.0,
) -> dict[str, Any]:
    """Run a delegated task in Claude Code's sandbox without persisting a native session."""
    from xsession.delegate import run_managed_subprocess

    # Commands run without prompts, but only inside the sandbox. Refuse to start without it.
    sandbox: dict[str, Any] = {
        "enabled": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "failIfUnavailable": True,
    }
    if read_only:
        sandbox["filesystem"] = {"denyWrite": [str(Path(cwd).resolve())]}
    cmd = [
        os.environ.get("CLAUDE_BIN") or "claude",
        "--print",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--permission-prompts",
        "none",
        "--permission-mode",
        "dontAsk" if read_only else "acceptEdits",
        "--settings",
        json.dumps({"sandbox": sandbox}, ensure_ascii=False),
    ]
    if read_only:
        cmd.extend(["--disallowedTools", "Edit,Write,NotebookEdit"])
    if model is not None:
        cmd.extend(["--model", model])
    if effort is not None:
        cmd.extend(["--effort", effort])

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

    content, actual_model, tool_calls, denied, error = _parse_print_output(process["stdout"])
    exit_code = process["exit_code"]
    if exit_code == 0 and (error or not content):
        exit_code = 1
        if not error and denied:
            error = f"Claude Code headless mode denied permission(s): {', '.join(denied)}."
        error = error or "Claude Code finished without a reply."
    result = {
        "content": content,
        "model": actual_model or (model or ""),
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


def _read_default_model() -> str:
    model = os.environ.get("ANTHROPIC_MODEL")
    if not model:
        try:
            settings = json.loads((_config_dir() / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        model = settings.get("model") if isinstance(settings, dict) else None
    return model.strip() if isinstance(model, str) else ""


def list_models() -> dict[str, Any]:
    """Dynamically discover available Claude model IDs from the local model catalog."""
    catalog_dir = _config_dir() / "cache" / "model-catalog"
    result: dict[str, Any] = {
        "models": [], "default": _read_default_model(), "source": str(catalog_dir),
    }
    try:
        # Each account has its own catalog. The newest one belongs to the current login.
        catalog = max(catalog_dir.glob("*-cc.json"), key=lambda path: path.stat().st_mtime)
        result["source"] = str(catalog)
        items = json.loads(catalog.read_text(encoding="utf-8"))["catalog"]["config"]["models"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result["error"] = f"No readable Claude Code model catalog in {catalog_dir}: {exc}"
        return result

    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        model_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(model_id, str) or model_id in seen or item.get("disabled"):
            continue
        seen.add(model_id)
        name = str(item.get("name") or model_id)
        badge = item.get("badge")
        if item.get("billing") and isinstance(badge, dict) and badge.get("message"):
            # The plan does not cover this model, so say so wherever it is offered.
            name = f"{name} - {badge['message']}"
        result["models"].append({"id": model_id, "name": name})
    return result


def _format_reset(value: Any) -> tuple[str, bool]:
    """Return a reset time as ISO-8601 UTC, and whether it has passed."""
    try:
        reset = datetime.fromisoformat(value).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return "", False
    return reset.strftime("%Y-%m-%dT%H:%M:%SZ"), reset <= datetime.now(timezone.utc)


def _scope_name(scope: Any) -> str:
    """Name what a limit covers: one model or surface, or the whole plan."""
    for value in scope.values() if isinstance(scope, dict) else ():
        label = value.get("display_name") if isinstance(value, dict) else value
        if isinstance(label, str) and label.strip():
            return label.strip()
    return "scoped limit" if scope else CLI_NAME


def get_quota() -> dict[str, Any]:
    """Query Claude Code 5h and weekly balances via `/usage`, which makes no model call."""
    claude_bin = os.environ.get("CLAUDE_BIN") or "claude"
    result: dict[str, Any] = {"groups": [], "source": f"{claude_bin} --print /usage"}
    try:
        proc = subprocess.run(
            [claude_bin, "--print", "--output-format", "stream-json", "--verbose",
             "--no-session-persistence", "--safe-mode", "/usage"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        result["error"] = str(exc)
        return result

    groups: dict[str, list[dict[str, Any]]] = {}
    for line in proc.stdout.splitlines():
        try:
            limits = json.loads(line)["usage_report"]["rate_limits"]["limits"]
        except (ValueError, KeyError, TypeError):
            continue
        for limit in limits if isinstance(limits, list) else []:
            used = limit.get("percent") if isinstance(limit, dict) else None
            if not isinstance(used, (int, float)):
                continue
            kind = str(limit.get("kind") or "unknown")
            window = "weekly" if kind.startswith("weekly") else kind
            reset_at, reset_passed = _format_reset(limit.get("resets_at"))
            groups.setdefault(_scope_name(limit.get("scope")), []).append({
                "window": "5h" if kind == "session" else window,
                "remaining_pct": round(max(0.0, min(100.0, 100.0 - float(used))), 1),
                "reset_at": reset_at,
                "reset_passed": reset_passed,
            })

    result["groups"] = [{"name": name, "windows": windows} for name, windows in groups.items()]
    if not groups:
        error = _parse_print_output(proc.stdout)[-1] or proc.stderr.strip()
        result["error"] = error[:400] or "Claude Code reported no plan limits."
    return result
