"""Adapter protocol and dynamic loader for xsession CLI log adapters."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass
class AdapterSpec:
    cli_name: str
    path: Path
    detect_log: Callable[..., tuple[Path | None, str | None, str | None]]
    parse_turns: Callable[..., list[dict[str, Any]]]
    run_delegate: Callable[..., dict[str, Any]] | None = None
    list_models: Callable[[], dict[str, Any]] | None = None
    get_quota: Callable[[], dict[str, Any]] | None = None
    last_compaction: Callable[..., str] | None = None
    description: str = ""


def discover_adapters(adapters_dir: Path) -> dict[str, AdapterSpec]:
    """Load all Python adapter modules in adapters_dir."""
    adapters: dict[str, AdapterSpec] = {}
    if not adapters_dir.exists():
        return adapters

    for py_file in sorted(adapters_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        module_name = f"xsession_adapter_{py_file.stem}"
        spec = importlib.util.spec_from_file_location(module_name, py_file)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        cli_name = getattr(module, "CLI_NAME", None)
        detect_log = getattr(module, "detect_log", None)
        parse_turns = getattr(module, "parse_turns", None)
        run_delegate = getattr(module, "run_delegate", None)
        list_models = getattr(module, "list_models", None)
        get_quota = getattr(module, "get_quota", None)
        last_compaction = getattr(module, "last_compaction", None)
        if not isinstance(cli_name, str) or not callable(detect_log) or not callable(parse_turns):
            continue

        adapters[cli_name] = AdapterSpec(
            cli_name=cli_name,
            path=py_file,
            detect_log=detect_log,
            parse_turns=parse_turns,
            run_delegate=run_delegate if callable(run_delegate) else None,
            list_models=list_models if callable(list_models) else None,
            get_quota=get_quota if callable(get_quota) else None,
            last_compaction=last_compaction if callable(last_compaction) else None,
            description=str(getattr(module, "DESCRIPTION", "")),
        )
    return adapters
