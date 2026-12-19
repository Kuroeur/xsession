"""Same-session cross-CLI task delegation (xsession delegate) and stateless subagents (xsession subagent)."""

from __future__ import annotations

import ctypes
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .adapter_base import discover_adapters
from .store import (
    SessionStore,
    XSessionError,
    _redact_obj,
    atomic_write_json,
    utc_now_iso,
)
from .sync import (
    DEFAULT_MAX_PULL_CHARS,
    _format_pull_turn,
    _load_refs,
    _read_transcript_lines,
    _save_refs,
    _store_lock,
    make_client_key,
    push_client,
)

DELEGATE_DEPTH_ENV = "XSESSION_DELEGATE_DEPTH"
DEFAULT_HEARTBEAT_SECONDS = 15.0


def _make_preexec_fn() -> Callable[[], None]:
    """Create a child preexec hook: new process group + Linux PR_SET_PDEATHSIG."""
    def _preexec() -> None:
        os.setsid()
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                pr_set_pdeathsig = 1
                libc.prctl(pr_set_pdeathsig, signal.SIGTERM)
            except Exception:
                pass
    return _preexec


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate the entire child process group and reap it cleanly."""
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass

    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass

    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def run_managed_subprocess(
    cmd: list[str],
    *,
    cwd: str,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    idle_timeout: float = 0.0,
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
    label: str = "delegate",
    on_stdout_line: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run a child CLI in its own process group with orphan protection, heartbeats, and optional idle timeout."""
    child_env = os.environ.copy()
    if env:
        child_env.update(env)
    child_env[DELEGATE_DEPTH_ENV] = "1"

    start = time.monotonic()
    last_activity = start
    last_heartbeat = start
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=child_env,
        preexec_fn=_make_preexec_fn(),
    )

    timed_out = False
    prev_sigterm: Any = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread():
        try:
            existing_sigterm = signal.getsignal(signal.SIGTERM)
            if existing_sigterm != signal.SIG_IGN:
                def _handle_sigterm(_signum: int, _frame: Any) -> None:
                    raise SystemExit(128 + signal.SIGTERM)

                prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
                installed_sigterm = True
        except (OSError, ValueError):
            installed_sigterm = False
    try:
        if stdin_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except BrokenPipeError:
                pass

        assert proc.stdout is not None and proc.stderr is not None
        open_fds = [proc.stdout, proc.stderr]

        while open_fds:
            now = time.monotonic()
            wait_sec = 1.0
            if idle_timeout > 0:
                remaining = idle_timeout - (now - last_activity)
                if remaining <= 0:
                    timed_out = True
                    break
                wait_sec = min(wait_sec, remaining)

            ready, _, _ = select.select(open_fds, [], [], wait_sec)
            now = time.monotonic()
            if ready:
                for stream in ready:
                    line = stream.readline()
                    if line == "":
                        open_fds.remove(stream)
                        continue
                    last_activity = now
                    if stream is proc.stdout:
                        stdout_chunks.append(line)
                        if on_stdout_line is not None:
                            on_stdout_line(line)
                    else:
                        stderr_chunks.append(line)
            else:
                if idle_timeout > 0 and (now - last_activity) >= idle_timeout:
                    timed_out = True
                    break
                if heartbeat_seconds > 0 and (now - last_heartbeat) >= heartbeat_seconds:
                    elapsed = int(now - start)
                    print(
                        f"[xsession delegate] running {label} (pid={proc.pid}, elapsed={elapsed}s)...",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_heartbeat = now

        if timed_out:
            _terminate_process_group(proc)
            return {
                "exit_code": 124,
                "timed_out": True,
                "stdout": "".join(stdout_chunks),
                "stderr": "".join(stderr_chunks),
                "elapsed_s": round(time.monotonic() - start, 2),
            }

        exit_code = proc.wait()
        return {
            "exit_code": exit_code,
            "timed_out": False,
            "stdout": "".join(stdout_chunks),
            "stderr": "".join(stderr_chunks),
            "elapsed_s": round(time.monotonic() - start, 2),
        }
    except BaseException:
        _terminate_process_group(proc)
        raise
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass
        if installed_sigterm:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (OSError, ValueError):
                pass


def _build_delegate_prompt(
    store: SessionStore,
    session_id: str,
    task: str,
    *,
    read_only: bool,
    max_recent_chars: int = DEFAULT_MAX_PULL_CHARS,
) -> str:
    sdir = store.session_dir(session_id)
    summary_path = sdir / "summary.md"
    summary_text = summary_path.read_text(encoding="utf-8").strip() if summary_path.exists() else ""

    records = _read_transcript_lines(sdir / "transcript.jsonl")
    recent_blocks: list[str] = []
    used = 0
    for rec in reversed(records):
        block = _format_pull_turn(rec)
        if not block:
            continue
        if recent_blocks and used + len(block) + 2 > max_recent_chars:
            break
        recent_blocks.append(block)
        used += len(block) + 2
    recent_blocks.reverse()

    mode_note = (
        "Mode: READ-ONLY. Do NOT modify files; inspect, review, or answer the task only."
        if read_only
        else "Mode: WORKSPACE-WRITE. You may edit files and run commands as needed to complete the task."
    )

    sections = [
        "You are executing a delegated subtask within a shared xsession.",
        mode_note,
        "Do NOT invoke `xsession delegate` recursively.",
        "",
        "=== Session Summary (summary.md) ===",
        summary_text or "(empty)",
    ]
    if recent_blocks:
        sections.extend(["", "=== Recent Conversation Turns ===", "\n\n".join(recent_blocks)])
    sections.extend(["", "=== Delegated Task ===", task.strip(), ""])
    return "\n".join(sections)


def delegate_task(
    store: SessionStore,
    target_session: str,
    *,
    to_cli: str,
    task: str,
    cwd: str | None = None,
    from_cli: str | None = None,
    from_native_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    write: bool = False,
    idle_timeout: float = 0.0,
) -> dict[str, Any]:
    """Delegate a subtask to another CLI within the same xsession."""
    if os.environ.get(DELEGATE_DEPTH_ENV):
        raise XSessionError(
            "Nested delegation is forbidden (XSESSION_DELEGATE_DEPTH is already set).",
            exit_code=4,
        )

    clean_task = task.strip()
    if not clean_task:
        raise XSessionError("Delegated task prompt cannot be empty.")

    sid = store.resolve_id(target_session)
    meta = store._read_meta(sid)
    resolved_cwd = str(Path(cwd or meta.get("cwd") or os.getcwd()).expanduser().resolve())

    adapters = discover_adapters(store.adapters_dir)
    adapter = adapters.get(to_cli)
    if adapter is None:
        raise XSessionError(
            f"No adapter found for target CLI '{to_cli}'.",
            exit_code=3,
            details={"available_adapters": sorted(adapters.keys())},
        )
    if adapter.run_delegate is None:
        raise XSessionError(
            f"Adapter '{to_cli}' does not implement run_delegate(). "
            "Onboard delegation for this CLI via Step 6 of ~/.xsession/BOOTSTRAP.md.",
            exit_code=3,
        )

    caller_key: str | None = None
    if from_cli and from_native_id:
        caller_key = make_client_key(from_cli, from_native_id)
        try:
            push_client(store, cli=from_cli, native_id=from_native_id, cwd=resolved_cwd)
        except XSessionError:
            pass

    prompt = _build_delegate_prompt(store, sid, clean_task, read_only=not write)
    t0 = time.monotonic()
    result = adapter.run_delegate(
        prompt=prompt,
        cwd=resolved_cwd,
        model=model,
        effort=effort,
        read_only=not write,
        idle_timeout=idle_timeout,
    )
    elapsed_s = round(result.get("elapsed_s", time.monotonic() - t0), 2)

    exit_code = int(result.get("exit_code", 1))
    if result.get("timed_out"):
        raise XSessionError(
            f"Delegated run on '{to_cli}' exceeded idle timeout ({idle_timeout}s) and was terminated.",
            exit_code=124,
            details={"to_cli": to_cli, "elapsed_s": elapsed_s},
        )

    content = str(result.get("content", "") or "").strip()
    actual_model = str(result.get("model", "") or "")
    tool_calls = result.get("tool_calls") or []
    ephemeral = bool(result.get("ephemeral", False))
    err_detail = str(result.get("error", "") or result.get("stderr", "")).strip()
    is_partial = exit_code != 0 and not content

    if is_partial and not tool_calls:
        raise XSessionError(
            f"Delegated run on '{to_cli}' failed (exit {exit_code}): {err_detail[:400]}",
            exit_code=exit_code,
            details={"to_cli": to_cli, "elapsed_s": elapsed_s, "partial_saved": False},
        )

    recorded_content = (
        f"[partial/interrupted exit={exit_code}] {err_detail[:400]}".strip()
        if is_partial
        else content
    )

    now_iso = utc_now_iso()
    ts_ms = time.time_ns() // 1_000_000
    delegate_client = f"{to_cli}:delegate-{ts_ms}"

    raw_user_turn = {
        "turn_id": f"{delegate_client}:task",
        "ts": now_iso,
        "cli": from_cli or "delegate",
        "client": delegate_client,
        "role": "user",
        "content": f"[delegated to {to_cli}] {clean_task}",
        "meta": {
            "delegated_to": to_cli,
            "delegated_by": caller_key or "",
            "read_only": not write,
        },
    }
    asst_meta: dict[str, Any] = {
        "model": actual_model,
        "tool_calls": tool_calls,
        "delegated_by": caller_key or "",
        "ephemeral": ephemeral,
        "elapsed_s": elapsed_s,
        "exit_code": exit_code,
    }
    if is_partial:
        asst_meta["partial"] = True
        asst_meta["error"] = err_detail[:400]

    raw_asst_turn = {
        "turn_id": f"{delegate_client}:reply",
        "ts": utc_now_iso(),
        "cli": to_cli,
        "client": delegate_client,
        "role": "assistant",
        "content": recorded_content,
        "meta": asst_meta,
    }

    red_user, c1 = _redact_obj(raw_user_turn)
    red_asst, c2 = _redact_obj(raw_asst_turn)
    redactions = c1 + c2

    with _store_lock(store):
        sdir = store.session_dir(sid)
        tpath = sdir / "transcript.jsonl"
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(red_user, ensure_ascii=False) + "\n")
            fh.write(json.dumps(red_asst, ensure_ascii=False) + "\n")
        total_lines = len(_read_transcript_lines(tpath))

        # Advance caller's head_line so caller doesn't re-pull what it just received directly,
        # while other mounted peers WILL pull this delegated exchange on their next turn.
        if caller_key:
            refs = _load_refs(store)
            caller_entry = refs["clients"].get(caller_key)
            if isinstance(caller_entry, dict) and caller_entry.get("session_id") == sid:
                caller_entry["head_line"] = total_lines
                caller_entry["updated_at"] = utc_now_iso()
                _save_refs(store, refs)

        meta_path = sdir / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["turn_count"] = total_lines
        meta["last_cli"] = to_cli
        meta["updated_at"] = utc_now_iso()
        meta["redaction_count"] = int(meta.get("redaction_count", 0)) + redactions
        atomic_write_json(meta_path, meta)
        store._sync_index_entry(meta)

    if is_partial:
        raise XSessionError(
            f"Delegated run on '{to_cli}' failed (exit {exit_code}); partial progress saved to transcript: "
            f"{err_detail[:400]}",
            exit_code=exit_code,
            details={
                "to_cli": to_cli,
                "elapsed_s": elapsed_s,
                "partial_saved": True,
                "tool_calls": len(tool_calls),
            },
        )

    return {
        "session_id": sid,
        "name": meta["name"],
        "to_cli": to_cli,
        "model": actual_model,
        "read_only": not write,
        "ephemeral": ephemeral,
        "elapsed_s": elapsed_s,
        "exit_code": exit_code,
        "redactions": redactions,
        "content": red_asst["content"],
    }


def _build_subagent_prompt(task: str, *, read_only: bool) -> str:
    mode_note = (
        "Mode: READ-ONLY. Do NOT modify files; inspect, review, or answer the task only."
        if read_only
        else "Mode: WORKSPACE-WRITE. You may edit files and run commands as needed to complete the task."
    )
    sections = [
        "You are executing an isolated, stateless headless subagent task.",
        mode_note,
        "Do NOT invoke `xsession delegate` or `xsession subagent` recursively.",
        "If requirements are ambiguous, require out-of-scope edits, or fail verification twice, "
        "stop and report the exact blocker clearly instead of guessing.",
        "",
        "=== Subagent Task ===",
        task.strip(),
        "",
    ]
    return "\n".join(sections)


def _infer_caller_client(
    from_cli: str | None,
    from_native_id: str | None,
) -> tuple[str | None, str | None]:
    """Infer caller (cli, native_id) from explicit args or native CLI environment variables."""
    env_specs = (
        ("antigravity", ("ANTIGRAVITY_CONVERSATION_ID",)),
        ("codex", ("CODEX_THREAD_ID", "CODEX_SESSION_ID")),
        ("claude-code", ("CLAUDE_CODE_SESSION_ID",)),
    )
    cli = from_cli if (from_cli and from_cli != "unknown") else None
    native_id = from_native_id or None

    if cli and not native_id:
        for spec_cli, env_vars in env_specs:
            if spec_cli == cli:
                for var in env_vars:
                    val = os.environ.get(var)
                    if val:
                        native_id = val
                        break
                break
    elif not cli:
        for spec_cli, env_vars in env_specs:
            for var in env_vars:
                val = os.environ.get(var)
                if val:
                    return spec_cli, native_id or val

    return cli, native_id


def run_subagent(
    store: SessionStore,
    *,
    to_cli: str,
    task: str,
    target_session: str | None = None,
    cwd: str | None = None,
    from_cli: str | None = None,
    from_native_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    write: bool = False,
    idle_timeout: float = 0.0,
) -> dict[str, Any]:
    """Run an isolated, stateless headless subagent without injecting session context or touching transcript.jsonl."""
    if os.environ.get(DELEGATE_DEPTH_ENV):
        raise XSessionError(
            "Nested delegation/subagent execution is forbidden (XSESSION_DELEGATE_DEPTH is already set).",
            exit_code=4,
        )

    clean_task = task.strip()
    if not clean_task:
        raise XSessionError("Subagent task prompt cannot be empty.")

    resolved_from_cli, resolved_from_native_id = _infer_caller_client(from_cli, from_native_id)
    caller_key = (
        make_client_key(resolved_from_cli, resolved_from_native_id)
        if (resolved_from_cli and resolved_from_native_id)
        else ""
    )

    sid: str | None = None
    session_name: str | None = None
    meta_cwd: str | None = None
    if target_session:
        sid = store.resolve_id(target_session)
    elif caller_key:
        refs = _load_refs(store)
        entry = refs.get("clients", {}).get(caller_key)
        if isinstance(entry, dict):
            bound_sid = entry.get("session_id")
            if isinstance(bound_sid, str) and bound_sid and (store.session_dir(bound_sid) / "meta.json").exists():
                sid = bound_sid

    if sid:
        meta = store._read_meta(sid)
        session_name = meta.get("name")
        meta_cwd = meta.get("cwd")
        subagents_dir = store.session_dir(sid) / "subagents"
    else:
        subagents_dir = store.root / "subagents"

    resolved_cwd = str(Path(cwd or meta_cwd or os.getcwd()).expanduser().resolve())

    adapters = discover_adapters(store.adapters_dir)
    adapter = adapters.get(to_cli)
    if adapter is None:
        raise XSessionError(
            f"No adapter found for target CLI '{to_cli}'.",
            exit_code=3,
            details={"available_adapters": sorted(adapters.keys())},
        )
    if adapter.run_delegate is None:
        raise XSessionError(
            f"Adapter '{to_cli}' does not implement run_delegate(). "
            "Onboard delegation for this CLI via Step 6 of ~/.xsession/BOOTSTRAP.md.",
            exit_code=3,
        )

    prompt = _build_subagent_prompt(clean_task, read_only=not write)
    t0 = time.monotonic()
    result = adapter.run_delegate(
        prompt=prompt,
        cwd=resolved_cwd,
        model=model,
        effort=effort,
        read_only=not write,
        idle_timeout=idle_timeout,
    )
    elapsed_s = round(result.get("elapsed_s", time.monotonic() - t0), 2)

    exit_code = int(result.get("exit_code", 1))
    if result.get("timed_out"):
        raise XSessionError(
            f"Subagent run on '{to_cli}' exceeded idle timeout ({idle_timeout}s) and was terminated.",
            exit_code=124,
            details={"to_cli": to_cli, "elapsed_s": elapsed_s},
        )

    content = str(result.get("content", "") or "").strip()
    actual_model = str(result.get("model", "") or "")
    tool_calls = result.get("tool_calls") or []
    ephemeral = bool(result.get("ephemeral", False))
    err_detail = str(result.get("error", "") or result.get("stderr", "")).strip()
    is_partial = exit_code != 0 and not content

    if is_partial and not tool_calls:
        raise XSessionError(
            f"Subagent run on '{to_cli}' failed (exit {exit_code}): {err_detail[:400]}",
            exit_code=exit_code,
            details={"to_cli": to_cli, "elapsed_s": elapsed_s, "partial_saved": False},
        )

    recorded_content = (
        f"[partial/interrupted exit={exit_code}] {err_detail[:400]}".strip()
        if is_partial
        else content
    )

    now_iso = utc_now_iso()
    ts_stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    safe_cli = re.sub(r"[^a-zA-Z0-9._-]+", "-", to_cli).strip("-") or "cli"
    run_id = f"{ts_stamp}-{safe_cli}-{uuid.uuid4().hex[:8]}"
    subagent_client = f"{to_cli}:subagent-{run_id}"

    raw_user_turn = {
        "turn_id": f"{subagent_client}:task",
        "ts": now_iso,
        "cli": resolved_from_cli or "subagent",
        "client": subagent_client,
        "role": "user",
        "content": clean_task,
        "meta": {
            "subagent": True,
            "run_id": run_id,
            "to_cli": to_cli,
            "delegated_by": caller_key,
            "session_id": sid or "",
            "read_only": not write,
            "requested_model": model or "",
            "requested_effort": effort or "",
        },
    }
    asst_meta: dict[str, Any] = {
        "subagent": True,
        "run_id": run_id,
        "model": actual_model,
        "tool_calls": tool_calls,
        "delegated_by": caller_key,
        "session_id": sid or "",
        "ephemeral": ephemeral,
        "elapsed_s": elapsed_s,
        "exit_code": exit_code,
    }
    if is_partial:
        asst_meta["partial"] = True
        asst_meta["error"] = err_detail[:400]

    raw_asst_turn = {
        "turn_id": f"{subagent_client}:reply",
        "ts": utc_now_iso(),
        "cli": to_cli,
        "client": subagent_client,
        "role": "assistant",
        "content": recorded_content,
        "meta": asst_meta,
    }

    red_user, c1 = _redact_obj(raw_user_turn)
    red_asst, c2 = _redact_obj(raw_asst_turn)
    redactions = c1 + c2

    subagents_dir.mkdir(parents=True, exist_ok=True)
    log_path = subagents_dir / f"{run_id}.jsonl"
    with log_path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(red_user, ensure_ascii=False) + "\n")
        fh.write(json.dumps(red_asst, ensure_ascii=False) + "\n")

    if is_partial:
        raise XSessionError(
            f"Subagent run on '{to_cli}' failed (exit {exit_code}); partial progress saved to {log_path}: "
            f"{err_detail[:400]}",
            exit_code=exit_code,
            details={
                "run_id": run_id,
                "to_cli": to_cli,
                "elapsed_s": elapsed_s,
                "partial_saved": True,
                "log_path": str(log_path),
                "tool_calls": len(tool_calls),
            },
        )

    return {
        "run_id": run_id,
        "session_id": sid,
        "name": session_name,
        "to_cli": to_cli,
        "model": actual_model,
        "read_only": not write,
        "ephemeral": ephemeral,
        "elapsed_s": elapsed_s,
        "exit_code": exit_code,
        "redactions": redactions,
        "log_path": str(log_path),
        "content": red_asst["content"],
    }
