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
| Recall per prompt, catalog repo | **R** (R1b `b93376a3`: 1 candidate offered, fetched with `get`) | **R** (R2 `01a22240`: offered id fetched with `get`, no search) | **R** (R4 rerun `8e3cf9af`: the hook offered the id and `get` returned it; first in `bc20e6a7`) | **R** (R3 `cd42244c`: `mnemon_recall`, model-initiated) |
| Recall within the 4 s ceiling | T (4 s cap; every hook at most 4 s) | T (4 s documented; doc checked by a test) | T (4 s host / 3.5 s inner; stalled hook timed) | T |
| Synthetic record absent in an unrelated repo | **R** (R1b `af8112e4`: b's search 0 hits, a's same search 1) | T | T | T |
| Explicit owner save (maintain) | **R** (R1 `91feadf4`) | T | T | **R** (`nexus_remember`) |
| Save refused in recall-only | **R** (R1b `b93376a3`: `space_read_only`) | T | **R** (R4 rerun `3a8afdae`: `record` refused with `space_read_only`) | T |
| Subagent / worker cannot save | **R** (R1 `91feadf4`: guard denied the subagent's `record`) | – (guard not built; R2 `01a22240` showed a real subagent's `PreToolUse` carries `agent_id` and `agent_type`, the main thread's neither) | T (root only on equal ids, no parent id). R4 rerun: a real subagent (`fedaf2f8`) searched through its own lease; its save was not tried | T |
| Completion / Stop event | **R** (R1b `b8dfd127`: one nudge after the edit turn, maintain) | – (not installed; R2 showed `Stop` fires once per `codex exec` turn) | T (no receipt; no Stop output in any R4 turn) | n/a |
| Disable reaches an open session | T | T | T | **R** (R3 rerun `a0c6da97`: `grant_revoked` reason shown to the model) |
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
- **Open: catalog growth.** Each recall leaves a delegated session row in the catalog, 26 after one measurement round. The rows are never cleaned up. *Fixed 28 November; see below.*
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

**28 November, Antigravity catalog cleanup.**
- **Measured growth:** each hook recall left six catalog rows: three operations (launch, bind, mount) plus one row each in `sessions`, `exposure` and `admin_mounts`. A search adds one `publications` row per read, because reads pass the publication fence too.
- **Fix:** a new `Catalog.end_delegated_session(grant)`. The hook calls it once its single search has drained. It removes the session's `sessions`, `exposure`, `admin_mounts` and `publications` rows.
  - It acts only on the session that still holds this grant: revoking a grant clears its id, so the lookup finds nothing.
  - It acts only on a delegated session. Root sessions are never removed, because their ids can be written into memory provenance.
  - A delegated session can never hold a writable grant, so all of its publications are reads, which matter only until they drain.
  - The operation log is kept, because its keys are single-use.
  - A failed cleanup never costs the recall: the rows are left as before.
- **Tests:**
  - Catalog level: a finished delegated session leaves no rows, another session is untouched, and the ended grant reads nothing more. Root and revoked sessions are never removed. Ending before a read drains makes that read undeliverable, which is the fail-closed outcome.
  - Hook level: three real `hooks.py recall` runs on the gate fixture each find the record and add no session, exposure, publication or mount rows. The operation log grows by exactly nine.
  - The existing fence test now proves the hook's role from the operation log's launch digests. Switching the hook to a root grant fails it.
  - Five mutations are each caught: the hook never ending its session, root sessions removable, publications kept, and lookup by session id instead of grant id. A redundant epoch check that no test could catch was removed instead.
- **Test hygiene:** the fail-closed test first left its staged read in the process-wide publication queue, which caps reserved bytes. Seven later tests failed in a full run as a result. The test now frees the slot. The hook is not affected, because it ends its session only after the drain.
- **Cost (measured, macOS, fresh fixture, 20 runs after 2 warm-ups):** median 212 ms and p95 249 ms in repo a (20/20 hits); 201 ms and 228 ms in repo b (0/20). Forty recalls added no session rows. These figures are not comparable with the earlier 331 ms: a different fixture, at a different time.
- **Not addressed:** host launches (Claude, Codex, DSH, the Antigravity gateway) still leave one root session each. That is once per session start, not per prompt, and their ids can appear in provenance.
- **Checks:** full suite 1,014 passed, 4 skipped, 1 expected failure.

## Latency, plan step 7 (29 November, branch `3298217`)

Budget (Phase 0, accepted 26 November): warm recall p95 at 2,000 memories at most 25 ms above main's 4.9 ms, so **29.9 ms**; the first recall after a cold start, launch included, within **1 s**.

All measured on macOS 26.1 arm64, single run per row, on one 2,000-memory catalog store (recall-only, through the fence), with the Phase 0 corpus. **The machine was loaded:** the 1-minute load average stayed between 5.9 and 7.2 throughout (15-minute: 12 to 13), so main's own baseline was re-measured in the same window.

| Host path | Script | Warm p95 (p50) | Cold first recall p95 (p50, max) | Offers | Empty-store control |
|---|---|---:|---:|---:|---:|
| main baseline, re-measured (`dsh-0.1.0a3-main-8e57c33`) | `run.py` | 6.3 ms (3.8) | – | 200/200 | – |
| Claude Code hook server (`claude-hooks`, `nexus_recall`) | `catalog.py` | 7.2 ms (5.3) | 830 ms (573, max 890; 0 of 30 over 1 s) | 200/200, 30/30 | 0/200 |
| Codex launch (`codex`, `codex_recall`) | `catalog.py … codex` | 8.1 ms (5.0) | 750 ms (517, max 793; 0 of 30 over 1 s) | 200/200, 30/30 | 0/200 |
| DSH bridge (`dsh-worker`, NDJSON `search`) | `dsh_bridge.py` | 8.7 ms (6.2) | 240 ms (206, max 249; 0 of 30) | 200/200, 30/30 | 0/200 |
| Antigravity hook (`node hook.mjs recall`, a fresh process per prompt) | `antigravity_hook.py` | n/a: every prompt is cold | 295 ms (260, max 302; 0 of 30) | 30/30 | 0/30 |

**Reading:** every host path is inside both limits. Warm p95 is 7.2 to 8.7 ms against 29.9 ms; the earlier 12.2 ms (Phase 1, one run) is not reproduced. Cold first recall p95 is 240 to 830 ms against 1 s. The Claude and Codex launches are the tightest, at 75 to 83 % of the limit under this load.

**Not measured:**
- No host's own dispatch is included: not Claude Code's or Codex's hook runner, not agy's, not mnemon, Memory Spaces or the DSH host on top of the bridge.
- The Phase 1 series of 12 cold runs with 11 over 1 s is still unexplained; three series since (Phase 1's 30, and two here) had none.

**Instruments:** `catalog.py` gains a role (`claude-hooks` or `codex`) and a cold series (launch to the end of the first recall). `antigravity_hook.py` and `dsh_bridge.py` reuse a `catalog.py` store. The Antigravity script must give each prompt a fresh conversation id: the hook never re-offers an id a conversation has already seen. A rerun with reused ids showed 0 of 3 offers.

## Linux replay (29 November, `f9c3ea4`)

PR #32 targets `feat/stage-b-phase2`, so GitHub CI does not run on it. The CI jobs were replayed locally with the Phase 1 recipe (`docs/implementation/phase1-linux-replay.md`). This also covers Phase 2, which closed on macOS evidence only.

**Environment (measured):** Docker Desktop on macOS 26.1; Ubuntu 24.04, linux/arm64 native; git 2.56.1 from ppa:git-core; uv 0.11.21; Python 3.13.14 with SQLite 3.53.1; unprivileged user `dev` with a private group. For the provider job: Node 22.19.0 (official tarball, checksum-verified) and pnpm 10.13.1, the versions `tests.yml` pins. The Phase 2 macOS run did not have that Node.

| CI job, step | umask 022 | umask 002 |
|---|---|---|
| `suite`: pytest | 1,015 passed, 0 failed, 15 skipped, 1 xfailed | the same |
| `suite`: mutation matrix | 36 passed | 36 passed |
| `suite`: installed-package lifecycle | `install.py --check-only` ok; `check_install` 9/9 | the same |
| `stage-a`: protocol and recovery drills | both passed | both passed |
| `dsh-provider`: bridge tests | 5 passed | 5 passed |
| `dsh-provider`: typecheck, build, test, test:packed, test:loader, test:writer | all exit 0 (19, 1, 1, 8 tests) | not run (CI runs it once) |
| `fresh-install` (ubuntu): installer, installed-command lifecycle, source-removal check | install ok, lifecycle ok, 10/10 steps | not run |
| Node-only tests skipped above (`test_recall_ceiling`, agy correlation probe) | 9 passed (Node image) | 9 passed |
| Private-group negative control | 7/7 as expected | (the probe sets each umask itself) |

**Skipped, by design or by tool:** no `agy` CLI; the PR #17 branch checks; the macOS letter-case test; the move test (Linux has no birth time); the installed Codex e2e; the development-run mutation stubs, which run separately above. **Not run:** the `atlas-ui` job (Playwright browsers) and `fresh-install` on macOS. This is local evidence, not GitHub CI.

## Real-run plan (proposed 28 November, nothing approved)

The gate needs one real disposable-host interaction per claimed feature. Each run below uses a fresh gate fixture (`tools/phase3_fixture.py create`). You run every command that uses your login or key. All costs are **estimated** from the turn count, not measured. A run's result marks its matrix cells R, with the session id.

| Run | Host and mode | Turns | Proves | Cost (estimated) |
|---|---|---|---|---|
| R1 | Claude Code 2.1.318, `claude -p`, Haiku, plugin dir and strict MCP config, as in `tools/probes/claude_matrix.py` | 5 to 6 | Recall offers the record in repo a and nothing in b; a save is refused at recall-only; in maintain, a Task subagent's save is denied and the main thread's lands; the Stop check nudges once on an edit turn | Haiku tokens or subscription quota. About $0.20 at API prices |
| R2 | Codex CLI 0.169.0, `codex exec`, the documented catalog config, plus two logging-only command hooks (Stop and PreToolUse) | 2 to 3 | Recall offers the ID and a write is refused; whether `Stop` fires, and what a subagent's `agent_id` looks like | Default model, about $0.10 to $0.30 |
| R3 | DSH 0.2.2-alpha.2, headless DeepSeek, writer host profile | 2 | A recall turn through mnemon finds the record; after a disable, the next turn shows the readable reason to the model | About 1 to 2 cents per turn |
| R4 | Antigravity, `agy -p` | 2 to 3 | Recall in repo a, a read-only subagent, and which Stop output the user sees (the deferred receipt) | Depends on model; about $0.10 |

**R4 decision (29 November): option A.** `NEXUS_SCOPE_HOME` moves the Nexus storage to a fixture and never changes HOME (f4dcb97). agy has no plugin-folder switch, so `r4-run` swaps the branch plugin into `~/.gemini/config/plugins/nexus-memory` for the run and restores it, checked by checksum.

Order: R3, then R1, then R2, then R4. R3 is the cheapest and reuses the Phase 2 profile. After the runs, latency is re-measured per host (plan step 7).

### R4 (29 November): two attempts, no cell proven

- **Attempt 1** ran no model turn. agy's `-p` takes the prompt as its value, so `-p --output-format …` sent the flag as the prompt and agy refused all three calls. Fixed in 147ceab (`-p=<prompt>`; a refused call stops the rest).
- **Attempt 2** ran three turns and is void as evidence. agy loads every directory under `plugins/`, dot-named ones included, so the owner's installed plugin, moved aside to `plugins/.nexus-memory.r4-backup`, ran as a second Nexus server (`_nexus-memory_r4-backup_nexus-memory`). The model called that server in all three turns. From the fixture repo it answered `project_scope_unavailable` to search, status and record, so nothing was read from or written to the owner's memory stores (their files' times did not move, measured). The agy log shows one hooks.json loaded per session, and which copy it was is not recorded. The owner's `.agy_host_leases.json` was rewritten during turn 3 (now `[]`; its earlier content was not recorded). The plugin was restored, checksum-equal.
- **Fix (884cba8):** the backup now lives outside `~/.gemini` (`~/.nexus-r4-backup/`), and `r4-run` refuses to start when any other directory under `plugins/` holds a Nexus plugin.
- Side note: Antigravity's own monitor (`sir_flash_lite`) flagged the turn-2 subagent prompt as possible exfiltration and let it run.
- **Attempt 3** (13:07, owner plugin restored checksum-equal, owner registry and leases unchanged) ran only the branch plugin.
  - **Recall proven** (`bc20e6a7`): the model answered "SQLite" citing memory `4d5e2064…` and token `gate13b3f30a0c1a`. Neither appears in the prompt, and its `get` failed, so the hook's injection is the only source. The fixture's `seen.json` moved; the owner's did not.
  - **Every MCP call was refused** with plain `project_scope_unavailable`: `get` and `status` (turn 1), the subagent's `search` (turn 2, `eea3df50`), and `record` (turn 3, `19bbb8c3`). So the subagent and recall-only cells are not established: the refusal came from scope admission, not from the policy under test.
  - **Likely cause, reproduced offline, not observed in agy:** the branch gateway, driven by a Python MCP client with `NEXUS_SCOPE_HOME` set, answers `status` and `get` when the client returns one root. It returns exactly agy's pattern (plain denial even for `status`) only when the client advertises roots and then hangs or errors on `roots/list`; with no roots capability or two roots, `status` returns a diagnostic instead. The gateway's roots branch (`mcp_gateway.py` `authorize`) never falls back to the hook's host lease, which the App path uses (the App advertises no roots, record b457e1ea).
  - **Stop: not observed.** No turn produced Stop output, and no `stop_nudge.json` appeared in the fixture, so which Stop field agy renders is still unknown.
  - **Cause confirmed (probe, 14:13, trace on):** agy's client (`antigravity-client v1.0.0`) speaks MCP 2026-07-28 and declares roots, but that protocol forbids server-initiated requests. Every `roots/list` raised `NoBackChannelError` ("this transport context has no back-channel"), for `get` (twice) and `status`. The env reached both hooks and server (the trace file landed in the fixture). Fix: a session whose `can_send_request` is false is treated as roots-less and admitted through the hook's conversation-bound lease. A roots reply that fails on a channel that can carry it still refuses (`tests/transport/test_gateway_no_back_channel.py`; reverting the fix fails the admit test).
  - Side finding: the diagnostic `status` result fails the tool's own output schema (`exact_retrieval` is required), so a validating client raises instead of showing it.
- **Rerun with the fix** (14:56, 77be538; owner plugin restored checksum-equal, owner registry and leases unchanged; 90,000 uncached input, 157,867 cached and 1,377 output tokens over three turns, measured from the stream):
  - **Recall** (`8e3cf9af`): the hook offered the id, and `get` was admitted and returned the record. The model answered "SQLite".
  - **Recall-only refusal** (`3a8afdae`): `record` was refused with `space_read_only`; the fixture store still holds only the gate record.
  - **Subagent** (`541d4024`, subagent `fedaf2f8`): the subagent's `search` was admitted and returned the hit, so the lease matched the subagent's own conversation id in the CLI as in the App. Its save was not tried, so "subagent cannot save" stays T.
  - **Stop: not established.** No turn produced Stop output and no `stop_nudge.json` appeared. None of the turns met the nudge conditions (no edit, no decision prompt), so which Stop field agy renders is still unknown.

### R2 (28 November): Codex recall proven, the refusal not reached

Codex CLI 0.169.0, thread `01a22240-c090-7cf3-ba12-457b6615b85e`. It ran three turns (`codex exec`, then two `exec resume`) with `--ignore-user-config`, apps, plugins and memories disabled, and `default_tools_approval_mode = "approve"` on the Nexus server. The thread is kept in `~/.codex/sessions`.

- **Recall.** Turn 1 asked only the question. The model called `get` on `af6926db…`, the id the recall hook placed in context (present in the rollout), without searching first, and answered SQLite.
- **Refusal, not reached.** Turn 2 asked for a `record` call that would be refused. The model declined, citing the recall-only cue, so the server's refusal was not exercised on Codex.
- **Subagent.** Turn 3 spawned one subagent. Its `PreToolUse` for `mcp__nexus_memory__search` carried `agent_id` `01a22241-580b-7581-93a4-306074aa625f` and `agent_type`, and no main-thread event carried either. Codex therefore delivers what a guard like Claude's needs. No guard is built yet, so the cell stays unbuilt.
- **Stop.** It fired once per turn (three times).
- **Usage (measured).** 331,258 input tokens (256,640 cached) and 920 output.

First run, same fixture, kept as `run1-*`. One padded prompt lost recall, and exec's approval policy refused every Nexus call ("requires approval, but approval policy is never"). `--ephemeral` left a spawned subagent no rollout, so it never started. The owner's Codex apps were also live despite `--ignore-user-config`, and the model sent two `search_memory` queries to the owner's Supermemory (reads only). Stop fired there too.

### R3 (28 November): recall and disable both proven, on the second run

DSH 0.2.2-alpha.2 headless, `deepseek-account` / `deepseek-flash`, session `session-cd42244c-2857-4552-b354-4933a7f3100d`. Usage (**measured**, from the stream): 5,142 uncached input, 40,192 cache-read and 576 output tokens over three steps.

Proven: a real `mnemon_recall` on a catalog repo returned the seeded record (`82a7bb65…`, token `gate867239da8c3d`) through the `dsh-worker` read grant. That read path was the Phase 2 gap.

Not established, **disable reaches an open session**. The watcher disabled repo a after the first result (`status` then reported `Off`, exit 3). The second call used the same query, and the DSH host answered it from its own cache: "This Recall query already ran. The Host replayed its admitted evidence without another Provider query." Nexus was never asked again, so the revoked grant was never exercised. A rerun needs a different second query. Replaying evidence the model already holds discloses nothing new, but it means a disable cannot withdraw what one turn has already admitted.

Rerun, session `session-a0c6da97-9563-425b-b824-2d4a29655fc2`, after `enable` restored repo a. The second query was different (`SQLite gate record`). The watcher disabled repo a after call 1, and call 2 came back with `results: []` and `unavailable: "Nexus memory: unavailable: this session no longer has access to the repo. Its owner turned Nexus off for it or withdrew its folder, and re-enabling needs a new session (grant_revoked)"`. The model reported that line verbatim. Every word of the second query occurs in the seeded record, and the reason names the revoked grant, so the empty result comes from the revoke, not from a missed match. Usage (**measured**): 4,778 uncached input, 40,320 cache-read and 761 output tokens. Run 1's stream is kept as `run1-turn.out`.

Credentials, five attempts before this one. The `dsh-headless` bundle disables the `credentials`, `authorization` and `deepseek-account` rows, so a headless run sees only environment variables: no stored key, no ChatGPT sign-in, no DeepSeek account sign-in. The owner's exported key is rejected with a 401. The R3 profile re-enables the three rows, and the owner signed in to the DeepSeek account inside the throwaway home.

### R1 rerun (28 November): the four missing Claude cells proven

Fixture `r1b`, same three sessions with the probe fixed (bare question, one search query shared by both repos, the refusal named as the owner's test, sessions persisted). Sessions: `b93376a3-f5b0-42bd-8a41-4f9a41b39b70` (a, recall-only), `b8dfd127-26bb-4fe1-bf0c-edc4f92659cd` (a, maintain), `af8112e4-f0e7-4082-89be-b02243a70c0c` (b).

- **Recall.** In a, `UserPromptSubmit` offered one candidate ("Nexus: 1 memory candidate offered for this prompt"), and the model fetched it with `get` and answered SQLite. In b, no candidate was offered.
- **Refusal.** In a at recall-only, `record` came back `space_read_only: space read only`.
- **Isolation.** The same `search` for "staging database" returned the record in a and `{"hits":[]}` in b.
- **Stop.** In maintain, after the turn that wrote `notes.txt`, the Stop hook blocked once with the memory check (`HEAD=05eeddd, changed_files=1`), and the model answered `NO_MEMORY`. The subagent's `record` was denied again and the main thread's landed.
- **Cost.** As Claude Code reported it (**measured**): $0.036 if each result's total covers the session so far (the per-session figures only ever rise), $0.087 if each covers one turn.

### R1, first run (28 November): two cells proven, four not established

Claude Code 2.1.318, Haiku, fixture under the session scratchpad. Sessions `e8723e80-e2b8-4cc8-ab62-15d19f44b859` (a, recall-only), `91feadf4-47c5-4511-abe8-14420fd10550` (a, maintain), `c25ce3bc-199f-4449-b2f9-47e516683661` (b). Cost as Claude Code reported it (**measured**): $0.028 if each result's total covers the session so far, $0.058 if each covers one turn; which applies was not established.

Proven:
- In a real subagent the `PreToolUse` input carries `agent_id`. `subagent_guard.py` denied the subagent's `record` with its reason, and the main thread's `record` landed (store a then held the seeded record and `R1 main-thread write probe`, and not the subagent's).
- `SessionStart` gave the recall-only cue in a and b, and the policy cue in maintain.

Not established, each with its cause:
- **Recall per prompt.** `nexus_recall` returned `{}` in both repos. The prompts padded the question with instructions, and recall matches every non-stopword (`_prompt_terms` gave 13 terms), so nothing matched. Offline, against the same fixture and server, the padded prompt gives `{}` and `staging database` offers the record. Because a also got nothing, b's empty result proves nothing about isolation.
- **Save refused in recall-only.** Haiku followed the recall-only cue and declined to call `record`, so the server's refusal was never reached.
- **Stop nudge.** The run passed `--no-session-persistence`, so no main transcript was written (only `subagents/` metadata) and `stop.py` found no turn to read.

The probe now asks the bare question, adds the same explicit search in both repos, tells the model the owner is testing the refusal, and keeps the sessions on disk. That means transcripts are written under `~/.claude/projects/<fixture path>`. A second run needs approval.
