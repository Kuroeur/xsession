"""On-demand Markdown exporter for xsession transcripts."""

from __future__ import annotations

from typing import Any


def export_turns_to_markdown(meta: dict[str, Any], turns: list[dict[str, Any]]) -> str:
    """Render session metadata and transcript turns as readable Markdown."""
    lines: list[str] = [
        f"# {meta.get('name', 'Untitled Session')}",
        "",
        f"- **Session ID**: `{meta.get('id', '')}`",
        f"- **Status**: `{meta.get('status', '')}`",
        f"- **Last CLI**: `{meta.get('last_cli', '')}`",
        f"- **CWD**: `{meta.get('cwd', '')}`",
        f"- **Updated**: `{meta.get('updated_at', '')}`",
        f"- **Turns**: `{len(turns)}`",
        "",
        "---",
        "",
    ]

    for idx, turn in enumerate(turns, start=1):
        role = str(turn.get("role", "unknown")).upper()
        ts = str(turn.get("ts", ""))
        cli = str(turn.get("cli", ""))
        turn_id = str(turn.get("turn_id", ""))
        lines.append(f"## [{idx}] {role} · {cli} · {ts}")
        if turn_id:
            lines.append(f"_turn_id: `{turn_id}`_")
        lines.append("")

        content = str(turn.get("content", "")).strip()
        if content:
            lines.append(content)
            lines.append("")

        tool_calls = (turn.get("meta") or {}).get("tool_calls") or []
        if tool_calls:
            lines.append("**Tool Calls:**")
            for tc in tool_calls:
                name = tc.get("name", "unknown")
                args = tc.get("args", {})
                lines.append(f"- `{name}`: `{args}`")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"
