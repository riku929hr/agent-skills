#!/usr/bin/env python3
"""flow.py - deterministic workflow runtime and design tooling for agent skills.

Inspired by the graph workflow concepts of Google ADK 2.x (nodes + routed edges,
START/END, DEFAULT route, fan-out/join, bounded loops, callbacks as guards,
trajectory evaluation), implemented with the Python standard library only.
Not API-compatible with ADK; contains no ADK code; not affiliated with or
endorsed by Google.

Design tooling:  validate | mermaid | scaffold
Runtime:         start | next | complete | status | trace | check-trace | report

The runtime, not the LLM, decides ordering, routing, loop bounds and guardrails.
It executes function nodes itself and only hands llm / human nodes to the caller.
All output is JSON on stdout (except `mermaid` and `report`). Exit codes:
0 ok, 1 usage/validation error, 2 output rejected, 3 blocked by guard, 4 failed.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

START, END, DEFAULT_ROUTE = "START", "END", "DEFAULT"
NODE_TYPES = ("function", "llm", "human")
PYTHON_NAMES = ("python", "python3")
SUBPROCESS_TIMEOUT = 60
TOOL_POLICY_KEYS = ("allowed_tools", "disallowed_tools", "hooks", "rules")
TOOL_RULE_KEYS = ("node", "tools", "action", "reason", "path_regex")
NODE_GUARD_PHASES = ("before", "after", "transform")
BUILTIN_HOOK_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash")  # needed by tool_guard's built-in .flow-run protection
LITERAL_TOOLS_RE = re.compile(r"[A-Za-z0-9_]+(?:\|[A-Za-z0-9_]+)*")
EXACT_MATCHER_RE = re.compile(r"[A-Za-z0-9_\-, |]*")
MARKER_PREFIX = ".flow-active-"
EXIT_OK, EXIT_ERROR, EXIT_REJECTED, EXIT_BLOCKED, EXIT_FAILED = 0, 1, 2, 3, 4
NODE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
STATE_REF_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
SCHEMA_KEYWORDS = {
    "type", "enum", "properties", "required", "items", "additionalProperties",
    "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems",
    "description", "title",
}
SCHEMA_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


class FlowError(Exception):
    """Usage or environment error; reported as JSON with exit code 1."""


# --------------------------------------------------------------------------
# JSON and schema helpers
# --------------------------------------------------------------------------

def emit(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def json_eq(a, b) -> bool:
    """JSON equality that keeps booleans distinct from numbers."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def type_name(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    return {dict: "object", list: "array", str: "string", int: "integer", float: "number"}.get(
        type(value), type(value).__name__)


def type_matches(value, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return type_name(value) == expected


def check_value(value, schema: dict, path: str = "$") -> list[str]:
    """Validate `value` against the supported JSON-schema subset."""
    errors: list[str] = []
    declared = schema.get("type")
    if declared is not None:
        allowed = declared if isinstance(declared, list) else [declared]
        if not any(type_matches(value, t) for t in allowed):
            return [f"{path}: expected {'|'.join(allowed)}, got {type_name(value)}"]
    if "enum" in schema and not any(json_eq(value, e) for e in schema["enum"]):
        errors.append(f"{path}: {json.dumps(value, ensure_ascii=False)} is not one of {json.dumps(schema['enum'], ensure_ascii=False)}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than maxLength {schema['maxLength']}")
    if type_matches(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required property '{key}'")
        for key, item in value.items():
            if key in props:
                errors.extend(check_value(item, props[key], f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected property '{key}'")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than maxItems {schema['maxItems']}")
        if "items" in schema:
            for i, item in enumerate(value):
                errors.extend(check_value(item, schema["items"], f"{path}[{i}]"))
    return errors


def check_schema_shape(schema, path: str) -> list[str]:
    """Check that a schema only uses the supported subset."""
    if not isinstance(schema, dict):
        return [f"{path}: schema must be an object"]
    errors = []
    for key in schema:
        if key not in SCHEMA_KEYWORDS:
            errors.append(f"{path}: unsupported schema keyword '{key}'")
    declared = schema.get("type")
    for t in declared if isinstance(declared, list) else ([declared] if declared else []):
        if t not in SCHEMA_TYPES:
            errors.append(f"{path}: unknown type '{t}'")
    if "enum" in schema and not isinstance(schema["enum"], list):
        errors.append(f"{path}: enum must be a list")
    if "required" in schema and not (isinstance(schema["required"], list)
                                     and all(isinstance(r, str) for r in schema["required"])):
        errors.append(f"{path}: required must be a list of strings")
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        errors.append(f"{path}: additionalProperties must be a boolean")
    if "properties" in schema:
        if isinstance(schema["properties"], dict):
            for key, sub in schema["properties"].items():
                errors.extend(check_schema_shape(sub, f"{path}.properties.{key}"))
        else:
            errors.append(f"{path}: properties must be an object")
    if "items" in schema:
        errors.extend(check_schema_shape(schema["items"], f"{path}.items"))
    return errors


def skeleton(schema: dict):
    """Build a minimal placeholder value from a schema (used in generated stubs)."""
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    declared = schema.get("type")
    declared = declared[0] if isinstance(declared, list) else declared
    if declared == "object":
        props = schema.get("properties", {})
        return {k: skeleton(props.get(k, {})) for k in schema.get("required", list(props))}
    return {"array": [], "string": "TODO", "number": 0, "integer": 0,
            "boolean": False, "null": None}.get(declared)


def deep_subset(expected, actual) -> bool:
    """True if `expected` is a deep-partial match of `actual` (dicts: subset, others: equal)."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and deep_subset(v, actual[k]) for k, v in expected.items())
    return json_eq(expected, actual)


# --------------------------------------------------------------------------
# Workflow model
# --------------------------------------------------------------------------

def load_json(path) -> dict:
    p = Path(path)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FlowError(f"file not found: {p}")
    except json.JSONDecodeError as exc:
        raise FlowError(f"{p} is not valid JSON: {exc}")


def route_field(node: dict) -> str | None:
    return node.get("route_by") or ("choice" if node.get("type") == "human" else None)


def effective_schema(node: dict) -> dict | None:
    """The schema a node's output must satisfy (human nodes get an implied one)."""
    if node.get("output_schema"):
        return node["output_schema"]
    if node.get("type") == "human":
        return {"type": "object", "required": ["choice"],
                "properties": {"choice": {"enum": node.get("options", [])}, "comment": {"type": "string"}}}
    return None


def out_edges(wf: dict, node_id: str) -> list[dict]:
    return [e for e in wf["edges"] if e["from"] == node_id]


def error_edges(wf: dict) -> list[tuple[str, str]]:
    """(failing node, handler) pairs declared with `on_error`."""
    return [(nid, n["on_error"]) for nid, n in wf["nodes"].items()
            if isinstance(n, dict) and isinstance(n.get("on_error"), str)]


def adjacency(wf: dict) -> dict[str, list[str]]:
    """Graph used for reachability: normal edges plus on_error edges (node -> handler)."""
    adj: dict[str, list[str]] = {n: [] for n in [START, *wf["nodes"]]}
    for src, dst in [*((e["from"], e["to"]) for e in wf["edges"]), *error_edges(wf)]:
        if src in adj and dst not in adj[src]:
            adj[src].append(dst)
    return adj


def reachable(adj: dict[str, list[str]], source: str, blocked: str | None = None) -> set[str]:
    """Nodes reachable from `source` via >=1 edge, never expanding through `blocked`."""
    seen: set[str] = set()
    stack = list(adj.get(source, []))
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        if n != blocked:
            stack.extend(adj.get(n, []))
    return seen


def select_edges(wf: dict, node_id: str, output) -> list[dict]:
    """Edges that fire after `node_id` produced `output` (ADK route semantics)."""
    field = route_field(wf["nodes"].get(node_id, {}))
    if field and isinstance(output, dict) and field in output:
        return select_edges_by_route(wf, node_id, output[field], True)
    return select_edges_by_route(wf, node_id, None, False)


def select_edges_by_route(wf: dict, node_id: str, value, present: bool) -> list[dict]:
    """Edges that fire when `node_id` emitted route `value` (`present`: the output had a route value)."""
    edges = out_edges(wf, node_id)
    fired = [e for e in edges if "route" not in e]
    routed = [e for e in edges if "route" in e and e["route"] != DEFAULT_ROUTE]
    matched = []
    if routed and present:
        for e in routed:
            options = e["route"] if isinstance(e["route"], list) else [e["route"]]
            if any(json_eq(value, o) for o in options):
                matched.append(e)
    if not matched:
        fired += [e for e in edges if e.get("route") == DEFAULT_ROUTE]
    return fired + matched


def interpolate(text: str, state: dict) -> str:
    def repl(m):
        key = m.group(1)
        if key not in state:
            return m.group(0)
        value = state[key]
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return STATE_REF_RE.sub(repl, text)


# --------------------------------------------------------------------------
# validate
# --------------------------------------------------------------------------

def _shape_errors(wf) -> list[str]:
    errors: list[str] = []
    if not isinstance(wf, dict):
        return ["workflow must be a JSON object"]
    if not (isinstance(wf.get("name"), str) and wf["name"]):
        errors.append("'name' must be a non-empty string")
    if "lang" in wf and wf["lang"] not in LANGS:
        errors.append(f"'lang' must be one of {list(LANGS)}")
    for key, kind in (("state", dict), ("nodes", dict), ("edges", list)):
        if not isinstance(wf.get(key), kind):
            errors.append(f"'{key}' must be {'an object' if kind is dict else 'a list'}")
    if errors:
        return errors
    if "guards_all" in wf:
        errors.extend(_guards_shape_errors(wf["guards_all"], "workflow", "guards_all"))
    if "tool_policy" in wf:
        errors.extend(_tool_policy_errors(wf["tool_policy"], wf["nodes"]))
    for key, spec in wf["state"].items():
        if not isinstance(spec, dict):
            errors.append(f"state.{key}: must be an object")
            continue
        if "schema" in spec:
            errors.extend(check_schema_shape(spec["schema"], f"state.{key}.schema"))
    for nid, node in wf["nodes"].items():
        errors.extend(_node_shape_errors(nid, node))
    for i, e in enumerate(wf["edges"]):
        if not (isinstance(e, dict) and isinstance(e.get("from"), str) and isinstance(e.get("to"), str)):
            errors.append(f"edges[{i}]: needs string 'from' and 'to'")
        elif "route" in e and e["from"] == START:
            errors.append(f"edges[{i}]: edges from START cannot be routed")
    return errors


def _node_shape_errors(nid: str, node) -> list[str]:
    errors: list[str] = []
    where = f"node '{nid}'"
    if nid in (START, END):
        errors.append(f"{where}: START and END are reserved ids")
    elif not NODE_ID_RE.match(nid):
        errors.append(f"{where}: id must match {NODE_ID_RE.pattern}")
    if not isinstance(node, dict):
        return errors + [f"{where}: must be an object"]
    kind = node.get("type")
    if kind not in NODE_TYPES:
        return errors + [f"{where}: type must be one of {list(NODE_TYPES)}"]
    required = {"function": ["command"], "llm": ["instruction", "output_key", "output_schema"],
                "human": ["prompt", "options"]}[kind]
    for key in required:
        if not node.get(key):
            errors.append(f"{where}: {kind} nodes require '{key}'")
    if "command" in node and not _is_str_list(node["command"]):
        errors.append(f"{where}: command must be a non-empty list of strings")
    if "options" in node and not _is_str_list(node["options"]):
        errors.append(f"{where}: options must be a non-empty list of strings")
    if "inputs" in node and not (isinstance(node["inputs"], list) and all(isinstance(i, str) for i in node["inputs"])):
        errors.append(f"{where}: inputs must be a list of strings")
    if "output_schema" in node:
        errors.extend(check_schema_shape(node["output_schema"], f"{where}.output_schema"))
    for key, minimum in (("max_visits", 1), ("max_retries", 0)):
        if key in node and not (isinstance(node[key], int) and not isinstance(node[key], bool) and node[key] >= minimum):
            errors.append(f"{where}: {key} must be an integer >= {minimum}")
    errors.extend(_guards_shape_errors(node.get("guards", {}), where, "guards", NODE_GUARD_PHASES))
    if node.get("side_effect") and kind != "function":
        errors.append(f"{where}: side_effect is only valid on function nodes")
    if "on_error" in node:
        if kind != "function":
            errors.append(f"{where}: on_error is only valid on function nodes")
        elif not (isinstance(node["on_error"], str) and node["on_error"]):
            errors.append(f"{where}: on_error must be a node id")
    return errors


def _guards_shape_errors(guards, where: str, label: str, phases: tuple[str, ...] = ("before", "after")) -> list[str]:
    """Shape check shared by a node's `guards` and the workflow's `guards_all` (no transform there)."""
    names = "'" + "'/'".join(phases) + "'"
    if not isinstance(guards, dict):
        return [f"{where}: {label} must be an object with {' / '.join(repr(x) for x in phases)}"]
    return [f"{where}: {label}.{phase} must be {names} holding a list of commands"
            for phase, cmds in guards.items()
            if phase not in phases or not (isinstance(cmds, list) and all(_is_str_list(c) for c in cmds))]


def _regex_error(pattern, where: str) -> str | None:
    if not isinstance(pattern, str) or not pattern:
        return f"{where}: must be a non-empty regex string"
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"{where}: invalid regex ({exc})"
    return None


def _tool_policy_errors(policy, nodes: dict) -> list[str]:
    """Shape check for the optional top-level `tool_policy` (see references/workflow-spec.md)."""
    if not isinstance(policy, dict):
        return ["tool_policy: must be an object"]
    errors = [f"tool_policy: unknown key '{k}'" for k in policy if k not in TOOL_POLICY_KEYS]
    for key in ("allowed_tools", "disallowed_tools"):
        if key in policy and not (isinstance(policy[key], list) and all(isinstance(v, str) for v in policy[key])):
            errors.append(f"tool_policy.{key}: must be a list of strings (an empty list is the same as omitting it)")
    hooks = policy.get("hooks", {})
    if not isinstance(hooks, dict) or set(hooks) - {"matcher"}:
        errors.append("tool_policy.hooks: must be an object with only 'matcher'")
    elif "matcher" in hooks and (e := _regex_error(hooks["matcher"], "tool_policy.hooks.matcher")):
        errors.append(e)
    rules = policy.get("rules", [])
    if not isinstance(rules, list):
        return errors + ["tool_policy.rules: must be a list"]
    for i, rule in enumerate(rules):
        where = f"tool_policy.rules[{i}]"
        if not isinstance(rule, dict):
            errors.append(f"{where}: must be an object")
            continue
        errors += [f"{where}: unknown key '{k}'" for k in rule if k not in TOOL_RULE_KEYS]
        node = rule.get("node")
        if node != "*" and not (isinstance(node, str) and node in nodes and nodes[node].get("type") in ("llm", "human")):
            errors.append(f"{where}: node must be \"*\" or an existing llm/human node id")
        if e := _regex_error(rule.get("tools"), f"{where}.tools"):
            errors.append(e)
        if "path_regex" in rule and (e := _regex_error(rule["path_regex"], f"{where}.path_regex")):
            errors.append(e)
        if rule.get("action") != "deny":
            errors.append(f"{where}: action must be \"deny\"")
        if not (isinstance(rule.get("reason"), str) and rule["reason"]):
            errors.append(f"{where}: reason must be a non-empty string")
    return errors


def hook_matcher_matches(matcher: str, tool: str) -> bool:
    """Claude Code hook matcher semantics: only letters/digits/_/-/space/,/| => exact-match alternatives
    (empty or "*" matches everything); anything else is an unanchored regex search."""
    if matcher in ("", "*"):
        return True
    if EXACT_MATCHER_RE.fullmatch(matcher):
        return tool in [a.strip() for a in re.split(r"[|,]", matcher) if a.strip()]
    return re.search(matcher, tool) is not None


def build_hook_matcher(policy: dict) -> str:
    """Matcher of the generated hook: the built-in tools (always, for the .flow-run protection) plus either the
    explicit `hooks.matcher` (widened, never narrowed) or every rule's `tools`."""
    explicit = policy.get("hooks", {}).get("matcher")
    parts: list[str] = list(BUILTIN_HOOK_TOOLS)
    if explicit is not None:
        if explicit in ("", "*"):
            return "*"
        extra = ([a.strip() for a in re.split(r"[|,]", explicit) if a.strip()]
                 if EXACT_MATCHER_RE.fullmatch(explicit) else [f"(?:{explicit})"])
        for part in extra:
            if part not in parts:
                parts.append(part)
        return "|".join(parts)
    for rule in policy.get("rules", []):
        tools = rule["tools"]
        for part in (tools.split("|") if LITERAL_TOOLS_RE.fullmatch(tools) else [f"(?:{tools})"]):
            if part not in parts:
                parts.append(part)
    return "|".join(parts)


def _tool_policy_coverage(policy: dict) -> tuple[list[str], list[str]]:
    """With a custom `hooks.matcher`, check every rule's `tools` is covered (errors) or cannot be proven (warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    matcher = policy.get("hooks", {}).get("matcher")
    if matcher is None or not isinstance(policy.get("rules"), list):
        return errors, warnings
    matcher = build_hook_matcher(policy)  # coverage is judged against the final, widened matcher
    alternatives = matcher.split("|") + policy["hooks"]["matcher"].split("|")
    for i, rule in enumerate(policy["rules"]):
        tools = rule.get("tools") if isinstance(rule, dict) else None
        if not isinstance(tools, str):
            continue
        where = f"tool_policy.rules[{i}]"
        if LITERAL_TOOLS_RE.fullmatch(tools):
            missing = [t for t in tools.split("|") if not hook_matcher_matches(matcher, t)]
            if missing:
                errors.append(f"{where}: tools {', '.join(missing)} never reach the hook because the effective hook matcher "
                              f"'{matcher}' does not match them; the rule would never fire (widen hooks.matcher)")
        elif tools not in alternatives:
            warnings.append(f"{where}: cannot prove hooks.matcher '{matcher}' covers tools regex '{tools}'; "
                            "verify manually or omit hooks.matcher to derive it from the rules")
    return errors, warnings


def _is_str_list(value) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value)


def _strongly_connected(adj: dict[str, list[str]]) -> list[list[str]]:
    """Tarjan's algorithm."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    result: list[list[str]] = []

    def visit(v: str) -> None:
        index[v] = low[v] = len(index)
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, []):
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            result.append(comp)

    for v in adj:
        if v not in index:
            visit(v)
    return result


def _has_cycle(nodes: set[str], edges: list[tuple[str, str]]) -> bool:
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for a, b in edges:
        if a in nodes and b in nodes:
            adj[a].append(b)
    color: dict[str, int] = {}

    def dfs(v: str) -> bool:
        color[v] = 1
        for w in adj[v]:
            if color.get(w) == 1 or (w not in color and dfs(w)):
                return True
        color[v] = 2
        return False

    return any(n not in color and dfs(n) for n in nodes)


def validate_workflow(wf) -> tuple[list[str], list[str]]:
    errors = _shape_errors(wf)
    if errors:
        return errors, []
    warnings: list[str] = []
    nodes, edges, state = wf["nodes"], wf["edges"], wf["state"]
    if not wf.get("description"):
        warnings.append("'description' is empty")

    for i, e in enumerate(edges):
        if e["from"] != START and e["from"] not in nodes:
            errors.append(f"edges[{i}]: unknown source '{e['from']}'")
        if e["from"] == END:
            errors.append(f"edges[{i}]: END cannot have outgoing edges")
        if e["to"] != END and e["to"] not in nodes:
            errors.append(f"edges[{i}]: unknown target '{e['to']}'")
        if e["to"] == START:
            errors.append(f"edges[{i}]: START cannot be a target")
    errors += _on_error_errors(wf)
    if "tool_policy" in wf:
        cov_errors, cov_warnings = _tool_policy_coverage(wf["tool_policy"])
        errors += cov_errors
        warnings += cov_warnings
    if errors:
        return errors, warnings
    adj = adjacency(wf)
    if not adj[START]:
        errors.append("START has no outgoing edges")

    errors += _reachability_errors(wf, adj)
    errors += _cycle_errors(wf)
    r_errors, r_warnings = _route_checks(wf)
    errors += r_errors
    warnings += r_warnings
    errors += _state_errors(wf, adj)
    errors += _side_effect_errors(wf, adj)
    for nid, node in nodes.items():
        if node.get("join") and sum(1 for e in edges if e["to"] == nid) < 2:
            errors.append(f"node '{nid}': join requires at least 2 incoming edges")
        refs = set(STATE_REF_RE.findall(node.get("instruction", "") + node.get("prompt", "")))
        for key in sorted(refs & set(state) - set(node.get("inputs", []))):
            warnings.append(f"node '{nid}': text references {{{key}}} but it is not listed in inputs")
    return errors, warnings


def _on_error_errors(wf: dict) -> list[str]:
    errors = []
    nodes = wf["nodes"]
    pairs = error_edges(wf)
    if pairs and "last_error" not in wf["state"]:
        errors.append("on_error is used, so 'last_error' must be declared in state")
    targets = {dst for _, dst in pairs}
    for nid, handler in pairs:
        where = f"node '{nid}': on_error"
        if handler not in nodes:
            errors.append(f"{where} handler '{handler}' does not exist")
            continue
        if handler == nid:
            errors.append(f"{where} cannot be the node itself")
        if nodes[handler]["type"] != "function":
            errors.append(f"{where} handler '{handler}' must be a function node")
        if nodes[handler].get("join"):
            errors.append(f"{where} handler '{handler}' must not have join")
        if "on_error" in nodes[handler]:
            errors.append(f"{where} handler '{handler}' has its own on_error (chained on_error is not allowed)")
        if nid in targets and nid != handler:
            errors.append(f"{where}: node is itself the handler of another on_error (chained on_error is not allowed)")
    return errors


def _reachability_errors(wf: dict, adj: dict[str, list[str]]) -> list[str]:
    errors = []
    from_start = reachable(adj, START)
    for nid in wf["nodes"]:
        if nid not in from_start:
            errors.append(f"node '{nid}' is not reachable from START")
    reverse: dict[str, list[str]] = {n: [] for n in [*wf["nodes"], END]}
    for src, dst in [*((e["from"], e["to"]) for e in wf["edges"]), *error_edges(wf)]:
        reverse[dst].append(src)
    to_end = reachable(reverse, END)
    for nid in wf["nodes"]:
        if nid not in to_end:
            errors.append(f"END is not reachable from node '{nid}'")
    return errors


def _cycle_errors(wf: dict) -> list[str]:
    errors = []
    edges = [(e["from"], e["to"], "route" in e) for e in wf["edges"] if e["from"] != START and e["to"] != END]
    edges += [(src, dst, True) for src, dst in error_edges(wf)]  # on_error is conditional, like a routed edge
    adj: dict[str, list[str]] = {n: [] for n in wf["nodes"]}
    for a, b, _ in edges:
        adj[a].append(b)
    for comp in _strongly_connected(adj):
        members = set(comp)
        if len(comp) == 1 and comp[0] not in adj[comp[0]]:
            continue
        label = ", ".join(sorted(members))
        if _has_cycle(members, [(a, b) for a, b, routed in edges if not routed]):
            errors.append(f"cycle [{label}] has a path with no routed (conditional) edge")
        unbounded = {n for n in members if "max_visits" not in wf["nodes"][n]}
        if _has_cycle(unbounded, [(a, b) for a, b, _ in edges]):
            errors.append(f"cycle [{label}] is unbounded: set max_visits on at least one node in it")
    return errors


def _route_checks(wf: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    for nid, node in wf["nodes"].items():
        edges = out_edges(wf, nid)
        routed = [e for e in edges if "route" in e]
        if not routed:
            continue
        field = route_field(node)
        if not field:
            errors.append(f"node '{nid}' has routed out-edges but no route_by")
            continue
        schema = effective_schema(node)
        prop = (schema or {}).get("properties", {}).get(field)
        if schema and schema.get("properties") is not None and prop is None:
            errors.append(f"node '{nid}': route_by '{field}' is not a property of its output_schema")
            continue
        if not schema:
            warnings.append(f"node '{nid}': routes on '{field}' without an output_schema, so routes cannot be checked")
            continue
        domain = prop.get("enum") if prop else None
        if domain is None and prop and prop.get("type") == "boolean":
            domain = [True, False]
        if domain is None:
            continue
        routes = []
        for e in routed:
            routes.extend(e["route"] if isinstance(e["route"], list) else [e["route"]])
        for r in routes:
            if r != DEFAULT_ROUTE and not any(json_eq(r, d) for d in domain):
                errors.append(f"node '{nid}': route {json.dumps(r)} is not in the allowed values {json.dumps(domain)} of '{field}'")
        has_default = DEFAULT_ROUTE in routes
        if not has_default and len(routed) == len(edges):
            for d in domain:
                if not any(json_eq(d, r) for r in routes):
                    warnings.append(f"node '{nid}': value {json.dumps(d)} of '{field}' has no edge and there is no DEFAULT")
    return errors, warnings


def _state_errors(wf: dict, adj: dict[str, list[str]]) -> list[str]:
    errors = []
    state, nodes = wf["state"], wf["nodes"]
    reach = {n: reachable(adj, n) for n in nodes}
    writers: dict[str, list[str]] = {}
    for nid, node in nodes.items():
        key = node.get("output_key")
        if key:
            if key not in state:
                errors.append(f"node '{nid}': output_key '{key}' is not declared in state")
            writers.setdefault(key, []).append(nid)
    if error_edges(wf):
        writers.setdefault("last_error", []).extend(src for src, _ in error_edges(wf))
    for nid, node in nodes.items():
        for key in node.get("inputs", []):
            if key not in state:
                errors.append(f"node '{nid}': input '{key}' is not declared in state")
            elif not state[key].get("initial") and not any(nid in reach[w] for w in writers.get(key, [])):
                errors.append(f"node '{nid}': input '{key}' is never written before it on any path from START")
    return errors


def _side_effect_errors(wf: dict, adj: dict[str, list[str]]) -> list[str]:
    """A side-effect node needs a before-guard, or every path to it must pass a human node."""
    errors = []
    seen: set[str] = set()
    stack = list(adj[START])
    while stack:
        n = stack.pop()
        if n in seen or n == END:
            continue
        seen.add(n)
        if wf["nodes"][n]["type"] != "human":
            stack.extend(adj[n])
    global_before = bool(wf.get("guards_all", {}).get("before"))
    for nid, node in wf["nodes"].items():
        if node.get("side_effect") and not global_before and not node.get("guards", {}).get("before") and nid in seen:
            errors.append(f"node '{nid}': side_effect node needs a before-guard or a human node on every path to it")
    return errors


def cmd_validate(args) -> int:
    errors, warnings = validate_workflow(load_json(args.workflow_file))
    emit({"ok": not errors, "errors": errors, "warnings": warnings})
    return EXIT_ERROR if errors else EXIT_OK


# --------------------------------------------------------------------------
# mermaid
# --------------------------------------------------------------------------

def _mermaid_id(nid: str) -> str:
    return nid if nid not in ("end", "graph", "subgraph") else f"n_{nid}"


def _mermaid_label(text: str) -> str:
    return text.replace('"', "#quot;")


def render_mermaid(wf: dict, overlay: dict | None = None) -> str:
    """Flowchart of the workflow. With a run `overlay` (see run_overlay), styled by what the run did."""
    lines = ["flowchart TD", "    START((START))", "    END((END))"]
    side_effects = []
    visited, unvisited = [], []
    for nid, node in wf["nodes"].items():
        tags = [node["type"]]
        if node.get("join"):
            tags.append("join")
        if node.get("side_effect"):
            tags.append("side-effect")
            side_effects.append(_mermaid_id(nid))
        if node.get("max_visits"):
            tags.append(f"max {node['max_visits']} visits")
        guards = node.get("guards", {})
        if guards.get("before") or guards.get("after"):
            tags.append(f"guards {len(guards.get('before', []))}/{len(guards.get('after', []))}")
        label = f"{nid}<br/>" + ", ".join(tags)
        if overlay:
            count = overlay["visits"][nid]
            badge = " ".join(f"{sym}{n}" for sym, n in (("✔", overlay["guards"][nid]["passed"]),
                                                       ("✖", overlay["guards"][nid]["blocked"])) if n)
            note = " · ".join(filter(None, [f"×{count}" if count else "", f"guard {badge}" if badge else ""]))
            label += f"<br/>{note}" if note else ""
            (visited if count else unvisited).append(_mermaid_id(nid))
        shape = {"function": '["%s"]', "llm": '(["%s"])', "human": '{{"%s"}}'}[node["type"]]
        lines.append(f"    {_mermaid_id(nid)}{shape % _mermaid_label(label)}")
    taken = []
    for i, e in enumerate(wf["edges"]):
        src = START if e["from"] == START else _mermaid_id(e["from"])
        dst = END if e["to"] == END else _mermaid_id(e["to"])
        count = overlay["edges"][i] if overlay else 0
        text = ""
        if "route" in e:
            routes = e["route"] if isinstance(e["route"], list) else [e["route"]]
            text = ", ".join(r if isinstance(r, str) else json.dumps(r) for r in routes)
        if count:
            taken.append(i)
            text = f"{text} ×{count}".strip()
        lines.append(f'    {src} -->|"{_mermaid_label(text)}"| {dst}' if text else f"    {src} --> {dst}")
    err_pairs = error_edges(wf)
    for k, (src, dst) in enumerate(err_pairs):
        count = overlay["errors"][src] if overlay else 0
        text = "on_error" + (f" ×{count}" if count else "")
        if count:
            taken.append(len(wf["edges"]) + k)
        lines.append(f'    {_mermaid_id(src)} -.->|"{text}"| {_mermaid_id(dst)}')
    if side_effects:
        lines.append("    classDef sideEffect stroke:#c00,stroke-width:3px,stroke-dasharray:4 2")
        lines.append(f"    class {','.join(side_effects)} sideEffect")
    if overlay:
        stopped = overlay["stopped"]
        visited = [n for n in visited if n != _mermaid_id(stopped or "")]
        unvisited = [n for n in unvisited if n != _mermaid_id(stopped or "")]
        lines.append("    classDef visited fill:#d4f4dd")
        lines.append("    classDef unvisited fill:#eee,color:#888")
        lines.append("    classDef stopped fill:#f8c9c9,stroke:#c00,stroke-width:3px")
        for name, members in (("visited", visited + [START] + ([END] if overlay["end"] else [])),
                              ("unvisited", unvisited + ([] if overlay["end"] else [END])),
                              ("stopped", [_mermaid_id(stopped)] if stopped in wf["nodes"] else [])):
            if members:
                lines.append(f"    class {','.join(members)} {name}")
        for i in range(len(wf["edges"]) + len(err_pairs)):
            lines.append(f"    linkStyle {i} stroke:#2a9d4a,stroke-width:3px" if i in taken
                         else f"    linkStyle {i} stroke:#bbb,stroke-dasharray:4 3")
    return "\n".join(lines)


def cmd_mermaid(args) -> int:
    print(render_mermaid(load_json(args.workflow_file)))
    return EXIT_OK


# --------------------------------------------------------------------------
# Subprocess execution of function nodes and guards
# --------------------------------------------------------------------------

def resolve_command(cmd: list[str]) -> list[str]:
    return [sys.executable, *cmd[1:]] if cmd[0] in PYTHON_NAMES else list(cmd)


def child_env(caller_cwd: str, run_dir: Path) -> dict:
    return {**os.environ, "FLOW_CALLER_CWD": caller_cwd, "FLOW_RUN_DIR": str(run_dir)}


def guard_name(cmd: list[str]) -> str:
    """Readable name of a guard command: its script path, else the joined command."""
    return command_script(cmd) or " ".join(cmd)


def run_guards(commands: list[list[str]], payload: dict, cwd: Path, env: dict) -> list[dict]:
    """Run guards in order and stop at the first failure (fail closed).

    Returns one result per guard that ran: guard, duration_ms and reason (None when it passed).
    """
    results = []
    for cmd in commands:
        started = time.monotonic()
        reason = None
        try:
            proc = subprocess.run(resolve_command(cmd), input=json.dumps(payload), capture_output=True,
                                  text=True, cwd=cwd, env=env, timeout=SUBPROCESS_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            reason = f"guard {' '.join(cmd)} could not run: {exc}"
        else:
            if proc.returncode != 0:
                reason = proc.stderr.strip() or proc.stdout.strip() or f"guard {' '.join(cmd)} exited {proc.returncode}"
        results.append({"guard": guard_name(cmd), "duration_ms": round((time.monotonic() - started) * 1000),
                        "reason": reason})
        if reason:
            break
    return results


def run_function(node_id: str, node: dict, inputs: dict, cwd: Path, env: dict):
    """Run a function node's command; return (output, error)."""
    payload = {"node": node_id, "inputs": inputs, "caller_cwd": env["FLOW_CALLER_CWD"]}
    try:
        proc = subprocess.run(resolve_command(node["command"]), input=json.dumps(payload),
                              capture_output=True, text=True, cwd=cwd, env=env, timeout=SUBPROCESS_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"command could not run: {exc}"
    if proc.returncode != 0:
        return None, f"command exited {proc.returncode}: {proc.stderr.strip()}"
    try:
        return json.loads(proc.stdout), None
    except json.JSONDecodeError as exc:
        return None, f"command printed invalid JSON: {exc}"


def canonical_hash(value) -> str:
    """sha256 of the canonical JSON form of a value (trace records hashes, never content)."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_transform(cmd: list[str], payload: dict, cwd: Path, env: dict):
    """Run one transform command; return (new_output, error). Fail closed on anything but `{"output": ...}`."""
    try:
        proc = subprocess.run(resolve_command(cmd), input=json.dumps(payload), capture_output=True,
                              text=True, cwd=cwd, env=env, timeout=SUBPROCESS_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"transform {' '.join(cmd)} could not run: {exc}"
    if proc.returncode != 0:
        return None, proc.stderr.strip() or proc.stdout.strip() or f"transform {' '.join(cmd)} exited {proc.returncode}"
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"transform {' '.join(cmd)} printed invalid JSON: {exc}"
    if not isinstance(result, dict) or "output" not in result:
        return None, f"transform {' '.join(cmd)} must print a JSON object with an 'output' key"
    return result["output"], None


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------

class Run:
    """A workflow run persisted in a run directory (state.json, status.json, trace.jsonl)."""

    def __init__(self, wf: dict, base_dir: Path, run_dir: Path):
        self.wf, self.base_dir, self.dir = wf, base_dir, run_dir
        self.state: dict = {}
        self.st: dict = {}

    # persistence ----------------------------------------------------------
    def _write(self, name: str, data) -> None:
        tmp = self.dir / f".{name}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.dir / name)

    def save(self) -> None:
        self._write("state.json", self.state)
        self._write("status.json", self.st)
        self._sync_marker()

    def _sync_marker(self) -> None:
        """`<run dir parent>/.flow-active-<name>` exists while the run is running/awaiting (read by tool_guard.py)."""
        marker = self.dir.parent / (MARKER_PREFIX + self.wf["name"])
        if self.st["status"] in ("running", "awaiting"):
            marker.write_text(json.dumps({"status": "active", "run_dir": str(self.dir)}), encoding="utf-8")
        else:
            marker.unlink(missing_ok=True)

    def load(self) -> "Run":
        try:
            self.state = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
            self.st = json.loads((self.dir / "status.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise FlowError(f"no run found in {self.dir}; run `start` first")
        return self

    def trace(self, event: str, node: str | None = None, **extra) -> None:
        self.st["seq"] += 1
        record = {"seq": self.st["seq"], "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                  "event": event}
        if node:
            record["node"] = node
        record.update(extra)
        with open(self.dir / "trace.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    # lifecycle ------------------------------------------------------------
    def begin(self, initial: dict) -> None:
        self.dir.mkdir(parents=True)
        self.state = dict(initial)
        self.st = {"status": "running", "node": None, "reason": None, "ready": [], "awaiting": [],
                   "caller_cwd": str(Path.cwd()), "arrivals": {}, "visits": {}, "retries": {}, "end_reached": False, "seq": 0}
        self.trace("start", inputs=sorted(initial))
        self.activate(START, [e["to"] for e in select_edges(self.wf, START, None)])
        self.save()

    def fail(self, node: str | None, reason: str) -> None:
        self.st.update(status="failed", node=node, reason=reason)
        self.trace("failed", node, reason=reason)

    def block(self, node: str, reason: str) -> None:
        self.st.update(status="blocked", node=node, reason=reason)

    def check_guards(self, nid: str, phase: str, output=None) -> str | None:
        """Run guards_all, then the node's own guards, for `phase`; trace each result and return the first block reason."""
        node = self.wf["nodes"][nid]
        payload = {"node": nid, "phase": phase, "inputs": self.inputs_for(node)}
        if phase == "before" and node["type"] == "llm":
            payload["instruction"] = interpolate(node["instruction"], self.state)
        elif phase == "before" and node["type"] == "human":
            payload["prompt"] = interpolate(node["prompt"], self.state)
        if phase == "after":
            payload["output"] = output
        payload.update(state=self.state, caller_cwd=self.st["caller_cwd"])
        env = child_env(self.st["caller_cwd"], self.dir)
        for scope, guards in (("global", self.wf.get("guards_all", {})), ("node", node.get("guards", {}))):
            for r in run_guards(guards.get(phase, []), payload, self.base_dir, env):
                if r["reason"]:
                    self.trace("guard_blocked", nid, phase=phase, scope=scope, guard=r["guard"],
                               duration_ms=r["duration_ms"], reason=r["reason"])
                    return r["reason"]
                self.trace("guard_passed", nid, phase=phase, scope=scope, guard=r["guard"], duration_ms=r["duration_ms"])
        return None

    def apply_transforms(self, nid: str, output):
        """Run the node's `guards.transform` commands in order on a schema-valid output.

        Returns (output, reason, hard). `reason` is set when a transform failed (hard=False) or the final output
        violates the schema (hard=True). Each transform is traced as `output_transformed` with hashes only.
        """
        node = self.wf["nodes"][nid]
        commands = node.get("guards", {}).get("transform", [])
        if not commands:
            return output, None, False
        env = child_env(self.st["caller_cwd"], self.dir)
        for cmd in commands:
            payload = {"node": nid, "phase": "transform", "inputs": self.inputs_for(node), "output": output,
                       "state": self.state, "caller_cwd": self.st["caller_cwd"]}
            started = time.monotonic()
            new, error = run_transform(cmd, payload, self.base_dir, env)
            duration_ms = round((time.monotonic() - started) * 1000)
            if error:
                self.trace("guard_blocked", nid, phase="transform", scope="node", guard=guard_name(cmd),
                           duration_ms=duration_ms, reason=error)
                return output, error, False
            before, after = canonical_hash(output), canonical_hash(new)
            self.trace("output_transformed", nid, guard=guard_name(cmd), duration_ms=duration_ms,
                       changed=before != after, before_sha256=before, after_sha256=after)
            output = new
        schema = effective_schema(node)
        problems = check_value(output, schema) if schema else []
        if problems:
            return output, "transformed output violates output_schema: " + "; ".join(problems), True
        return output, None, False

    def stopped(self) -> bool:
        return self.st["status"] in ("blocked", "failed")

    # graph traversal ------------------------------------------------------
    def activate(self, source: str, targets: list[str]) -> None:
        for target in targets:
            if target == END:
                self.st["end_reached"] = True
                continue
            node = self.wf["nodes"][target]
            if node.get("join") and source != START:
                arrived = self.st["arrivals"].setdefault(target, [])
                if source not in arrived:
                    arrived.append(source)
            if target in self.st["ready"] or target in self.st["awaiting"]:
                continue
            visits = self.st["visits"][target] = self.st["visits"].get(target, 0) + 1
            if node.get("max_visits") and visits > node["max_visits"]:
                self.fail(target, f"max_visits exceeded ({node['max_visits']})")
                return
            self.st["ready"].append(target)

    def join_ready(self, node_id: str) -> bool:
        """A join waits while any active node can still produce an arrival it is missing."""
        adj = adjacency(self.wf)
        preds = {e["from"] for e in self.wf["edges"] if e["to"] == node_id and e["from"] != START}
        missing = preds - set(self.st["arrivals"].get(node_id, []))
        active = (set(self.st["ready"]) | set(self.st["awaiting"])) - {node_id}
        return not any(a == p or p in reachable(adj, a, blocked=node_id) for p in missing for a in active)

    def next_runnable(self) -> str | None:
        for nid in self.st["ready"]:
            if not self.wf["nodes"][nid].get("join") or self.join_ready(nid):
                return nid
        return None

    def inputs_for(self, node: dict) -> dict:
        return {k: self.state[k] for k in node.get("inputs", []) if k in self.state}

    def finish_node(self, nid: str, output, **extra) -> None:
        node = self.wf["nodes"][nid]
        if node.get("output_key"):
            self.state[node["output_key"]] = output
        self.st["arrivals"].pop(nid, None)
        self.trace("node_completed", nid, output_key=node.get("output_key"), **extra)
        fired = select_edges(self.wf, nid, output)
        targets = [e["to"] for e in fired]
        field = route_field(node)
        self.trace("routed", nid, route=output.get(field) if field and isinstance(output, dict) else None, targets=targets)
        if not targets:
            self.fail(nid, "no outgoing edge matched the node output (add a DEFAULT edge)")
            return
        self.activate(nid, targets)

    def route_error(self, nid: str, reason: str) -> None:
        """A function node failed and declares on_error: record last_error and activate the handler.

        The node's normal out-edges are not activated. Other active parallel branches keep running.
        """
        handler = self.wf["nodes"][nid]["on_error"]
        self.st["arrivals"].pop(nid, None)
        self.state["last_error"] = {"node": nid, "reason": reason}
        self.trace("error_routed", nid, handler=handler, reason=reason)
        self.activate(nid, [handler])

    # execution ------------------------------------------------------------
    def advance(self) -> None:
        """Run everything the runtime can decide on its own, stopping at llm/human nodes."""
        while not self.stopped():
            nid = self.next_runnable()
            if nid is None:
                break
            self.st["ready"].remove(nid)
            self.execute(nid)
        if self.stopped():
            return
        if self.st["awaiting"]:
            self.st["status"] = "awaiting"
        elif self.st["ready"]:
            self.fail(None, "deadlock: join nodes are waiting for each other")
        elif self.st["end_reached"]:
            if self.st["status"] != "done":
                self.st["status"] = "done"
                self.trace("done")
        else:
            self.fail(None, "no active nodes remain and END was not reached")

    def execute(self, nid: str) -> None:
        node = self.wf["nodes"][nid]
        inputs = self.inputs_for(node)
        self.trace("node_issued", nid, type=node["type"])
        reason = self.check_guards(nid, "before")
        if reason:
            self.block(nid, reason)
            return
        if node["type"] != "function":
            self.st["retries"][nid] = 0
            self.st["awaiting"].append(nid)
            return
        started = time.monotonic()
        output, error = run_function(nid, node, inputs, self.base_dir, child_env(self.st["caller_cwd"], self.dir))
        duration_ms = round((time.monotonic() - started) * 1000)
        if error is None and node.get("output_schema"):
            schema_errors = check_value(output, node["output_schema"])
            error = "output violates output_schema: " + "; ".join(schema_errors) if schema_errors else None
        if error:
            if node.get("on_error"):
                self.route_error(nid, error)
            else:
                self.fail(nid, error)
            return
        output, reason, hard = self.apply_transforms(nid, output)
        if reason:
            (self.fail if hard else self.block)(nid, reason)
            return
        reason = self.check_guards(nid, "after", output)
        if reason:
            self.block(nid, reason)
            return
        self.finish_node(nid, output, duration_ms=duration_ms)

    def task(self, nid: str) -> dict:
        node = self.wf["nodes"][nid]
        task = {"node": nid, "type": node["type"], "description": node.get("description", "")}
        if node["type"] == "llm":
            task["instruction"] = interpolate(node["instruction"], self.state)
        else:
            task["prompt"] = interpolate(node["prompt"], self.state)
            task["options"] = node["options"]
        task["inputs"] = self.inputs_for(node)
        task["output_schema"] = effective_schema(node)
        return task

    def report(self) -> dict:
        status = self.st["status"]
        if status == "awaiting":
            return {"status": status, "tasks": [self.task(n) for n in self.st["awaiting"]]}
        if status == "done":
            return {"status": status, "state": self.state}
        if status in ("blocked", "failed"):
            return {"status": status, "node": self.st["node"], "reason": self.st["reason"]}
        return {"status": status}

    def exit_code(self) -> int:
        return {"blocked": EXIT_BLOCKED, "failed": EXIT_FAILED}.get(self.st["status"], EXIT_OK)


# --------------------------------------------------------------------------
# Runtime commands
# --------------------------------------------------------------------------

def open_run(args, must_exist: bool = True) -> Run:
    wf_path = Path(args.workflow).resolve()
    wf = load_json(wf_path)
    errors, _ = validate_workflow(wf)
    if errors:
        raise FlowError("workflow is invalid, run `validate`: " + "; ".join(errors[:3]))
    run_dir = Path(args.run_dir) if args.run_dir else Path(".flow-run") / wf["name"]
    run = Run(wf, wf_path.parent, run_dir.resolve())
    return run.load() if must_exist else run


def parse_inputs(pairs: list[str], state_spec: dict) -> dict:
    values = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep or key not in state_spec:
            raise FlowError(f"--input '{pair}': expected <declared state key>=<value|@file.json>")
        if raw.startswith("@"):
            values[key] = load_json(raw[1:])
            continue
        wants_string = state_spec[key].get("schema", {}).get("type") == "string"
        try:
            values[key] = raw if wants_string else json.loads(raw)
        except json.JSONDecodeError:
            values[key] = raw
    return values


def cmd_start(args) -> int:
    run = open_run(args, must_exist=False)
    spec = run.wf["state"]
    values = parse_inputs(args.input or [], spec)
    required = [k for k, s in spec.items() if s.get("initial")]
    missing = [k for k in required if k not in values]
    if missing:
        raise FlowError(f"missing initial inputs: {', '.join(missing)} (use --input key=value)")
    problems = [f"{k}: {e}" for k, v in values.items() if "schema" in spec[k] for e in check_value(v, spec[k]["schema"], k)]
    if problems:
        raise FlowError("invalid initial inputs: " + "; ".join(problems))
    if run.dir.exists():
        if not args.reset:
            raise FlowError(f"run directory {run.dir} already exists (use --reset to discard it)")
        shutil.rmtree(run.dir)
    run.begin(values)
    ignore = run.dir / ".gitignore" if args.run_dir else run.dir.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    emit({"status": run.st["status"], "run_dir": str(run.dir), "ready": run.st["ready"]})
    return run.exit_code()


def cmd_next(args) -> int:
    run = open_run(args)
    if run.st["status"] in ("running", "awaiting"):
        run.advance()
        run.save()
    emit(run.report())
    return run.exit_code()


def parse_output(raw: str):
    text = Path(raw[1:]).read_text(encoding="utf-8") if raw.startswith("@") else raw
    return json.loads(text)


def cmd_complete(args) -> int:
    run = open_run(args)
    nid = args.node
    if run.st["status"] != "awaiting" or nid not in run.st["awaiting"]:
        raise FlowError(f"node '{nid}' is not awaiting completion (status={run.st['status']}, "
                        f"awaiting={run.st['awaiting']})")
    node = run.wf["nodes"][nid]
    try:
        output = parse_output(args.output)
        errors = check_value(output, effective_schema(node) or {})
    except (json.JSONDecodeError, OSError) as exc:
        output, errors = None, [f"output is not valid JSON: {exc}"]
    if not errors:
        output, reason, _ = run.apply_transforms(nid, output)
        if not reason:
            reason = run.check_guards(nid, "after", output)
        errors = [reason] if reason else []
    if errors:
        run.st["retries"][nid] += 1
        left = node.get("max_retries", 2) - run.st["retries"][nid]
        run.trace("output_rejected", nid, errors=errors, retries_left=max(left, 0))
        if left < 0:
            run.fail(nid, "output rejected too many times: " + "; ".join(errors))
            run.save()
            emit(run.report())
            return EXIT_FAILED
        run.save()
        emit({"status": "rejected", "node": nid, "errors": errors, "retries_left": left})
        return EXIT_REJECTED
    run.st["awaiting"].remove(nid)
    run.finish_node(nid, output)
    if not run.stopped():
        run.st["status"] = "awaiting" if run.st["awaiting"] else "running"
    run.save()
    if run.stopped():
        emit(run.report())
        return run.exit_code()
    emit({"status": "accepted", "node": nid, "ready": run.st["ready"], "awaiting": run.st["awaiting"]})
    return EXIT_OK


def cmd_status(args) -> int:
    run = open_run(args)
    emit({"status": run.st["status"], "node": run.st["node"], "reason": run.st["reason"],
          "ready": run.st["ready"], "awaiting": run.st["awaiting"], "visits": run.st["visits"],
          "retries": run.st["retries"], "run_dir": str(run.dir)})
    return EXIT_OK


def read_trace(run: Run) -> list[dict]:
    path = run.dir / "trace.jsonl"
    if not path.exists():
        raise FlowError(f"no trace found in {run.dir}")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def cmd_trace(args) -> int:
    emit(read_trace(open_run(args)))
    return EXIT_OK


def trajectory_matches(expected: list[str], actual: list[str], mode: str) -> bool:
    """ADK tool_trajectory_avg_score match types applied to completed node ids."""
    if mode == "EXACT":
        return expected == actual
    if mode == "IN_ORDER":
        it = iter(actual)
        return all(any(a == e for a in it) for e in expected)
    need, have = Counter(expected), Counter(actual)
    return all(have[k] >= n for k, n in need.items())


def cmd_check_trace(args) -> int:
    run = open_run(args)
    spec = load_json(args.expected)
    mode = spec.get("match", "IN_ORDER")
    if mode not in ("EXACT", "IN_ORDER", "ANY_ORDER"):
        raise FlowError("match must be EXACT, IN_ORDER or ANY_ORDER")
    actual = [e["node"] for e in read_trace(run) if e["event"] == "node_completed"]
    checks = []
    if "trajectory" in spec:
        checks.append({"check": f"trajectory ({mode})", "pass": trajectory_matches(spec["trajectory"], actual, mode),
                       "expected": spec["trajectory"], "actual": actual})
    want_status = spec.get("final_status", "done")
    checks.append({"check": "final_status", "pass": run.st["status"] == want_status,
                   "expected": want_status, "actual": run.st["status"]})
    if "final_state" in spec:
        checks.append({"check": "final_state", "pass": deep_subset(spec["final_state"], run.state),
                       "expected": spec["final_state"], "actual": run.state})
    passed = all(c["pass"] for c in checks)
    emit({"pass": passed, "checks": checks})
    return EXIT_OK if passed else EXIT_ERROR


# --------------------------------------------------------------------------
# text (en / ja): scaffold output and report labels. Machine output stays English.
# --------------------------------------------------------------------------

RUN_PROTOCOL = """\
Run the workflow only through `scripts/flow.py` (paths below are relative to this skill's directory;
use an absolute path if you run from elsewhere). The runtime decides ordering, routing, loop bounds and
guardrails, runs the function nodes itself, and records every step in `.flow-run/{name}/trace.jsonl`
(the run directory is created in the current directory, with a `.gitignore` containing `*` so it stays out of git).

1. Start a run with the user's inputs:
   `python3 scripts/flow.py start --input key=value [--input key=@file.json ...]`
   (add `--reset` to discard a previous run)
2. Ask for the next work: `python3 scripts/flow.py next`
3. Read the `status` in the JSON it prints:
   - `awaiting`: do every task in `tasks` (several tasks are parallel branches; any order). For an `llm`
     task, follow its `instruction` and produce JSON that matches `output_schema`. For a `human` task,
     ask the user the `prompt` with the given `options` and record exactly their answer as
     `{"choice": "<option>", "comment": "<optional>"}`. Submit each result with
     `python3 scripts/flow.py complete <node> --output '<json>'` (or `--output @file.json`), then run `next` again.
   - `rejected` (from `complete`, exit code 2): fix the output according to `errors` and call `complete` again.
     The number of attempts is limited (`retries_left`).
   - `done`: summarize the final `state` for the user.
   - `blocked` / `failed`: stop. Report `node` and `reason` to the user verbatim. Do not work around it.
4. Repeat steps 2-3 until `done`.
5. On `done`, `blocked` or `failed`, run `python3 scripts/flow.py report` and include its Mermaid diagram and
   Guards table in your summary to the user. For a shareable file add `--format html --out report.html`."""

RUN_PROTOCOL_JA = """\
ワークフローは必ず `scripts/flow.py` 経由で実行する（以下のパスはこのスキルのディレクトリからの相対パス。
別のディレクトリから実行する場合は絶対パスを使う）。ノードの順序、ルーティング、ループの上限、ガードレールは
ランタイムが決める。関数ノードもランタイムが自ら実行し、すべてのステップを `.flow-run/{name}/trace.jsonl` に記録する
（実行ディレクトリはカレントディレクトリに作られ、git の管理対象外になるよう `*` を書いた `.gitignore` が置かれる）。
ユーザーへの報告や要約は日本語で行う。

1. ユーザーの入力を渡して実行を開始する。
   `python3 scripts/flow.py start --input key=value [--input key=@file.json ...]`
   （前回の実行を破棄するには `--reset` を付ける）
2. 次の作業を取得する: `python3 scripts/flow.py next`
3. 出力された JSON の `status` を読む。
   - `awaiting`: `tasks` のすべてのタスクを行う（複数のタスクは並列ブランチであり、順不同でよい）。`llm`
     タスクは `instruction` に従い、`output_schema` に一致する JSON を作る。`human` タスクは `prompt` を
     `options` とともにユーザーに尋ね、回答をそのまま
     `{"choice": "<option>", "comment": "<optional>"}` の形で記録する。各結果は
     `python3 scripts/flow.py complete <node> --output '<json>'`（または `--output @file.json`）で提出し、再び `next` を実行する。
   - `rejected`（`complete` が返す。終了コード 2）: `errors` に従って出力を直し、もう一度 `complete` を呼ぶ。
     試行回数には上限がある（`retries_left`）。
   - `done`: 最終的な `state` をユーザーに要約する。
   - `blocked` / `failed`: 停止する。`node` と `reason` をそのままユーザーに報告する。回避策は取らない。
4. `done` になるまで手順 2〜3 を繰り返す。
5. `done`、`blocked`、`failed` のいずれかになったら `python3 scripts/flow.py report` を実行し、その Mermaid 図と
   ガードの表をユーザーへの要約に含める。共有用のファイルが必要なら `--format html --out report.html` を付ける。"""

RULES = """\
- Never skip, reorder, or invent nodes, and never decide routing yourself. The runtime does that.
- Never edit files in `.flow-run/` by hand, and never run function nodes or guards manually to fake a result.
- Never fabricate the output of a function node. They run inside `next`.
- Never answer a `human` task on the user's behalf.
- Keep `llm` outputs minimal: exactly the fields in `output_schema`, nothing extra.
- On `blocked` or `failed`, report to the user and stop."""

RULES_JA = """\
- ノードを飛ばしたり、並べ替えたり、作り足したりしない。ルーティングを自分で決めない。それはランタイムの役割である。
- `.flow-run/` 内のファイルを手で編集しない。関数ノードやガードを手動で実行して結果を偽装しない。
- 関数ノードの出力を捏造しない。関数ノードは `next` の中で実行される。
- `human` タスクにユーザーの代わりに答えない。
- `llm` の出力は最小限にする。`output_schema` にあるフィールドだけを返し、余計なものは付けない。
- `blocked` または `failed` になったら、ユーザーに報告して停止する。"""

LANGS = ("en", "ja")

MESSAGES: dict[str, dict] = {
    "en": {
        "run_protocol": RUN_PROTOCOL,
        "rules": RULES,
        "description_todo": "TODO: add trigger phrases (include Japanese phrases if relevant).",
        "overview": "Overview",
        "intro": "This skill is a deterministic workflow (an ADK 2.x style graph). `scripts/flow.py` runs it; "
                 "you only handle the `llm` and `human` nodes it hands you.\n",
        "diagram": "Workflow diagram",
        "how_to_run": "How to run",
        "rules_heading": "Rules",
        "tool_policy_heading": "Tool policy",
        "tool_policy_text": "This skill restricts which tools Claude may call (`tool_policy` in `workflow.json`). "
                            "`disallowed-tools` / `allowed-tools` in the frontmatter apply while the skill is active. "
                            "Rules are enforced by the PreToolUse hook `hooks/tool_guard.py` (matcher is a regex, so "
                            "`mcp__.*` covers MCP tools); a blocked call prints its reason, so report it and do not work around it. "
                            "Limits: once the skill has been invoked the hook stays active for the whole session "
                            "(it passes when no run is active), and it does not cover tool calls made by subagents. "
                            "It also denies Write/Edit into `.flow-run/` and Bash commands that touch `.flow-run` without "
                            "going through `scripts/flow.py` (best-effort, not a security boundary); never edit run state by hand.",
        "tg_test_doc": "Smoke tests for hooks/tool_guard.py. Extend them with your own rules.",
        "tg_test_tool": "first tool name of the first rule",
        "tg_test_adapt": "TODO: adapt to your rules (node, path_regex)",
        "functions_heading": "Function nodes (run automatically, nothing to do)",
        "function_columns": ["Node", "Purpose", "Side effect", "Guards"],
        "on_error_note": "On error: `{nid}` routes its failure to `{handler}` (the reason is written to state `last_error`; guard blocks are never routed).",
        "yes": "yes",
        "no": "no",
        "node_heading": "Node `{nid}` ({type})",
        "inputs": "Inputs: ",
        "instruction": "Instruction (the task from `next` carries the interpolated version):",
        "ask": "Ask the user: ",
        "options": "Options: ",
        "routing": "Routing is decided by the runtime from `{field}`.",
        "output_schema": "Output schema:",
        "fn_doc_head": "Function node `{node}`: {desc}",
        "fn_doc_body": '''stdin:  JSON {"node": ..., "inputs": {...}, "caller_cwd": "<absolute dir where the user started the run>"}
        (cwd of this script is the workflow.json directory; env FLOW_CALLER_CWD and FLOW_RUN_DIR are also set)
stdout: JSON that matches the node's output_schema in workflow.json
Must be deterministic for the same inputs. A nonzero exit marks the node as failed.''',
        "fn_resolve_doc": "Resolve a user-supplied relative path against where the user started the run.",
        "fn_resolve_comment": "an absolute `path` stays absolute",
        "fn_todo": "TODO: implement the real logic and remove PLACEHOLDER.",
        "fn_example": "e.g. repo = resolve(inputs[\"repo_path\"], caller_cwd)",
        "guard_doc_head": "Guard used by node `{node}`.",
        "guard_doc_body": '''stdin:  JSON {"node", "phase": "before"|"after", "inputs", "instruction" (before, llm node) / "prompt" (before, human node), "output" (after only), "state", "caller_cwd"}
        ("caller_cwd" is the absolute dir where the user started the run; resolve relative paths against it.
        The script's own cwd is the workflow.json directory.)
exit 0 = pass; nonzero = block, with the reason printed to stderr.''',
        "transform_doc_head": "Output transform used by node `{node}` (`guards.transform`).",
        "transform_doc_body": '''stdin:  JSON {"node", "phase": "transform", "inputs", "output", "state", "caller_cwd"}
stdout: JSON {"output": <new output>}; it must still match the node's output_schema.
Deterministic normalization only (trim, canonicalize, redact known patterns). Exit nonzero to fail closed.''',
        "transform_fn_doc": "Return the normalized output.",
        "transform_todo": "TODO: implement the normalization. Never fix semantically wrong output here; reject it with a guard instead.",
        "test_transform": "TODO: add real input/output cases for the transform ({path})",
        "transform_note": "Transform guards on this node (run after the output passes the schema, before the after-guards): ",
        "guard_check_doc": "Return a reason string to block, or None to pass.",
        "guard_todo": "TODO: implement the guard. Fail closed: block when the input is missing or malformed.",
        "test_known": "TODO: add real input/output cases for {node}",
        "test_valid": "TODO: a valid payload must exit 0 ({path})",
        "test_invalid": "TODO: an invalid payload must exit nonzero with a reason on stderr ({path})",
        "eval_happy": "TODO happy path. Provide: {initial}",
        "eval_block": "TODO guard block or human rejection",
        "eval_loop": "TODO loop (revise) or edge case",
        "report_title": "Run report: {name}",
        "report_workflow": "Workflow",
        "report_status": "Status",
        "report_started": "Started",
        "report_last_event": "Last event",
        "report_steps": "Steps",
        "report_steps_value": "{n} nodes completed",
        "report_status_at": "{status} at {node}: {reason}",
        "report_status_plain": "{status}: {reason}",
        "report_flow": "Flow",
        "report_guards": "Guards",
        "report_timeline": "Timeline",
        "report_no_guard": "No guard ran.",
        "global_marker": "[global]",
        "global_guards_heading": "Global guards (run before / after every node)",
        "global_guards_text": "These guards run on every node, before the node's own guards. If one blocks, report the reason and stop.",
        "guard_doc_head_global": "Global guard (`guards_all`): runs on every node.",
        "guard_columns": ["seq", "node", "phase", "guard", "result", "duration_ms", "reason"],
        "timeline_columns": ["seq", "time", "event", "node", "detail"],
    },
    "ja": {
        "run_protocol": RUN_PROTOCOL_JA,
        "rules": RULES_JA,
        "description_todo": "TODO: トリガーとなる語句（日本語の語句を含める）を追加する。",
        "overview": "概要",
        "intro": "このスキルは決定論的なワークフロー（ADK 2.x 形式のグラフ）である。実行は `scripts/flow.py` が行い、"
                 "Claude は渡された `llm` ノードと `human` ノードだけを扱う。\n",
        "diagram": "ワークフロー図",
        "how_to_run": "実行手順",
        "rules_heading": "ルール",
        "tool_policy_heading": "ツールポリシー",
        "tool_policy_text": "このスキルは Claude が呼べるツールを制限する（`workflow.json` の `tool_policy`）。"
                            "frontmatter の `disallowed-tools` / `allowed-tools` はスキルが有効な間だけ効く。"
                            "ルールは PreToolUse フック `hooks/tool_guard.py` が強制する（matcher は正規表現なので "
                            "`mcp__.*` で MCP ツールも対象になる）。ブロックされたら理由を報告し、回避策は取らない。"
                            "制限: 一度スキルを呼び出すとフックはセッション全体で有効なままになる（実行中のランが無ければ通過する）。"
                            "サブエージェントのツール呼び出しは対象外である。"
                            "また `.flow-run/` への Write/Edit と、`scripts/flow.py` を介さず `.flow-run` に触れる Bash も拒否する"
                            "（ベストエフォートでありセキュリティ境界ではない）。実行状態を手で編集しない。",
        "tg_test_doc": "hooks/tool_guard.py のスモークテスト。自分のルールに合わせて拡張すること。",
        "tg_test_tool": "最初のルールの最初のツール名",
        "tg_test_adapt": "TODO: ルール（node, path_regex）に合わせて調整する",
        "functions_heading": "関数ノード（自動実行・操作不要）",
        "function_columns": ["ノード", "目的", "副作用", "ガード"],
        "on_error_note": "エラー時: `{nid}` は失敗を `{handler}` に回す（理由は state `last_error` に書かれる。ガードのブロックは回されない）。",
        "yes": "あり",
        "no": "なし",
        "node_heading": "ノード `{nid}`（{type}）",
        "inputs": "入力: ",
        "instruction": "指示（`next` が返すタスクには変数展開後の指示が入る）:",
        "ask": "ユーザーへの質問: ",
        "options": "選択肢: ",
        "routing": "ルーティングはランタイムが `{field}` から決める。",
        "output_schema": "出力スキーマ:",
        "fn_doc_head": "関数ノード `{node}`: {desc}",
        "fn_doc_body": '''stdin:  JSON {"node": ..., "inputs": {...}, "caller_cwd": "<ユーザーが実行を開始した絶対パスのディレクトリ>"}
        （このスクリプトの cwd は workflow.json のあるディレクトリ。環境変数 FLOW_CALLER_CWD と FLOW_RUN_DIR も設定される）
stdout: workflow.json のこのノードの output_schema に一致する JSON
同じ入力に対しては常に同じ結果を返すこと（決定論的）。終了コードが 0 以外ならノードは failed になる。''',
        "fn_resolve_doc": "ユーザーが指定した相対パスを、ユーザーが実行を開始したディレクトリ基準で解決する。",
        "fn_resolve_comment": "`path` が絶対パスならそのまま使われる",
        "fn_todo": "TODO: 実際の処理を実装し、PLACEHOLDER を削除する。",
        "fn_example": "例: repo = resolve(inputs[\"repo_path\"], caller_cwd)",
        "guard_doc_head": "ノード `{node}` が使うガード。",
        "guard_doc_body": '''stdin:  JSON {"node", "phase": "before"|"after", "inputs", "instruction" (before・llm ノード) / "prompt" (before・human ノード), "output" (after のみ), "state", "caller_cwd"}
        ("caller_cwd" はユーザーが実行を開始した絶対パスのディレクトリ。相対パスはこれを基準に解決する。
        このスクリプト自身の cwd は workflow.json のあるディレクトリ)
終了コード 0 = 通過、0 以外 = ブロック（理由は stderr に出力する）。''',
        "transform_doc_head": "ノード `{node}` の出力変換（`guards.transform`）。",
        "transform_doc_body": '''stdin:  JSON {"node", "phase": "transform", "inputs", "output", "state", "caller_cwd"}
stdout: JSON {"output": <新しい出力>}。結果はノードの output_schema を満たす必要がある。
決定的な正規化のみ（トリム、正準化、既知パターンのマスク）。失敗時は非 0 で終了（fail closed）。''',
        "transform_fn_doc": "正規化した出力を返す。",
        "transform_todo": "TODO: 正規化を実装する。意味的に誤った出力はここで直さず、ガードで reject する。",
        "test_transform": "TODO: 変換の入出力ケースを追加する ({path})",
        "transform_note": "このノードの変換ガード（出力がスキーマを満たした後、after ガードの前に実行）: ",
        "guard_check_doc": "ブロックする場合は理由の文字列を、通過させる場合は None を返す。",
        "guard_todo": "TODO: ガードを実装する。fail closed にする（入力が無い・不正な場合はブロックする）。",
        "test_known": "TODO: {node} の実際の入出力ケースを追加する",
        "test_valid": "TODO: 有効なペイロードは終了コード 0 になること（{path}）",
        "test_invalid": "TODO: 無効なペイロードは 0 以外で終了し、stderr に理由を出すこと（{path}）",
        "eval_happy": "TODO 正常系。次を与える: {initial}",
        "eval_block": "TODO ガードによるブロック、または人間による差し戻し",
        "eval_loop": "TODO ループ（修正）またはエッジケース",
        "report_title": "実行レポート: {name}",
        "report_workflow": "ワークフロー",
        "report_status": "ステータス",
        "report_started": "開始",
        "report_last_event": "最終イベント",
        "report_steps": "ステップ",
        "report_steps_value": "{n} ノード完了",
        "report_status_at": "{status}（{node}）: {reason}",
        "report_status_plain": "{status}: {reason}",
        "report_flow": "フロー",
        "report_guards": "ガード",
        "report_timeline": "タイムライン",
        "report_no_guard": "実行されたガードはありません。",
        "global_marker": "[全体]",
        "global_guards_heading": "グローバルガード（すべてのノードの前後で実行）",
        "global_guards_text": "これらのガードはすべてのノードで、ノード固有のガードより先に実行される。ブロックされたら理由を報告して停止する。",
        "guard_doc_head_global": "グローバルガード（`guards_all`）: すべてのノードで実行される。",
        "guard_columns": ["連番", "ノード", "フェーズ", "ガード", "結果", "所要時間(ms)", "理由"],
        "timeline_columns": ["連番", "時刻", "イベント", "ノード", "詳細"],
    },
}


def texts(wf: dict) -> dict:
    """The message table for the workflow's `lang` (default: en)."""
    return MESSAGES[wf.get("lang", "en")]


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------

def run_overlay(wf: dict, events: list[dict], st: dict) -> dict:
    """Summarize a trace for render_mermaid: visits, guard results and taken edges per node."""
    overlay = {"visits": Counter(), "errors": Counter(), "guards": {n: Counter() for n in wf["nodes"]}, "edges": Counter(),
               "stopped": st["node"] if st["status"] in ("blocked", "failed") else None}
    index_of = {id(e): i for i, e in enumerate(wf["edges"])}
    if events:
        overlay["edges"].update(index_of[id(e)] for e in select_edges(wf, START, None))
    for ev in events:
        if ev["event"] == "node_issued":
            overlay["visits"][ev["node"]] += 1
        elif ev["event"] in ("guard_passed", "guard_blocked"):
            overlay["guards"][ev["node"]][ev["event"].removeprefix("guard_")] += 1
        elif ev["event"] == "error_routed":
            overlay["errors"][ev["node"]] += 1
        elif ev["event"] == "routed":
            route = ev.get("route")
            overlay["edges"].update(index_of[id(e)] for e in
                                    select_edges_by_route(wf, ev["node"], route, route is not None))
    overlay["end"] = any(wf["edges"][i]["to"] == END for i in overlay["edges"])
    return overlay


def event_detail(ev: dict) -> str:
    kind = ev["event"]
    if kind == "start":
        return "inputs: " + ", ".join(ev["inputs"])
    if kind == "node_issued":
        return ev["type"]
    if kind == "node_completed":
        parts = [f"output_key={ev['output_key']}"] if ev.get("output_key") else []
        return ", ".join(parts + ([f"{ev['duration_ms']} ms"] if "duration_ms" in ev else []))
    if kind == "routed":
        route = f"route={json.dumps(ev['route'], ensure_ascii=False)} " if ev["route"] is not None else ""
        return f"{route}-> {', '.join(ev['targets']) or '(none)'}"
    if kind in ("guard_passed", "guard_blocked"):
        return f"{ev['phase']} {'global ' if ev.get('scope') == 'global' else ''}guard {ev['guard']}" + (f": {ev['reason']}" if "reason" in ev else "")
    if kind == "output_transformed":
        return f"transform {ev['guard']}: {'changed' if ev['changed'] else 'unchanged'}"
    if kind == "error_routed":
        return f"-> {ev['handler']}: {ev['reason']}"
    if kind == "output_rejected":
        return f"{'; '.join(ev['errors'])} (retries left: {ev['retries_left']})"
    return ev.get("reason", "")


def clock(ts: str) -> str:
    return datetime.fromisoformat(ts).strftime("%H:%M:%S.%f")[:-3]


def build_report(run: Run) -> dict:
    """Everything a report shows, as plain text: header pairs, Mermaid source and table rows."""
    events = read_trace(run)
    st = run.st
    t = texts(run.wf)
    status = st["status"]
    if status in ("blocked", "failed"):
        key = "report_status_at" if st["node"] else "report_status_plain"
        status = t[key].format(status=status, node=st["node"], reason=st["reason"])
    steps = t["report_steps_value"].format(n=sum(e["event"] == "node_completed" for e in events))
    return {
        "lang": run.wf.get("lang", "en"),
        "title": t["report_title"].format(name=run.wf["name"]),
        "header": [(t["report_workflow"], run.wf["name"]), (t["report_status"], status),
                   (t["report_started"], events[0]["ts"]), (t["report_last_event"], events[-1]["ts"]),
                   (t["report_steps"], steps)],
        "mermaid": render_mermaid(run.wf, run_overlay(run.wf, events, st)),
        "guards": sorted([[e["seq"], e["node"], e["phase"],
                    (t["global_marker"] + " " if e.get("scope") == "global" else "") + e["guard"],
                    e["event"].removeprefix("guard_"),
                    e["duration_ms"], e.get("reason", "")]
                   for e in events if e["event"] in ("guard_passed", "guard_blocked")] +
                  [[e["seq"], e["node"], "transform", e["guard"], "changed" if e["changed"] else "unchanged",
                    e["duration_ms"], ""] for e in events if e["event"] == "output_transformed"], key=lambda row: row[0]),
        "timeline": [[e["seq"], clock(e["ts"]), e["event"], e.get("node", ""), event_detail(e)] for e in events],
    }


def _md_table(columns: list[str], rows: list[list]) -> str:
    def cell(value) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")
    return "\n".join([f"| {' | '.join(columns)} |", f"| {' | '.join('---' for _ in columns)} |",
                      *(f"| {' | '.join(cell(v) for v in row)} |" for row in rows)])


def render_report_markdown(report: dict) -> str:
    t = MESSAGES[report["lang"]]
    guards = _md_table(t["guard_columns"], report["guards"]) if report["guards"] else t["report_no_guard"]
    return "\n".join([
        f"# {report['title']}", "", *(f"- {k}: {v}" for k, v in report["header"]), "",
        f"## {t['report_flow']}", "", "```mermaid", report["mermaid"], "```", "",
        f"## {t['report_guards']}", "", guards, "",
        f"## {t['report_timeline']}", "", _md_table(t["timeline_columns"], report["timeline"]), ""])


REPORT_CSS = """\
body { font-family: system-ui, sans-serif; margin: 2rem; color: #222; }
table { border-collapse: collapse; margin-bottom: 1.5rem; }
th, td { border: 1px solid #ccc; padding: 0.25rem 0.6rem; text-align: left; vertical-align: top; }
th { background: #f3f3f3; }
"""


def _html_table(columns: list[str], rows: list[list]) -> str:
    head = "".join(f"<th>{html.escape(c)}</th>" for c in columns)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in row) + "</tr>" for row in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def render_report_html(report: dict) -> str:
    esc = html.escape
    t = MESSAGES[report["lang"]]
    guards = (_html_table(t["guard_columns"], report["guards"]) if report["guards"]
              else f"<p>{esc(t['report_no_guard'])}</p>")
    header = "".join(f"<li>{esc(k)}: {esc(v)}</li>" for k, v in report["header"])
    return f"""<!DOCTYPE html>
<html lang="{report['lang']}">
<head>
<meta charset="utf-8">
<title>{esc(report['title'])}</title>
<style>
{REPORT_CSS}</style>
</head>
<body>
<h1>{esc(report['title'])}</h1>
<ul>{header}</ul>
<h2>{esc(t['report_flow'])}</h2>
<pre class="mermaid">
{esc(report['mermaid'])}
</pre>
<script type="module">import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs"; mermaid.initialize({{startOnLoad:true}});</script>
<h2>{esc(t['report_guards'])}</h2>
{guards}
<h2>{esc(t['report_timeline'])}</h2>
{_html_table(t['timeline_columns'], report['timeline'])}
</body>
</html>
"""


def cmd_report(args) -> int:
    report = build_report(open_run(args))
    text = (render_report_html if args.format == "html" else render_report_markdown)(report)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        emit({"report": str(Path(args.out).resolve())})
    else:
        print(text, end="")
    return EXIT_OK


# --------------------------------------------------------------------------
# scaffold
# --------------------------------------------------------------------------

def command_script(cmd: list[str]) -> str | None:
    """Relative path of the .py file a command runs, if it is a local Python script."""
    candidates = cmd[1:] if cmd[0] in PYTHON_NAMES else cmd[:1]
    for arg in candidates:
        if arg.endswith(".py") and not Path(arg).is_absolute() and ".." not in Path(arg).parts:
            return arg
    return None


def _script_jobs(wf: dict) -> list[dict]:
    """Every local script the workflow needs, as dicts: path, kind (function|guard|transform), node, desc.

    Scripts of `guards_all` come first with node None and scope "global"."""
    jobs: dict[str, dict] = {}
    for phase in ("before", "after"):
        for cmd in wf.get("guards_all", {}).get(phase, []):
            path = command_script(cmd)
            if path and path not in jobs:
                jobs[path] = {"path": path, "kind": "guard", "node": None, "desc": "", "scope": "global"}
    for nid, node in wf["nodes"].items():
        entries = []
        if node["type"] == "function":
            entries.append(("function", node["command"]))
        for phase in NODE_GUARD_PHASES:
            entries.extend(("transform" if phase == "transform" else "guard", cmd)
                           for cmd in node.get("guards", {}).get(phase, []))
        for kind, cmd in entries:
            path = command_script(cmd)
            if path and path not in jobs:
                jobs[path] = {"path": path, "kind": kind, "node": nid, "desc": node.get("description", "")}
    return list(jobs.values())


def render_function_stub(job: dict, node: dict, t: dict) -> str:
    placeholder = repr(json.dumps(skeleton(node.get("output_schema", {})), ensure_ascii=False))
    return f'''#!/usr/bin/env python3
"""{t['fn_doc_head'].format(node=job['node'], desc=job['desc'])}

{t['fn_doc_body']}
"""
import json
import sys
from pathlib import Path

PLACEHOLDER = json.loads({placeholder})


def resolve(path: str, caller_cwd: str) -> Path:
    """{t['fn_resolve_doc']}"""
    return Path(caller_cwd) / path  # {t['fn_resolve_comment']}


def run(inputs: dict, caller_cwd: str):
    # {t['fn_todo']}
    # {t['fn_example']}
    return PLACEHOLDER


if __name__ == "__main__":
    request = json.load(sys.stdin)
    json.dump(run(request["inputs"], request["caller_cwd"]), sys.stdout)
'''


def render_guard_stub(job: dict, t: dict) -> str:
    return f'''#!/usr/bin/env python3
"""{t['guard_doc_head_global'] if job.get('scope') == 'global' else t['guard_doc_head'].format(node=job['node'])}

{t['guard_doc_body']}
"""
import json
import sys


def check(request: dict):
    """{t['guard_check_doc']}"""
    # {t['guard_todo']}
    return None


if __name__ == "__main__":
    reason = check(json.load(sys.stdin))
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(1)
'''


def render_transform_stub(job: dict, t: dict) -> str:
    return f'''#!/usr/bin/env python3
"""{t['transform_doc_head'].format(node=job['node'])}

{t['transform_doc_body']}
"""
import json
import sys


def transform(output):
    """{t['transform_fn_doc']}"""
    # {t['transform_todo']}
    return output


if __name__ == "__main__":
    request = json.load(sys.stdin)
    json.dump({{"output": transform(request["output"])}}, sys.stdout)
'''


def render_test_stub(job: dict, node: dict, t: dict) -> str:
    head = f'''import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import flow  # noqa: E402,F401

SCRIPT = ROOT / {job['path']!r}


def run_script(payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps(payload),
                          capture_output=True, text=True, cwd=ROOT)

'''
    if job["kind"] == "function":
        schema = json.dumps(node.get("output_schema", {}), ensure_ascii=False)
        return head + f'''OUTPUT_SCHEMA = json.loads({schema!r})


def test_output_matches_schema():
    proc = run_script({{"node": {job['node']!r}, "inputs": {{}}, "caller_cwd": str(ROOT)}})
    assert proc.returncode == 0, proc.stderr
    assert flow.check_value(json.loads(proc.stdout), OUTPUT_SCHEMA) == []


def test_known_input_gives_expected_output():
    pytest.fail("{t['test_known'].format(node=job['node'])}")
'''
    if job["kind"] == "transform":
        return head + f'''def test_unchanged_output_is_echoed():
    out = {{"k": 1}}
    proc = run_script({{"node": {job['node']!r}, "phase": "transform", "inputs": {{}}, "output": out,
                       "state": {{}}, "caller_cwd": str(ROOT)}})
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {{"output": out}}


def test_known_input_gives_expected_output():
    pytest.fail("{t['test_transform'].format(path=job['path'])}")
'''
    return head + f'''def test_passes_on_valid_input():
    pytest.fail("{t['test_valid'].format(path=job['path'])}")


def test_blocks_on_invalid_input():
    pytest.fail("{t['test_invalid'].format(path=job['path'])}")
'''


def _schema_block(schema) -> str:
    return "```json\n" + json.dumps(schema, ensure_ascii=False, indent=2) + "\n```"


def render_frontmatter(wf: dict, t: dict) -> str:
    desc = " ".join(f"{wf.get('description') or ''} {t['description_todo']}".split())
    # json.dumps yields a double-quoted string that is also valid YAML (escapes ':', quotes, newlines).
    lines = ["---", f"name: {wf['name']}", f"description: {json.dumps(desc, ensure_ascii=False)}"]
    policy = wf.get("tool_policy")
    if policy:
        for key, fm_key in (("allowed_tools", "allowed-tools"), ("disallowed_tools", "disallowed-tools")):
            if policy.get(key):
                lines += [f"{fm_key}:"] + [f"  - {json.dumps(tool)}" for tool in policy[key]]
        if policy.get("rules"):
            matcher = build_hook_matcher(policy)
            command = 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/tool_guard.py"'
            lines += ["hooks:", "  PreToolUse:", f"    - matcher: {json.dumps(matcher)}", "      hooks:",
                      "        - type: command", f"          command: {json.dumps(command)}",
                      "          timeout: 10", "          onFailure: block"]
    return "\n".join(lines + ["---\n"])


def render_tool_guard_test(wf: dict, t: dict) -> str:
    rules = wf["tool_policy"]["rules"]
    rule = next((r for r in rules if "path_regex" not in r), rules[0])
    node = rule["node"] if rule["node"] != "*" else None
    tool = re.sub(r"[^A-Za-z0-9_]", "", rule["tools"].split("|")[0]) or "Write"
    return f'''"""{t['tg_test_doc']}"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "hooks" / "tool_guard.py"
WORKFLOW = json.loads((ROOT / "workflow.json").read_text(encoding="utf-8"))
NODE = {node!r}  # None: the first rule applies to every node
TOOL = {tool!r}  # {t['tg_test_tool']}


def run_guard(tmp_path, status, tool=TOOL):
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    if status is not None:
        (run_dir / "status.json").write_text(status if isinstance(status, str) else json.dumps(status), encoding="utf-8")
    env = {{**os.environ, "FLOW_RUN_DIR": str(run_dir)}}
    payload = {{"tool_name": tool, "tool_input": {{"file_path": "x.txt", "command": "x"}}, "cwd": str(tmp_path)}}
    return subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), capture_output=True, text=True, env=env)


def test_no_run_passes(tmp_path):
    assert run_guard(tmp_path, None).returncode == 0


def test_active_run_denies_listed_tool(tmp_path):
    # {t['tg_test_adapt']}
    awaiting = [NODE] if NODE else ["any_node"]
    proc = run_guard(tmp_path, {{"status": "awaiting", "awaiting": awaiting}})
    assert proc.returncode == 2 and proc.stderr.strip()


def test_corrupt_state_fails_closed(tmp_path):
    assert run_guard(tmp_path, "{{not json").returncode == 2
'''


def render_skill_md(wf: dict) -> str:
    t = texts(wf)
    out = [render_frontmatter(wf, t),
           f"# {wf['name']}\n", f"## {t['overview']}\n", wf.get("description") or "TODO", "", t["intro"],
           f"## {t['diagram']}\n", "```mermaid", render_mermaid(wf), "```\n",
           f"## {t['how_to_run']}\n", t["run_protocol"].replace("{name}", wf["name"]), "",
           f"## {t['rules_heading']}\n", t["rules"], ""]
    if wf.get("tool_policy"):
        out += [f"## {t['tool_policy_heading']}\n", t["tool_policy_text"], ""]
    global_guards = [(p, c) for p in ("before", "after") for c in wf.get("guards_all", {}).get(p, [])]
    if global_guards:
        out += [f"## {t['global_guards_heading']}\n", t["global_guards_text"], "",
                *(f"- {p}: `{' '.join(c)}`" for p, c in global_guards), ""]
    functions = [(n, d) for n, d in wf["nodes"].items() if d["type"] == "function"]
    if functions:
        columns = t["function_columns"]
        out += [f"## {t['functions_heading']}\n", f"| {' | '.join(columns)} |", f"|{' --- |' * len(columns)}"]
        for nid, node in functions:
            g = node.get("guards", {})
            guards = "; ".join(f"{p}: {' '.join(c)}" for p in NODE_GUARD_PHASES for c in g.get(p, [])) or "-"
            side_effect = t["yes"] if node.get("side_effect") else t["no"]
            out.append(f"| `{nid}` | {node.get('description', '')} | {side_effect} | {guards} |")
        out.append("")
        for src, handler in error_edges(wf):
            out += [f"- {t['on_error_note'].format(nid=src, handler=handler)}"]
        if error_edges(wf):
            out.append("")
    for nid, node in wf["nodes"].items():
        if node["type"] == "function":
            continue
        out += [f"## {t['node_heading'].format(nid=nid, type=node['type'])}\n", node.get("description", ""), ""]
        if node.get("inputs"):
            out += [f"{t['inputs']}{', '.join(f'`{k}`' for k in node['inputs'])}", ""]
        if node["type"] == "llm":
            out += [t["instruction"], "", f"> {node['instruction']}", ""]
        else:
            out += [f"{t['ask']}{node['prompt']}", "", f"{t['options']}{', '.join(f'`{o}`' for o in node['options'])}", ""]
        field = route_field(node)
        if field:
            out += [t["routing"].format(field=field), ""]
        out += [t["output_schema"], "", _schema_block(effective_schema(node)), ""]
        if node.get("guards", {}).get("transform"):
            out += [t["transform_note"] + ", ".join(f"`{' '.join(c)}`" for c in node["guards"]["transform"]), ""]
    return "\n".join(out).rstrip() + "\n"


def render_evals(wf: dict) -> dict:
    adj = adjacency(wf)
    order, queue = [], [START]
    while queue:
        n = queue.pop(0)
        for m in adj.get(n, []):
            if m != END and m not in order:
                order.append(m)
                queue.append(m)
    initial = [k for k, s in wf["state"].items() if s.get("initial")]
    t = texts(wf)
    return {"skill_name": wf["name"], "evals": [
        {"id": 1, "prompt": t["eval_happy"].format(initial=", ".join(initial)), "expected_output": "TODO",
         "files": [], "expectations": ["TODO"],
         "trajectory": {"nodes": order, "match": "IN_ORDER"}, "final_state": {}},
        {"id": 2, "prompt": t["eval_block"], "expected_output": "TODO",
         "files": [], "expectations": ["TODO"],
         "trajectory": {"nodes": [], "match": "IN_ORDER"}, "final_state": {}},
        {"id": 3, "prompt": t["eval_loop"], "expected_output": "TODO",
         "files": [], "expectations": ["TODO"],
         "trajectory": {"nodes": [], "match": "EXACT"}, "final_state": {}},
    ]}


def cmd_scaffold(args) -> int:
    src = Path(args.workflow_file).resolve()
    wf = load_json(src)
    errors, _ = validate_workflow(wf)
    if errors:
        emit({"ok": False, "errors": errors})
        return EXIT_ERROR
    out = Path(args.out_dir).resolve()
    created: list[str] = []
    skipped: list[str] = []

    def put(rel: str, content: str | None = None, source: Path | None = None, executable: bool = False) -> None:
        target = out / rel
        if target.exists() and not args.force or (source and source.resolve() == target.resolve()):
            skipped.append(rel)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        if source:
            shutil.copyfile(source, target)
        else:
            target.write_text(content, encoding="utf-8")
        if executable:
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        created.append(rel)

    put("SKILL.md", render_skill_md(wf))
    put("workflow.json", source=src)
    put("scripts/flow.py", source=Path(__file__), executable=True)
    if wf.get("tool_policy", {}).get("rules"):
        put("hooks/tool_guard.py", source=Path(__file__).resolve().parent / "tool_guard.py", executable=True)
        put("tests/test_tool_guard.py", render_tool_guard_test(wf, texts(wf)))
    t = texts(wf)
    used_tests: set[str] = set()
    for job in _script_jobs(wf):
        node = wf["nodes"].get(job["node"], {})
        text = {"function": lambda: render_function_stub(job, node, t),
                "transform": lambda: render_transform_stub(job, t)}.get(job["kind"], lambda: render_guard_stub(job, t))()
        put(job["path"], text, executable=True)
        stem = Path(job["path"]).stem
        test_name = f"tests/test_{stem}.py" if stem not in used_tests else f"tests/test_{job['kind']}_{stem}.py"
        used_tests.add(stem)
        put(test_name, render_test_stub(job, node, t))
    put("evals/evals.json", json.dumps(render_evals(wf), ensure_ascii=False, indent=2) + "\n")
    emit({"ok": True, "out_dir": str(out), "created": created, "skipped": skipped})
    return EXIT_OK


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="flow.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    for name, helptext in (("validate", "static checks of a workflow.json"),
                           ("mermaid", "print a Mermaid flowchart")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("workflow_file")
    p = sub.add_parser("scaffold", help="generate a skill directory from a workflow.json")
    p.add_argument("workflow_file")
    p.add_argument("out_dir")
    p.add_argument("--force", action="store_true", help="overwrite existing files")

    runtime = argparse.ArgumentParser(add_help=False)
    runtime.add_argument("--workflow", default=str(Path(__file__).resolve().parent.parent / "workflow.json"),
                         help="workflow file (default: ../workflow.json next to this script)")
    runtime.add_argument("--run-dir", help="run directory (default: ./.flow-run/<workflow name>)")

    p = sub.add_parser("start", parents=[runtime], help="begin a run")
    p.add_argument("--input", action="append", metavar="KEY=VALUE|KEY=@FILE", help="initial state value")
    p.add_argument("--reset", action="store_true", help="discard an existing run directory")
    sub.add_parser("next", parents=[runtime], help="advance to the next llm/human task, or done")
    p = sub.add_parser("complete", parents=[runtime], help="submit the output of an awaiting node")
    p.add_argument("node")
    p.add_argument("--output", required=True, metavar="JSON|@FILE")
    sub.add_parser("status", parents=[runtime], help="show run status")
    sub.add_parser("trace", parents=[runtime], help="print trace.jsonl as a JSON array")
    p = sub.add_parser("report", parents=[runtime], help="visualize a run: flowchart, guard results, timeline")
    p.add_argument("--format", choices=("markdown", "html"), default="markdown")
    p.add_argument("--out", help="write the report to this file instead of stdout")
    p = sub.add_parser("check-trace", parents=[runtime], help="compare the trace with an expected trajectory")
    p.add_argument("--expected", required=True, help="expected.json: trajectory, match, final_status, final_state")
    return parser


COMMANDS = {"validate": cmd_validate, "mermaid": cmd_mermaid, "scaffold": cmd_scaffold, "start": cmd_start,
            "next": cmd_next, "complete": cmd_complete, "status": cmd_status, "trace": cmd_trace,
            "check-trace": cmd_check_trace, "report": cmd_report}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args)
    except FlowError as exc:
        emit({"status": "error", "reason": str(exc)})
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
