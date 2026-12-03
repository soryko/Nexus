"""Time the DSH bridge (launcher dsh-worker -> nexus-memory-bridge, NDJSON v1 search) on a catalog store.
Excludes mnemon, Memory Spaces and the DSH host: server side only, like the Phase 0 benchmark.

usage: uv run python -I benchmarks/recall_latency/dsh_bridge.py <catalog.py-workdir> <n_memories> <warm_calls> <cold_runs>

Reuses a store built by catalog.py (same corpus).
"""
import json, os, statistics, subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import WORDS, token
B = str(ROOT)
work, n_mem, calls, cold_runs = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
repo = (work / "work" / "repo").resolve()
env = {"PATH": os.environ["PATH"], "HOME": str(work / "home"), "GIT_CONFIG_GLOBAL": "/dev/null", "PWD": str(repo)}
cmd = [sys.executable, "-I", f"{B}/integrations/project_scope/launcher.py", "dsh-worker", str(Path(sys.executable).parent / "nexus-memory-bridge")]
def query(c): return f"{token((c * 7919) % max(n_mem, 1))} {WORDS[c % len(WORDS)]}"
def ask(p, c):
    p.stdin.write(json.dumps({"v": 1, "id": f"q{c}", "method": "search", "params": {"query": query(c), "limit": 5}}) + "\n"); p.stdin.flush()
    reply = json.loads(p.stdout.readline()); assert reply["ok"], reply
    return bool(reply["result"].get("hits"))
def start(): return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(repo))
p = start(); warm, hits = [], 0
for c in range(calls + 2):
    t = time.perf_counter(); h = ask(p, c); ms = (time.perf_counter() - t) * 1000
    if c >= 2: warm.append(ms); hits += h
p.stdin.close(); p.wait(10)
cold, chits = [], 0
for c in range(cold_runs):
    t = time.perf_counter(); p = start(); h = ask(p, 1000 + c); cold.append((time.perf_counter() - t) * 1000); chits += h
    p.stdin.close(); p.wait(10)
q = statistics.quantiles(warm, n=100); out = {"memories": n_mem, "warm": {"calls": calls, "p50": round(q[49], 1), "p95": round(q[94], 1), "max": round(max(warm), 1), "hits": hits}}
if cold:
    cq = statistics.quantiles(cold, n=100); out["cold_first_search"] = {"runs": cold_runs, "p50": round(cq[49], 1), "p95": round(cq[94], 1), "max": round(max(cold), 1), "over_1s": sum(x > 1000 for x in cold), "hits": chits}
print(json.dumps(out))
