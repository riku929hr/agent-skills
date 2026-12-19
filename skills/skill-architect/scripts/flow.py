#!/usr/bin/env python3
"""flow.py - deterministic workflow runtime and design tooling for agent skills.

Emulates the graph Workflow runtime of Google ADK 2.x (nodes + routed edges,
START/END, DEFAULT route, fan-out/join, bounded loops, callbacks as guards,
trajectory evaluation) with the Python standard library only.

Design tooling:  validate | mermaid | scaffold
Runtime:         start | next | complete | status | trace | check-trace | report

The runtime, not the LLM, decides ordering, routing, loop bounds and guardrails.
It executes function nodes itself and only hands llm / human nodes to the caller.
All output is JSON on stdout (except `mermaid` and `report`). Exit codes:
0 ok, 1 usage/validation error, 2 output rejected, 3 blocked by guard, 4 failed.
"""
from __future__ import annotations

import argparse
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


def adjacency(wf: dict) -> dict[str, list[str]]:
    adj: dict[str, list[str]] = {n: [] for n in [START, *wf["nodes"]]}
    for e in wf["edges"]:
        if e["from"] in adj and e["to"] not in adj[e["from"]]:
            adj[e["from"]].append(e["to"])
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
    for key, kind in (("state", dict), ("nodes", dict), ("edges", list)):
        if not isinstance(wf.get(key), kind):
            errors.append(f"'{key}' must be {'an object' if kind is dict else 'a list'}")
    if errors:
        return errors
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
    guards = node.get("guards", {})
    if not isinstance(guards, dict):
        errors.append(f"{where}: guards must be an object with 'before' / 'after'")
    else:
        for phase, cmds in guards.items():
            if phase not in ("before", "after") or not (
                    isinstance(cmds, list) and all(_is_str_list(c) for c in cmds)):
                errors.append(f"{where}: guards.{phase} must be 'before'/'after' holding a list of commands")
    if node.get("side_effect") and kind != "function":
        errors.append(f"{where}: side_effect is only valid on function nodes")
    return errors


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


def _reachability_errors(wf: dict, adj: dict[str, list[str]]) -> list[str]:
    errors = []
    from_start = reachable(adj, START)
    for nid in wf["nodes"]:
        if nid not in from_start:
            errors.append(f"node '{nid}' is not reachable from START")
    reverse: dict[str, list[str]] = {n: [] for n in [*wf["nodes"], END]}
    for e in wf["edges"]:
        reverse[e["to"]].append(e["from"])
    to_end = reachable(reverse, END)
    for nid in wf["nodes"]:
        if nid not in to_end:
            errors.append(f"END is not reachable from node '{nid}'")
    return errors


def _cycle_errors(wf: dict) -> list[str]:
    errors = []
    edges = [(e["from"], e["to"], "route" in e) for e in wf["edges"] if e["from"] != START and e["to"] != END]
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
    for nid, node in wf["nodes"].items():
        if node.get("side_effect") and not node.get("guards", {}).get("before") and nid in seen:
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
        for i in range(len(wf["edges"])):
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
        """Run a node's guards for `phase`, trace each result, and return the first block reason."""
        node = self.wf["nodes"][nid]
        payload = {"node": nid, "phase": phase, "inputs": self.inputs_for(node)}
        if phase == "after":
            payload["output"] = output
        payload.update(state=self.state, caller_cwd=self.st["caller_cwd"])
        results = run_guards(node.get("guards", {}).get(phase, []), payload, self.base_dir,
                             child_env(self.st["caller_cwd"], self.dir))
        for r in results:
            if r["reason"]:
                self.trace("guard_blocked", nid, phase=phase, guard=r["guard"], duration_ms=r["duration_ms"],
                           reason=r["reason"])
                return r["reason"]
            self.trace("guard_passed", nid, phase=phase, guard=r["guard"], duration_ms=r["duration_ms"])
        return None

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
            self.fail(nid, error)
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
# report
# --------------------------------------------------------------------------

def run_overlay(wf: dict, events: list[dict], st: dict) -> dict:
    """Summarize a trace for render_mermaid: visits, guard results and taken edges per node."""
    overlay = {"visits": Counter(), "guards": {n: Counter() for n in wf["nodes"]}, "edges": Counter(),
               "stopped": st["node"] if st["status"] in ("blocked", "failed") else None}
    index_of = {id(e): i for i, e in enumerate(wf["edges"])}
    if events:
        overlay["edges"].update(index_of[id(e)] for e in select_edges(wf, START, None))
    for ev in events:
        if ev["event"] == "node_issued":
            overlay["visits"][ev["node"]] += 1
        elif ev["event"] in ("guard_passed", "guard_blocked"):
            overlay["guards"][ev["node"]][ev["event"].removeprefix("guard_")] += 1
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
        return f"{ev['phase']} guard {ev['guard']}" + (f": {ev['reason']}" if "reason" in ev else "")
    if kind == "output_rejected":
        return f"{'; '.join(ev['errors'])} (retries left: {ev['retries_left']})"
    return ev.get("reason", "")


def clock(ts: str) -> str:
    return datetime.fromisoformat(ts).strftime("%H:%M:%S.%f")[:-3]


def build_report(run: Run) -> dict:
    """Everything a report shows, as plain text: header pairs, Mermaid source and table rows."""
    events = read_trace(run)
    st = run.st
    status = st["status"]
    if status in ("blocked", "failed"):
        status += f" at {st['node']}: {st['reason']}" if st["node"] else f": {st['reason']}"
    return {
        "title": f"Run report: {run.wf['name']}",
        "header": [("Workflow", run.wf["name"]), ("Status", status), ("Started", events[0]["ts"]),
                   ("Last event", events[-1]["ts"]),
                   ("Steps", f"{sum(e['event'] == 'node_completed' for e in events)} nodes completed")],
        "mermaid": render_mermaid(run.wf, run_overlay(run.wf, events, st)),
        "guards": [[e["seq"], e["node"], e["phase"], e["guard"], e["event"].removeprefix("guard_"),
                    e["duration_ms"], e.get("reason", "")]
                   for e in events if e["event"] in ("guard_passed", "guard_blocked")],
        "timeline": [[e["seq"], clock(e["ts"]), e["event"], e.get("node", ""), event_detail(e)] for e in events],
    }


GUARD_COLUMNS = ["seq", "node", "phase", "guard", "result", "duration_ms", "reason"]
TIMELINE_COLUMNS = ["seq", "time", "event", "node", "detail"]


def _md_table(columns: list[str], rows: list[list]) -> str:
    def cell(value) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")
    return "\n".join([f"| {' | '.join(columns)} |", f"| {' | '.join('---' for _ in columns)} |",
                      *(f"| {' | '.join(cell(v) for v in row)} |" for row in rows)])


def render_report_markdown(report: dict) -> str:
    guards = _md_table(GUARD_COLUMNS, report["guards"]) if report["guards"] else "No guard ran."
    return "\n".join([
        f"# {report['title']}", "", *(f"- {k}: {v}" for k, v in report["header"]), "",
        "## Flow", "", "```mermaid", report["mermaid"], "```", "",
        "## Guards", "", guards, "",
        "## Timeline", "", _md_table(TIMELINE_COLUMNS, report["timeline"]), ""])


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
    guards = _html_table(GUARD_COLUMNS, report["guards"]) if report["guards"] else "<p>No guard ran.</p>"
    header = "".join(f"<li>{esc(k)}: {esc(v)}</li>" for k, v in report["header"])
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{esc(report['title'])}</title>
<style>
{REPORT_CSS}</style>
</head>
<body>
<h1>{esc(report['title'])}</h1>
<ul>{header}</ul>
<h2>Flow</h2>
<pre class="mermaid">
{esc(report['mermaid'])}
</pre>
<script type="module">import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs"; mermaid.initialize({{startOnLoad:true}});</script>
<h2>Guards</h2>
{guards}
<h2>Timeline</h2>
{_html_table(TIMELINE_COLUMNS, report['timeline'])}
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

RULES = """\
- Never skip, reorder, or invent nodes, and never decide routing yourself. The runtime does that.
- Never edit files in `.flow-run/` by hand, and never run function nodes or guards manually to fake a result.
- Never fabricate the output of a function node. They run inside `next`.
- Never answer a `human` task on the user's behalf.
- Keep `llm` outputs minimal: exactly the fields in `output_schema`, nothing extra.
- On `blocked` or `failed`, report to the user and stop."""


def command_script(cmd: list[str]) -> str | None:
    """Relative path of the .py file a command runs, if it is a local Python script."""
    candidates = cmd[1:] if cmd[0] in PYTHON_NAMES else cmd[:1]
    for arg in candidates:
        if arg.endswith(".py") and not Path(arg).is_absolute() and ".." not in Path(arg).parts:
            return arg
    return None


def _script_jobs(wf: dict) -> list[dict]:
    """Every local script the workflow needs, as dicts: path, kind (function|guard), node, desc."""
    jobs: dict[str, dict] = {}
    for nid, node in wf["nodes"].items():
        entries = []
        if node["type"] == "function":
            entries.append(("function", node["command"]))
        for phase in ("before", "after"):
            entries.extend(("guard", cmd) for cmd in node.get("guards", {}).get(phase, []))
        for kind, cmd in entries:
            path = command_script(cmd)
            if path and path not in jobs:
                jobs[path] = {"path": path, "kind": kind, "node": nid, "desc": node.get("description", "")}
    return list(jobs.values())


def render_function_stub(job: dict, node: dict) -> str:
    placeholder = repr(json.dumps(skeleton(node.get("output_schema", {})), ensure_ascii=False))
    return f'''#!/usr/bin/env python3
"""Function node `{job['node']}`: {job['desc']}

stdin:  JSON {{"node": ..., "inputs": {{...}}, "caller_cwd": "<absolute dir where the user started the run>"}}
        (cwd of this script is the workflow.json directory; env FLOW_CALLER_CWD and FLOW_RUN_DIR are also set)
stdout: JSON that matches the node's output_schema in workflow.json
Must be deterministic for the same inputs. A nonzero exit marks the node as failed.
"""
import json
import sys
from pathlib import Path

PLACEHOLDER = json.loads({placeholder})


def resolve(path: str, caller_cwd: str) -> Path:
    """Resolve a user-supplied relative path against where the user started the run."""
    return Path(caller_cwd) / path  # an absolute `path` stays absolute


def run(inputs: dict, caller_cwd: str):
    # TODO: implement the real logic and remove PLACEHOLDER.
    # e.g. repo = resolve(inputs["repo_path"], caller_cwd)
    return PLACEHOLDER


if __name__ == "__main__":
    request = json.load(sys.stdin)
    json.dump(run(request["inputs"], request["caller_cwd"]), sys.stdout)
'''


def render_guard_stub(job: dict) -> str:
    return f'''#!/usr/bin/env python3
"""Guard used by node `{job['node']}`.

stdin:  JSON {{"node", "phase": "before"|"after", "inputs", "output" (after only), "state", "caller_cwd"}}
        ("caller_cwd" is the absolute dir where the user started the run; resolve relative paths against it.
        The script's own cwd is the workflow.json directory.)
exit 0 = pass; nonzero = block, with the reason printed to stderr.
"""
import json
import sys


def check(request: dict):
    """Return a reason string to block, or None to pass."""
    # TODO: implement the guard. Fail closed: block when the input is missing or malformed.
    return None


if __name__ == "__main__":
    reason = check(json.load(sys.stdin))
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(1)
'''


def render_test_stub(job: dict, node: dict) -> str:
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
    pytest.fail("TODO: add real input/output cases for {job['node']}")
'''
    return head + f'''def test_passes_on_valid_input():
    pytest.fail("TODO: a valid payload must exit 0 ({job['path']})")


def test_blocks_on_invalid_input():
    pytest.fail("TODO: an invalid payload must exit nonzero with a reason on stderr ({job['path']})")
'''


def _schema_block(schema) -> str:
    return "```json\n" + json.dumps(schema, ensure_ascii=False, indent=2) + "\n```"


def render_skill_md(wf: dict) -> str:
    out = [f"---\nname: {wf['name']}\ndescription: TODO write a description that says what this skill does, "
           "when to use it, and the trigger phrases (include Japanese phrases if relevant).\n---\n",
           f"# {wf['name']}\n", "## Overview\n", wf.get("description") or "TODO", "",
           "This skill is a deterministic workflow (an ADK 2.x style graph). `scripts/flow.py` runs it; "
           "you only handle the `llm` and `human` nodes it hands you.\n",
           "## Workflow diagram\n", "```mermaid", render_mermaid(wf), "```\n",
           "## How to run\n", RUN_PROTOCOL.replace("{name}", wf["name"]), "",
           "## Rules\n", RULES, ""]
    functions = [(n, d) for n, d in wf["nodes"].items() if d["type"] == "function"]
    if functions:
        out += ["## Function nodes (run automatically, nothing to do)\n", "| Node | Purpose | Side effect | Guards |", "| --- | --- | --- | --- |"]
        for nid, node in functions:
            g = node.get("guards", {})
            guards = "; ".join(f"{p}: {' '.join(c)}" for p in ("before", "after") for c in g.get(p, [])) or "-"
            out.append(f"| `{nid}` | {node.get('description', '')} | {'yes' if node.get('side_effect') else 'no'} | {guards} |")
        out.append("")
    for nid, node in wf["nodes"].items():
        if node["type"] == "function":
            continue
        out += [f"## Node `{nid}` ({node['type']})\n", node.get("description", ""), ""]
        if node.get("inputs"):
            out += [f"Inputs: {', '.join(f'`{k}`' for k in node['inputs'])}", ""]
        if node["type"] == "llm":
            out += ["Instruction (the task from `next` carries the interpolated version):", "", f"> {node['instruction']}", ""]
        else:
            out += [f"Ask the user: {node['prompt']}", "", f"Options: {', '.join(f'`{o}`' for o in node['options'])}", ""]
        field = route_field(node)
        if field:
            out += [f"Routing is decided by the runtime from `{field}`.", ""]
        out += ["Output schema:", "", _schema_block(effective_schema(node)), ""]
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
    return {"skill_name": wf["name"], "evals": [
        {"id": 1, "prompt": f"TODO happy path. Provide: {', '.join(initial)}", "expected_output": "TODO",
         "files": [], "expectations": ["TODO"],
         "trajectory": {"nodes": order, "match": "IN_ORDER"}, "final_state": {}},
        {"id": 2, "prompt": "TODO guard block or human rejection", "expected_output": "TODO",
         "files": [], "expectations": ["TODO"],
         "trajectory": {"nodes": [], "match": "IN_ORDER"}, "final_state": {}},
        {"id": 3, "prompt": "TODO loop (revise) or edge case", "expected_output": "TODO",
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
    used_tests: set[str] = set()
    for job in _script_jobs(wf):
        node = wf["nodes"][job["node"]]
        text = render_function_stub(job, node) if job["kind"] == "function" else render_guard_stub(job)
        put(job["path"], text, executable=True)
        stem = Path(job["path"]).stem
        test_name = f"tests/test_{stem}.py" if stem not in used_tests else f"tests/test_{job['kind']}_{stem}.py"
        used_tests.add(stem)
        put(test_name, render_test_stub(job, node))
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
