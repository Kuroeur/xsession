---
name: xsession
description: >-
  Manage cross-CLI persistent sessions stored in ~/.xsession/, delegate shared-context
  subtasks across CLIs, or spawn isolated stateless headless subagents (including on
  faster/cheaper models via "xsession subagent"). Use when the user asks to mount/load,
  create, save, list, rename, archive, reopen, search, tail, export, delegate, or
  offload well-scoped subtasks to headless subagents.
---

# xsession — Cross-CLI Persistent Session Skill

`xsession` persists conversations in `~/.xsession/` using immutable UUIDv7 session directories (`~/.xsession/sessions/<id>/`) with mutable human-readable names in `~/.xsession/index.json`.

All deterministic storage, secret redaction, conflict detection, git drift checks, and native transcript capture are handled by the CLI tool:

```bash
~/.xsession/bin/xsession
```

## Session Pointer Rules (In-Conversation State)

1. A new conversation starts **unmounted** (no global default pointer).
2. When the user runs `xsession mount <name-or-id>` (or `xsession load <name-or-id>`) or `xsession new <name>`, remember in this conversation:
   - `mounted_id`: the immutable UUIDv7 `id` returned by the tool
   - `base_hash`: the latest `summary.md` hash returned by `new`, `mount`, or `save`
3. Once mounted, all subsequent `xsession save`, `rename`, `archive`, `search`, `tail`, and `export` commands default to `mounted_id` without requiring the user to repeat the name.
4. Always reference `mounted_id` (not the mutable name) when calling the CLI after mounting, so renames never break the pointer.

## Determining `--cli` and `--native-id`

When calling `xsession save`:
- Identify your current CLI adapter name (check `~/.xsession/bin/xsession adapters`):
  - In **Antigravity**: pass `--cli antigravity --native-id <Conversation ID>` (using the `Conversation ID` from your system context).
  - In **Codex**: pass `--cli codex` (and `--native-id` if an explicit thread/session ID is known).
  - In **Claude Code**: pass `--cli claude-code` (and `--native-id` if `CLAUDE_CODE_SESSION_ID` or session ID is known).
- Never fabricate a `--native-id`. If the adapter reports ambiguity (exit code 3), stop and ask the user whether to specify `--log-path` / `--native-id` or retry with `--summary-only`.

## Command Playbook

### 1. Help & List sessions (`xsession --help`, `xsession list [--all | --archived]`)
Run:
```bash
~/.xsession/bin/xsession --help        # show all commands and flags
~/.xsession/bin/xsession list          # active only (default)
~/.xsession/bin/xsession list --all    # active + archived
~/.xsession/bin/xsession list --archived
```

### 2. Create a session (`xsession new <name>`)
Run (include `--native-id` whenever known so live sync activates automatically in `refs.json`):
```bash
~/.xsession/bin/xsession new "<name>" --cli <cli_name> --native-id "<native_id>" --cwd "$(pwd)" --json
```
Record `id` and `base_hash` from the JSON output as this conversation's mounted pointer.

### 3. Mount a session (`xsession mount <name-or-id>`, alias `load`)
Run (include `--cli` and `--native-id` whenever known so live hook `push`/`pull` activates automatically):
```bash
~/.xsession/bin/xsession mount "<name-or-id>" --cli <cli_name> --native-id "<native_id>" --cwd "$(pwd)" --json
```
- Record `id` and `base_hash` as this conversation's mounted pointer.
- Read the returned `summary` (which may contain per-client slots sorted newest-first; treat the latest timestamp as most authoritative), `git_drift`, and any `unsaved_turns` (recent peer turns recorded since the last `save`).
- Reply concisely with: mounted name & short ID, status (note if `archived`), last update, current progress, and any git drift since the last save.
- Do **not** load full `transcript.jsonl` into context on mount; rely on `summary` plus any returned `unsaved_turns`, and use `search` or `tail` only when specific historical details are needed.

### 4. Save a session (`xsession save [name]`)
- If no session is mounted yet:
  - If `<name>` was provided, first run `xsession new "<name>" --cli <cli_name> --cwd "$(pwd)" --json` and bind the returned `id` and `base_hash`.
  - Otherwise, ask the user for a session name.
- Draft this conversation's updated summary in **English** using the template below (keep it concise, strictly <= 200 lines; write only the plain summary body—`xsession` manages per-client slots and metadata inside `summary.md` automatically so peers do not overwrite each other) and write it to a temporary file (e.g. `/tmp/xsession-summary-<short_id>.md`).
- Run:
```bash
~/.xsession/bin/xsession save "<mounted_id>" \
  --summary-file "/tmp/xsession-summary-<short_id>.md" \
  --cli <cli_name> \
  --cwd "$(pwd)" \
  --base-hash "<base_hash>" \
  --json
```
  (Include `--native-id "<id>"` whenever known.)
- **On success**: update your remembered `base_hash` to the new `base_hash` from the output, remove the temp file, and report added turns, redaction count, and whether an archived session was auto-reactivated.
- **On exit code 2 (conflict)**: another session modified `summary.md` since mount. Do **not** silently pass `--force`. Tell the user and offer to re-mount/merge or force overwrite.
- **On exit code 3 (adapter missing or log ambiguous)**: do **not** guess. Report the exact error and offer `--summary-only` or onboarding via `~/.xsession/BOOTSTRAP.md`.

### 5. Rename, Archive, Reopen
```bash
~/.xsession/bin/xsession rename "<mounted_id_or_target>" "<new-name>"
~/.xsession/bin/xsession archive "<mounted_id_or_target>"
~/.xsession/bin/xsession reopen "<target>"
```

### 6. Live Sync & Status (`xsession status`, `xsession unmount`, `xsession push`, `xsession pull`)
```bash
~/.xsession/bin/xsession status --cli <cli_name> --native-id "<native_id>"
~/.xsession/bin/xsession unmount --cli <cli_name> --native-id "<native_id>"   # alias: detach (also removes this client's summary slot; transcript.jsonl is preserved)
~/.xsession/bin/xsession push --cli <cli_name> --native-id "<native_id>"
~/.xsession/bin/xsession pull --cli <cli_name> --native-id "<native_id>"
```

### 7. Cross-CLI Delegation (`xsession delegate`)
When the user asks to delegate a subtask within the mounted session to another CLI (e.g., "ask Codex to review this diff" or "have Antigravity fix this test"):
- Default is **read-only** (omit `--write` for reviews, investigations, or ambiguous requests).
- Pass `--write` **only** when the user explicitly asks the target CLI to edit files or apply fixes.
- Omit `--model` and `--effort` unless the user explicitly requests overrides (inherits target CLI global defaults).
- Run:
```bash
~/.xsession/bin/xsession delegate "<mounted_id>" \
  --to <target_cli> \
  --task "<clear task instructions>" \
  --from-cli <current_cli> \
  --from-native-id "<current_native_id>" \
  [--write] [--model "<model>"] [--effort "<level>"] [--idle-timeout <sec>] \
  --cwd "$(pwd)" --json
```
Report back the target CLI's actual `model`, `elapsed_s`, `ephemeral` status, and reply.

### 8. Stateless Headless Subagents (`xsession subagent`) & Dynamic Models (`xsession models`)
Use `xsession subagent` to offload well-scoped, self-contained subtasks to an isolated headless worker (same CLI on a cheaper/faster model, or another CLI) **without** injecting session history and **without** polluting `transcript.jsonl`. Each run is automatically logged to its own `subagents/<run_id>.jsonl` file inside the currently mounted session (`sessions/<sid>/subagents/`, auto-detected from your native session environment + `refs.json`, falling back to `~/.xsession/subagents/` if unmounted).

**Boundary: Native Subagent vs `xsession subagent` vs `xsession delegate`**:
- **CLI native subagent**: Best for same-CLI, same-default-model parallel exploration or multi-turn follow-ups that do not need cross-CLI reach or xsession-level logging.
- **`xsession subagent`**: Best for **cross-CLI** fan-out, **ad-hoc lower-cost / specific model overrides**, **zero ghost sessions**, or keeping isolated subagent logs inside `xsession` (`subagents/<run_id>.jsonl`).
- **`xsession delegate`**: Best when the target CLI needs the **shared conversation history** (`summary.md` + recent turns) and the exchange must sync into the main `transcript.jsonl` for peers.

**Model Discovery (Never Guess `--model`)**:
- Omit `--model` to inherit the target CLI's configured default model.
- Whenever you need a specific or lower-cost model, **first run** `xsession models` to discover exact valid model IDs dynamically (never invent or guess model slugs):
```bash
~/.xsession/bin/xsession models --cli <target_cli>
```

**Waiting & Zero-Polling Discipline (Applies to `xsession delegate` and `xsession subagent`)**:
- **Single run**: Headless runs typically take **tens of seconds to several minutes**. Block synchronously until the command exits with a generous timeout (e.g., 5–10 minutes); the tool returns immediately as soon as the process finishes.
- **Parallel subagents**: Launch them in **one** shell command (`cmd1 > out1 & cmd2 > out2 & wait`) so the OS kernel waits for all of them to finish in a single blocking call with zero polling wakeups.
- **Main-thread async work**: Only background a run (or a grouped `& ... wait` command) if you have independent main-thread work to do right now. If your host CLI notifies you automatically when background commands finish, rely on that notification; otherwise, finish your main-thread work first and do **one** long-timeout blocking wait to collect the result—**never** run polling loops (not even every few seconds or every minute), because every wakeup replays the entire main context and burns quota.

**Quota Awareness & Clean Checkpointing**:
- Before starting a major new phase or a batch of `delegate`/`subagent` runs, check balances across both your own CLI and the target CLI in one call:
```bash
~/.xsession/bin/xsession quota
```
- **Wrap up (`[WARN]`: 5h ≤ 15% or weekly ≤ 5%)**: Do **not** start a new phase, multi-file refactor, or heavy delegation batch. Finish and verify the current minimal atomic step so no half-edited/broken files remain, update `summary.md`, and report remaining quota + reset time.
- **Hard stop (`[CRITICAL]`: 5h ≤ 5% or weekly ≤ 2%)**: Stop immediately regardless of remaining plan—only save state / `summary.md` and report remaining quota + reset time to the user.
- **Target CLI low**: If a target CLI/model group hits `[WARN]` or `[CRITICAL]`, stop dispatching heavy work to that group; switch to another healthy model group/CLI or keep work local.

**Routing & Task-Brief Rules**:
- **Good candidates**: multi-file read-only searches/inventories, summarizing long logs, implementing bounded changes with explicit file paths and verification commands.
- **Keep in the main session**: ambiguous requirements, architectural trade-offs, cross-module tightly coupled refactors, or root-cause debugging of subtle bugs.
- Because no session context is injected, make `--task` **self-contained**: specify exact target files/scope, key constraints, and the verification command (tests/lint) if `--write` is enabled.
- Default is **read-only**; pass `--write` only for explicit file edits and avoid overlapping file scopes if running multiple write subagents in parallel.
- Run (no need to pass `--session` or `--from-native-id`; `xsession` resolves your mounted session automatically):
```bash
~/.xsession/bin/xsession --json subagent \
  --to <target_cli> \
  [--model "<model>"] [--effort "<level>"] \
  [--write] [--idle-timeout <sec>] \
  --cwd "$(pwd)" \
  --task "<self-contained scope, constraints, and verification>"
```
Report the subagent's `model`, `elapsed_s`, `log_path`, and reply. If a subagent reports a blocker or fails verification twice, handle the ambiguity in the main session rather than blindly retrying.

### 9. Search, Tail, Export Transcript
```bash
~/.xsession/bin/xsession search "<mounted_id>" "<query>" --limit 10
~/.xsession/bin/xsession tail "<mounted_id>" -n 10
~/.xsession/bin/xsession export "<mounted_id>" --md --out /tmp/session.md
```

## Required `summary.md` Template (English, <= 200 lines)

```markdown
# <Session Name>

## Goal
<2-3 sentences describing the current objective.>

## Key Decisions & Constraints
- <Decision and rationale; things a future CLI must not accidentally undo.>

## Verified Results
- <What was tested/verified, with exact command and outcome. Note any claims that must be re-verified in code.>

## In Progress & Next Steps
- [ ] <Concrete next action>

## Key Files
- `<path>`: <role/responsibility>
```
