"""Core storage engine for xsession."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .adapter_base import discover_adapters
from .git_info import compute_git_drift, get_git_state
from .redact import redact_text

DEFAULT_ROOT = Path.home() / ".xsession"
DEFAULT_MAX_PULL_CHARS = 6000

SLOT_START_PREFIX = "<!-- xsession:slot "
SLOT_END_MARKER = "<!-- /xsession:slot -->"
SLOT_HEADER_PREFIX = "> **Session Slot** | "
_INITIAL_SUMMARY_MARKER = "(Not yet saved.)"


class XSessionError(Exception):
    """Base error with an exit code for CLI handling."""

    def __init__(self, message: str, exit_code: int = 1, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.exit_code = exit_code
        self.details = details or {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def generate_uuidv7() -> str:
    """Generate a time-ordered RFC 9562 UUIDv7 string."""
    ts_ms = time.time_ns() // 1_000_000
    rand_bytes = os.urandom(10)
    rand_a = int.from_bytes(rand_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(rand_bytes[2:], "big") & 0x3FFFFFFFFFFFFFFF

    value = (ts_ms & 0xFFFFFFFFFFFF) << 80
    value |= 0x7 << 76
    value |= rand_a << 64
    value |= 0x2 << 62
    value |= rand_b
    return str(uuid.UUID(int=value))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _sanitize_slot_body(body: str) -> str:
    """Strip bare slot marker lines so user/model text cannot break slot parsing."""
    cleaned_lines: list[str] = []
    for line in body.strip().splitlines():
        stripped = line.strip()
        if stripped == SLOT_END_MARKER:
            continue
        if stripped.startswith(SLOT_START_PREFIX) and stripped.endswith(" -->"):
            continue
        if stripped.startswith(SLOT_HEADER_PREFIX) and not cleaned_lines:
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()


def parse_summary_slots(summary_text: str) -> dict[str, dict[str, Any]]:
    """Parse per-client slots embedded in summary.md.

    Returns a dict keyed by client key (`cli:native_id`). Legacy unslotted
    summary files return an empty dict.
    """
    slots: dict[str, dict[str, Any]] = {}
    lines = summary_text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()
        if stripped.startswith(SLOT_START_PREFIX) and stripped.endswith(" -->"):
            raw_meta = stripped[len(SLOT_START_PREFIX) : -len(" -->")].strip()
            try:
                meta = json.loads(raw_meta)
            except json.JSONDecodeError:
                i += 1
                continue
            if not isinstance(meta, dict) or not isinstance(meta.get("client"), str) or not meta["client"].strip():
                i += 1
                continue

            body_lines: list[str] = []
            i += 1
            if i < n and lines[i].strip().startswith(SLOT_HEADER_PREFIX):
                i += 1
            closed = False
            while i < n:
                if lines[i].strip() == SLOT_END_MARKER:
                    closed = True
                    i += 1
                    break
                body_lines.append(lines[i])
                i += 1
            if not closed:
                continue

            client_key = meta["client"].strip()
            slot_entry: dict[str, Any] = {
                "client": client_key,
                "cli": str(meta.get("cli") or ""),
                "native_id": str(meta.get("native_id") or ""),
                "updated_at": str(meta.get("updated_at") or ""),
                "saved_at_line": int(meta["saved_at_line"]) if isinstance(meta.get("saved_at_line"), int) else 0,
                "cwd": str(meta.get("cwd") or ""),
                "git_branch": str(meta.get("git_branch") or ""),
                "git_head": str(meta.get("git_head") or ""),
                "body": "\n".join(body_lines).strip(),
            }
            slots[client_key] = slot_entry
            continue
        i += 1
    return slots


def _sorted_slots(slots: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(slots.values(), key=lambda s: str(s.get("updated_at") or ""), reverse=True)


def _parse_iso_ts(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def summary_slot_metadata(slots: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return sorted per-slot metadata without body text."""
    return [
        {
            "client": s["client"],
            "cli": s.get("cli", ""),
            "native_id": s.get("native_id", ""),
            "updated_at": s.get("updated_at", ""),
            "saved_at_line": int(s.get("saved_at_line", 0)),
            "cwd": s.get("cwd", ""),
            "git_branch": s.get("git_branch", ""),
            "git_head": s.get("git_head", ""),
        }
        for s in _sorted_slots(slots)
    ]


def render_summary_slots(slots: dict[str, dict[str, Any]]) -> str:
    """Render per-client summary slots into a single summary.md document."""
    if not slots:
        return ""
    blocks: list[str] = []
    for slot in _sorted_slots(slots):
        meta_obj = {
            "client": slot["client"],
            "cli": slot.get("cli", ""),
            "native_id": slot.get("native_id", ""),
            "updated_at": slot.get("updated_at", ""),
            "saved_at_line": int(slot.get("saved_at_line", 0)),
            "cwd": slot.get("cwd", ""),
            "git_branch": slot.get("git_branch", ""),
            "git_head": slot.get("git_head", ""),
        }
        marker = f"{SLOT_START_PREFIX}{json.dumps(meta_obj, ensure_ascii=False)} -->"
        header_parts = [
            f"**Client:** `{slot['client']}`",
            f"**Updated:** `{slot.get('updated_at') or 'unknown'}`",
        ]
        branch = str(slot.get("git_branch") or "").strip()
        head = str(slot.get("git_head") or "").strip()
        if branch or head:
            git_label = f"{branch}@{head}" if (branch and head) else (branch or head)
            header_parts.append(f"**Git:** `{git_label}`")
        header_line = f"{SLOT_HEADER_PREFIX}{' | '.join(header_parts)}"
        body = _sanitize_slot_body(str(slot.get("body") or ""))
        if body:
            block = f"{marker}\n{header_line}\n\n{body}\n{SLOT_END_MARKER}"
        else:
            block = f"{marker}\n{header_line}\n{SLOT_END_MARKER}"
        blocks.append(block)
    return "\n\n---\n\n".join(blocks) + "\n"


def _read_transcript_lines(transcript_path: Path) -> list[dict[str, Any]]:
    if not transcript_path.exists():
        return []
    records: list[dict[str, Any]] = []
    with transcript_path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec, dict):
                    records.append(rec)
            except json.JSONDecodeError:
                continue
    return records


def _shift_line(line: int, removed: list[int]) -> int:
    """Return where a transcript line number points after the given indexes were removed."""
    return line - sum(idx < line for idx in removed)


def _is_same_client(rec: dict[str, Any], client_key: str) -> bool:
    if rec.get("client") == client_key:
        return True
    tid = str(rec.get("turn_id", ""))
    return tid.startswith(f"{client_key}:")


def _is_known_to_client(rec: dict[str, Any], client_key: str) -> bool:
    """A client knows its own turns, and the tasks it delegated because it got the replies directly."""
    return _is_same_client(rec, client_key) or (rec.get("meta") or {}).get("delegated_by") == client_key


def _format_pull_turn(rec: dict[str, Any]) -> str | None:
    role = str(rec.get("role", ""))
    cli = str(rec.get("cli", "unknown"))
    content = str(rec.get("content", "") or "").strip()
    meta = rec.get("meta") or {}

    if role == "system":
        if meta.get("event") == "rewind" and content:
            return f"SYSTEM: {content}"
        return None
    if role == "tool":
        return None
    if role == "user":
        if not content:
            return None
        return f"USER ({cli}): {content}"
    if role == "assistant":
        tool_calls = meta.get("tool_calls") or []
        tool_names = [str(tc.get("name", "?")) for tc in tool_calls if isinstance(tc, dict)]
        tool_suffix = f" [tools: {', '.join(tool_names)}]" if tool_names else ""
        if not content and not tool_suffix:
            return None
        if not content:
            return f"ASSISTANT ({cli}):{tool_suffix}"
        return f"ASSISTANT ({cli}): {content}{tool_suffix}"
    return None


def _format_turns_window(
    records: list[dict[str, Any]],
    *,
    exclude_client: str | None = None,
    max_chars: int = DEFAULT_MAX_PULL_CHARS,
    header: str = "",
    omitted_notice: str = "(... older turns omitted; run 'xsession tail' for full history)",
) -> dict[str, Any]:
    """Format a slice of transcript records into a capped text window.

    `omitted_before` is the index of the first shown record: earlier ones did not fit.
    """
    formatted_blocks: list[str] = []
    block_positions: list[int] = []
    peer_tool_counts: dict[str, int] = {}
    peer_has_reply: set[str] = set()
    for position, rec in enumerate(records):
        if exclude_client and _is_known_to_client(rec, exclude_client):
            continue
        r_cli = str(rec.get("cli", "unknown"))
        r_role = str(rec.get("role", ""))
        if r_role == "tool":
            peer_tool_counts[r_cli] = peer_tool_counts.get(r_cli, 0) + 1
        elif r_role == "assistant" and str(rec.get("content", "") or "").strip():
            peer_has_reply.add(r_cli)
        block = _format_pull_turn(rec)
        if block:
            formatted_blocks.append(block)
            block_positions.append(position)

    for peer_cli, tool_cnt in peer_tool_counts.items():
        if peer_cli not in peer_has_reply:
            formatted_blocks.append(
                f"SYSTEM: [xsession] {peer_cli} recorded {tool_cnt} tool step(s) without a final reply yet "
                "(in progress or interrupted); run 'xsession tail' to inspect."
            )
            block_positions.append(len(records))

    if not formatted_blocks:
        return {"count": 0, "shown": 0, "truncated": False, "omitted_before": 0, "text": ""}

    selected: list[str] = []
    used_chars = (len(header) + 1) if header else 0
    truncated = False
    for block in reversed(formatted_blocks):
        block_len = len(block) + 2
        if selected and used_chars + block_len > max_chars:
            truncated = True
            break
        if not selected and used_chars + block_len > max_chars:
            budget = max(200, max_chars - used_chars - 40)
            selected.append(block[:budget] + "... [truncated]")
            truncated = len(formatted_blocks) > 1
            break
        selected.append(block)
        used_chars += block_len
    selected.reverse()

    lines: list[str] = []
    if header:
        lines.append(header)
    if truncated and omitted_notice:
        lines.append(omitted_notice)
    lines.extend(selected)
    return {
        "count": len(formatted_blocks),
        "shown": len(selected),
        "truncated": truncated,
        "omitted_before": block_positions[-len(selected)] if truncated else 0,
        "text": "\n\n".join(lines),
    }


def _infer_native_id_from_turns(cli: str, raw_turns: list[dict[str, Any]]) -> str | None:
    prefix = f"{cli}:"
    for turn in raw_turns:
        tid = str(turn.get("turn_id", ""))
        if tid.startswith(prefix):
            rest = tid[len(prefix) :]
            parts = rest.split(":", 1)
            if len(parts) == 2 and parts[0].strip():
                return parts[0].strip()
    return None


def _extract_summary_line(summary_text: str) -> str:
    """Extract a short one-line description from summary.md (newest slot if slotted)."""
    slots = parse_summary_slots(summary_text)
    source_text = _sorted_slots(slots)[0].get("body", "") if slots else summary_text

    in_goal = False
    for raw in source_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("<!--"):
            continue
        if line.lower().startswith("## goal") or line.lower().startswith("## current goal"):
            in_goal = True
            continue
        if line.startswith("#"):
            if in_goal:
                break
            continue
        if in_goal:
            cleaned = line.lstrip("-* ").strip()
            if cleaned and not cleaned.startswith("("):
                return cleaned[:140]
    for raw in source_text.splitlines():
        line = raw.strip()
        if (
            line
            and not line.startswith("#")
            and not line.startswith("---")
            and not line.startswith("<!--")
            and not line.startswith(">")
        ):
            return line.lstrip("-* ").strip()[:140]
    return ""


def _redact_obj(obj: Any) -> tuple[Any, int]:
    """Recursively redact strings in JSON-serializable objects."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        total = 0
        out = []
        for item in obj:
            red, cnt = _redact_obj(item)
            out.append(red)
            total += cnt
        return out, total
    if isinstance(obj, dict):
        total = 0
        out_dict = {}
        for k, v in obj.items():
            red, cnt = _redact_obj(v)
            out_dict[k] = red
            total += cnt
        return out_dict, total
    return obj, 0


class SessionStore:
    """Manages ~/.xsession storage, index, and session operations."""

    def __init__(self, root: Path | None = None):
        env_root = os.environ.get("XSESSION_HOME")
        if root is not None:
            self.root = Path(root).expanduser().resolve()
        elif env_root:
            self.root = Path(env_root).expanduser().resolve()
        else:
            self.root = DEFAULT_ROOT.resolve()

        self.sessions_dir = self.root / "sessions"
        self.adapters_dir = self.root / "adapters"
        self.index_path = self.root / "index.json"

    def ensure_initialized(self) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.adapters_dir.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            atomic_write_json(self.index_path, {"version": 1, "sessions": {}})

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.ensure_initialized()
        lock_path = self.root / ".xsession.lock"
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def load_index(self) -> dict[str, Any]:
        self.ensure_initialized()
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {"version": 1, "sessions": {}}
        if not isinstance(data, dict) or "sessions" not in data:
            data = {"version": 1, "sessions": {}}
        return data

    def save_index(self, index_data: dict[str, Any]) -> None:
        index_data["updated_at"] = utc_now_iso()
        atomic_write_json(self.index_path, index_data)

    def session_dir(self, session_id: str) -> Path:
        return self.sessions_dir / session_id

    def _meta_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "meta.json"

    def _summary_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "summary.md"

    def _transcript_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "transcript.jsonl"

    def _read_meta(self, session_id: str) -> dict[str, Any]:
        path = self._meta_path(session_id)
        if not path.exists():
            raise XSessionError(f"Session metadata not found for id: {session_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def _sync_index_entry(self, meta: dict[str, Any], summary_text: str | None = None) -> None:
        index_data = self.load_index()
        sid = meta["id"]
        index_data["sessions"][sid] = {
            "id": sid,
            "name": meta["name"],
            "status": meta["status"],
            "cwd": meta.get("cwd", ""),
            "last_cli": meta.get("last_cli", ""),
            "updated_at": meta.get("updated_at", ""),
            "turn_count": meta.get("turn_count", 0),
            "summary_line": _extract_summary_line(summary_text)
            if summary_text is not None
            else index_data["sessions"].get(sid, {}).get("summary_line", ""),
        }
        self.save_index(index_data)

    def resolve_id(self, query: str) -> str:
        """Resolve an immutable session_id from exact id, id prefix, or name."""
        index_data = self.load_index()
        sessions: dict[str, dict[str, Any]] = index_data.get("sessions", {})

        # 1. Exact ID match
        if query in sessions:
            return query

        # 2. Unique ID prefix match
        prefix_matches = [sid for sid in sessions if sid.startswith(query)]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        if len(prefix_matches) > 1:
            raise XSessionError(
                f"Ambiguous session ID prefix '{query}'. Matches: {', '.join(prefix_matches)}",
                exit_code=1,
                details={"candidates": [sessions[sid] for sid in prefix_matches]},
            )

        # 3. Exact name match
        exact_name = [sid for sid, entry in sessions.items() if entry.get("name") == query]
        if len(exact_name) == 1:
            return exact_name[0]
        if len(exact_name) > 1:
            raise XSessionError(
                f"Multiple sessions share the name '{query}'. Specify the session ID instead.",
                exit_code=1,
                details={"candidates": [sessions[sid] for sid in exact_name]},
            )

        # 4. Case-insensitive name match
        q_lower = query.lower()
        ci_name = [
            sid for sid, entry in sessions.items() if str(entry.get("name", "")).lower() == q_lower
        ]
        if len(ci_name) == 1:
            return ci_name[0]
        if len(ci_name) > 1:
            raise XSessionError(
                f"Multiple sessions match '{query}' (case-insensitive). Specify the session ID.",
                exit_code=1,
                details={"candidates": [sessions[sid] for sid in ci_name]},
            )

        raise XSessionError(f"Session not found: '{query}'", exit_code=1)

    def create_session(
        self,
        name: str,
        cwd: str | None = None,
        cli: str = "unknown",
    ) -> dict[str, Any]:
        self.ensure_initialized()
        clean_name = name.strip()
        if not clean_name:
            raise XSessionError("Session name cannot be empty.")

        index_data = self.load_index()
        existing_active = [
            sid
            for sid, entry in index_data.get("sessions", {}).items()
            if entry.get("name") == clean_name and entry.get("status") == "active"
        ]
        if existing_active:
            raise XSessionError(
                f"An active session named '{clean_name}' already exists (id: {existing_active[0]}). "
                "Use 'xsession mount' or choose a different name.",
                exit_code=1,
                details={"existing_id": existing_active[0]},
            )

        sid = generate_uuidv7()
        now = utc_now_iso()
        resolved_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())
        git_state = get_git_state(resolved_cwd)

        initial_summary = (
            f"# {clean_name}\n\n"
            "## Goal\n(Not yet saved.)\n\n"
            "## Key Decisions & Constraints\n- (None yet)\n\n"
            "## Verified Results\n- (None yet)\n\n"
            "## In Progress & Next Steps\n- [ ] (Pending)\n\n"
            "## Key Files\n- (None yet)\n"
        )
        base_hash = sha256_text(initial_summary)

        meta = {
            "id": sid,
            "name": clean_name,
            "status": "active",
            "cwd": resolved_cwd,
            "git_branch": git_state.get("branch", ""),
            "git_head": git_state.get("head", ""),
            "last_cli": cli,
            "created_at": now,
            "updated_at": now,
            "summary_hash": base_hash,
            "summary_saved_at_line": 0,
            "turn_count": 0,
            "redaction_count": 0,
        }

        sdir = self.session_dir(sid)
        sdir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._meta_path(sid), meta)
        atomic_write_text(self._summary_path(sid), initial_summary)
        self._transcript_path(sid).touch(exist_ok=True)
        self._sync_index_entry(meta, initial_summary)

        return {
            "id": sid,
            "name": clean_name,
            "status": "active",
            "base_hash": base_hash,
            "path": str(sdir),
            "meta": meta,
        }

    def _latest_saved_line(
        self,
        meta: dict[str, Any],
        summary_path: Path,
        summary_text: str,
        records: list[dict[str, Any]],
    ) -> int:
        """Return the transcript line of the latest save by any client."""
        raw_saved_line = meta.get("summary_saved_at_line")
        if type(raw_saved_line) is int:
            return min(max(0, raw_saved_line), len(records))
        if not summary_text.strip() or _INITIAL_SUMMARY_MARKER in summary_text:
            return 0
        # Legacy session without summary_saved_at_line: count turns recorded
        # strictly after summary.md's last modification time as unsaved.
        try:
            mtime_dt = datetime.fromtimestamp(summary_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            return len(records)
        for idx, rec in enumerate(records):
            rec_dt = _parse_iso_ts(str(rec.get("ts") or ""))
            if rec_dt is not None and rec_dt > mtime_dt:
                return idx
        return len(records)

    def _unsaved_turns_for_mount(
        self,
        sid: str,
        meta: dict[str, Any],
        summary_path: Path,
        summary_text: str,
        *,
        exclude_client: str | None = None,
        max_chars: int = DEFAULT_MAX_PULL_CHARS,
    ) -> dict[str, Any]:
        """Return the turns that no summary covers.

        Each turn is compared with the last save of the client that wrote it, so one
        client's save never hides another's unsaved turns.
        """
        from .sync import _load_refs

        records = _read_transcript_lines(self._transcript_path(sid))
        total_lines = len(records)
        latest = self._latest_saved_line(meta, summary_path, summary_text, records)

        slots = parse_summary_slots(summary_text)
        saved_lines: dict[str, int] = {}
        if slots:
            # A mounted client without a slot is covered only by the summary that existed
            # before per-client slots, if there was one.
            for client, entry in _load_refs(self)["clients"].items():
                if isinstance(entry, dict) and entry.get("session_id") == sid:
                    saved_lines[client] = int(meta.get("legacy_saved_at_line") or 0)
            saved_lines.update((client, slot["saved_at_line"]) for client, slot in slots.items())

        def is_unsaved(idx: int, rec: dict[str, Any]) -> bool:
            for client, line in saved_lines.items():
                if _is_same_client(rec, client):
                    return idx >= line
            # Unmounted clients and delegated tasks have no slot of their own.
            return idx >= latest

        unsaved = [
            (idx, rec)
            for idx, rec in enumerate(records)
            if is_unsaved(idx, rec) and not (exclude_client and _is_same_client(rec, exclude_client))
        ]
        saved_at_line = unsaved[0][0] if unsaved else total_lines
        formatted = _format_turns_window(
            [rec for _, rec in unsaved],
            max_chars=max_chars,
            header="",
            omitted_notice="(... older unsaved turns omitted; run 'xsession tail' for full history)",
        )
        return {
            "since_line": saved_at_line,
            "total_lines": total_lines,
            "behind_lines": max(0, total_lines - saved_at_line),
            "count": formatted["count"],
            "shown": formatted["shown"],
            "truncated": formatted["truncated"],
            "text": formatted["text"],
        }

    def mount_session(
        self,
        query: str,
        cwd: str | None = None,
        *,
        cli: str | None = None,
        native_id: str | None = None,
        max_unsaved_chars: int = DEFAULT_MAX_PULL_CHARS,
    ) -> dict[str, Any]:
        sid = self.resolve_id(query)
        meta = self._read_meta(sid)
        summary_path = self._summary_path(sid)
        summary_text = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
        slots = parse_summary_slots(summary_text)

        clean_cli = (cli or "").strip()
        clean_nid = (native_id or "").strip()
        client_key = f"{clean_cli}:{clean_nid}" if (clean_cli and clean_cli != "unknown" and clean_nid) else None

        if client_key and client_key in slots:
            base_hash = sha256_text(slots[client_key]["body"])
        else:
            base_hash = sha256_text(summary_text)

        check_cwd = cwd or meta.get("cwd") or os.getcwd()
        git_drift = compute_git_drift(
            check_cwd,
            saved_branch=meta.get("git_branch"),
            saved_head=meta.get("git_head"),
        )
        unsaved_turns = self._unsaved_turns_for_mount(
            sid,
            meta,
            summary_path,
            summary_text,
            exclude_client=client_key,
            max_chars=max_unsaved_chars,
        )

        return {
            "id": sid,
            "name": meta["name"],
            "status": meta["status"],
            "base_hash": base_hash,
            "meta": meta,
            "summary": summary_text,
            "summary_slots": summary_slot_metadata(slots),
            "git_drift": git_drift,
            "unsaved_turns": unsaved_turns,
        }

    def _remove_summary_slot_unlocked(self, session_id: str, client_key: str) -> dict[str, Any]:
        """Remove a client's summary slot from summary.md; caller must hold self.lock()."""
        meta_path = self._meta_path(session_id)
        summary_path = self._summary_path(session_id)
        if not meta_path.exists() or not summary_path.exists():
            return {"removed": False, "remaining_slots": 0, "summary_saved_at_line": 0}

        summary_text = summary_path.read_text(encoding="utf-8")
        slots = parse_summary_slots(summary_text)
        if client_key not in slots:
            return {
                "removed": False,
                "remaining_slots": len(slots),
                "summary_saved_at_line": max((int(s.get("saved_at_line", 0)) for s in slots.values()), default=0),
            }

        del slots[client_key]
        new_summary = render_summary_slots(slots)
        atomic_write_text(summary_path, new_summary)
        new_hash = sha256_text(new_summary)
        new_saved_at_line = max((int(s.get("saved_at_line", 0)) for s in slots.values()), default=0)

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["summary_hash"] = new_hash
        meta["summary_saved_at_line"] = new_saved_at_line
        meta["updated_at"] = utc_now_iso()
        atomic_write_json(meta_path, meta)
        self._sync_index_entry(meta, new_summary)

        return {
            "removed": True,
            "remaining_slots": len(slots),
            "summary_saved_at_line": new_saved_at_line,
        }

    def _shift_saved_lines_unlocked(
        self, session_id: str, meta: dict[str, Any], removed: list[int]
    ) -> None:
        """Move saved line numbers after a rewind removed the given transcript indexes.

        Updates `meta` in place; the caller must write it and hold self.lock().
        """
        for key in ("summary_saved_at_line", "legacy_saved_at_line"):
            if type(meta.get(key)) is int:
                meta[key] = _shift_line(meta[key], removed)

        summary_path = self._summary_path(session_id)
        slots = parse_summary_slots(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
        if slots:
            for slot in slots.values():
                slot["saved_at_line"] = _shift_line(slot["saved_at_line"], removed)
            new_summary = render_summary_slots(slots)
            atomic_write_text(summary_path, new_summary)
            meta["summary_hash"] = sha256_text(new_summary)

    def remove_summary_slot(self, session_id: str, client_key: str) -> dict[str, Any]:
        """Remove a client's summary slot from summary.md under the store lock."""
        with self.lock():
            return self._remove_summary_slot_unlocked(session_id, client_key)

    def _existing_turn_ids(self, transcript_path: Path) -> set[str]:
        ids: set[str] = set()
        if not transcript_path.exists():
            return ids
        with transcript_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    tid = rec.get("turn_id")
                    if tid:
                        ids.add(str(tid))
                except json.JSONDecodeError:
                    continue
        return ids

    def save_session(
        self,
        query: str,
        summary_text: str,
        cli: str = "unknown",
        cwd: str | None = None,
        native_id: str | None = None,
        log_path: str | None = None,
        base_hash: str | None = None,
        force: bool = False,
        summary_only: bool = False,
    ) -> dict[str, Any]:
        with self.lock():
            sid = self.resolve_id(query)
            meta = self._read_meta(sid)
            summary_path = self._summary_path(sid)
            current_summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
            current_file_hash = sha256_text(current_summary)
            existing_slots = parse_summary_slots(current_summary)

            resolved_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())
            clean_cli = (cli or "").strip()
            effective_native_id = (native_id or "").strip() or None
            detected_log: str | None = None
            raw_turns: list[dict[str, Any]] = []
            transcript_note = "summary-only"

            if not summary_only:
                adapters = discover_adapters(self.adapters_dir)
                adapter = adapters.get(cli)
                if adapter is None:
                    raise XSessionError(
                        f"No adapter found for CLI '{cli}' in {self.adapters_dir}. "
                        "Pass --summary-only to save without transcript capture, or onboard this CLI via BOOTSTRAP.md.",
                        exit_code=3,
                        details={"available_adapters": sorted(adapters.keys())},
                    )

                if log_path:
                    resolved_log = Path(log_path).expanduser().resolve()
                    if not resolved_log.exists():
                        raise XSessionError(f"Specified --log-path does not exist: {resolved_log}", exit_code=3)
                    resolved_native_id = effective_native_id
                else:
                    resolved_log, resolved_native_id, err = adapter.detect_log(
                        cwd=resolved_cwd,
                        native_session_id=effective_native_id,
                    )
                    if err:
                        raise XSessionError(
                            f"Could not uniquely locate native log for '{cli}': {err}. "
                            "Pass --native-id, --log-path, or --summary-only.",
                            exit_code=3,
                        )
                    if resolved_log is None:
                        raise XSessionError(
                            f"No native log found for '{cli}'. Pass --log-path or --summary-only.",
                            exit_code=3,
                        )

                detected_log = str(resolved_log)
                raw_turns = adapter.parse_turns(resolved_log, native_id=resolved_native_id)
                if not resolved_native_id and clean_cli and clean_cli != "unknown":
                    resolved_native_id = _infer_native_id_from_turns(clean_cli, raw_turns)
                if resolved_native_id:
                    effective_native_id = resolved_native_id
                transcript_note = f"captured from {resolved_log.name}"

            client_key = (
                f"{clean_cli}:{effective_native_id}"
                if (clean_cli and clean_cli != "unknown" and effective_native_id)
                else None
            )

            # Optimistic concurrency check: per-slot when client_key is known so
            # peers saving to their own slots never conflict with each other.
            if base_hash and not force:
                if client_key is not None:
                    existing_slot = existing_slots.get(client_key)
                    if existing_slot is not None:
                        slot_hash = sha256_text(existing_slot["body"])
                        if base_hash not in {slot_hash, current_file_hash}:
                            raise XSessionError(
                                f"Conflict detected for session '{meta['name']}' ({sid}) slot '{client_key}': "
                                f"slot changed on disk (expected {base_hash}, found {slot_hash}). "
                                "Re-mount to inspect changes or pass --force to overwrite.",
                                exit_code=2,
                                details={
                                    "id": sid,
                                    "slot": client_key,
                                    "expected_hash": base_hash,
                                    "current_hash": slot_hash,
                                },
                            )
                    elif not existing_slots and base_hash != current_file_hash:
                        raise XSessionError(
                            f"Conflict detected for session '{meta['name']}' ({sid}): "
                            f"summary.md changed on disk (expected {base_hash}, found {current_file_hash}). "
                            "Re-mount to inspect changes or pass --force to overwrite.",
                            exit_code=2,
                            details={
                                "id": sid,
                                "expected_hash": base_hash,
                                "current_hash": current_file_hash,
                            },
                        )
                elif base_hash != current_file_hash:
                    raise XSessionError(
                        f"Conflict detected for session '{meta['name']}' ({sid}): "
                        f"summary.md changed on disk (expected {base_hash}, found {current_file_hash}). "
                        "Re-mount to inspect changes or pass --force to overwrite.",
                        exit_code=2,
                        details={
                            "id": sid,
                            "expected_hash": base_hash,
                            "current_hash": current_file_hash,
                        },
                    )

            added_turns = 0
            redaction_count = 0
            transcript_path = self._transcript_path(sid)
            if not summary_only:
                existing_ids = self._existing_turn_ids(transcript_path)
                new_lines: list[str] = []
                for turn in raw_turns:
                    tid = str(turn.get("turn_id", ""))
                    if not tid or tid in existing_ids:
                        continue
                    redacted_turn, cnt = _redact_obj(turn)
                    redaction_count += cnt
                    if client_key and not redacted_turn.get("client"):
                        redacted_turn["client"] = client_key
                    new_lines.append(json.dumps(redacted_turn, ensure_ascii=False))
                    existing_ids.add(tid)

                if new_lines:
                    with transcript_path.open("a", encoding="utf-8") as fh:
                        fh.write("\n".join(new_lines) + "\n")
                    added_turns = len(new_lines)

            records = _read_transcript_lines(transcript_path)
            total_lines = len(records)

            redacted_summary, sum_redactions = redact_text(summary_text)
            redaction_count += sum_redactions
            clean_body = _sanitize_slot_body(redacted_summary)

            git_state = get_git_state(resolved_cwd)
            now = utc_now_iso()
            git_branch = git_state.get("branch", meta.get("git_branch", ""))
            git_head = git_state.get("head", meta.get("git_head", ""))

            slot_key: str | None = None
            if client_key is not None:
                if not existing_slots:
                    # The first slot replaces an unslotted summary, which covered every client.
                    meta["legacy_saved_at_line"] = self._latest_saved_line(
                        meta, summary_path, current_summary, records
                    )
                slot_key = client_key
                new_slot = {
                    "client": slot_key,
                    "cli": clean_cli,
                    "native_id": effective_native_id or "",
                    "updated_at": now,
                    "saved_at_line": total_lines,
                    "cwd": resolved_cwd,
                    "git_branch": git_branch,
                    "git_head": git_head,
                    "body": clean_body,
                }
                existing_slots = {
                    slot_key: new_slot,
                    **{k: v for k, v in existing_slots.items() if k != slot_key},
                }
                final_summary = render_summary_slots(existing_slots)
                atomic_write_text(summary_path, final_summary)
                returned_hash = sha256_text(clean_body)
                file_hash = sha256_text(final_summary)
                saved_at_line = max(int(s.get("saved_at_line", 0)) for s in existing_slots.values())
            elif existing_slots:
                slot_key = f"{clean_cli or 'unknown'}:manual"
                new_slot = {
                    "client": slot_key,
                    "cli": clean_cli or "unknown",
                    "native_id": "",
                    "updated_at": now,
                    "saved_at_line": total_lines,
                    "cwd": resolved_cwd,
                    "git_branch": git_branch,
                    "git_head": git_head,
                    "body": clean_body,
                }
                existing_slots = {
                    slot_key: new_slot,
                    **{k: v for k, v in existing_slots.items() if k != slot_key},
                }
                final_summary = render_summary_slots(existing_slots)
                atomic_write_text(summary_path, final_summary)
                returned_hash = sha256_text(clean_body)
                file_hash = sha256_text(final_summary)
                saved_at_line = max(int(s.get("saved_at_line", 0)) for s in existing_slots.values())
            else:
                final_summary = redacted_summary.rstrip() + "\n"
                atomic_write_text(summary_path, final_summary)
                returned_hash = sha256_text(final_summary)
                file_hash = returned_hash
                saved_at_line = total_lines

            was_archived = meta.get("status") == "archived"
            meta["status"] = "active"
            meta["cwd"] = resolved_cwd
            meta["git_branch"] = git_branch
            meta["git_head"] = git_head
            meta["last_cli"] = cli
            meta["updated_at"] = now
            meta["summary_hash"] = file_hash
            meta["summary_saved_at_line"] = saved_at_line
            meta["turn_count"] = total_lines
            meta["redaction_count"] = int(meta.get("redaction_count", 0)) + redaction_count

            atomic_write_json(self._meta_path(sid), meta)
            self._sync_index_entry(meta, final_summary)

            return {
                "id": sid,
                "name": meta["name"],
                "status": meta["status"],
                "reactivated": was_archived,
                "base_hash": returned_hash,
                "slot": slot_key,
                "summary_saved_at_line": saved_at_line,
                "added_turns": added_turns,
                "total_turns": meta["turn_count"],
                "redactions": redaction_count,
                "transcript_source": detected_log,
                "transcript_note": transcript_note,
                "meta": meta,
            }

    def list_sessions(self, mode: str = "active") -> list[dict[str, Any]]:
        index_data = self.load_index()
        items = list(index_data.get("sessions", {}).values())
        if mode == "active":
            items = [x for x in items if x.get("status") == "active"]
        elif mode == "archived":
            items = [x for x in items if x.get("status") == "archived"]
        items.sort(key=lambda x: str(x.get("updated_at", "")), reverse=True)
        return items

    def rename_session(self, query: str, new_name: str) -> dict[str, Any]:
        clean_name = new_name.strip()
        if not clean_name:
            raise XSessionError("New session name cannot be empty.")
        sid = self.resolve_id(query)
        meta = self._read_meta(sid)
        old_name = meta["name"]
        meta["name"] = clean_name
        meta["updated_at"] = utc_now_iso()
        atomic_write_json(self._meta_path(sid), meta)
        summary_path = self._summary_path(sid)
        summary_text = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
        self._sync_index_entry(meta, summary_text)
        return {"id": sid, "old_name": old_name, "new_name": clean_name}

    def set_status(self, query: str, status: str) -> dict[str, Any]:
        if status not in {"active", "archived"}:
            raise XSessionError(f"Invalid status: {status}")
        sid = self.resolve_id(query)
        meta = self._read_meta(sid)
        old_status = meta["status"]
        meta["status"] = status
        meta["updated_at"] = utc_now_iso()
        atomic_write_json(self._meta_path(sid), meta)
        summary_path = self._summary_path(sid)
        summary_text = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
        self._sync_index_entry(meta, summary_text)
        return {"id": sid, "name": meta["name"], "old_status": old_status, "status": status}

    def read_turns(self, query: str) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        sid = self.resolve_id(query)
        meta = self._read_meta(sid)
        tpath = self._transcript_path(sid)
        turns: list[dict[str, Any]] = []
        if tpath.exists():
            with tpath.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        turns.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return sid, meta, turns

    def search_turns(
        self,
        query: str,
        keyword: str,
        role: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        sid, meta, turns = self.read_turns(query)
        needle = keyword.lower()
        matches: list[dict[str, Any]] = []
        for idx, turn in enumerate(turns):
            if role and turn.get("role") != role:
                continue
            blob = json.dumps(turn, ensure_ascii=False).lower()
            if needle in blob:
                matches.append({"index": idx, **turn})
        return {
            "id": sid,
            "name": meta["name"],
            "query": keyword,
            "total_matches": len(matches),
            "matches": matches[-limit:],
        }

    def tail_turns(
        self,
        query: str,
        count: int = 10,
        role: str | None = None,
    ) -> dict[str, Any]:
        sid, meta, turns = self.read_turns(query)
        if role:
            turns = [t for t in turns if t.get("role") == role]
        return {
            "id": sid,
            "name": meta["name"],
            "total_turns": len(turns),
            "turns": turns[-count:] if count > 0 else [],
        }
