# Cross-host plan, Phase 3: four-host recall (draft, 27 November 2026)

[The cross-host plan](../plans/cross-host-project-memory.md) §5 defines Phase 3 as follows:
- **Work:** integrate Antigravity, Claude and Codex with the same policy and the verified DSH route.
- **Deliverables:** a per-build capability matrix and replayable fixtures.
- **Gate:** one synthetic record is visible to authorized hosts only, with at least one real disposable-host interaction per claimed host feature.

**The plan file is not on this branch.** It is committed only on the salvage branch (`6771958`), so the Stage B stack (#29 → #30 → #31) does not carry it. The link above resolves only once it is brought across.

## Where each host stands (inventory of `feat/stage-b-phase3`, read 27 Nov)

Each item below was checked against the code at the reference given.

- **Shared:** every host's server for a catalog repo is launched through `integrations/project_scope/launcher.py`. It mints a one-time catalog grant and resumes a v2 broker, and its hook tools search through the fence (`FencedSearch`).
- **Claude Code 2.1.318:**
  - Recall is a `UserPromptSubmit` `mcp_tool` call with `timeout: 2` (`integrations/claude-plugin/hooks/hooks.json:14`). The plan's ceiling is 4 s.
  - The launcher always mints a **root** grant, so subagents share it and can save in `maintain`.
  - `scope.py:45` resolves without `allow_catalog`, so `session_start.py` and `stop.py` stay silent on catalog repos.
- **Codex CLI 0.169.0:**
  - `launcher.py codex` exists, but `docs/codex-desktop.md` documents only the legacy `--db` launch, with timeout 2.
  - There is no Stop/completion hook. Which completion event the build delivers is unproven.
- **Antigravity plugin 0.2.0:**
  - The gateway keeps one broker per (project, role). **A call without `_meta` is treated as root** (`scripts/mcp_gateway.py` `_role`).
  - Hook timeouts are 5 s (`hooks.json`) and 4500 ms (`scripts/hook.mjs:59`), both above the 4 s ceiling.
  - Recall mints a delegated grant per call through an admin subprocess. Its cost is unmeasured.
  - Studio and Atlas refuse catalog repos. The Stop nudge shows no receipt.
- **DSH:** done in Phase 2, with two gaps: no real recall turn yet, and a disabled repo returns "no hits" rather than a reason.

## Capability matrix (to be filled only from real disposable-host runs)

Legend: **R** = proven by a real disposable-host run, recorded with its session id; **T** = covered by tests only; **–** = not built; **n/a** = refused by design.

| Feature | Claude Code 2.1.318 | Codex 0.169.0 | Antigravity (plugin, this branch) | DSH 0.2.2-alpha.2 |
|---|---|---|---|---|
| Recall per prompt, catalog repo | T | T | T | T |
| Recall within the 4 s ceiling | T (4 s cap; every hook at most 4 s) | T (4 s documented; doc checked by a test) | T (4 s host / 3.5 s inner; stalled hook timed) | T |
| Synthetic record absent in an unrelated repo | T | T | T | T |
| Explicit owner save (maintain) | T | T | T | **R** (`nexus_remember`) |
| Save refused in recall-only | T | T | T | T |
| Subagent / worker cannot save | T (host guard on `agent_id`) | – (`agent_id` declared, not used; recall-only advised) | T (root only on equal ids, no parent id) | T |
| Completion / Stop event | T (catalog: maintain only) | – (`Stop` declared, not installed) | T (no receipt) | n/a |
| Disable reaches an open session | T | T | T | T (reason shown on the Evidence) |
| Viewer (Studio / Atlas) on catalog repo | n/a | n/a | n/a (refused) | n/a |

## Work, in order

1. **Fixture:** one replayable synthetic-record fixture. Catalog repo A holds the record, and an unrelated repo B stays empty; both live in a disposable Nexus home. Every host's gate run uses it.
2. **Antigravity fixes:**
   - Lower the ceiling to under 4 s.
   - Fail closed (delegated) when `_meta` is absent.
   - Measure per-call grant minting.
   - Add a Stop receipt.
3. **Claude Code fixes:**
   - Raise the recall timeout to 4 s.
   - Resolve catalog repos in `session_start.py` and `stop.py`, with the ceiling check.
   - Make subagents read-only. The approach depends on what Claude Code's hook input carries for a subagent tool call (to be probed first).
4. **Codex:**
   - Document the launcher-based catalog config, and raise the timeout to 4 s.
   - Probe for a reliable completion event. If none, mark automatic maintenance unavailable.
5. **DSH:**
   - Surface `grant_revoked` as a reason.
   - Run one real recall turn.
6. **Real runs:** one disposable-host run per claimed feature, per host. The owner runs anything that needs their credentials, as in Phase 2.
7. **Latency:** re-measure recall per host against the budget (warm p95 at most 25 ms over 4.9 ms; cold first recall within 1 s). Record the results here.

## Progress

**28 November, Antigravity, commit after `953a983`.** All macOS measurements were taken against the gate fixture.
- **Gate fixture:** `tools/phase3_fixture.py`, with tests. The negative control (disable repo a) reports broken.
- **Roles:**
  - The gateway now treats a call as root only on positive evidence: both conversation ids present and equal, and no parent id.
  - A call without `_meta` is delegated (read-only). The new test assertions fail against the old code.
- **Ceiling:** every hook in `hooks.json` is capped at 4 s, and `hook.mjs` gives the Python hook 3.5 s. A stalled hook returns the fallback inside 4 s; the old limits fail that test.
- **Recall cost (measured, macOS, 20 runs per repo after 2 warm-ups):**
  - Before: median about 1,030 ms. About 0.6 s of that was importing the MCP SDK and pydantic, through `nexus_memory.activity` and `nexus_memory.transport.codex`, and neither is used on the hook path.
  - After those imports became lazy: median 331 ms, p95 385 ms in repo a (22/22 hits); 356 ms and 395 ms in repo b (0/22 hits).
  - Minting the per-call grant costs about 136 ms.
  - A regression test keeps both SDKs out of the hook process.
- **Open: catalog growth.** Each recall leaves a delegated session row in the catalog, 26 after one measurement round. The rows are never cleaned up.
- **Deferred: Stop receipt.** Two things are unknown: which Stop-hook output field Antigravity renders to the user, and a committed-write record to report from (the transcript only shows that a tool was called). Both need a real-host probe.

**28 November, Claude Code.** Tests run against the gate fixture with the repo's own resolver. Nothing has run in a real Claude session yet.
- **Ceiling:** recall is capped at 4 s and the Stop check at 4 s (from 5). SessionStart and the per-tool hooks stay at 2 s. A test keeps every hook at or under 4 s.
- **Catalog repos:** `scope.py` now resolves catalog repos when the installed resolver supports them. It falls back to the legacy call otherwise, which is the case on this machine: the installed resolver predates the catalog, so nothing changes here until it is reinstalled.
- **Mode check:** the hooks read the repo's mode from its catalog row, read-only, without opening memory.
  - SessionStart gives the write cue only in maintain mode. In recall-only mode, or when the row cannot be read, it gives the engine's recall-only cue. A repo that is off gets nothing.
  - The Stop check nudges a catalog repo only in maintain mode. Its once-per-prompt state sits beside the catalog, one file per repo.
- **Subagents:** Claude Code 2.1.318 puts `agent_id` in hook input only inside a subagent (its bundled hook-input schema says so). Every session of a repo shares one server and one root grant, so only the host can tell them apart.
  - A new PreToolUse command hook, `subagent_guard.py`, lets a subagent call only the listed read tools. Any other Nexus tool is denied, including one added later, and so is input the hook cannot read.
  - It is a command hook because it needs the whole input: how an `mcp_tool` hook's `${agent_id}` renders when the field is absent could not be found in the bundle.
  - This is host enforcement only: a Claude Code build that renamed the field would let subagents write. A real subagent run is still needed to mark this R.
- **Checks:** 21 new tests. Each of nine mutations (no catalog resolution, unreadable catalog treated as maintain, mode ignored, recall given the write cue, off not silent, Stop ignoring mode, guard always allowing, guard as a deny-list, unreadable input allowed) fails at least one test. The full suite passes: 1,007 passed, 4 skipped, 1 expected failure.
- **Cost (measured, macOS, 20 runs after 2 warm-ups, system Python 3.14.7):** SessionStart on a catalog repo median 181 ms, p95 247 ms. The subagent guard median 67 ms, p95 85 ms, on each Nexus tool call.

**28 November, Codex CLI 0.169.0.** Nothing has run in a real Codex session.
- **Catalog launch:** `docs/codex-desktop.md` now documents the launcher-based config for a catalog repo (`launcher.py codex <runtime> --expected-project <repo>`), with recall at 4 s.
  - `tests/transport/test_codex_catalog_launch.py` runs exactly that launch over MCP stdio against the gate fixture.
  - Recall-only: repo a gets the recall-only cue, recall offers the seeded record's ID without its text, search finds it, a write is refused, and each launch consumes its grant.
  - Maintain: the same write succeeds, which shows the earlier refusal came from the mode. Repo b sees nothing in either mode.
  - A third test keeps the documented TOML equal to the tested launch, and keeps every documented hook at 4 s or less. Setting the doc's recall timeout back to 2 s fails it.
- **Probe (offline, the 0.169.0 binary's embedded hook schemas):**
  - Codex declares a `Stop` command hook. Its input carries `turn_id`, `last_assistant_message`, `stop_hook_active` and a transcript path, and its output may block with a reason.
  - `PreToolUse` and `UserPromptSubmit` input carry an optional `agent_id` and `agent_type`, as Claude Code's does.
  - Declared is not delivered. Neither has been seen in a real session.
- **Decision for now:** automatic maintenance is unavailable on Codex, and the doc says so. A Codex Stop hook needs, first, a real run showing that `Stop` fires and what its transcript holds (Codex rollouts are compressed). Until a guard is wired and proven, the doc advises keeping a repo at recall-only while Codex subagents work in it, because every session shares one root grant.
- **Checks:** full suite 1,010 passed, 4 skipped, 1 expected failure.

**28 November, DSH.** No model was called.
- **Correction to Phase 2:** the reason for a disabled repo was never swallowed. The Phase 2 disable test read only the result's items.
  - The Source's Evidence also carries `unavailable: "Nexus memory: unavailable: grant_revoked"`: Memory Spaces turns a failed provider read into that line.
  - mnemon 0.5.50's `recall` passes `unavailable` on in its result (`lib/index.js:12785`). The reason reached that point as a bare code.
  - Whether DSH shows that line to the model as it stands is unproven until a real recall turn.
- **Fix:** the provider's read paths (`search`, `get`) now explain `grant_revoked`. The session no longer has access, its owner turned Nexus off or withdrew its folder, and re-enabling needs a new session. The code stays at the end of the message. Saves keep the bare code, which callers match on.
- **Test:** the disable scenario now asserts the readable line, and asserts that no `unavailable` line appears before the disable. Removing the mapping fails it, and the failure shows the Phase 2 output, the bare `grant_revoked`.
- **Checks:** all six provider checks pass (typecheck, build, 19 SDK and conformance tests, packed, loader, 8 writer tests). No Python file changed since the last full suite run (1,010 passed).
- **Still open:** one real DSH recall turn, which needs your approval and a cost estimate.
