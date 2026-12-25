# xsession CLI Onboarding Protocol (`BOOTSTRAP.md`)

Use this guide when onboarding a new CLI (e.g., **Codex CLI**, **Claude Code**, **OpenCode**, etc.) into the shared `~/.xsession/` cross-CLI session system.

## Core Invariants (Do Not Break)

1. **Do NOT modify the core library or storage schema** (`~/.xsession/lib/xsession/*`, `~/.xsession/bin/xsession`, `~/.xsession/index.json`, or existing adapters).
2. **Do NOT duplicate `SKILL.md`**. The single source of truth is `~/.agents/skills/xsession/SKILL.md`.
3. All code, docs, adapter names, and tests must be in **English** and use **Python 3 standard library only** (no third-party pip packages).

---

## Step 1: Connect the Shared Skill

Check where your CLI discovers global skills:
- If your CLI natively scans `~/.agents/skills/` (e.g., Codex CLI), verify that `~/.agents/skills/xsession/SKILL.md` is discovered automatically. No symlink is needed unless your CLI uses a separate directory.
- If your CLI uses its own global skills directory (e.g., `~/.claude/skills/`, `~/.gemini/config/skills/`), create a **symbolic link**:
  ```bash
  mkdir -p <cli_global_skills_dir>
  ln -sfn ~/.agents/skills/xsession <cli_global_skills_dir>/xsession
  ```
- Verify the symlink resolves to `~/.agents/skills/xsession/SKILL.md`.
- **Optional native shortcut (`/xsession` or `$xsession`)**: Plain-text `xsession ...` via the shared `SKILL.md` is the mandatory baseline for every CLI. If your CLI natively exposes skills as `/xsession` (e.g., Claude Code) or `$xsession` (e.g., Codex), or supports a thin custom slash-command wrapper that delegates to `~/.agents/skills/xsession/SKILL.md` without duplicating instructions, enable it as an optional bonus; otherwise skip it.

---

## Step 2: Inspect Your CLI's Native Session Logs & Environment

Before writing code, inspect your actual local environment:
1. Check environment variables (`env`) for any native session/thread identifier exposed by your CLI (for example `CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`, etc.).
2. Locate where your CLI writes its native conversation logs (usually `.jsonl` files under `~/.codex/sessions/`, `~/.claude/projects/`, etc.).
3. Read 1-2 real log files (including at least one long or resumed session) to confirm the exact JSONL schema:
   - Where timestamps, roles (`user`, `assistant`, `tool`, `system`), text content, tool calls, and working directory (`cwd`) live.
   - Whether a single session can span **multiple log files** (e.g., segmented rollouts, compacted/resumed continuations, or rotated logs sharing the same session/thread ID).
   - How turns/events are uniquely identified or ordered so `turn_id` is deterministic and idempotent across repeated saves.

---

## Step 3: Implement Your CLI Adapter

Create `~/.xsession/adapters/<cli_name>.py` (lowercase, hyphen or underscore, e.g., `codex.py` with `CLI_NAME = "codex"`, or `claude_code.py` with `CLI_NAME = "claude-code"`).

Reference `~/.xsession/adapters/antigravity.py` as a working example.

### Required Module Interface

```python
from pathlib import Path
from typing import Any

CLI_NAME: str = "<cli-name>"
DESCRIPTION: str = "<short English description>"

def detect_log(
    cwd: str,
    native_session_id: str | None = None,
) -> tuple[Path | None, str | None, str | None]:
    """Locate the active native log file for this CLI.

    Returns (log_path, native_id, error_message).
    """

def parse_turns(
    log_path: Path,
    native_id: str | None = None,
) -> list[dict[str, Any]]:
    """Parse native log file into normalized xsession turn dicts."""
```

### Mandatory Safety Rules for `detect_log`

1. **Priority order**:
   1. Explicit `native_session_id` argument.
   2. Native session ID environment variable (if your CLI sets one).
   3. Safe heuristic fallback (filter by `cwd` if available, sort by `mtime` descending).
2. **Never guess under ambiguity**: If falling back to heuristics and 2 or more candidate logs for the same `cwd` were modified within 120 seconds of each other, return:
   `(None, None, "Multiple recently active <cli> sessions found (...); pass --native-id or --log-path")`
3. **Multi-file / Segmented sessions**: Never assume 1 session = 1 log file. If the CLI splits a single session across multiple files sharing the same session/thread ID:
   - `detect_log` must group segments belonging to the same session ID together (do not treat two segments of the *same* session as multi-session ambiguity) and return the latest active segment path (or canonical path) with that session ID.
   - `parse_turns` must discover and parse **all segments** belonging to that session in chronological order (unless a single isolated fixture file has no sibling segments) so `transcript.jsonl` covers the full conversation up to the latest turn.
4. **Testability**: Support an environment variable override for the log root directory (e.g., `CODEX_SESSIONS_DIR` or `CLAUDE_PROJECTS_DIR`) so unit tests can run against synthetic fixtures in `/tmp`.

### Required Normalized Turn Schema for `parse_turns`

Each item in the returned list must be a dict with:

```json
{
  "turn_id": "<cli_name>:<native_id>:<stable_seq_or_event_id>",
  "ts": "2026-12-11T03:00:00Z",
  "cli": "<cli_name>",
  "role": "user | assistant | tool | system",
  "content": "plain text content",
  "meta": {
    "model": "optional",
    "tool_calls": []
  }
}
```

- `turn_id` **must be stable** across repeated parses of the same growing log file so `xsession save` deduplicates cleanly.
- **Append-only rewind handling**: If the CLI records rewinds/rollbacks by appending new turns with reset sequence/step indices (or rollback markers) instead of physically truncating the native log, `parse_turns` must discard superseded turns so it returns **only the active linear timeline**.
- Do **not** skip user/assistant text; keep tool calls in `meta.tool_calls` when present. Secret redaction is handled automatically by `xsession` core.

---

## Step 4: Write Unit Tests & Verify

1. Add a focused test file `~/.xsession/tests/test_adapter_<cli_name>.py` covering:
   - Exact lookup by `native_session_id` (and env var if supported)
   - Ambiguity rejection when two distinct sessions are modified simultaneously
   - Multi-segment / multi-file session handling (if applicable to this CLI)
   - `parse_turns` normalization and `turn_id` stability
   - End-to-end `SessionStore.save_session(..., cli="<cli_name>")` deduplication
2. Run verification commands:
   ```bash
   ~/.xsession/bin/xsession adapters
   python3 -m unittest discover -s ~/.xsession/tests -v
   ```
3. **Real-log freshness check**: Run a read-only check of `detect_log` and `parse_turns` against at least one real local session (preferring a long/resumed session) and verify that the latest parsed turn's timestamp matches recent activity rather than stopping at an old segment.
4. Confirm both existing tests and your new adapter tests pass with exit code 0.

---

## Step 5 (Optional): Connect Lifecycle Hooks for Live Multi-CLI Sync (`push` / `pull`)

If your CLI supports lifecycle hooks (e.g., a turn-end hook and a pre-prompt / pre-invocation hook), connect it so mounted sessions automatically `push` new turns to `transcript.jsonl` and `pull` unseen turns from other clients via `refs.json`:

1. **Inspect your CLI's hook specification**: confirm where global hooks are registered, the exact event names for pre-prompt and turn-end, the `stdin` JSON payload fields (especially native session/thread ID and log path), and the `stdout` JSON schema for injecting context.
2. **Create `~/.xsession/hooks/<cli_name>.py`** (executable, stdlib-only; reference `~/.xsession/hooks/antigravity.py`):
   - On turn-end: call `push_client(SessionStore(), cli="<cli_name>", native_id=..., cwd=..., log_path=...)`.
   - On pre-prompt: call `pull_client(SessionStore(), cli="<cli_name>", native_id=...)`; if `res["text"]` is non-empty, emit it using your CLI's native context-injection JSON schema, otherwise emit `{}`.
   - Optional save after compaction: if your adapter implements `last_compaction` and your turn-end hook can ask the agent to continue, call `request_save_after_compaction(SessionStore(), cli="<cli_name>", native_id=..., log_path=...)` after the push. Pass any returned text to the agent as the reason to continue. Skip this when a hook has already extended the turn.
   - **Always fail open**: wrap `main()` in `try/except`, emit `{}` on unexpected errors, and exit `0` so a hook issue never blocks the user's conversation.
3. **Register the hook** in your CLI's global hook config (merge cleanly; never overwrite existing user hooks).
4. **Test**: add unit tests verifying your hook's `stdin`/`stdout` JSON contract for unmounted sessions, `pull` injection, and `push` calls.

---

## Step 6 (Optional): Same-Session Cross-CLI Delegation (`run_delegate`)

To allow other CLIs to delegate a subtask to your CLI within the same `xsession` (`xsession delegate --to <cli> --task "..."`), add an optional `run_delegate` function to `~/.xsession/adapters/<cli_name>.py` (reference `~/.xsession/adapters/antigravity.py`):

### Required Signature & Return Schema

```python
def run_delegate(
    *,
    prompt: str,
    cwd: str,
    model: str | None = None,
    effort: str | None = None,
    read_only: bool = True,
    idle_timeout: float = 0.0,
) -> dict[str, Any]:
    """Run a non-interactive delegated task and return normalized results."""
```

Return dict fields:
- `content` (`str`): final text reply from the CLI
- `model` (`str`): actual model name used (empty string if unknown)
- `tool_calls` (`list[dict]`): optional list of tool calls made
- `exit_code` (`int`): subprocess exit code
- `timed_out` (`bool`): whether idle timeout fired
- `stderr` (`str`): captured stderr for diagnostics
- `elapsed_s` (`float`): wall-clock duration in seconds
- `ephemeral` (`bool`): `True` if no temporary session file remains on disk

### Mandatory Delegation Rules

1. **Reuse `run_managed_subprocess`**: Import `run_managed_subprocess` from `xsession.delegate` so every delegated CLI automatically gets process-group cleanup, Linux `PR_SET_PDEATHSIG` orphan protection, 15s progress heartbeats, `XSESSION_DELEGATE_DEPTH=1` recursion guard, and optional `idle_timeout`.
2. **Respect `read_only` & Surface Headless Permission Denials**: Map `read_only=True` to your CLI's read-only/plan sandbox mode, and `read_only=False` to a **sandboxed, non-interactive workspace-write mode** that also permits running local verification commands (tests/linters) without interactive permission prompts. If the CLI auto-denies a tool permission in headless mode and produces an empty reply (even with exit code `0`), return a non-zero `exit_code` and a clear `error` message instead of silently returning empty success. Do not hardcode model/effort when `None` (inherit the CLI's own global defaults).
3. **3-Tier Ephemeral Execution (avoid history clutter)**:
   - **Preferred**: Enable the CLI's native ephemeral / no-persistence flag (e.g., `--ephemeral`, `--no-session-persistence`) so no temporary session is written to disk (`"ephemeral": True`).
   - **Fallback**: If no native ephemeral flag exists but the CLI provides a non-interactive delete/clean command for a specific session ID, **prefer streaming output** (e.g., `stream-json` / NDJSON via `on_stdout_line`) so progress keeps `idle_timeout` accurate and the temporary ID is captured as soon as the session starts; delete **only that exact ID** in a `finally` block (`"ephemeral": True` if cleanup succeeds).
   - **Last resort**: If neither is available, skip cleanup and return `"ephemeral": False`.
4. **Testability**: Support an env-var override for the CLI executable (e.g., `CODEX_BIN`, `AGY_BIN`, `CLAUDE_BIN`) and add unit tests verifying flag construction, JSON parsing, and ephemeral cleanup using a stub script in `/tmp`.
5. **Approval / Sandbox Interop (User-Confirmed Only)**: If this CLI uses an automated approval policy or guardian that blocks non-sandboxed network calls from `~/.xsession/bin/xsession` (for `delegate`, `subagent`, or `models`), document the CLI's native allow-rule mechanism and **ask the user for confirmation** before adding `~/.xsession/bin/xsession` to their local approval rules (never silently weaken security settings).

### Optional Model Discovery (`list_models`)

To let `xsession models [--cli <cli>]` dynamically discover valid `--model` IDs for `delegate` and `subagent` without hardcoding model names, optionally implement:

```python
def list_models() -> dict[str, Any]: ...
```

Return a dict with:
- `models` (`list[dict[str, str]]`): available entries `{"id": "<exact_model_id>", "name": "<display_name>"}`
- `default` (`str`): current configured default model ID (or `""` if unknown)
- `source` (`str`): cache file path or CLI command used to discover the list
- `error` (`str`, optional): diagnostic message if discovery failed

Prefer fast local cache files when the CLI maintains one; otherwise invoke the CLI's native model-listing subcommand. Never hardcode a static list of model names.

### Optional Quota Discovery (`get_quota`)

To let `xsession quota [--cli <cli>]` report 5h and weekly remaining balances across CLIs, optionally implement:

```python
def get_quota() -> dict[str, Any]: ...
```

Return a dict with:
- `groups` (`list[dict]`): each group has `{"name": "<group_name>", "windows": [{"window": "5h" | "weekly", "remaining_pct": 0.0..100.0, "reset_at": "<ISO-8601 UTC or empty>", "reset_passed": bool}]}`
- `source` (`str`): local log path or CLI command used to read quota
- `updated_at` (`str`, optional): ISO-8601 timestamp of the snapshot
- `error` (`str`, optional): diagnostic message if unavailable

Prefer reading local session/telemetry files when available (zero network latency); mark `reset_passed: True` if a local snapshot's `reset_at` timestamp has already passed so stale readings never trigger false low-quota stops.

### Optional Compaction Time (`last_compaction`)

To let the turn-end hook request an `xsession save` after the CLI compacts a conversation, optionally implement:

```python
def last_compaction(log_path: Path, native_id: str | None = None) -> str: ...
```

Return the ISO-8601 UTC time of the newest compaction recorded in the native log, or `""` if there is none. Use the time of the compaction itself, because a CLI can write its summary earlier. The hook runs after every turn, so filter raw lines before parsing them as JSON.

---

## Step 7: Report Summary

Report back concisely:
- Skill discovery/symlink path verified
- Env vars and native log path/schema discovered
- Adapter file and test file created
- Test command output (`N tests OK`)
