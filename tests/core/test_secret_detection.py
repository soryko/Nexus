"""Tests for write-time secret detection across service and MCP layers."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client

from nexus_memory.domain.errors import SecretDetected
from nexus_memory.domain.models import MemoryInput, MemoryPatch, Scope
from nexus_memory.memory import MemoryService
from nexus_memory.secrets import scan_fields, scan_text
from nexus_memory.storage import SQLiteRepository
from nexus_memory.transport.mcp_server import create_server

REPO_ROOT = Path(__file__).resolve().parents[2]


def _service(tmp_path: Path, *, secret_scan: bool = True) -> MemoryService:
    return MemoryService(SQLiteRepository(tmp_path / "memory.sqlite3"), Scope("sec-test", "local"), secret_scan=secret_scan)


def _fake_jwt() -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(b'{"sub":"user-1234567890","role":"admin"}').decode().rstrip("=")
    sig = "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    return f"{hdr}.{body}.{sig}"


def _positive_cases() -> list[tuple[str, str]]:
    return [
        ("private_key", "key=" + "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nabc123\n-----END OPENSSH PRIVATE KEY-----"),
        ("aws_access_key_id", "aws id AKIA" + "IOSFODNN7EXAMPL1"),
        ("github_token", "token=" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"),
        ("github_token", "fine pat " + "github_pat_" + "11AAAAAAA0" + "bC2dE3fG4hI5jK6lM7nO8p"),
        ("anthropic_api_key", "key " + "sk-ant-" + "api03-AbCdEf1234567890GhIjKl"),
        ("openai_api_key", "key " + "sk-proj-" + "AbCdEf1234567890GhIjKlMn"),
        ("google_api_key", "key " + "AIza" + "SyDaB9cD8eF7gH6iJ5kL4mN3oP2qR1sT0uV"),
        ("stripe_key", "stripe " + "sk_live_" + "51AbCdEf1234567890GhIjKlMnOpQr"),
        ("slack_token", "slack " + "xoxb-" + "123456789012-1234567890123-AbCdEf123456"),
        ("pypi_token", "pypi " + "pypi-AgEI" + "cHlwaS5vcmcCJGYwAbCdEf123456"),
        ("npm_token", "npm " + "npm_" + "AbCdEf1234567890GhIjKlMnOpQrStUvWxYz"),
        ("huggingface_token", "hf " + "hf_" + "AbCdEf1234567890GhIjKlMnOpQrStUv"),
        ("sendgrid_api_key", "sg " + "SG." + ("aB3dE4fG5hI6jK7lM8nO9p") + "." + ("qR1sT2uV3wX4yZ5aB6cD7eF8gH9iJ0kL1mN2oP3qR4s")),
        ("gitlab_token", "gl " + "glpat-" + "AbCdEf1234567890GhIj"),
        ("databricks_token", "db " + "dapi" + "0123456789abcdef0123456789abcdef-2"),
        ("jwt_token", "jwt " + _fake_jwt()),
        ("credential_in_uri", "postgres://svcacct:sUp3r$ecretVal99@db.internal.local:5432/prod"),
        ("bearer_token", "Authorization: Bearer Qz8mK2pL9xR4vN7wT1yB6cF3hJ5nM0qW8"),
        ("secret_assignment", 'api_key = "Xv9!mK2#pL8qR4zT1wY7"'),
    ]


@pytest.mark.parametrize(("expected_rule", "secret_text"), _positive_cases())
def test_scan_detects_supported_secrets_without_echoing_value(expected_rule: str, secret_text: str) -> None:
    finding = scan_text(secret_text, field="content")
    assert finding is not None
    assert finding.field == "content"
    assert finding.rule == expected_rule


def test_service_blocks_secrets_in_record_revise_and_patch_without_echoing(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    secret_uri = "postgres://appuser:R9xK4mP7vQ2nL8wZ@prod.db.internal/app"

    with pytest.raises(SecretDetected) as exc_info:
        svc.record(MemoryInput("Database connection configured", source_uri=secret_uri), "k-uri")
    msg = str(exc_info.value)
    assert "source_uri" in msg
    assert "credential_in_uri" in msg
    assert "R9xK4mP7vQ2nL8wZ" not in msg
    assert svc.status().active_memories == 0

    receipt = svc.record(MemoryInput("Clean initial decision"), "k-clean")
    tok = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"

    with pytest.raises(SecretDetected) as exc_revise:
        svc.revise(receipt.memory_id, receipt.revision_id, MemoryInput(f"Updated with {tok}"), "k-rev")
    assert tok not in str(exc_revise.value)
    assert "github_token" in str(exc_revise.value)

    with pytest.raises(SecretDetected) as exc_patch:
        svc.revise_patch(
            receipt.memory_id,
            receipt.revision_id,
            MemoryPatch(snapshot=f"Bearer token Authorization: Bearer {tok}"),
            "k-patch",
        )
    assert tok not in str(exc_patch.value)
    assert "snapshot" in str(exc_patch.value)
    assert svc.get(receipt.memory_id).content == "Clean initial decision"


def test_secret_scan_opt_out_only_at_construction(tmp_path: Path) -> None:
    svc = _service(tmp_path, secret_scan=False)
    tok = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
    receipt = svc.record(MemoryInput(f"Trusted bypass test {tok}"), "k-bypass")
    assert svc.get(receipt.memory_id).memory_id == receipt.memory_id


def test_mcp_server_returns_safe_secret_detected_error(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    server = create_server(svc)
    secret_val = "sk-ant-" + "api03-AbCdEf1234567890GhIjKl"

    async def exercise() -> tuple[Any, Any]:
        async with Client(server) as client:
            tools = await client.list_tools()
            record_tool = next(t for t in tools.tools if t.name == "record")
            res = await client.call_tool("record", {"content": f"Use key {secret_val}"})
            return record_tool.input_schema, res

    schema, result = anyio.run(exercise)
    assert "secret_scan" not in (schema.get("properties") or {})
    assert result.is_error is True
    text = result.content[0].text
    assert text.startswith("secret_detected:")
    assert "anthropic_api_key" in text
    assert secret_val not in text


@pytest.mark.parametrize(
    "benign_text",
    [
        "Commit SHA1 9e20b3eb55360cc7e3256378ae7ee5e792c70f0e and SHA256 " + "a1b2c3d4" * 8,
        "Memory UUID 29ff3444-e291-4e33-9488-fe74af4f7a33 resolved cleanly.",
        "Set OPENAI_API_KEY and FIREBASE_TOKEN in CI environment variables; never log them.",
        "postgres://user:password@localhost:5432/dbname",
        "https://user:<token>@example.com/repo.git",
        'api_key = "your_api_key_here"',
        'api_key = os.environ["API_KEY"]',
        'secret_key = "only_lowercase_snake_case_identifier"',
        "Authorization: Bearer <redacted-token-value-1234>",
        "STUDIO_SECRET_SENTINEL decision",
        "sk-multi-segment-hyphenated-prose-identifier-here",
    ],
)
def test_scan_avoids_false_positives_on_benign_text(benign_text: str) -> None:
    assert scan_text(benign_text, field="content") is None


def test_scan_has_zero_false_positives_across_a1_v3_corpus() -> None:
    corpus_path = REPO_ROOT / "benchmarks" / "agent" / "a1-v3-corpus.json"
    payload = json.loads(corpus_path.read_text(encoding="utf-8"))
    entries = payload["memories"]
    assert len(entries) == 60
    for entry in entries:
        finding = scan_fields({
            "content": entry["content"],
            "source_uri": entry.get("source_uri"),
            "snapshot": entry.get("snapshot"),
            "tags": tuple(entry.get("tags", ())),
        })
        assert finding is None, f"unexpected false positive on {entry.get('id')}: {finding}"
