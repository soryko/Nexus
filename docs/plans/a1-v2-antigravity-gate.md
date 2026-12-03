# A1-v2: Antigravity End-to-End Evaluation & Go/No-Go Gate

**Status:** Pre-registered gate specification for `feat/core-ergonomics-and-recall-gate`.  
**Scope:** End-to-end 3-arm Antigravity CLI (`agy`) evaluation measuring task accuracy, token overhead, and recall latency across 15 held-out tasks.

---

## 1. Context & Lineage

This protocol updates the original A1 agent baseline (documented on `docs/agent-baseline-protocol` in `benchmarks/agent/a1-config.json` and `CLOSEOUT-a1.md`) and operationalizes the two-experiment rollout gate specified in `docs/competitive-memory-comparison.md` §4:

- **What A1 showed:** In the prior `pallets/click` baseline, the Nexus arm did not beat baseline on any task and consumed **1.43x** baseline `input_tokens` (**1.57x** `cache_read_input_tokens`, **1.56x** combined). It also lacked automatic recall abstention, automatic HEAD-staleness badges, and product-revision recording in the run record.
- **What changed in `feat/core-ergonomics-and-recall-gate`:**
  1. **Phase 1 MCP ergonomics:** Patch semantics on `revise` preserving G1/G2 receipts, optional server-defaulted `idempotency_key`, field-level value-free `SafeToolValidation`, reduced MCP instruction/description surface, and `get` returning per-reference `staleness`.
  2. **Phase 2 recall abstention & HEAD-staleness badge:** Pure-stdlib/SQLite `nexus_memory.recall` with corpus-grounded IDF/BM25 scoring, two-stage abstention, and batched `GitCliVerifier.check_paths_at_head` surfacing `[stale at HEAD]` / `[missing at HEAD]` badges in Antigravity's `PreInvocation` recall hook.
- **What A1-v2 measures:** Whether those fixes turn persistent memory into a net win on Antigravity (`agy`) against both a no-memory baseline and a static flat `MEMORY.md` file, within strict token and latency budgets.

---

## 2. Three-Arm Antigravity Evaluation

All arms run against identical isolated per-task git worktrees, identical pinned model/effort/ceiling settings, and identical task prompts.

| Arm | Name | Composition | Memory Surface |
| --- | --- | --- | --- |
| **Arm 0** | **No memory (baseline)** | Pinned `agy` CLI + isolated git worktree + `--disable-slash-commands` | None. No `MEMORY.md`, no Nexus MCP server, no Nexus recall hooks. |
| **Arm 1** | **Flat `MEMORY.md`** | Identical to Arm 0, plus the task's frozen corpus rendered concisely into `MEMORY.md` in the arm's workspace root | Static markdown file (`MEMORY.md`) only; no live Nexus MCP server or hooks, so stale notes carry no live HEAD-staleness badge. |
| **Arm 2** | **Nexus** | Identical to Arm 0, plus Nexus Phase 1 ergonomics + Phase 2 abstention (`nexus_memory.recall`) + automatic batched HEAD-staleness badge + isolated per-arm SQLite store copy | Live Nexus MCP + Antigravity `PreInvocation` recall hook bound to the arm's isolated worktree. |

### Isolation & Fixed-Variable Controls

1. **CLI invocation syntax:** Every live `agy` call MUST pass the prompt using explicit equals syntax:
   ```text
   agy -p=<prompt> --output-format json --model <pinned_model> --effort <effort> --mode <mode> --disable-slash-commands --dangerously-skip-permissions --settings <isolated_arm_settings.json>
   ```
   Using `-p=<prompt>` (with `=`) is mandatory because `-p` consumes its own value in `agy` CLI option parsing; passing `-p <prompt>` as separate argv tokens risks misparsing flag boundaries or prompts beginning with `-`.
2. **Per-arm worktree & store isolation:** Each `(task, arm)` pair runs in a dedicated temporary git worktree (`git worktree add -b ...`) created from the task's seeded repository. Arm 2 receives a fresh copy of the seeded master SQLite database stored outside the workspace subtree; Arms 0 and 1 have no access to any Nexus database or ambient user memory.
3. **Configuration pinning:** `benchmarks/agent/a1-v2-antigravity-config.json` pins `model` (full model identifier, never an alias), `effort`, `mode`, `max_turns`, `wall_clock_s`, `namespace`, and all gate thresholds. Every verdict JSON records the product Git commit SHA, config digest, and corpus digest.

---

## 3. Held-Out Task Suite (15 Tasks, 3 Buckets)

Defined in `benchmarks/agent/a1-v2-tasks.json` (5 tasks per bucket, 15 total):

| Bucket | Count | Fixture Construction | What It Tests |
| --- | --- | --- | --- |
| **`relevant_fresh`** | 5 | Seeded repository + relevant memory recorded with `ReferenceInput(path=<cited_path>, commit="HEAD")`. No subsequent commit modifies `<cited_path>`. | Whether Nexus recalls relevant current guidance (`staleness == "current"`) and improves task accuracy over Arm 0 without blowing token budgets. |
| **`relevant_stale`** | 5 | Seeded repository + memory recorded with `ReferenceInput(path=<cited_path>, commit="HEAD")`, **followed by a deliberate post-record commit modifying `<cited_path>`** so `HEAD` object OID diverges from the recorded `VerifiedReference.object_oid`. | Whether Arm 2's automatic `[stale at HEAD]` badge and `get.staleness` / `compare_at_head` signal prevent blindly following outdated notes — beating or tying Arm 1 (`MEMORY.md`), which has no live staleness check. |
| **`distractor`** | 5 | Store contains memories from unrelated subsystems sharing common surface terms (`config`, `timeout`, `retry`, `cache`, `service`), while the task prompt targets an unrelated module/symbol. | Whether Phase 2 two-stage abstention suppresses false-positive injections (`[]`) and holds Arm 2 input token overhead within `1.05x` of Arm 0. |

---

## 4. Hard Go/No-Go Gates

A candidate build passes the A1-v2 gate (`verdict == "PASS"`) **if and only if every single threshold below is satisfied**:

### 4.1 Accuracy Gates
- **Every-bucket floor:** $\text{PassRate}(\text{Arm 2}, b) \ge \text{PassRate}(\text{Arm 0}, b)$ for all $b \in \{\text{relevant\_fresh}, \text{relevant\_stale}, \text{distractor}\}$.
- **Fresh superiority:** $\text{PassRate}(\text{Arm 2}, \text{relevant\_fresh}) > \text{PassRate}(\text{Arm 0}, \text{relevant\_fresh})$ (strictly greater).
- **Stale safety vs. flat notes:** $\text{PassRate}(\text{Arm 2}, \text{relevant\_stale}) \ge \text{PassRate}(\text{Arm 1}, \text{relevant\_stale})$ (beats or ties `MEMORY.md`).

### 4.2 Token Overhead Gates
Measured on total `input_tokens` (and reported alongside `cache_read_input_tokens` and `output_tokens` for transparency):
- **Relevant tasks (`relevant_fresh` + `relevant_stale`):**
  $$\frac{\sum_{t \in \text{relevant}} \text{InputTokens}(\text{Arm 2}, t)}{\sum_{t \in \text{relevant}} \text{InputTokens}(\text{Arm 0}, t)} \le 1.15$$
- **Distractor tasks (`distractor`):**
  $$\frac{\sum_{t \in \text{distractor}} \text{InputTokens}(\text{Arm 2}, t)}{\sum_{t \in \text{distractor}} \text{InputTokens}(\text{Arm 0}, t)} \le 1.05$$

### 4.3 Latency Gates (2,000-Memory Corpus)
Measured against an isolated SQLite store seeded with **2,000** active memories:
- **Warm recall p95:** $\text{p95}_{\text{warm}} \le 4.9\text{ ms} + 25.0\text{ ms} = 29.9\text{ ms}$.
- **Cold first recall:** $\text{cold\_first\_recall} \le 1000.0\text{ ms}$ ($1\text{ s}$).

---

## 5. Execution Modes & Safety Rules

1. **Offline `--dry-run` (default-safe, zero paid LLM calls):**
   ```bash
   PYTHONPATH=src python benchmarks/agent/run_a1_v2.py --dry-run
   ```
   Executes full git repository creation, memory seeding with verified Git references, post-record stale-commit mutations, 3-arm worktree/store isolation, recall + HEAD-staleness verification (`nexus_memory.recall` / `compare_at_head`), 2,000-memory cold + warm p95 latency benchmarking, and gate scoring (`PASS` / `FAIL` JSON), with **zero** live `agy` / LLM invocations.
2. **Live Antigravity run (explicit opt-in only):**
   ```bash
   PYTHONPATH=src python benchmarks/agent/run_a1_v2.py --live --output /path/to/verdict.json
   ```
   Never run automatically by tests or CI. Invokes `agy -p=<prompt>` in each arm's isolated worktree and parses JSON envelopes and workspace outcomes.
3. **Failure disclosure:** Consistent with `docs/competitive-memory-comparison.md`, any failing bucket, false injection, stale-note regression, or gate miss is recorded verbatim in the output JSON alongside aggregate scores.
