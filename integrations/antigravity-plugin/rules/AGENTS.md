# Nexus Memory Agent Rules

- **Precedence**: Repository `AGENTS.md` rules override these defaults.
- **MCP Server**: Call Nexus tools on `nexus-memory_nexus-memory`; follow the server's tool instructions.
- **Search Budget**: Hook recall candidates are lexical hints—verify with `get` and current files, keeping opening lookups brief (at most 1 `search` and 2 `get` calls unless exploring on request).
- **Stop Hook**: Reply `NO_MEMORY` when a `Stop` check fires on a turn with no qualifying durable knowledge.
- **Sidecar UI**: Link `[Nexus Studio](sidecar://nexus-memory/nexus-studio/)` only when the user wants activity, setup diagnostics, or the read-only Atlas.
