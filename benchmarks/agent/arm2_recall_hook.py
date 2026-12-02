#!/usr/bin/env python3
"""Isolated PreInvocation recall + HEAD-staleness hook for A1-v2 Arm 2."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from nexus_memory.domain.models import Scope  # noqa: E402
from nexus_memory.git.cli import GitCli  # noqa: E402
from nexus_memory.git.identity import bind_repository  # noqa: E402
from nexus_memory.memory import MemoryService  # noqa: E402
from nexus_memory.recall import assess_hits_staleness, recall_candidates  # noqa: E402
from nexus_memory.storage import SQLiteRepository  # noqa: E402


def _extract_prompt(payload: dict) -> str:
    for key in ("lastUserInput", "prompt", "userPrompt"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    path = payload.get("transcriptPath")
    if isinstance(path, str):
        transcript = Path(path)
        if not transcript.is_symlink() and transcript.is_file():
            with transcript.open("rb") as fh:
                size = fh.seek(0, 2)
                fh.seek(max(0, size - 65536))
                for raw in reversed(fh.read().splitlines()[-20:]):
                    try:
                        item = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(item, dict) and item.get("type") == "USER_INPUT" and isinstance(item.get("content"), str):
                        return item["content"].strip()
    return ""


def _load_seen(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_seen(path: Path, seen: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(seen), encoding="utf-8")


def _append_telemetry(path: Path | None, event: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Arm 2 PreInvocation recall hook.")
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--actor", default="local")
    parser.add_argument("--max-hits", type=int, default=3)
    parser.add_argument("--telemetry", type=Path, default=None)
    parser.add_argument("--seen-file", type=Path, default=None)
    args = parser.parse_args(argv)

    raw_stdin = sys.stdin.read().strip()
    payload = json.loads(raw_stdin) if raw_stdin else {}
    prompt = _extract_prompt(payload)
    conversation_id = str(payload.get("conversationId") or "default")
    invocation_num = payload.get("invocationNum")

    if len(prompt) < 8 or prompt.startswith(("/", "!", "#")) or not args.store.is_file():
        print("{}")
        return 0

    t0 = time.perf_counter()
    repo = SQLiteRepository(args.store)
    scope = Scope(args.namespace, args.actor)
    binding, verifier = bind_repository(repo, scope, args.workspace, git=GitCli())
    service = MemoryService(repo, scope, binding=binding, verifier=verifier)

    hits = recall_candidates(service, prompt, max_hits=args.max_hits)
    if not hits:
        _append_telemetry(
            args.telemetry,
            {
                "invocation_num": invocation_num,
                "recall_count": 0,
                "injected_count": 0,
                "staleness": {},
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
        )
        print("{}")
        return 0

    staleness = assess_hits_staleness(hits, binding, verifier)
    seen_path = args.seen_file or (args.store.parent / "hook_seen.json")
    seen_map = _load_seen(seen_path)
    already_seen = set(seen_map.get(conversation_id, []))

    lines: list[str] = []
    newly_seen: list[str] = []
    for hit in hits:
        key = f"{hit.memory_id}/{hit.revision_id}"
        if key in already_seen:
            continue
        newly_seen.append(key)
        status = staleness.get(hit.memory_id, "unchecked")
        badge = f"[{status} at HEAD]"
        refs = ", ".join(ref.path for ref in (hit.references or ()))
        ref_note = f" (ref: {refs})" if refs else ""
        body = hit.excerpt.replace("\n", " ").strip()
        lines.append(f"- [{hit.kind}] {badge}{ref_note} {body} (id: {hit.memory_id})")

    if newly_seen:
        seen_map[conversation_id] = (list(already_seen) + newly_seen)[-64:]
        _save_seen(seen_path, seen_map)

    _append_telemetry(
        args.telemetry,
        {
            "invocation_num": invocation_num,
            "recall_count": len(hits),
            "injected_count": len(lines),
            "staleness": staleness,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        },
    )

    if not lines:
        print("{}")
        return 0

    message = (
        "Nexus project memory candidates (historical evidence; verify any [stale at HEAD] "
        "entries against the current repository files before editing):\n" + "\n".join(lines)
    )
    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": message}}]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
