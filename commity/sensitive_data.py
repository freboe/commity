"""Detect and redact credential-like values before sending data to an LLM."""

import re
from dataclasses import dataclass
from urllib.parse import quote

_KNOWN_SECRET_PATTERNS = (
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    (
        "GitHub token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("Slack token", re.compile(r"\bxox(?:a|b|p|r|s)-[A-Za-z0-9-]{10,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b")),
    ("Stripe secret key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    (
        "URL credentials",
        re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/@\s:]+:[^/@\s]+@[^/\s]+"),
    ),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
)
_ASSIGNMENT_PATTERN = re.compile(
    r"""(?i)(?<![A-Za-z0-9])(?:export\s+)?["']?[A-Za-z_][A-Za-z0-9_.-]*?"""
    r"""(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH)["']?\s*[:=]\s*["']?"""
    r"""(?P<value>[^"'\s,}\]]{6,})"""
)
_SAFE_ASSIGNMENT_VALUES = re.compile(
    r"^(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|os\.environ(?:\.get)?|"
    r"getenv\(|<[^>]+>|your[-_]|example|changeme|replace[-_]|test[-_])",
    re.IGNORECASE,
)
_DIFF_HEADER_PATTERN = re.compile(r"^diff --git a/(?P<old>.+) b/(?P<new>.+)$")
_HUNK_HEADER_PATTERN = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<line>\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class SensitiveDataMatch:
    """A credential location safe to include in an error message."""

    category: str
    content: str
    path: str | None = None
    line: int | None = None


def find_sensitive_data(value: str) -> tuple[str, ...]:
    """Return categories of credential-like values found in text."""
    return tuple(dict.fromkeys(match.category for match in find_sensitive_data_matches(value)))


def find_sensitive_data_matches(value: str) -> tuple[SensitiveDataMatch, ...]:
    """Return redacted credential matches and their Git diff locations when available."""
    findings: list[SensitiveDataMatch] = []
    path: str | None = None
    line: int | None = None

    for text_line in value.splitlines():
        if header := _DIFF_HEADER_PATTERN.match(text_line):
            path = header.group("new")
            line = None
            continue
        if hunk := _HUNK_HEADER_PATTERN.match(text_line):
            line = int(hunk.group("line"))
            continue

        match_line = line if text_line.startswith(("+", " ")) else None
        known_secret_found = False
        for category, pattern in _KNOWN_SECRET_PATTERNS:
            for match in pattern.finditer(text_line):
                findings.append(
                    SensitiveDataMatch(category, _redact(match.group()), path, match_line)
                )
                known_secret_found = True

        if not known_secret_found:
            for match in _ASSIGNMENT_PATTERN.finditer(text_line):
                assigned_value = match.group("value")
                if not _SAFE_ASSIGNMENT_VALUES.match(assigned_value):
                    findings.append(
                        SensitiveDataMatch(
                            "credential assignment",
                            _redact(assigned_value),
                            path,
                            match_line,
                        )
                    )

        if line is not None and text_line[:1] in {"+", " "}:
            line += 1

    return tuple(dict.fromkeys(findings))


def redact_sensitive_text(
    value: str, secrets: tuple[str | None, ...] | list[str | None] = ()
) -> str:
    """Redact configured credentials, common tokens, and credential assignments."""
    redacted = value
    for secret in secrets:
        if not secret:
            continue
        for candidate in {secret, quote(secret, safe="")}:
            if len(candidate) >= 4:
                redacted = redacted.replace(candidate, "[REDACTED]")

    for _, pattern in _KNOWN_SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)

    redacted = re.sub(
        r"(?i)([?&](?:key|api_key|access_token|token)=)[^&\s]+",
        r"\1[REDACTED]",
        redacted,
    )
    redacted = re.sub(
        r"(?i)(\b(?:authorization\s*[:=]\s*bearer|bearer)\s+)[^\s,;]+",
        r"\1[REDACTED]",
        redacted,
    )
    redacted = re.sub(
        r"(?i)(?<=://)[^/@\s]+:[^/@\s]+@",
        "[REDACTED]@",
        redacted,
    )
    for match in reversed(list(_ASSIGNMENT_PATTERN.finditer(redacted))):
        secret_value = match.group("value")
        if not _SAFE_ASSIGNMENT_VALUES.match(secret_value):
            redacted = (
                redacted[: match.start("value")] + "[REDACTED]" + redacted[match.end("value") :]
            )
    return redacted


def _redact(value: str) -> str:
    if len(value) <= 10:
        return "[redacted]"
    return f"{value[:6]}…{value[-4:]}"
