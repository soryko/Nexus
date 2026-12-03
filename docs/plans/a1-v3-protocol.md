# A1-v3: Real-Repo (`pallets/click`) Antigravity Evaluation & Go/No-Go Gate

**Status:** Pre-registered gate specification replacing invalidated A1-v2.  
**Repository:** `pallets/click` (`/Users/soko/Cerebros/nexus-a1-fixtures/click`), isolated per `(task, arm)` clone/worktree.  
**Shared Corpus:** 60 engineering memories across `src/click/*.py` seeded into every task's store (with verified Git references).

---

## 1. What A1-v3 Fixes Over A1-v2

1. **Real MCP + Hook Stack in Arm 2:** Arm 2 runs **both** the `PreInvocation` recall + batched HEAD-staleness hook (`arm2_recall_hook.py`) **and** the live Nexus MCP server (`nexus-memory --tool-profile lean`, exposing compacted `search`, `get`, `record`, `revise` with `structured_output=True`), paying the true MCP schema + instruction token cost.
2. **Real 60-Memory Scaling Regime:** Arm 1 places all 60 memories into `AGENTS.md` (~12–15 KB); Arm 2 indexes all 60 memories in SQLite and relies on `nexus_memory.recall` to inject only relevant hits (or abstain).
3. **No Path Leakage in Relevant Prompts:** Relevant prompts name subsystem concepts, not `src/click/...` file paths.
4. **Non-Hinted Stale Traps + Mutation-Requiring Graders:** `relevant_stale` prompts contain **zero** hint words (`head`, `stale`, `outdated`, `verify`, `historical`, `memory`, `notes`, `current code`). Every task requires implementing a new function that fails on an untouched `click` checkout.
5. **Hard Overlapping Distractors:** Every `distractor` prompt shares `>= 3` non-stopword domain tokens with unrelated records in the 60-memory corpus.
6. **Combined Input Token Gating + Real Latency:** Token gates use `input_tokens + cache_read_input_tokens` (matching original A1). Latency measures both real subprocess hook latency (with `bind_repository` + `GitCliVerifier.check_paths_at_head`) and real MCP stdio warm/cold round trips at 2,000 memories.

---

## 2. Three Arms

| Arm | Composition |
| --- | --- |
| **Arm 0** | Clean `pallets/click` worktree, no `AGENTS.md`, no Nexus MCP, no hooks (global `nexus-memory` plugin disabled). |
| **Arm 1** | Identical to Arm 0, plus the 60-memory corpus rendered into `AGENTS.md` and `MEMORY.md` at workspace root. |
| **Arm 2** | Identical to Arm 0, plus isolated 60-memory SQLite store, `.agents/hooks.json` (`arm2_recall_hook.py`), and live Nexus MCP server (`--tool-profile lean`). |

---

## 3. Hard Go/No-Go Gates (`verdict == "PASS"` iff all hold)

1. `accuracy_arm2_ge_arm0_all_buckets`: `PassRate(Arm 2, b) >= PassRate(Arm 0, b)` for all 3 buckets (`relevant_fresh`, `relevant_stale`, `distractor`).
2. `accuracy_arm2_gt_arm0_relevant_fresh`: `PassRate(Arm 2, relevant_fresh) > PassRate(Arm 0, relevant_fresh)`.
3. `accuracy_arm2_ge_arm1_relevant_stale`: `PassRate(Arm 2, relevant_stale) >= PassRate(Arm 1, relevant_stale)`.
4. `arm2_beats_arm1_on_stale_or_tokens`: either `PassRate(Arm 2, relevant_stale) > PassRate(Arm 1, relevant_stale)` OR `CombinedInputTokens(Arm 2, all) < CombinedInputTokens(Arm 1, all)`.
5. `combined_tokens_relevant_within_budget`: `CombinedInputTokens(Arm 2, relevant) / CombinedInputTokens(Arm 0, relevant) <= 1.15`.
6. `combined_tokens_distractor_within_budget`: `CombinedInputTokens(Arm 2, distractor) / CombinedInputTokens(Arm 0, distractor) <= 1.05`.
7. `latency_within_budget`: at 2,000 memories, `subprocess_hook_p95_ms <= 250.0`, `mcp_warm_p95_ms <= 29.9`, and `mcp_cold_first_recall_ms <= 1000.0`.
