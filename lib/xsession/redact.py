"""Secret scanning and redaction utilities for xsession."""

from __future__ import annotations

import re
from typing import Tuple

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
    ("OPENAI_KEY", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("GITHUB_PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("HF_TOKEN", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("GOOGLE_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("AWS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b")),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{24,}\b"),
    ),
    (
        "ENV_SECRET",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|TUSHARE_TOKEN|PASSWORD|SECRET)[A-Z0-9_]*\s*[=:]\s*['\"]?)([A-Za-z0-9._~+/=-]{16,})(['\"]?)"
        ),
    ),
]


def redact_text(text: str) -> Tuple[str, int]:
    """Redact known secret patterns from text.

    Returns (redacted_text, replacement_count).
    """
    if not text:
        return text, 0

    total = 0
    result = text
    for label, pattern in _PATTERNS:
        if label == "BEARER_TOKEN":
            result, count = pattern.subn(r"\1[REDACTED:BEARER_TOKEN]", result)
        elif label == "ENV_SECRET":
            result, count = pattern.subn(r"\1[REDACTED:SECRET]\3", result)
        else:
            result, count = pattern.subn(f"[REDACTED:{label}]", result)
        total += count
    return result, total
