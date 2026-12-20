#!/usr/bin/env python3
"""tool_guard.py - PreToolUse hook that enforces `tool_policy.rules` of workflow.json.

Generic and stdlib only. Registered in the skill's SKILL.md frontmatter (matcher from
`tool_policy.hooks.matcher`, `onFailure: block`). Hooks stay active for the whole session once the
skill was invoked, so this script passes (exit 0) whenever no workflow run is active.

stdin:  hook JSON {"tool_name", "tool_input", "cwd", ...}
exit 0: allow.  exit 2: block, the reason goes to stderr (shown to the model).
Run lookup: $FLOW_RUN_DIR, else <CLAUDE_PROJECT_DIR | stdin cwd | cwd>/.flow-run/<workflow name>.
workflow.json is expected one directory above this script (hooks/tool_guard.py next to it).
Run status lives in <run dir>/status.json ("status", "awaiting").
"""
import json
import os
import re
import sys
from pathlib import Path

ACTIVE = ("running", "awaiting")


def deny(reason: str) -> None:
    sys.stderr.write(reason + "\n")
    sys.exit(2)


def candidate_dirs(payload: dict) -> list:
    dirs = []
    for d in (os.environ.get("CLAUDE_PROJECT_DIR"), payload.get("cwd") if isinstance(payload, dict) else None, os.getcwd()):
        if d and Path(d) not in dirs:
            dirs.append(Path(d))
    return dirs


def find_run_dirs(payload: dict, wf) -> list:
    """Run directories that exist (an env override wins). wf may be None when workflow.json is unreadable."""
    override = os.environ.get("FLOW_RUN_DIR")
    if override:
        return [Path(override)]
    found = []
    for base in candidate_dirs(payload):
        root = base / ".flow-run"
        if isinstance(wf, dict) and isinstance(wf.get("name"), str):
            names = [root / wf["name"]]
        else:
            names = sorted(root.glob("*")) if root.is_dir() else []
        found += [d for d in names if (d / "status.json").exists()]
    return found


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = None
    try:
        wf = json.loads((Path(__file__).resolve().parent.parent / "workflow.json").read_text(encoding="utf-8"))
        if not isinstance(wf, dict):
            raise ValueError("not an object")
        wf_error = None
    except (OSError, ValueError) as exc:
        wf, wf_error = None, str(exc)

    active, status_error = [], None
    for run_dir in find_run_dirs(payload if isinstance(payload, dict) else {}, wf):
        try:
            st = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
            if not isinstance(st, dict) or not isinstance(st.get("status"), str):
                raise ValueError("no 'status' string")
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            status_error = f"{run_dir}/status.json: {exc}"
            break
        if st["status"] in ACTIVE:
            active.append(st)
    if status_error:
        deny(f"tool_guard: run state is unreadable ({status_error}); blocking (fail closed).")
    if not active:
        return  # no active run: do not interfere with unrelated work
    if wf_error or not isinstance(payload, dict):
        deny(f"tool_guard: a run is active but {'workflow.json is unreadable: ' + wf_error if wf_error else 'hook input is not valid JSON'}; blocking (fail closed).")

    try:
        awaiting = {n for st in active for n in st.get("awaiting", [])}
        rules = (wf.get("tool_policy") or {}).get("rules", [])
        tool = payload.get("tool_name", "")
        tool_input = payload.get("tool_input") or {}
        target = str(tool_input.get("file_path") or tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
        for rule in rules:
            if rule["node"] != "*" and rule["node"] not in awaiting:
                continue
            if not re.fullmatch(rule["tools"], str(tool)):
                continue
            if rule.get("path_regex") and not re.search(rule["path_regex"], target):
                continue
            if rule.get("action", "deny") == "deny":
                deny(f"tool_guard: {tool} denied by tool_policy (node {rule['node']}): {rule.get('reason', 'no reason given')}")
    except (KeyError, TypeError, AttributeError, re.error) as exc:
        deny(f"tool_guard: invalid tool_policy ({exc!r}); blocking (fail closed).")


if __name__ == "__main__":
    main()
