"""Write-time secret detection for Nexus Memory."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from nexus_memory.domain.errors import SecretDetected

_PLACEHOLDER_EXACT = frozenset({"password", "changeme", "example", "redacted", "dummy", "placeholder"})
_PLACEHOLDER_SUBSTRINGS = (
    "example",
    "placeholder",
    "changeme",
    "redacted",
    "dummy",
    "your_",
    "xxxx",
    "0000",
    "123456",
)
_LOWERCASE_UNDERSCORE_RE = re.compile(r"^[a-z_]+\Z")

_PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----")
_AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_GITHUB_TOKEN_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{22,255}\b")
_ANTHROPIC_API_KEY_RE = re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")
_OPENAI_API_KEY_RE = re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?([A-Za-z0-9_-]{20,})\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")
_STRIPE_KEY_RE = re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{24,}\b")
_SLACK_TOKEN_RE = re.compile(r"\bxox[bpars]-[0-9A-Za-z-]{10,}\b")
_PYPI_TOKEN_RE = re.compile(r"\bpypi-AgEI[A-Za-z0-9_-]{20,}\b")
_NPM_TOKEN_RE = re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")
_HUGGINGFACE_TOKEN_RE = re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")
_SENDGRID_API_KEY_RE = re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b")
_GITLAB_TOKEN_RE = re.compile(r"\b(?:glpat|gldt|glrt)-[A-Za-z0-9_-]{20,}\b")
_DATABRICKS_TOKEN_RE = re.compile(r"\bdapi[0-9a-f]{32}(?:-\d)?\b")
_JWT_TOKEN_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_CREDENTIAL_IN_URI_RE = re.compile(
    r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps|https?)://"
    r"[^/\s:@]{1,64}:([^/\s@]{8,})@[^\s/]+"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+([A-Za-z0-9._~+/-]{20,}={0,2})\b")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(?:aws_secret_access_key|secret_key|api_key|api_secret|access_token|private_key|"
    r"client_secret|db_password|database_password|auth_token)\b\s*[:=]\s*"
    r"(?:[\"']([A-Za-z0-9/+._!@#%^&*-]{16,})[\"']|([A-Za-z0-9/+._-]{16,}))"
)


@dataclass(frozen=True, slots=True)
class SecretFinding:
    """Identifies only the field and rule that matched, never the secret text itself."""

    field: str
    rule: str


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    length = len(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _is_placeholder(value: str) -> bool:
    stripped = value.strip()
    lower = stripped.lower()
    if not stripped:
        return True
    if stripped.startswith(("<", "${", "{")) or stripped.endswith(">"):
        return True
    if "*" in stripped or "xxx" in lower:
        return True
    if lower in _PLACEHOLDER_EXACT:
        return True
    return any(sub in lower for sub in _PLACEHOLDER_SUBSTRINGS)


def _valid_openai_key(match: re.Match[str]) -> bool:
    suffix = match.group(1)
    has_letter = any("a" <= ch.lower() <= "z" for ch in suffix)
    has_digit = any(ch.isdigit() for ch in suffix)
    return has_letter and has_digit


def _valid_uri_or_bearer(match: re.Match[str]) -> bool:
    return not _is_placeholder(match.group(1))


def _valid_secret_assignment(match: re.Match[str]) -> bool:
    value = (match.group(1) or match.group(2) or "").strip()
    lower = value.lower()
    if value.startswith(("$", "<", "{")):
        return False
    if lower.startswith(("os.", "env.", "process.", "settings.", "config.")):
        return False
    if _is_placeholder(value):
        return False
    if _LOWERCASE_UNDERSCORE_RE.fullmatch(value):
        return False
    classes = sum((
        any("a" <= ch <= "z" for ch in value),
        any("A" <= ch <= "Z" for ch in value),
        any(ch.isdigit() for ch in value),
        any(not ch.isalnum() for ch in value),
    ))
    if classes < 2:
        return False
    return _shannon_entropy(value) >= 3.0


_RULES: tuple[tuple[str, re.Pattern[str], Callable[[re.Match[str]], bool] | None], ...] = (
    ("private_key", _PRIVATE_KEY_RE, None),
    ("aws_access_key_id", _AWS_ACCESS_KEY_RE, None),
    ("github_token", _GITHUB_TOKEN_RE, None),
    ("anthropic_api_key", _ANTHROPIC_API_KEY_RE, None),
    ("openai_api_key", _OPENAI_API_KEY_RE, _valid_openai_key),
    ("google_api_key", _GOOGLE_API_KEY_RE, None),
    ("stripe_key", _STRIPE_KEY_RE, None),
    ("slack_token", _SLACK_TOKEN_RE, None),
    ("pypi_token", _PYPI_TOKEN_RE, None),
    ("npm_token", _NPM_TOKEN_RE, None),
    ("huggingface_token", _HUGGINGFACE_TOKEN_RE, None),
    ("sendgrid_api_key", _SENDGRID_API_KEY_RE, None),
    ("gitlab_token", _GITLAB_TOKEN_RE, None),
    ("databricks_token", _DATABRICKS_TOKEN_RE, None),
    ("jwt_token", _JWT_TOKEN_RE, None),
    ("credential_in_uri", _CREDENTIAL_IN_URI_RE, _valid_uri_or_bearer),
    ("bearer_token", _BEARER_TOKEN_RE, _valid_uri_or_bearer),
    ("secret_assignment", _SECRET_ASSIGNMENT_RE, _valid_secret_assignment),
)


def scan_text(text: str, *, field: str = "content") -> SecretFinding | None:
    """Return the first suspected secret finding in ``text``, or ``None``."""
    if not text:
        return None
    for rule_name, pattern, validator in _RULES:
        for match in pattern.finditer(text):
            if validator is None or validator(match):
                return SecretFinding(field=field, rule=rule_name)
    return None


def scan_fields(fields: Mapping[str, str | tuple[str, ...] | None]) -> SecretFinding | None:
    """Scan named text fields (string, tuple of strings, or ``None``) in order."""
    for field_name, value in fields.items():
        if value is None:
            continue
        if isinstance(value, str):
            finding = scan_text(value, field=field_name)
            if finding is not None:
                return finding
            continue
        for item in value:
            finding = scan_text(item, field=field_name)
            if finding is not None:
                return finding
    return None


def assert_no_secrets(fields: Mapping[str, str | tuple[str, ...] | None]) -> None:
    """Raise ``SecretDetected`` with field and rule metadata if any field contains a secret."""
    finding = scan_fields(fields)
    if finding is not None:
        raise SecretDetected(
            f"suspected secret detected in {finding.field} ({finding.rule}); remove credentials before storing"
        )
