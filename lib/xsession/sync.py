"""Git-style live sync (refs.json, push, pull, status, unmount) for xsession."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .adapter_base import discover_adapters
from .store import (
    DEFAULT_MAX_PULL_CHARS,
    SessionStore,
    XSessionError,
    _INITIAL_SUMMARY_MARKER,
    _format_pull_turn,
    _format_turns_window,
    _is_same_client,
    _parse_iso_ts,
    _read_transcript_lines,
    _redact_obj,
    _shift_line,
    atomic_write_json,
    atomic_write_text,
    parse_summary_slots,
    sha256_text,
    utc_now_iso,
)


def make_client_key(cli: str, native_id: str) -> str:
    clean_cli = cli.strip()
    clean_id = native_id.strip()
    if not clean_cli or not clean_id:
        raise XSessionError("Both --cli and --native-id are required for client binding.")
    return f"{clean_cli}:{clean_id}"


@contextmanager
def _store_lock(store: SessionStore) -> Iterator[None]:
    with store.lock():
        yield


def _refs_path(store: SessionStore) -> Path:
    return store.root / "refs.json"


def _load_refs(store: SessionStore) -> dict[str, Any]:
    path = _refs_path(store)
    if not path.exists():
        return {"version": 1, "clients": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "clients": {}}
    if not isinstance(data, dict) or not isinstance(data.get("clients"), dict):
        return {"version": 1, "clients": {}}
    return data


def _save_refs(store: SessionStore, refs: dict[str, Any]) -> None:
    refs["updated_at"] = utc_now_iso()
    atomic_write_json(_refs_path(store), refs)


def bind_client(
    store: SessionStore,
    session_id: str,
    cli: str,
    native_id: str,
) -> dict[str, Any]:
    """Register or update a client's active mount in refs.json."""
    client_key = make_client_key(cli, native_id)
    with _store_lock(store):
        tpath = store.session_dir(session_id) / "transcript.jsonl"
        total_lines = len(_read_transcript_lines(tpath))
        refs = _load_refs(store)
        previous = refs["clients"].get(client_key)
        remount = isinstance(previous, dict) and previous.get("session_id") == session_id
        entry = {
            "session_id": session_id,
            "cli": cli,
            "native_id": native_id,
            "head_line": total_lines,
            # Compactions up to this time need no save request. See request_save_after_compaction.
            "compaction_seen_at": previous.get("compaction_seen_at", "") if remount else utc_now_iso(),
            "updated_at": utc_now_iso(),
        }
        refs["clients"][client_key] = entry
        _save_refs(store, refs)
        return {"client": client_key, **entry}


def unmount_client(
    store: SessionStore,
    cli: str,
    native_id: str,
) -> dict[str, Any]:
    """Remove a client's active mount from refs.json and its summary slot from summary.md."""
    client_key = make_client_key(cli, native_id)
    with _store_lock(store):
        refs = _load_refs(store)
        removed = refs["clients"].pop(client_key, None)
        if removed is not None:
            _save_refs(store, refs)
        sid = removed.get("session_id") if isinstance(removed, dict) else None
        slot_removed = False
        remaining_slots: int | None = None
        if isinstance(sid, str) and sid:
            slot_res = store._remove_summary_slot_unlocked(sid, client_key)
            slot_removed = bool(slot_res.get("removed", False))
            remaining_slots = int(slot_res.get("remaining_slots", 0))
        return {
            "client": client_key,
            "unmounted": removed is not None,
            "session_id": sid,
            "summary_slot_removed": slot_removed,
            "remaining_summary_slots": remaining_slots,
        }


def client_status(
    store: SessionStore,
    cli: str,
    native_id: str,
) -> dict[str, Any]:
    """Return mount and sync status for a client."""
    client_key = make_client_key(cli, native_id)
    with _store_lock(store):
        refs = _load_refs(store)
        entry = refs["clients"].get(client_key)
        if not isinstance(entry, dict):
            return {"client": client_key, "mounted": False}

        sid = str(entry["session_id"])
        meta_path = store.session_dir(sid) / "meta.json"
        if not meta_path.exists():
            return {"client": client_key, "mounted": False, "stale_session_id": sid}

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        tpath = store.session_dir(sid) / "transcript.jsonl"
        total_lines = len(_read_transcript_lines(tpath))
        head_line = int(entry.get("head_line", 0))
        peers = [
            k
            for k, v in refs["clients"].items()
            if isinstance(v, dict) and v.get("session_id") == sid
        ]
        return {
            "client": client_key,
            "mounted": True,
            "session_id": sid,
            "name": meta.get("name", ""),
            "status": meta.get("status", ""),
            "head_line": head_line,
            "total_lines": total_lines,
            "behind_lines": max(0, total_lines - head_line),
            "active_clients": sorted(peers),
        }


def _log_signature(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_mtime:.6f}:{st.st_size}"
    except OSError:
        return ""


def _push_client_unlocked(
    store: SessionStore,
    refs: dict[str, Any],
    client_key: str,
    cli: str,
    native_id: str,
    *,
    cwd: str | None = None,
    log_path: str | None = None,
    skip_if_unchanged: bool = False,
    advance_self_head: bool = True,
) -> dict[str, Any]:
    """Internal push implementation; caller must hold _store_lock(store)."""
    entry = refs["clients"].get(client_key)
    if not isinstance(entry, dict):
        return {"client": client_key, "mounted": False, "added": 0, "rewound": 0}

    sid = str(entry["session_id"])
    sdir = store.session_dir(sid)
    meta_path = sdir / "meta.json"
    if not meta_path.exists():
        return {"client": client_key, "mounted": False, "added": 0, "rewound": 0}

    adapters = discover_adapters(store.adapters_dir)
    adapter = adapters.get(cli)
    if adapter is None:
        if skip_if_unchanged:
            return {"client": client_key, "mounted": True, "session_id": sid, "added": 0, "rewound": 0}
        raise XSessionError(f"No adapter found for CLI '{cli}'.", exit_code=3)

    if log_path:
        resolved_log = Path(log_path).expanduser().resolve()
        if not resolved_log.exists():
            if skip_if_unchanged:
                return {"client": client_key, "mounted": True, "session_id": sid, "added": 0, "rewound": 0}
            raise XSessionError(f"Log path does not exist: {resolved_log}", exit_code=3)
        resolved_native_id = native_id
    else:
        resolved_log, resolved_native_id, err = adapter.detect_log(
            cwd=cwd or "",
            native_session_id=native_id,
        )
        if err or resolved_log is None:
            return {
                "client": client_key,
                "mounted": True,
                "session_id": sid,
                "added": 0,
                "rewound": 0,
                "skipped_reason": err or "native log not found",
            }

    sig = _log_signature(resolved_log)
    if skip_if_unchanged and sig and entry.get("last_log_sig") == sig:
        return {
            "client": client_key,
            "mounted": True,
            "session_id": sid,
            "added": 0,
            "rewound": 0,
            "skipped_unchanged": True,
        }

    raw_turns = adapter.parse_turns(resolved_log, native_id=resolved_native_id)
    redaction_count = 0
    new_by_id: dict[str, dict[str, Any]] = {}
    for turn in raw_turns:
        tid = str(turn.get("turn_id", ""))
        if not tid:
            continue
        redacted_turn, cnt = _redact_obj(turn)
        redaction_count += cnt
        redacted_turn["client"] = client_key
        # If an adapter emits duplicate turn_ids, keep only the latest occurrence.
        if tid in new_by_id:
            del new_by_id[tid]
        new_by_id[tid] = redacted_turn
    normalized_turns = list(new_by_id.values())

    tpath = sdir / "transcript.jsonl"
    existing = _read_transcript_lines(tpath)

    # Detect in-place rewind/truncation for this client's non-rewind turns
    removed: list[int] = []
    kept_records: list[dict[str, Any]] = []
    for idx, rec in enumerate(existing):
        is_rewind_evt = (rec.get("meta") or {}).get("event") == "rewind"
        if not is_rewind_evt and _is_same_client(rec, client_key):
            tid = str(rec.get("turn_id", ""))
            replacement = new_by_id.get(tid)
            if replacement is None or replacement.get("content") != rec.get("content"):
                removed.append(idx)
                continue
        kept_records.append(rec)
    rewound_count = len(removed)

    existing_ids = {str(r.get("turn_id", "")) for r in kept_records if r.get("turn_id")}
    to_append = [t for t in normalized_turns if str(t.get("turn_id", "")) not in existing_ids]

    changed = rewound_count > 0 or len(to_append) > 0
    if rewound_count > 0:
        rewind_notice = {
            "turn_id": f"xsession:rewind:{client_key}:{time.time_ns() // 1_000_000}",
            "ts": utc_now_iso(),
            "cli": cli,
            "client": client_key,
            "role": "system",
            "content": (
                f"[xsession] {cli} rewound {rewound_count} turn(s); "
                f"earlier turns from {client_key} were removed."
            ),
            "meta": {"event": "rewind", "rewound_count": rewound_count},
        }
        notice_idx = len(kept_records)
        final_records = kept_records + [rewind_notice] + to_append
        atomic_write_text(
            tpath,
            "\n".join(json.dumps(r, ensure_ascii=False) for r in final_records) + "\n",
        )
        # Keep each peer's place, so its next pull has its unread turns and the rewind notice
        for peer_key, peer_entry in refs["clients"].items():
            if peer_key == client_key or not isinstance(peer_entry, dict):
                continue
            if peer_entry.get("session_id") == sid:
                peer_head = _shift_line(int(peer_entry.get("head_line", 0)), removed)
                peer_entry["head_line"] = min(peer_head, notice_idx)
        total_lines = len(final_records)
    elif to_append:
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r, ensure_ascii=False) for r in to_append) + "\n")
        total_lines = len(existing) + len(to_append)
    else:
        total_lines = len(existing)

    if advance_self_head:
        entry["head_line"] = total_lines
    if sig:
        entry["last_log_sig"] = sig
    entry["updated_at"] = utc_now_iso()
    _save_refs(store, refs)

    if changed:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["turn_count"] = total_lines
        meta["last_cli"] = cli
        meta["updated_at"] = utc_now_iso()
        meta["redaction_count"] = int(meta.get("redaction_count", 0)) + redaction_count
        if removed:
            store._shift_saved_lines_unlocked(sid, meta, removed)
        atomic_write_json(meta_path, meta)
        store._sync_index_entry(meta)

    return {
        "client": client_key,
        "mounted": True,
        "session_id": sid,
        "added": len(to_append),
        "rewound": rewound_count,
        "total_lines": total_lines,
        "redactions": redaction_count,
    }


def _sync_peers_unlocked(
    store: SessionStore,
    refs: dict[str, Any],
    session_id: str,
    exclude_client: str | None = None,
) -> int:
    """Best-effort lazy push for peer clients whose native logs changed since last push."""
    total_added = 0
    for peer_key, peer_entry in list(refs["clients"].items()):
        if peer_key == exclude_client or not isinstance(peer_entry, dict):
            continue
        if peer_entry.get("session_id") != session_id:
            continue
        peer_cli = str(peer_entry.get("cli", "") or "")
        peer_native_id = str(peer_entry.get("native_id", "") or "")
        if not peer_cli or not peer_native_id:
            continue
        try:
            res = _push_client_unlocked(
                store,
                refs,
                peer_key,
                peer_cli,
                peer_native_id,
                skip_if_unchanged=True,
                advance_self_head=False,
            )
            total_added += int(res.get("added", 0))
        except Exception:
            continue
    return total_added


def sync_session_peers(
    store: SessionStore,
    session_id: str,
    exclude_client: str | None = None,
) -> int:
    """Catch up any peer clients mounted to session_id whose native logs have unpushed turns."""
    with _store_lock(store):
        refs = _load_refs(store)
        return _sync_peers_unlocked(store, refs, session_id, exclude_client=exclude_client)


def push_client(
    store: SessionStore,
    cli: str,
    native_id: str,
    cwd: str | None = None,
    log_path: str | None = None,
) -> dict[str, Any]:
    """Push incremental native turns from a mounted client into transcript.jsonl.

    Handles both append-only growth and in-place rewind truncation.
    """
    client_key = make_client_key(cli, native_id)
    with _store_lock(store):
        refs = _load_refs(store)
        return _push_client_unlocked(
            store,
            refs,
            client_key,
            cli,
            native_id,
            cwd=cwd,
            log_path=log_path,
            skip_if_unchanged=False,
            advance_self_head=True,
        )


def request_save_after_compaction(
    store: SessionStore,
    cli: str,
    native_id: str,
    log_path: str | None = None,
) -> str:
    """Return a request to save, or "" unless the client was compacted after its last save.

    A turn-end hook passes the text to the agent. Each compaction is requested only once.
    """
    client_key = make_client_key(cli, native_id)
    with _store_lock(store):
        refs = _load_refs(store)
        entry = refs["clients"].get(client_key)
        adapter = discover_adapters(store.adapters_dir).get(cli)
        if not isinstance(entry, dict) or adapter is None or adapter.last_compaction is None:
            return ""
        log = Path(log_path) if log_path else adapter.detect_log(cwd="", native_session_id=native_id)[0]
        summary_path = store.session_dir(str(entry["session_id"])) / "summary.md"
        if log is None or not log.exists() or not summary_path.exists():
            return ""

        compacted = adapter.last_compaction(log, native_id=native_id)
        compacted_at = _parse_iso_ts(compacted)
        if compacted_at is None:
            return ""

        summary = summary_path.read_text(encoding="utf-8")
        slots = parse_summary_slots(summary)
        slot = slots.get(client_key)
        saved_at = None
        base_hash = sha256_text(summary)
        if slot:
            saved_at = _parse_iso_ts(slot["updated_at"])
            base_hash = sha256_text(slot["body"])
            first_step = f"First read the '{client_key}' section of {summary_path}. Update it and keep what is still valid."
        elif slots or not summary.strip() or _INITIAL_SUMMARY_MARKER in summary:
            first_step = "This conversation has no saved summary yet."
        else:
            saved_at = datetime.fromtimestamp(summary_path.stat().st_mtime, tz=timezone.utc)
            first_step = f"First read all of {summary_path}. Your save replaces it, so keep what is still valid."

        seen_at = _parse_iso_ts(str(entry.get("compaction_seen_at") or ""))
        if any(known is not None and compacted_at <= known for known in (saved_at, seen_at)):
            return ""

        entry["compaction_seen_at"] = compacted
        _save_refs(store, refs)
        return (
            "[xsession] This conversation was compacted after its last save. Follow the xsession skill to run "
            f"`xsession save` now for session {entry['session_id']} (--cli {cli} --native-id {native_id} "
            f"--base-hash {base_hash}). {first_step} Then reply with one short line, and do not start or "
            "continue any other work."
        )


def _covering_summary_notices(
    summary_path: Path,
    omitted: list[dict[str, Any]],
    first_line: int,
    client_key: str,
) -> list[str]:
    """Point to each peer summary that covers turns a trimmed pull left out."""
    if not omitted or not summary_path.exists():
        return []
    notices: list[str] = []
    for peer, slot in parse_summary_slots(summary_path.read_text(encoding="utf-8")).items():
        covered = omitted[: max(0, slot["saved_at_line"] - first_line)]
        if peer != client_key and any(_is_same_client(r, peer) and _format_pull_turn(r) for r in covered):
            notices.append(
                f"SYSTEM: [xsession] {slot['cli']} saved its summary at {slot['updated_at']}, and it covers "
                f"turns omitted above. If you need them, read the '{peer}' section of {summary_path}."
            )
    return notices


def pull_client(
    store: SessionStore,
    cli: str,
    native_id: str,
    max_chars: int = DEFAULT_MAX_PULL_CHARS,
) -> dict[str, Any]:
    """Pull unseen turns written by other clients since this client's head_line."""
    client_key = make_client_key(cli, native_id)
    with _store_lock(store):
        refs = _load_refs(store)
        entry = refs["clients"].get(client_key)
        if not isinstance(entry, dict):
            return {"client": client_key, "mounted": False, "count": 0, "text": ""}

        sid = str(entry["session_id"])
        sdir = store.session_dir(sid)
        meta_path = sdir / "meta.json"
        if not meta_path.exists():
            return {"client": client_key, "mounted": False, "count": 0, "text": ""}

        # Lazily catch up any peer clients whose native logs updated without a Stop push.
        _sync_peers_unlocked(store, refs, sid, exclude_client=client_key)

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        tpath = sdir / "transcript.jsonl"
        records = _read_transcript_lines(tpath)
        total_lines = len(records)
        head_line = min(int(entry.get("head_line", 0)), total_lines)

        header = f"[xsession pull | {meta.get('name', sid)} ({sid[:12]})]"
        formatted = _format_turns_window(
            records[head_line:],
            exclude_client=client_key,
            max_chars=max_chars,
            header=header,
            omitted_notice="(... older synced turns omitted; run 'xsession tail' for full history)",
        )
        omitted = records[head_line : head_line + formatted["omitted_before"]]
        notices = _covering_summary_notices(sdir / "summary.md", omitted, head_line, client_key)

        entry["head_line"] = total_lines
        entry["updated_at"] = utc_now_iso()
        _save_refs(store, refs)

        if formatted["count"] == 0:
            return {
                "client": client_key,
                "mounted": True,
                "session_id": sid,
                "name": meta.get("name", ""),
                "count": 0,
                "head_line": total_lines,
                "text": "",
            }

        return {
            "client": client_key,
            "mounted": True,
            "session_id": sid,
            "name": meta.get("name", ""),
            "count": formatted["count"],
            "shown": formatted["shown"],
            "truncated": formatted["truncated"],
            "head_line": total_lines,
            "text": "\n\n".join([formatted["text"], *notices]),
        }
