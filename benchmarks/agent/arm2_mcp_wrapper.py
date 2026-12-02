#!/usr/bin/env python3
"""Thin stdio MCP launcher for A1-v3 Arm 2 pointing at the checkout's src/nexus_memory."""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from nexus_memory.transport.mcp_server import main as mcp_main  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    env_db = os.environ.get("NEXUS_A1V3_DB")
    env_repo = os.environ.get("NEXUS_A1V3_REPO")
    if env_db and "--db" not in raw_args:
        raw_args.extend(["--db", env_db])
    if env_repo and "--repo" not in raw_args:
        raw_args.extend(["--repo", env_repo])
    return mcp_main(raw_args)


if __name__ == "__main__":
    raise SystemExit(main())
