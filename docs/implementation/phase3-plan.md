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
| Recall within the 4 s ceiling | – (2 s cap) | – (2 s documented) | T (4 s host / 3.5 s inner; stalled hook timed) | T |
| Synthetic record absent in an unrelated repo | T | T | T | T |
| Explicit owner save (maintain) | T | T | T | **R** (`nexus_remember`) |
| Save refused in recall-only | T | T | T | T |
| Subagent / worker cannot save | – | – (unknown) | T (root only on equal ids, no parent id) | T |
| Completion / Stop event | – on catalog | – (unproven) | T (no receipt) | n/a |
| Disable reaches an open session | T | T | T | T (no reason shown) |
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
