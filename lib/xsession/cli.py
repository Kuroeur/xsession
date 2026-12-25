"""Command-line interface for xsession."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .adapter_base import discover_adapters
from .delegate import delegate_task, run_subagent
from .export_md import export_turns_to_markdown
from .store import SessionStore, XSessionError, atomic_write_text
from .sync import (
    DEFAULT_MAX_PULL_CHARS,
    bind_client,
    client_status,
    pull_client,
    push_client,
    sync_session_peers,
    unmount_client,
)


def _infer_native_id(cli: str | None, explicit_id: str | None) -> str | None:
    if explicit_id:
        return explicit_id
    if not cli or cli == "unknown":
        return None
    env_map = {
        "antigravity": ("ANTIGRAVITY_CONVERSATION_ID",),
        "codex": ("CODEX_THREAD_ID", "CODEX_SESSION_ID"),
        "claude-code": ("CLAUDE_CODE_SESSION_ID",),
    }
    for key in env_map.get(cli, ()):
        val = os.environ.get(key)
        if val:
            return val
    return None


def _emit(payload: Any, as_json: bool, text_formatter) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(text_formatter(payload))


def _fmt_list(items: list[dict[str, Any]]) -> str:
    if not items:
        return "(no sessions)"
    lines = [f"{'ID (short)':<14} {'STATUS':<9} {'CLI':<12} {'UPDATED':<20} {'NAME'}"]
    lines.append("-" * 80)
    for item in items:
        sid = str(item.get("id", ""))[:12]
        status = str(item.get("status", ""))
        cli = str(item.get("last_cli", ""))[:11]
        updated = str(item.get("updated_at", ""))[:19]
        name = str(item.get("name", ""))
        summary_line = str(item.get("summary_line", ""))
        suffix = f"  — {summary_line}" if summary_line else ""
        lines.append(f"{sid:<14} {status:<9} {cli:<12} {updated:<20} {name}{suffix}")
    return "\n".join(lines)


def _fmt_mount(data: dict[str, Any]) -> str:
    meta = data["meta"]
    drift = data["git_drift"]
    lines = [
        f"Mounted session: {data['name']} ({data['id']})",
        f"Status: {data['status']} | Last CLI: {meta.get('last_cli', '')} | Updated: {meta.get('updated_at', '')}",
        f"Base Hash: {data['base_hash']} | CWD: {meta.get('cwd', '')}",
    ]
    if data["status"] == "archived":
        lines.append("[ARCHIVED] Read-only mount; running 'xsession save' will automatically reactivate.")
    if drift.get("is_repo"):
        if drift.get("drifted"):
            lines.append("")
            lines.append("=== Git Drift Since Last Save ===")
            if drift.get("branch_changed"):
                lines.append(f"Branch changed: {drift.get('saved_branch')} -> {drift.get('current_branch')}")
            if drift.get("head_changed"):
                lines.append(f"HEAD changed: {drift.get('saved_head')} -> {drift.get('current_head')}")
                for c in drift.get("new_commits", []):
                    lines.append(f"  + {c}")
            if drift.get("dirty_count", 0) > 0:
                lines.append(f"Uncommitted changes ({drift['dirty_count']}):")
                for d in drift.get("dirty_preview", []):
                    lines.append(f"  {d}")
        else:
            lines.append("Git: clean and matches saved HEAD.")
    lines.append("")
    lines.append("=== summary.md ===")
    summary_body = data["summary"].rstrip()
    lines.append(summary_body if summary_body else "(no active summary slots)")
    unsaved = data.get("unsaved_turns") or {}
    if unsaved.get("text"):
        lines.append("")
        lines.append(
            f"=== Recent Unsaved Turns (since last save, lines {unsaved.get('since_line', 0) + 1}-{unsaved.get('total_lines', 0)}) ==="
        )
        lines.append(unsaved["text"])
    return "\n".join(lines)


def _fmt_save(data: dict[str, Any]) -> str:
    slot_part = f" | Slot: {data['slot']}" if data.get("slot") else ""
    parts = [
        f"Saved session: {data['name']} ({data['id']})",
        f"Base Hash: {data['base_hash']}{slot_part} | Added turns: +{data['added_turns']} (total {data['total_turns']})",
        f"Transcript: {data['transcript_note']} | Secrets redacted: {data['redactions']}",
    ]
    if data.get("reactivated"):
        parts.append("Status automatically reactivated: archived -> active")
    return "\n".join(parts)


def _fmt_unmount(data: dict[str, Any]) -> str:
    if not data["unmounted"]:
        return f"Not mounted: {data['client']}"
    detail = f"was {data['session_id']}"
    if data.get("summary_slot_removed"):
        rem = data.get("remaining_summary_slots", 0)
        if rem == 0:
            detail += "; removed last summary slot (transcript.jsonl preserved)"
        else:
            detail += f"; removed summary slot ({rem} remaining)"
    return f"Unmounted {data['client']} ({detail})"


def _fmt_turns(turns: list[dict[str, Any]]) -> str:
    if not turns:
        return "(no matching turns)"
    lines = []
    for t in turns:
        role = str(t.get("role", "")).upper()
        ts = str(t.get("ts", ""))
        cli = str(t.get("cli", ""))
        content = str(t.get("content", "")).strip()
        preview = content if len(content) <= 1000 else content[:1000] + "\n... [truncated]"
        lines.append(f"--- [{role}] {cli} @ {ts} ({t.get('turn_id', '')}) ---")
        if preview:
            lines.append(preview)
        tool_calls = (t.get("meta") or {}).get("tool_calls") or []
        if tool_calls:
            names = ", ".join(str(tc.get("name", "?")) for tc in tool_calls)
            lines.append(f"[tool_calls: {names}]")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xsession",
        description="Cross-CLI persistent session store and handoff manager.",
    )
    parser.add_argument("--root", type=Path, default=None, help="Override ~/.xsession root directory.")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_new = sub.add_parser("new", help="Create a new persistent session.")
    p_new.add_argument("name", help="Human-readable session name.")
    p_new.add_argument("--cwd", default=None, help="Working directory associated with this session.")
    p_new.add_argument("--cli", default="unknown", help="CLI name creating the session.")
    p_new.add_argument("--native-id", default=None, help="Native CLI session ID to bind in refs.json.")

    p_mount = sub.add_parser("mount", aliases=["load"], help="Mount an existing session by name or ID.")
    p_mount.add_argument("target", help="Session name, ID, or unique ID prefix.")
    p_mount.add_argument("--cwd", default=None, help="Directory to check git drift against.")
    p_mount.add_argument("--cli", default=None, help="CLI name to bind in refs.json for live sync.")
    p_mount.add_argument("--native-id", default=None, help="Native CLI session ID to bind in refs.json.")

    p_unmount = sub.add_parser("unmount", aliases=["detach"], help="Unbind this client from live sync in refs.json.")
    p_unmount.add_argument("--cli", required=True, help="CLI name.")
    p_unmount.add_argument("--native-id", default=None, help="Native CLI session ID.")

    p_push = sub.add_parser("push", help="Push incremental native turns from this client into transcript.jsonl.")
    p_push.add_argument("--cli", required=True, help="CLI adapter name.")
    p_push.add_argument("--native-id", default=None, help="Native CLI session ID.")
    p_push.add_argument("--cwd", default=None, help="Current working directory.")
    p_push.add_argument("--log-path", default=None, help="Explicit native log path.")

    p_pull = sub.add_parser("pull", help="Pull unseen turns written by other clients since head_line.")
    p_pull.add_argument("--cli", required=True, help="CLI adapter name.")
    p_pull.add_argument("--native-id", default=None, help="Native CLI session ID.")
    p_pull.add_argument("--max-chars", type=int, default=DEFAULT_MAX_PULL_CHARS, help="Max characters to inject.")

    p_status = sub.add_parser("status", help="Show mount and sync status for this client.")
    p_status.add_argument("--cli", required=True, help="CLI name.")
    p_status.add_argument("--native-id", default=None, help="Native CLI session ID.")

    p_delegate = sub.add_parser("delegate", help="Delegate a subtask to another CLI within this xsession.")
    p_delegate.add_argument("target", help="Session ID or name.")
    p_delegate.add_argument("--to", required=True, dest="to_cli", help="Target CLI adapter (e.g. codex, antigravity).")
    p_delegate.add_argument("--task", required=True, help="Task instructions for the delegated CLI.")
    p_delegate.add_argument("--from-cli", default=None, help="Caller CLI name (for pre-push & cursor update).")
    p_delegate.add_argument("--from-native-id", default=None, help="Caller native session ID.")
    p_delegate.add_argument("--model", default=None, help="Optional model override.")
    p_delegate.add_argument("--effort", default=None, help="Optional reasoning effort override.")
    p_delegate.add_argument("--write", action="store_true", help="Allow target CLI to modify workspace files (default: read-only).")
    p_delegate.add_argument("--idle-timeout", type=float, default=0.0, help="Abort after N seconds with no output (0 = disabled).")
    p_delegate.add_argument("--cwd", default=None, help="Working directory for the delegated run.")

    p_subagent = sub.add_parser(
        "subagent",
        help="Run an isolated, stateless headless subagent (no session context injected; logged to its own JSONL).",
    )
    p_subagent.add_argument("--session", default=None, dest="target_session", help="Optional session ID or name to store the subagent JSONL under.")
    p_subagent.add_argument("--to", required=True, dest="to_cli", help="Target CLI adapter (e.g. codex, antigravity).")
    p_subagent.add_argument("--task", required=True, help="Self-contained task instructions for the subagent.")
    p_subagent.add_argument("--from-cli", default=None, help="Caller CLI name (for log metadata).")
    p_subagent.add_argument("--from-native-id", default=None, help="Caller native session ID (for log metadata).")
    p_subagent.add_argument("--model", default=None, help="Optional model override (e.g. a faster/cheaper model).")
    p_subagent.add_argument("--effort", default=None, help="Optional reasoning effort override.")
    p_subagent.add_argument("--write", action="store_true", help="Allow subagent to modify workspace files (default: read-only).")
    p_subagent.add_argument("--idle-timeout", type=float, default=0.0, help="Abort after N seconds with no output (0 = disabled).")
    p_subagent.add_argument("--cwd", default=None, help="Working directory for the subagent run.")

    p_save = sub.add_parser("save", help="Save summary.md and capture incremental native transcript.")
    p_save.add_argument("target", help="Session ID or name.")
    p_save.add_argument("--summary-file", required=True, help="Path to updated summary.md file (or '-' for stdin).")
    p_save.add_argument("--cli", default="unknown", help="CLI adapter name (e.g. antigravity, codex, claude-code).")
    p_save.add_argument("--native-id", default=None, help="Explicit native CLI session/conversation ID.")
    p_save.add_argument("--log-path", default=None, help="Explicit path to native CLI log file.")
    p_save.add_argument("--base-hash", default=None, help="Expected summary.md hash for conflict detection.")
    p_save.add_argument("--force", action="store_true", help="Overwrite even if base-hash conflicts.")
    p_save.add_argument("--summary-only", action="store_true", help="Skip native transcript capture.")
    p_save.add_argument("--cwd", default=None, help="Current working directory.")

    p_list = sub.add_parser("list", help="List persisted sessions.")
    g_list = p_list.add_mutually_exclusive_group()
    g_list.add_argument("--all", action="store_true", help="Include both active and archived sessions.")
    g_list.add_argument("--archived", action="store_true", help="Show only archived sessions.")

    p_rename = sub.add_parser("rename", help="Rename a session without changing its immutable ID.")
    p_rename.add_argument("target", help="Session ID or current name.")
    p_rename.add_argument("new_name", help="New human-readable name.")

    p_archive = sub.add_parser("archive", help="Soft-archive a session.")
    p_archive.add_argument("target", help="Session ID or name.")

    p_reopen = sub.add_parser("reopen", help="Reactivate an archived session.")
    p_reopen.add_argument("target", help="Session ID or name.")

    p_search = sub.add_parser("search", help="Search transcript.jsonl for a keyword.")
    p_search.add_argument("target", help="Session ID or name.")
    p_search.add_argument("query", help="Case-insensitive search keyword.")
    p_search.add_argument("--role", default=None, help="Filter by role (user, assistant, tool, system).")
    p_search.add_argument("--limit", type=int, default=20, help="Max matches to return.")

    p_tail = sub.add_parser("tail", help="Show recent turns from transcript.jsonl.")
    p_tail.add_argument("target", help="Session ID or name.")
    p_tail.add_argument("-n", "--count", type=int, default=10, help="Number of recent turns.")
    p_tail.add_argument("--role", default=None, help="Filter by role.")

    p_export = sub.add_parser("export", help="Export transcript.jsonl to readable Markdown.")
    p_export.add_argument("target", help="Session ID or name.")
    p_export.add_argument("--md", action="store_true", required=True, help="Export as Markdown.")
    p_export.add_argument("--out", default=None, help="Output file path (defaults to stdout).")

    sub.add_parser("adapters", help="List installed CLI log adapters.")

    p_models = sub.add_parser("models", help="Dynamically discover available model IDs from installed CLI adapters.")
    p_models.add_argument("--cli", default=None, help="Filter to a specific CLI adapter (e.g. codex, antigravity).")

    p_quota = sub.add_parser("quota", help="Check 5h and weekly quota balances across installed CLI adapters.")
    p_quota.add_argument("--cli", default=None, help="Filter to a specific CLI adapter (e.g. codex, antigravity).")

    # Accept --json after the command too. SUPPRESS keeps a --json given before it.
    for command in set(sub.choices.values()):
        command.add_argument(
            "--json", action="store_true", default=argparse.SUPPRESS, help="Output machine-readable JSON."
        )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store = SessionStore(root=args.root)

    try:
        cmd = args.command
        if cmd == "new":
            res = store.create_session(name=args.name, cwd=args.cwd, cli=args.cli)
            inferred_id = _infer_native_id(args.cli, args.native_id)
            if args.cli and args.cli != "unknown" and inferred_id:
                res["ref"] = bind_client(store, res["id"], args.cli, inferred_id)
            _emit(
                res,
                args.json,
                lambda d: f"Created session: {d['name']} ({d['id']})\nBase Hash: {d['base_hash']}\nPath: {d['path']}",
            )
            return 0

        if cmd in {"mount", "load"}:
            sid = store.resolve_id(args.target)
            inferred_id = _infer_native_id(args.cli, args.native_id)
            exclude_key = f"{args.cli}:{inferred_id}" if (args.cli and args.cli != "unknown" and inferred_id) else None
            try:
                sync_session_peers(store, sid, exclude_client=exclude_key)
            except Exception:
                pass
            res = store.mount_session(
                query=sid,
                cwd=args.cwd,
                cli=args.cli,
                native_id=inferred_id,
            )
            if args.cli and args.cli != "unknown" and inferred_id:
                res["ref"] = bind_client(store, res["id"], args.cli, inferred_id)
            _emit(res, args.json, _fmt_mount)
            return 0

        if cmd in {"unmount", "detach"}:
            inferred_id = _infer_native_id(args.cli, args.native_id)
            if not inferred_id:
                raise XSessionError("Missing --native-id for unmount.")
            res = unmount_client(store, args.cli, inferred_id)
            _emit(res, args.json, _fmt_unmount)
            return 0

        if cmd == "push":
            inferred_id = _infer_native_id(args.cli, args.native_id)
            if not inferred_id:
                raise XSessionError("Missing --native-id for push.")
            res = push_client(store, args.cli, inferred_id, cwd=args.cwd, log_path=args.log_path)
            _emit(
                res,
                args.json,
                lambda d: (
                    f"Pushed {d['client']} -> {d.get('session_id', '')}: +{d['added']} turns"
                    + (f", rewound {d['rewound']}" if d.get("rewound") else "")
                )
                if d.get("mounted")
                else f"Not mounted: {d['client']}",
            )
            return 0

        if cmd == "pull":
            inferred_id = _infer_native_id(args.cli, args.native_id)
            if not inferred_id:
                raise XSessionError("Missing --native-id for pull.")
            res = pull_client(store, args.cli, inferred_id, max_chars=args.max_chars)
            if args.json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            elif res.get("text"):
                print(res["text"])
            return 0

        if cmd == "status":
            inferred_id = _infer_native_id(args.cli, args.native_id)
            if not inferred_id:
                raise XSessionError("Missing --native-id for status.")
            res = client_status(store, args.cli, inferred_id)
            _emit(
                res,
                args.json,
                lambda d: (
                    f"Mounted: {d['name']} ({d['session_id']})\n"
                    f"Client: {d['client']} | Head Line: {d['head_line']}/{d['total_lines']} (behind {d['behind_lines']})\n"
                    f"Active Clients: {', '.join(d['active_clients'])}"
                )
                if d.get("mounted")
                else f"Not mounted: {d['client']}",
            )
            return 0

        if cmd == "delegate":
            caller_id = _infer_native_id(args.from_cli, args.from_native_id)
            res = delegate_task(
                store,
                target_session=args.target,
                to_cli=args.to_cli,
                task=args.task,
                cwd=args.cwd,
                from_cli=args.from_cli,
                from_native_id=caller_id,
                model=args.model,
                effort=args.effort,
                write=args.write,
                idle_timeout=args.idle_timeout,
            )
            _emit(
                res,
                args.json,
                lambda d: (
                    f"Delegated to {d['to_cli']} (model={d['model'] or 'default'}, "
                    f"mode={'read-only' if d['read_only'] else 'write'}, "
                    f"ephemeral={d['ephemeral']}, elapsed={d['elapsed_s']}s)\n\n"
                    f"{d['content']}"
                ),
            )
            return 0

        if cmd == "subagent":
            caller_id = _infer_native_id(args.from_cli, args.from_native_id)
            res = run_subagent(
                store,
                to_cli=args.to_cli,
                task=args.task,
                target_session=args.target_session,
                cwd=args.cwd,
                from_cli=args.from_cli,
                from_native_id=caller_id,
                model=args.model,
                effort=args.effort,
                write=args.write,
                idle_timeout=args.idle_timeout,
            )
            _emit(
                res,
                args.json,
                lambda d: (
                    f"Subagent {d['to_cli']} [{d['run_id']}] (model={d['model'] or 'default'}, "
                    f"mode={'read-only' if d['read_only'] else 'write'}, "
                    f"ephemeral={d['ephemeral']}, elapsed={d['elapsed_s']}s)\n"
                    f"Log: {d['log_path']}\n\n"
                    f"{d['content']}"
                ),
            )
            return 0

        if cmd == "save":
            if args.summary_file == "-":
                summary_text = sys.stdin.read()
            else:
                spath = Path(args.summary_file).expanduser()
                if not spath.exists():
                    raise XSessionError(f"Summary file not found: {spath}")
                summary_text = spath.read_text(encoding="utf-8")
            inferred_id = _infer_native_id(args.cli, args.native_id)
            res = store.save_session(
                query=args.target,
                summary_text=summary_text,
                cli=args.cli,
                cwd=args.cwd,
                native_id=inferred_id,
                log_path=args.log_path,
                base_hash=args.base_hash,
                force=args.force,
                summary_only=args.summary_only,
            )
            _emit(res, args.json, _fmt_save)
            return 0

        if cmd == "list":
            mode = "all" if args.all else ("archived" if args.archived else "active")
            items = store.list_sessions(mode=mode)
            _emit(items, args.json, _fmt_list)
            return 0

        if cmd == "rename":
            res = store.rename_session(query=args.target, new_name=args.new_name)
            _emit(res, args.json, lambda d: f"Renamed {d['id']}: '{d['old_name']}' -> '{d['new_name']}'")
            return 0

        if cmd == "archive":
            res = store.set_status(query=args.target, status="archived")
            _emit(res, args.json, lambda d: f"Archived session: {d['name']} ({d['id']})")
            return 0

        if cmd == "reopen":
            res = store.set_status(query=args.target, status="active")
            _emit(res, args.json, lambda d: f"Reopened session: {d['name']} ({d['id']})")
            return 0

        if cmd == "search":
            res = store.search_turns(query=args.target, keyword=args.query, role=args.role, limit=args.limit)
            _emit(
                res,
                args.json,
                lambda d: f"Matches for '{d['query']}' in {d['name']} ({d['total_matches']} total):\n"
                + _fmt_turns(d["matches"]),
            )
            return 0

        if cmd == "tail":
            res = store.tail_turns(query=args.target, count=args.count, role=args.role)
            _emit(
                res,
                args.json,
                lambda d: f"Last {len(d['turns'])} of {d['total_turns']} turns in {d['name']}:\n"
                + _fmt_turns(d["turns"]),
            )
            return 0

        if cmd == "export":
            sid, meta, turns = store.read_turns(args.target)
            md = export_turns_to_markdown(meta, turns)
            if args.out:
                out_path = Path(args.out).expanduser().resolve()
                atomic_write_text(out_path, md)
                res = {"id": sid, "out": str(out_path), "turns": len(turns)}
                _emit(res, args.json, lambda d: f"Exported {d['turns']} turns to {d['out']}")
            else:
                if args.json:
                    print(json.dumps({"id": sid, "markdown": md}, ensure_ascii=False))
                else:
                    print(md, end="")
            return 0

        if cmd == "adapters":
            adapters = discover_adapters(store.adapters_dir)
            payload = [
                {
                    "cli_name": a.cli_name,
                    "path": str(a.path),
                    "description": a.description,
                    "delegate": a.run_delegate is not None,
                    "models": a.list_models is not None,
                    "quota": a.get_quota is not None,
                }
                for a in adapters.values()
            ]
            _emit(
                payload,
                args.json,
                lambda items: "\n".join(
                    f"- {a['cli_name']}: {a['path']}"
                    + (f" ({a['description']})" if a["description"] else "")
                    + (" [delegate: yes]" if a["delegate"] else " [delegate: no]")
                    for a in items
                )
                or "(no adapters installed)",
            )
            return 0

        if cmd == "models":
            adapters = discover_adapters(store.adapters_dir)
            if args.cli:
                target_adapter = adapters.get(args.cli)
                if target_adapter is None:
                    raise XSessionError(
                        f"No adapter found for CLI '{args.cli}'.",
                        exit_code=3,
                        details={"available_adapters": sorted(adapters.keys())},
                    )
                selected = [target_adapter]
            else:
                selected = list(adapters.values())

            results: dict[str, Any] = {}
            for adapter in selected:
                if adapter.list_models is None:
                    results[adapter.cli_name] = {
                        "models": [],
                        "default": "",
                        "source": "",
                        "error": f"Adapter '{adapter.cli_name}' does not implement list_models().",
                    }
                    continue
                try:
                    info = adapter.list_models()
                except Exception as exc:
                    info = {"models": [], "default": "", "source": "", "error": str(exc)}
                results[adapter.cli_name] = {
                    "models": list(info.get("models") or []),
                    "default": str(info.get("default") or ""),
                    "source": str(info.get("source") or ""),
                    **({"error": str(info["error"])} if info.get("error") else {}),
                }

            def _fmt_models(data: dict[str, Any]) -> str:
                if not data:
                    return "(no adapters installed)"
                blocks: list[str] = []
                for cli_name, info in data.items():
                    header = f"[{cli_name}]"
                    if info.get("default"):
                        header += f" (default: {info['default']})"
                    lines = [header]
                    if info.get("error"):
                        lines.append(f"  error: {info['error']}")
                    for m in info.get("models", []):
                        mid = m.get("id", "")
                        mname = m.get("name", "")
                        suffix = f"  ({mname})" if mname and mname != mid else ""
                        lines.append(f"  - {mid}{suffix}")
                    if not info.get("models") and not info.get("error"):
                        lines.append("  (no models reported)")
                    blocks.append("\n".join(lines))
                return "\n\n".join(blocks)

            _emit(results, args.json, _fmt_models)
            return 0

        if cmd == "quota":
            adapters = discover_adapters(store.adapters_dir)
            if args.cli:
                target_adapter = adapters.get(args.cli)
                if target_adapter is None:
                    raise XSessionError(
                        f"No adapter found for CLI '{args.cli}'.",
                        exit_code=3,
                        details={"available_adapters": sorted(adapters.keys())},
                    )
                selected = [target_adapter]
            else:
                selected = list(adapters.values())

            def _eval_group_status(windows: list[dict[str, Any]]) -> str:
                status = "ok"
                for w in windows:
                    if w.get("reset_passed"):
                        continue
                    rem = w.get("remaining_pct")
                    if not isinstance(rem, (int, float)):
                        continue
                    wname = str(w.get("window") or "").lower()
                    if wname == "5h":
                        if rem <= 5.0:
                            return "critical"
                        if rem <= 15.0:
                            status = "warn"
                    elif wname in {"weekly", "7d"}:
                        if rem <= 2.0:
                            return "critical"
                        if rem <= 5.0:
                            status = "warn"
                return status

            quota_results: dict[str, Any] = {}
            for adapter in selected:
                if adapter.get_quota is None:
                    quota_results[adapter.cli_name] = {
                        "groups": [],
                        "source": "",
                        "error": f"Adapter '{adapter.cli_name}' does not implement get_quota().",
                    }
                    continue
                try:
                    info = adapter.get_quota()
                except Exception as exc:
                    info = {"groups": [], "source": "", "error": str(exc)}
                norm_groups: list[dict[str, Any]] = []
                for grp in info.get("groups") or []:
                    if not isinstance(grp, dict):
                        continue
                    wins = [w for w in (grp.get("windows") or []) if isinstance(w, dict)]
                    norm_groups.append(
                        {
                            "name": str(grp.get("name") or adapter.cli_name),
                            "status": _eval_group_status(wins),
                            "windows": wins,
                        }
                    )
                entry: dict[str, Any] = {
                    "groups": norm_groups,
                    "source": str(info.get("source") or ""),
                }
                if info.get("updated_at"):
                    entry["updated_at"] = str(info["updated_at"])
                if info.get("error"):
                    entry["error"] = str(info["error"])
                quota_results[adapter.cli_name] = entry

            def _fmt_quota(data: dict[str, Any]) -> str:
                if not data:
                    return "(no adapters installed)"
                status_tags = {
                    "ok": "[OK]",
                    "warn": "[WARN: wrap up]",
                    "critical": "[CRITICAL: stop now]",
                }
                lines: list[str] = []
                for cli_name, info in data.items():
                    groups = info.get("groups") or []
                    if not groups:
                        err = info.get("error") or "no quota data"
                        lines.append(f"{cli_name}: ({err})")
                        continue
                    for grp in groups:
                        gname = grp.get("name", "")
                        prefix = (
                            cli_name
                            if not gname or gname.lower() == cli_name.lower()
                            else f"{cli_name} / {gname}"
                        )
                        parts: list[str] = []
                        for w in grp.get("windows") or []:
                            wlabel = str(w.get("window") or "window")
                            rem = w.get("remaining_pct")
                            rem_str = f"{rem:.1f}%" if isinstance(rem, (int, float)) else "?"
                            reset_at = str(w.get("reset_at") or "")
                            short_reset = (
                                reset_at[:16] + "Z"
                                if len(reset_at) >= 16 and reset_at.endswith("Z")
                                else reset_at
                            )
                            if w.get("reset_passed"):
                                parts.append(f"{wlabel} reset passed ({short_reset or 'stale'})")
                            elif short_reset:
                                parts.append(f"{wlabel} {rem_str} left (resets {short_reset})")
                            else:
                                parts.append(f"{wlabel} {rem_str} left")
                        tag = status_tags.get(str(grp.get("status") or "ok"), "[OK]")
                        lines.append(f"{prefix}: {' | '.join(parts)} {tag}")
                return "\n".join(lines)

            _emit(quota_results, args.json, _fmt_quota)
            return 0

    except XSessionError as exc:
        if args.json:
            print(
                json.dumps(
                    {"error": str(exc), "exit_code": exc.exit_code, "details": exc.details},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code

    return 0
