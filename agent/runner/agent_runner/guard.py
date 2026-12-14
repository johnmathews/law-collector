"""The PreToolUse hook that keeps the agent's file tools inside the bundle and workspace.

Reads (`Read`, `Glob`, `Grep`) are allowed under /bundle and /workspace, writes (`Edit`,
`Write`) under /workspace only, after resolving symbolic links. The container is the real
boundary (it holds no secret and has no network); this hook keeps the agent on task and
out of the runner's own files.
"""

import os
import re
from typing import Any

READ_ROOTS = ("/bundle", "/workspace")
WRITE_ROOTS = ("/workspace",)
READ_TOOLS = frozenset({"Read", "Glob", "Grep"})
WRITE_TOOLS = frozenset({"Edit", "Write"})
MCP_PREFIX = "mcp__lawc__"


def _inside(path: str, roots: tuple[str, ...], cwd: str) -> bool:
    real = os.path.realpath(os.path.join(cwd, path))
    return any(real == root or real.startswith(root + "/") for root in roots)


def check(tool: str, tool_input: dict[str, Any], cwd: str) -> str | None:
    """Why the call is refused, or None to let it through."""
    if tool.startswith(MCP_PREFIX):
        return None
    if tool in WRITE_TOOLS:
        path = tool_input.get("file_path")
        if not isinstance(path, str) or not _inside(path, WRITE_ROOTS, cwd):
            return "files can be changed only under /workspace"
        return None
    if tool not in READ_TOOLS:
        return f"the tool {tool} is not available in this session"
    for key in ("file_path", "path"):
        value = tool_input.get(key)
        if value is not None and (
            not isinstance(value, str) or not _inside(value, READ_ROOTS, cwd)
        ):
            return "files can be read only under /bundle and /workspace"
    # Glob's pattern is a path pattern; Grep's pattern is a regular expression, not a path.
    for key in ("pattern", "glob") if tool == "Glob" else ("glob",):
        value = tool_input.get(key)
        if not isinstance(value, str):
            continue
        if ".." in value.split("/"):
            return "patterns with '..' are refused"
        if value.startswith("/"):
            fixed = re.split(r"[*?\[{]", value, maxsplit=1)[0]
            if not _inside(fixed or "/", READ_ROOTS, cwd):
                return "files can be read only under /bundle and /workspace"
    return None


def deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def make_hook(cwd: str) -> Any:
    async def guard(
        input_data: dict[str, Any], tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        tool = str(input_data.get("tool_name", ""))
        tool_input = input_data.get("tool_input")
        reason = check(tool, tool_input if isinstance(tool_input, dict) else {}, cwd)
        return deny(reason) if reason else {}

    return guard
