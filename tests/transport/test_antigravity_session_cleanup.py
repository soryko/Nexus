"""Antigravity's per-prompt recall opens a read-only catalog session for one search and ends it,
so repeated prompts do not pile up session rows. Runs the real hook against the Phase 3 fixture."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).parents[2]
HOOK = ROOT / "integrations" / "antigravity-plugin" / "scripts" / "hooks.py"
FIXTURE = ROOT / "tools" / "phase3_fixture.py"
TABLES = ("sessions", "exposure", "publications", "admin_mounts", "operations")


def counts(catalog: Path) -> dict[str, int]:
    with closing(sqlite3.connect(f"file:{catalog}?mode=ro", uri=True)) as db:
        return {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


def recall(record: dict, conversation: str) -> str:
    payload = {"workspacePaths": [record["repos"]["a"]], "conversationId": conversation,
               "lastUserInput": f"What did we decide about {record['token']}?"}
    out = subprocess.run([sys.executable, "-I", str(HOOK), "recall"], input=json.dumps(payload), text=True,
                         capture_output=True, check=True, timeout=60,
                         env={"HOME": record["home"], "PATH": "/usr/bin:/bin"}).stdout
    steps = json.loads(out)["injectSteps"]
    return " ".join(step.get("ephemeralMessage", "") for step in steps)


def test_repeated_recalls_leave_no_session_rows(tmp_path: Path) -> None:
    created = subprocess.run([sys.executable, "-I", str(FIXTURE), "create", str(tmp_path / "f")],
                             capture_output=True, text=True, check=False, timeout=300)
    assert created.returncode == 0, created.stderr
    record = json.loads(created.stdout)
    catalog = Path(record["home"]) / ".local/share/nexus-memory/project-scopes-v1/catalog.sqlite3"
    before = counts(catalog)
    for i in range(3):
        assert f"(id: {record['memory_id']})" in recall(record, f"conversation-{i}")   # the recall itself worked
    after = counts(catalog)
    assert {t: after[t] - before[t] for t in TABLES if t != "operations"} == {
        "sessions": 0, "exposure": 0, "publications": 0, "admin_mounts": 0}
    # The operation log is kept by design: three entries per recall (launch, bind, mount).
    assert after["operations"] - before["operations"] == 9
