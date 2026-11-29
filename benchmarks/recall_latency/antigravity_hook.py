"""Time the Antigravity plugin's per-prompt recall hook (node hook.mjs -> python hooks.py) on a catalog store.

usage: uv run python -I benchmarks/recall_latency/antigravity_hook.py <catalog.py-workdir> <n_memories> <runs>

Reuses a store built by catalog.py (same corpus). Each run is a fresh hook process, as every
Antigravity prompt is, so it is judged against the cold budget (1 s). Excludes agy's own dispatch.
"""
import json, os, statistics, subprocess, sys, time, uuid
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import WORDS, token
plugin = ROOT / "integrations" / "antigravity-plugin"
work, n_mem, runs = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
repo = (work / "work" / "repo").resolve()
env = {"PATH": os.environ["PATH"], "HOME": str(work / "home"), "PLUGIN_ROOT": str(plugin),
       "NEXUS_PYTHON": sys.executable, "GIT_CONFIG_GLOBAL": "/dev/null"}
samples, offered = [], 0
RUN = uuid.uuid4().hex[:8]   # fresh conversations: the hook never re-offers an id a conversation has seen
for c in range(runs + 2):
    target = (c * 7919) % max(n_mem, 1)
    payload = json.dumps({"workspacePaths": [str(repo)], "conversationId": f"lat-{RUN}-{c}",
                          "lastUserInput": f"what did we decide about {token(target)} and the {WORDS[c % len(WORDS)]} path?"})
    t = time.perf_counter()
    out = subprocess.run(["node", str(plugin / "scripts/hook.mjs"), "recall"], input=payload, text=True,
                         capture_output=True, env=env, cwd=str(plugin), timeout=10).stdout
    ms = (time.perf_counter() - t) * 1000
    hit = "(id: " in out
    if c >= 2:
        samples.append(ms); offered += hit
q = statistics.quantiles(samples, n=100)
print(json.dumps({"memories": n_mem, "runs": runs, "p50": round(q[49], 1), "p95": round(q[94], 1),
                  "max": round(max(samples), 1), "over_1s": sum(x > 1000 for x in samples), "offers": offered}))
