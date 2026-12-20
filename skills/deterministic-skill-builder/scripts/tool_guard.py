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

Built-in rules (only when a `.flow-run` directory exists, regardless of run state): Write/Edit/NotebookEdit into this
workflow's `.flow-run` files are denied, and Bash commands that mention `.flow-run` without invoking flow.py are denied
(best-effort heuristic; shell obfuscation evades it). flow.py keeps a marker `.flow-run/.flow-active-<name>` while a run
is active; marker present but status.json missing => deny (fail closed). The agent can reach these files too: this
raises the cost of accidental bypass, it is not a security boundary (use Claude Code permission rules for that).
"""
import json
import os
import re
import sys
from pathlib import Path

ACTIVE = ("running", "awaiting")
FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
PATH_FIELDS = ("file_path", "notebook_path", "path")
CANDIDATE_FIELDS = ("file_path", "notebook_path", "path", "url", "command", "pattern")
FLOW_INVOCATION = re.compile(r"\bpython3?\s+(?:-\S+\s+)*\S*flow\.py\b")
MARKER_PREFIX = ".flow-active-"


def deny(reason: str) -> None:
    sys.stderr.write(reason + "\n")
    sys.exit(2)


def candidate_dirs(payload: dict) -> list:
    dirs = []
    for d in (os.environ.get("CLAUDE_PROJECT_DIR"), payload.get("cwd") if isinstance(payload, dict) else None, os.getcwd()):
        if d and Path(d) not in dirs:
            dirs.append(Path(d))
    return dirs


def run_roots(payload: dict) -> list:
    return [base / ".flow-run" for base in candidate_dirs(payload)]


def find_run_dirs(payload: dict, wf) -> list:
    """Run directories that exist (an env override wins). wf may be None when workflow.json is unreadable."""
    override = os.environ.get("FLOW_RUN_DIR")
    if override:
        return [Path(override)]
    found = []
    for root in run_roots(payload):
        if isinstance(wf, dict) and isinstance(wf.get("name"), str):
            names = [root / wf["name"]]
        else:
            names = sorted(root.glob("*")) if root.is_dir() else []
        found += [d for d in names if (d / "status.json").exists()]
    return found


def marker_locations(payload: dict, wf) -> list:
    """(run_dir, marker) pairs whose marker file exists."""
    name = wf.get("name") if isinstance(wf, dict) and isinstance(wf.get("name"), str) else None
    override = os.environ.get("FLOW_RUN_DIR")
    pairs = []
    if override:
        run_dir = Path(override)
        pairs.append((run_dir, run_dir.parent / (MARKER_PREFIX + (name or run_dir.name))))
    else:
        for root in run_roots(payload):
            if name:
                pairs.append((root / name, root / (MARKER_PREFIX + name)))
            elif root.is_dir():
                pairs += [(root / m.name[len(MARKER_PREFIX):], m) for m in sorted(root.glob(MARKER_PREFIX + "*"))]
    return [(r, m) for r, m in pairs if m.exists()]


def flow_run_exists(payload: dict) -> bool:
    override = os.environ.get("FLOW_RUN_DIR")
    if override and Path(override).exists():
        return True
    return any(root.is_dir() for root in run_roots(payload))


def string_candidates(tool_input) -> list:
    """Known fields first, then any other top-level string value (parser-differential defence)."""
    if not isinstance(tool_input, dict):
        return []
    out = [tool_input[k] for k in CANDIDATE_FIELDS if isinstance(tool_input.get(k), str)]
    out += [v for k, v in tool_input.items() if k not in CANDIDATE_FIELDS and isinstance(v, str)]
    return out


def is_protected_path(raw: str, payload: dict, wf_name) -> bool:
    base = Path(payload.get("cwd") or os.getcwd())
    try:
        path = (base / raw).resolve()
    except (OSError, ValueError, RuntimeError):
        return True
    override = os.environ.get("FLOW_RUN_DIR")
    if override:
        o = Path(override).resolve()
        if path == o or o in path.parents:
            return True
    parts = path.parts
    for i, part in enumerate(parts):
        if part == ".flow-run":
            nxt = parts[i + 1] if i + 1 < len(parts) else None
            if nxt is None or wf_name is None or nxt in (wf_name, MARKER_PREFIX + wf_name):
                return True
    return False


def builtin_denial(payload: dict, wf_name):
    """Reason string when the built-in `.flow-run` protection denies this call, else None."""
    tool = payload.get("tool_name", "")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    if tool in FILE_TOOLS:
        for k in PATH_FIELDS:
            if isinstance(tool_input.get(k), str) and is_protected_path(tool_input[k], payload, wf_name):
                return f"{tool} into a .flow-run directory is not allowed; the runtime owns that state"
    elif tool == "Bash" and isinstance(tool_input.get("command"), str):
        for segment in re.split(r"[;&|\n]+|\$\(|`", tool_input["command"]):
            if ".flow-run" in segment and not FLOW_INVOCATION.search(segment):
                return "Bash commands touching .flow-run must go through scripts/flow.py; do not edit run state by hand"
    return None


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

    pdict = payload if isinstance(payload, dict) else {}
    if flow_run_exists(pdict):
        rules_present = bool(wf_error) or bool((wf.get("tool_policy") or {}).get("rules"))
        reason = builtin_denial(pdict, wf.get("name") if isinstance(wf, dict) else None) if rules_present else None
        if reason:
            deny(f"tool_guard: {reason} (built-in rule).")
        for run_dir, marker in marker_locations(pdict, wf):
            if not (run_dir / "status.json").exists():
                deny(f"tool_guard: {marker} says a run is active but {run_dir}/status.json is missing; "
                     "blocking (fail closed). Restart with `flow.py start --reset` or ask the user.")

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
        candidates = string_candidates(tool_input)
        for rule in rules:
            if rule["node"] != "*" and rule["node"] not in awaiting:
                continue
            if not re.fullmatch(rule["tools"], str(tool)):
                continue
            if rule.get("path_regex"):
                if not candidates:
                    deny(f"tool_guard: {tool} denied by tool_policy (node {rule['node']}): no inspectable string in "
                         f"tool_input to check path_regex; blocking (fail closed). {rule.get('reason', '')}")
                if not any(re.search(rule["path_regex"], c) for c in candidates):
                    continue
            if rule.get("action", "deny") == "deny":
                deny(f"tool_guard: {tool} denied by tool_policy (node {rule['node']}): {rule.get('reason', 'no reason given')}")
    except (KeyError, TypeError, AttributeError, re.error) as exc:
        deny(f"tool_guard: invalid tool_policy ({exc!r}); blocking (fail closed).")


if __name__ == "__main__":
    main()
