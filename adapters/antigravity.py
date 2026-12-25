"""Antigravity CLI native transcript adapter for xsession."""

from __future__ import annotations

import json
import os
import re
import subprocess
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
    """Parse Antigravity transcript JSONL into normalized xsession turns.

    Antigravity transcripts are append-only: when the user rewinds, new steps are
    appended with a reset step_index rather than truncating earlier lines. Discard
    any prior steps with step_index >= the newly appended step_index so only the
    active linear timeline is returned.
    """
    conv_id = native_id or log_path.parent.parent.parent.name
    active_turns: list[tuple[int | None, dict[str, Any]]] = []

    with log_path.open("r", encoding="utf-8") as fh:
        for line_idx, raw_line in enumerate(fh):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            raw_step_idx = rec.get("step_index")
            step_int = raw_step_idx if type(raw_step_idx) is int else None
            step_idx = step_int if step_int is not None else line_idx

            # If step_index went backwards or repeated, Antigravity rewound to this index.
            if step_int is not None and active_turns:
                active_turns = [
                    (prev_idx, prev_turn)
                    for prev_idx, prev_turn in active_turns
                    if prev_idx is None or prev_idx < step_int
                ]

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

            active_turns.append(
                (
                    step_int,
                    {
                        "turn_id": f"antigravity:{conv_id}:{step_idx}",
                        "ts": ts,
                        "cli": CLI_NAME,
                        "role": role,
                        "content": content,
                        "meta": meta,
                    },
                )
            )

    return [turn for _, turn in active_turns]


_CONV_ID_KEYS = ("conversation_id", "conversationId", "session_id", "sessionId")


def last_compaction(log_path: Path, native_id: str | None = None) -> str:
    """Return the time of the newest compaction, or an empty string."""
    latest = ""
    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"CHECKPOINT"' not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("type") == "CHECKPOINT":
                latest = max(latest, str(rec.get("created_at") or ""))
    return latest


def _find_conv_id(obj: dict[str, Any]) -> str | None:
    for cid_key in _CONV_ID_KEYS:
        val = obj.get(cid_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("init", "step_update", "result"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            for cid_key in _CONV_ID_KEYS:
                val = nested.get(cid_key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def _extract_agy_json(
    stdout_text: str,
) -> tuple[str, str, str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse agy -p --output-format stream-json (or legacy json) output.

    Returns (content, model, conversation_id, tool_calls, denied_actions).
    """
    text = stdout_text.strip()
    if not text:
        return "", "", None, [], []

    objs: list[dict[str, Any]] = []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            objs.append(parsed)
    except json.JSONDecodeError:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    objs.append(item)
            except json.JSONDecodeError:
                continue

    if not objs:
        return text, "", None, [], []

    content = ""
    model = ""
    conv_id: str | None = None
    tool_calls: list[dict[str, Any]] = []
    stream_tools: dict[int | str, dict[str, Any]] = {}
    denied_actions: list[dict[str, Any]] = []

    for obj in objs:
        found_cid = _find_conv_id(obj)
        if found_cid:
            conv_id = found_cid

        init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else None
        res_obj = obj.get("result") if isinstance(obj.get("result"), dict) else None
        step_obj = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else None

        for src in (obj, init_obj, res_obj):
            if src is None:
                continue
            mval = src.get("model") or src.get("modelName")
            if isinstance(mval, str) and mval.strip():
                model = mval.strip()

        if res_obj is not None:
            for text_key in ("response", "content", "text", "output"):
                tval = res_obj.get(text_key)
                if isinstance(tval, str) and tval.strip():
                    content = tval.strip()
                    break
            tcs = res_obj.get("tool_calls") or res_obj.get("toolCalls")
            if isinstance(tcs, list):
                tool_calls.extend(tc for tc in tcs if isinstance(tc, dict))
            denied = res_obj.get("denied_actions") or res_obj.get("deniedActions")
            if isinstance(denied, list):
                denied_actions.extend(da for da in denied if isinstance(da, dict))
        else:
            for text_key in ("result", "response", "content", "text", "output"):
                tval = obj.get(text_key)
                if isinstance(tval, str) and tval.strip():
                    content = tval.strip()
                    break

        tcs = obj.get("tool_calls") or obj.get("toolCalls")
        if isinstance(tcs, list):
            tool_calls.extend(tc for tc in tcs if isinstance(tc, dict))
        denied = obj.get("denied_actions") or obj.get("deniedActions")
        if isinstance(denied, list):
            denied_actions.extend(da for da in denied if isinstance(da, dict))

        if step_obj is not None and step_obj.get("step_type") == "tool":
            info = step_obj.get("tool_info") if isinstance(step_obj.get("tool_info"), dict) else {}
            tname = str(step_obj.get("tool_name") or info.get("name") or "").strip()
            if tname:
                entry: dict[str, Any] = {"name": tname}
                if isinstance(info.get("parameters"), dict):
                    entry["parameters"] = info["parameters"]
                key: int | str = (
                    step_obj["step_index"]
                    if type(step_obj.get("step_index")) is int
                    else f"{len(stream_tools)}:{tname}"
                )
                stream_tools[key] = entry

    if not tool_calls and stream_tools:
        tool_calls = list(stream_tools.values())

    return content, model, conv_id, tool_calls, denied_actions


def run_delegate(
    *,
    prompt: str,
    cwd: str,
    model: str | None = None,
    effort: str | None = None,
    read_only: bool = True,
    idle_timeout: float = 0.0,
) -> dict[str, Any]:
    """Run a non-interactive delegated task via Antigravity CLI and clean up its temporary conversation."""
    from xsession.delegate import run_managed_subprocess

    agy_bin = os.environ.get("AGY_BIN") or "agy"
    _ = read_only  # agy ignores --mode plan when --disable-slash-commands is set; read-only is enforced via prompt while --sandbox isolates the subprocess.
    cmd = [
        agy_bin,
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--sandbox",
        "--dangerously-skip-permissions",
    ]
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    cmd.append(f"-p={prompt}")

    conv_id: str | None = None

    def _on_stdout_line(line: str) -> None:
        nonlocal conv_id
        if conv_id is not None:
            return
        text = line.strip()
        if not text:
            return
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            return
        if isinstance(obj, dict):
            found = _find_conv_id(obj)
            if found:
                conv_id = found

    result: dict[str, Any] = {
        "content": "",
        "model": model or "",
        "tool_calls": [],
        "exit_code": 1,
        "timed_out": False,
        "stderr": "",
        "elapsed_s": 0.0,
        "ephemeral": False,
    }
    try:
        proc_res = run_managed_subprocess(
            cmd,
            cwd=cwd,
            stdin_text=None,
            idle_timeout=idle_timeout,
            label=CLI_NAME,
            on_stdout_line=_on_stdout_line,
        )
        content, actual_model, parsed_conv_id, tool_calls, denied_actions = _extract_agy_json(
            proc_res.get("stdout", "")
        )
        if parsed_conv_id:
            conv_id = parsed_conv_id
        exit_code = int(proc_res.get("exit_code", 1))
        stderr_text = str(proc_res.get("stderr", "")).strip()
        error_text = ""
        if denied_actions and not content:
            labels = []
            for da in denied_actions:
                label = str(da.get("display_name") or da.get("action") or "unknown").strip()
                action = str(da.get("action") or "").strip()
                if action and action.lower() != label.lower():
                    labels.append(f"{label} ({action})")
                else:
                    labels.append(label)
            error_text = f"Antigravity headless mode auto-denied permission(s): {', '.join(labels)}."
            if stderr_text:
                error_text = f"{error_text} {stderr_text}"
            if exit_code == 0:
                exit_code = 1

        result.update(
            {
                "content": content,
                "model": actual_model or (model or ""),
                "tool_calls": tool_calls,
                "exit_code": exit_code,
                "timed_out": bool(proc_res.get("timed_out", False)),
                "stderr": stderr_text,
                "elapsed_s": proc_res.get("elapsed_s", 0.0),
            }
        )
        if error_text:
            result["error"] = error_text
        if denied_actions:
            result["denied_actions"] = denied_actions
    finally:
        if conv_id:
            try:
                clean = subprocess.run(
                    [agy_bin, "conversations", "clean", "--yes", conv_id],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                result["ephemeral"] = clean.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                result["ephemeral"] = False

    return result


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _read_default_model() -> str:
    cfg_dir = Path(os.environ.get("AGY_CONFIG_DIR") or Path.home() / ".gemini" / "config").expanduser()
    settings_path = cfg_dir / "settings.json"
    if not settings_path.exists():
        return ""
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    val = data.get("model") or data.get("defaultModel")
    return val.strip() if isinstance(val, str) else ""


def list_models() -> dict[str, Any]:
    """Dynamically discover available Antigravity model IDs via `agy models`."""
    agy_bin = os.environ.get("AGY_BIN") or "agy"
    default_model = _read_default_model()
    try:
        proc = subprocess.run(
            [agy_bin, "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "models": [],
            "default": default_model,
            "source": f"{agy_bin} models",
            "error": str(exc),
        }

    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        # Strip carriage-return spinner updates (keep text after the last '\r') and ANSI escapes
        segment = raw_line.split("\r")[-1]
        clean = _ANSI_RE.sub("", segment).strip()
        if not clean:
            continue
        match = re.match(r"^([a-zA-Z0-9][a-zA-Z0-9._:-]+)(?:\t+|\s{2,})(.+)$", clean)
        if not match:
            continue
        mid, mname = match.group(1).strip(), match.group(2).strip()
        if mid in seen:
            continue
        seen.add(mid)
        models.append({"id": mid, "name": mname})

    res: dict[str, Any] = {
        "models": models,
        "default": default_model,
        "source": f"{agy_bin} models",
    }
    if proc.returncode != 0 and not models:
        err = (proc.stderr or proc.stdout).strip()
        res["error"] = err[:400] if err else f"exit code {proc.returncode}"
    return res


def get_quota() -> dict[str, Any]:
    """Query Antigravity 5h and weekly quota balances via `agy usage --json`."""
    agy_bin = os.environ.get("AGY_BIN") or "agy"
    try:
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "groups": [],
            "source": f"{agy_bin} usage --json",
            "error": str(exc),
        }

    text = (proc.stdout or "").strip()
    if not text:
        err = (proc.stderr or "").strip()
        return {
            "groups": [],
            "source": f"{agy_bin} usage --json",
            "error": err[:400] if err else f"exit code {proc.returncode}",
        }

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return {
            "groups": [],
            "source": f"{agy_bin} usage --json",
            "error": f"Failed to parse usage JSON: {exc}",
        }

    raw_groups = (
        ((data.get("command") or {}).get("data") or {}).get("groups")
        if isinstance(data, dict)
        else None
    )
    groups: list[dict[str, Any]] = []
    if isinstance(raw_groups, list):
        for grp in raw_groups:
            if not isinstance(grp, dict):
                continue
            gname = str(grp.get("name") or "Antigravity").strip()
            windows: list[dict[str, Any]] = []
            for bucket in grp.get("buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                wlabel = str(bucket.get("window") or bucket.get("name") or "").strip().lower()
                if "5h" in wlabel or "five" in wlabel:
                    wlabel = "5h"
                elif "week" in wlabel or "7d" in wlabel:
                    wlabel = "weekly"
                frac = bucket.get("remaining_fraction")
                if not isinstance(frac, (int, float)):
                    continue
                rem = round(max(0.0, min(100.0, float(frac) * 100.0)), 1)
                reset_at = str(bucket.get("reset_time") or "").strip()
                windows.append(
                    {
                        "window": wlabel or "unknown",
                        "remaining_pct": rem,
                        "reset_at": reset_at,
                        "reset_passed": False,
                    }
                )
            if windows:
                groups.append({"name": gname, "windows": windows})

    res: dict[str, Any] = {
        "groups": groups,
        "source": f"{agy_bin} usage --json",
    }
    if proc.returncode != 0 and not groups:
        err = (proc.stderr or text).strip()
        res["error"] = err[:400] if err else f"exit code {proc.returncode}"
    return res

