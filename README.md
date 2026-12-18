# xsession

A lightweight, cross-CLI persistent session store and agent skill for seamlessly handing off conversations between AI coding CLIs (**Antigravity CLI**, **Codex CLI**, **Claude Code**, and any future CLI).

## Why xsession?

Each AI coding CLI stores its conversation history in its own directory and JSONL format, making it hard to switch tools mid-task without losing context. `xsession` solves this with a minimal, tool-agnostic layer stored in `~/.xsession/`:

- **Zero repo pollution**: Stored in `~/.xsession/`, never touching your project's Git working tree.
- **Session-first, flat layout**: Sessions are first-class entities—not locked to a single project directory—with working directory and Git state recorded in metadata.
- **Immutable IDs, mutable names**: Each session lives under an immutable **UUIDv7** directory (`~/.xsession/sessions/<id>/`). Active terminals bind to the ID, so renaming a session in `index.json` never breaks mounted pointers.
- **Fast summary + lossless transcript**:
  - `summary.md` (<= 200 lines) is auto-loaded on `mount` to keep context windows lean.
  - `transcript.jsonl` (append-only, deduplicated by `turn_id`) preserves the full native conversation for on-demand `search`, `tail`, or Markdown `export`.
- **Safety built in**:
  - Automatic secret scanning & redaction (`sk-...`, `ghp_...`, `hf_...`, `AIza...`, `AWS`, `Bearer`, PEM keys) before writing to disk.
  - Optimistic concurrency control (`base_hash`) prevents silent overwrites when two terminals touch the same session.
  - Git drift reporting on `mount` shows commits and uncommitted edits made since the last save.
  - Refuses to guess if multiple native CLI logs are active simultaneously.
- **Zero external dependencies**: Pure Python 3 standard library.

---

## Repository & Runtime Layout

```text
~/.xsession/
├── README.md
├── BOOTSTRAP.md                 # Protocol for self-onboarding any new CLI
├── bin/
│   └── xsession                 # Executable CLI entrypoint
├── lib/xsession/                # Core store, CLI, redaction, git drift, exporter
├── adapters/                    # Pluggable native-log adapters
│   ├── antigravity.py
│   └── codex.py
├── hooks/                       # Optional CLI lifecycle hooks (PreInvocation=pull, Stop=push)
│   └── antigravity.py
├── skill/
│   └── SKILL.md                 # Single source of truth for the shared agent skill
├── tests/                       # Unit test suite
├── index.json                   # [gitignored] Local session registry
├── refs.json                    # [gitignored] Active client mount pointers & pull cursors
└── sessions/                    # [gitignored] Local per-session data
    └── <uuidv7>/
        ├── meta.json
        ├── summary.md
        └── transcript.jsonl
```

> **Privacy note**: `sessions/` and `index.json` are excluded in `.gitignore` so personal transcripts and metadata stay local and are never committed to Git.

---

## Installation

1. Clone the repository into `~/.xsession`:
   ```bash
   git clone https://github.com/Kuroeur/xsession.git ~/.xsession
   chmod +x ~/.xsession/bin/xsession
   ```

2. Link the shared skill into `~/.agents/skills/` (scanned natively by Codex CLI) and into any other CLI's global skills directory:
   ```bash
   mkdir -p ~/.agents/skills
   ln -sfn ~/.xsession/skill ~/.agents/skills/xsession

   # Antigravity CLI
   mkdir -p ~/.gemini/config/skills
   ln -sfn ~/.agents/skills/xsession ~/.gemini/config/skills/xsession

   # Claude Code (when installed)
   mkdir -p ~/.claude/skills
   ln -sfn ~/.agents/skills/xsession ~/.claude/skills/xsession
   ```

3. Verify the installation:
   ```bash
   ~/.xsession/bin/xsession adapters
   python3 -m unittest discover -s ~/.xsession/tests -v
   ```

---

## Usage (Inside Any Supported CLI)

Plain-text `xsession ...` works across every CLI via the shared `SKILL.md`. CLIs that expose native skill shortcuts also support them automatically (e.g., `$xsession ...` in Codex CLI, `/xsession ...` in Claude Code).

| Command | Action |
|---|---|
| `xsession new <name>` | Create a new session (UUIDv7) and bind this client in `refs.json` |
| `xsession mount <name-or-id>` | Resolve name/ID, load `summary.md` + Git drift report, and bind in `refs.json` (`load` alias) |
| `xsession unmount` | Remove this client from `refs.json` to stop live hook sync (`detach` alias) |
| `xsession status` | Show current mount, `head_line` cursor, and active peer clients |
| `xsession push` / `pull` | Push local native turns into `transcript.jsonl` / pull unseen turns from peers (also invoked automatically by CLI hooks) |
| `xsession delegate` | Delegate a subtask within the same `xsession` to another CLI (`--to <cli> --task "..."`, injects session context, writes to `transcript.jsonl`) |
| `xsession subagent` | Run an isolated, stateless headless subagent (`--to <cli> [--model <m>] --task "..."`, no session context injected, logged to its own `subagents/<run_id>.jsonl`) |
| `xsession models [--cli <cli>]` | Dynamically discover available `--model` IDs and defaults from installed CLI adapters |
| `xsession quota [--cli <cli>]` | Check 5h and weekly quota balances across installed CLI adapters (`[OK]` / `[WARN]` / `[CRITICAL]`) |
| `xsession save [name]` | Check for conflicts, capture & redact incremental native turns into `transcript.jsonl`, update `summary.md`, `meta.json`, and `index.json` |
| `xsession list [--all \| --archived]` | List sessions from `index.json` (`active` only by default) |
| `xsession rename <new-name>` | Rename the mounted session without changing its immutable ID |
| `xsession archive [name-or-id]` | Soft-archive a session (hidden from default list; files preserved) |
| `xsession reopen <name-or-id>` | Reactivate an archived session (or simply `mount` + `save` to auto-reactivate) |
| `xsession search <query>` | Search `transcript.jsonl` by keyword without flooding the context window |
| `xsession tail [N]` | View the last `N` turns from `transcript.jsonl` |
| `xsession export [name-or-id] --md` | Render `transcript.jsonl` to readable Markdown on demand |

### Typical Cross-CLI Handoff Flow

1. In **CLI A** (e.g., Codex):
   ```text
   $xsession save my-feature
   ```
2. Switch to **CLI B** (e.g., Antigravity or Claude Code) and start a new conversation:
   ```text
   xsession mount my-feature
   ```
3. Continue working; when ready to checkpoint again:
   ```text
   xsession save
   ```

---

## Onboarding a New CLI (`BOOTSTRAP.md`)

`xsession` is designed so an agent inside a newly installed CLI (such as Claude Code, OpenCode, etc.) can onboard itself without modifying the core library.

Open the new CLI and prompt:

> Read `~/.xsession/BOOTSTRAP.md` and onboard this CLI into `xsession`. Connect the shared skill symlink, inspect your native session log path and environment variables, implement `~/.xsession/adapters/<cli_name>.py` and `~/.xsession/tests/test_adapter_<cli_name>.py`, run the full unit test suite plus a real-log freshness check, and report back.

---

## Running Tests

```bash
python3 -m unittest discover -s ~/.xsession/tests -v
```
