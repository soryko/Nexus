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
| Recall within the 4 s ceiling | – (2 s cap) | – (2 s documented) | – (5 s / 4.5 s) | T |
| Synthetic record absent in an unrelated repo | T | T | T | T |
| Explicit owner save (maintain) | T | T | T | **R** (`nexus_remember`) |
| Save refused in recall-only | T | T | T | T |
| Subagent / worker cannot save | – | – (unknown) | T (missing `_meta` → root) | T |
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
