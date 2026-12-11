"""Core storage engine for xsession."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adapter_base import discover_adapters
from .git_info import compute_git_drift, get_git_state
from .redact import redact_text

DEFAULT_ROOT = Path.home() / ".xsession"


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


def _extract_summary_line(summary_text: str) -> str:
    """Extract a short one-line description from summary.md."""
    in_goal = False
    for raw in summary_text.splitlines():
        line = raw.strip()
        if not line:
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
    for raw in summary_text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and not line.startswith("---"):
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

    def _sync_index_entry(self, meta: dict[str, Any], summary_text: str = "") -> None:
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
            if summary_text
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

    def mount_session(self, query: str, cwd: str | None = None) -> dict[str, Any]:
        sid = self.resolve_id(query)
        meta = self._read_meta(sid)
        summary_path = self._summary_path(sid)
        summary_text = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
        base_hash = sha256_text(summary_text)

        check_cwd = cwd or meta.get("cwd") or os.getcwd()
        git_drift = compute_git_drift(
            check_cwd,
            saved_branch=meta.get("git_branch"),
            saved_head=meta.get("git_head"),
        )

        return {
            "id": sid,
            "name": meta["name"],
            "status": meta["status"],
            "base_hash": base_hash,
            "meta": meta,
            "summary": summary_text,
            "git_drift": git_drift,
        }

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
        sid = self.resolve_id(query)
        meta = self._read_meta(sid)
        summary_path = self._summary_path(sid)
        current_summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
        current_hash = sha256_text(current_summary)

        if base_hash and not force and base_hash != current_hash:
            raise XSessionError(
                f"Conflict detected for session '{meta['name']}' ({sid}): "
                f"summary.md changed on disk (expected {base_hash}, found {current_hash}). "
                "Re-mount to inspect changes or pass --force to overwrite.",
                exit_code=2,
                details={
                    "id": sid,
                    "expected_hash": base_hash,
                    "current_hash": current_hash,
                },
            )

        resolved_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())
        added_turns = 0
        redaction_count = 0
        transcript_note = "summary-only"
        detected_log: str | None = None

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
                resolved_native_id = native_id
            else:
                resolved_log, resolved_native_id, err = adapter.detect_log(
                    cwd=resolved_cwd,
                    native_session_id=native_id,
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
            transcript_path = self._transcript_path(sid)
            existing_ids = self._existing_turn_ids(transcript_path)

            new_lines: list[str] = []
            for turn in raw_turns:
                tid = str(turn.get("turn_id", ""))
                if not tid or tid in existing_ids:
                    continue
                redacted_turn, cnt = _redact_obj(turn)
                redaction_count += cnt
                new_lines.append(json.dumps(redacted_turn, ensure_ascii=False))
                existing_ids.add(tid)

            if new_lines:
                with transcript_path.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(new_lines) + "\n")
                added_turns = len(new_lines)
            transcript_note = f"captured from {resolved_log.name}"

        redacted_summary, sum_redactions = redact_text(summary_text)
        redaction_count += sum_redactions
        atomic_write_text(summary_path, redacted_summary.rstrip() + "\n")
        new_hash = sha256_text(redacted_summary.rstrip() + "\n")

        git_state = get_git_state(resolved_cwd)
        was_archived = meta.get("status") == "archived"
        meta["status"] = "active"
        meta["cwd"] = resolved_cwd
        meta["git_branch"] = git_state.get("branch", meta.get("git_branch", ""))
        meta["git_head"] = git_state.get("head", meta.get("git_head", ""))
        meta["last_cli"] = cli
        meta["updated_at"] = utc_now_iso()
        meta["summary_hash"] = new_hash
        meta["turn_count"] = len(self._existing_turn_ids(self._transcript_path(sid)))
        meta["redaction_count"] = int(meta.get("redaction_count", 0)) + redaction_count

        atomic_write_json(self._meta_path(sid), meta)
        self._sync_index_entry(meta, redacted_summary)

        return {
            "id": sid,
            "name": meta["name"],
            "status": meta["status"],
            "reactivated": was_archived,
            "base_hash": new_hash,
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
