#!/usr/bin/env python3
"""PreToolUse command hook: a subagent may read Nexus but never write it.

Claude Code puts `agent_id` in the hook input only when the hook fires inside a subagent, and
leaves it out on the main thread (hook input schema, 2.1.318). Every session of a repo shares one
server and one grant, so the server cannot tell a subagent's call apart; this hook is where the
host refuses it. A subagent gets only the listed read tools. Any other Nexus tool, including one
added later, is denied. Input this hook cannot read is denied too, since a subagent cannot then be
ruled out.
"""
import json
import sys

READS = frozenset({"get", "history", "search", "status", "spaces", "recall", "traverse", "explain", "read_pack"})


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))


def decide(event):
    """The deny reason, or None to let the call through."""
    if not isinstance(event, dict) or not isinstance(event.get("tool_name"), str):
        return "Nexus could not read this tool call, so it is refused."
    if "agent_id" not in event:
        return None  # the main thread
    tool = event["tool_name"].split("__", 2)[-1]
    if tool in READS:
        return None
    return "Nexus is read-only in a subagent. Return what should be saved to the main session instead."


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        event = None
    reason = decide(event)
    if reason:
        deny(reason)


if __name__ == "__main__":
    main()
