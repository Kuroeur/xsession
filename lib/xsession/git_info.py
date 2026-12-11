"""Git repository inspection and drift detection for xsession."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


def _run_git(cwd: Path, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def get_git_state(cwd: str | Path) -> dict[str, Any]:
    """Return current git repository state for cwd, or empty dict if not a git repo."""
    path = Path(cwd).expanduser()
    if not path.exists():
        return {"is_repo": False}

    root = _run_git(path, ["rev-parse", "--show-toplevel"])
    if not root:
        return {"is_repo": False}

    branch = _run_git(path, ["rev-parse", "--abbrev-ref", "HEAD"]) or ""
    head = _run_git(path, ["rev-parse", "--short=12", "HEAD"]) or ""
    status_raw = _run_git(path, ["status", "--short"]) or ""
    dirty_lines = [line for line in status_raw.splitlines() if line.strip()]
    return {
        "is_repo": True,
        "root": root,
        "branch": branch,
        "head": head,
        "dirty_count": len(dirty_lines),
        "dirty_preview": dirty_lines[:20],
    }


def compute_git_drift(
    cwd: str | Path,
    saved_branch: str | None,
    saved_head: str | None,
) -> dict[str, Any]:
    """Compare current git state against saved metadata."""
    current = get_git_state(cwd)
    if not current.get("is_repo"):
        return {"is_repo": False, "drifted": False}

    new_commits: list[str] = []
    head_changed = False
    if saved_head and current.get("head") and saved_head != current["head"]:
        head_changed = True
        log_out = _run_git(
            Path(cwd),
            ["log", f"{saved_head}..HEAD", "--oneline", "-n", "20"],
        )
        if log_out:
            new_commits = [line for line in log_out.splitlines() if line.strip()]

    branch_changed = bool(
        saved_branch and current.get("branch") and saved_branch != current["branch"]
    )
    dirty_count = int(current.get("dirty_count", 0))
    drifted = head_changed or branch_changed or dirty_count > 0

    return {
        "is_repo": True,
        "drifted": drifted,
        "saved_branch": saved_branch,
        "current_branch": current.get("branch"),
        "branch_changed": branch_changed,
        "saved_head": saved_head,
        "current_head": current.get("head"),
        "head_changed": head_changed,
        "new_commits": new_commits,
        "dirty_count": dirty_count,
        "dirty_preview": current.get("dirty_preview", []),
    }
