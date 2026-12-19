# workflow.json specification

`workflow.json` is the single source of truth of a generated skill. It is JSON (not YAML) so that `flow.py` needs only the standard library. All commands in it are resolved relative to the directory that contains `workflow.json`, which is also the working directory of every function node and guard.

## Top level

```json
{
  "name": "release-notes",
  "description": "What the workflow does, in one sentence.",
  "state": { "<key>": { "description": "...", "initial": true, "schema": { } } },
  "nodes": { "<id>": { } },
  "edges": [ { "from": "START", "to": "<id>" } ]
}
```

| Field | Meaning |
| --- | --- |
| `name` | Skill name. Also the default run directory name: `./.flow-run/<name>` (relative to the cwd of `start`) |
| `description` | One sentence; copied into the generated `SKILL.md` overview |
| `lang` | Optional. `en` (default) or `ja`. Language of the text that `scaffold` and `report` generate (`SKILL.md` headings and rules, stub comments, report headings). Commands, JSON keys and status values stay in English. Your own `description`, `instruction` and `prompt` text is copied as written |
| `state` | Every key the workflow can read or write (the ADK session state) |
| `nodes` | Map of node id to node definition. Ids match `[A-Za-z][A-Za-z0-9_]*`; `START` and `END` are reserved |
| `edges` | Directed edges between nodes, `START`, and `END` |

## State

```json
"commits": {
  "description": "Commits since the previous release",
  "initial": false,
  "schema": { "type": "object", "required": ["count"], "properties": { "count": { "type": "integer" } } }
}
```

- `initial: true` keys are provided by the user at `start` (`--input key=value` or `key=@file.json`) and are all required. They are validated against `schema` if present.
- Every other key is written by exactly the node that names it as `output_key`.
- A node's `output_key` and every entry of `inputs` must be declared here.
- There are no `user:` / `app:` / `temp:` scopes. A run is one session. Anything that must persist across runs belongs in a file written by a function node.

## Node types

All nodes accept: `description`, `inputs`, `output_key`, `output_schema`, `route_by`, `max_visits`, `max_retries`, `join`, `guards`.

| Field | Applies to | Meaning |
| --- | --- | --- |
| `type` | all | `function`, `llm`, or `human` |
| `inputs` | all | State keys the node reads. The task or the command gets `{key: value}` for those present (a key written later in the flow can be absent on the first visit) |
| `output_key` | all; required for `llm` | State key that receives the node's output (ADK `output_key`) |
| `output_schema` | required for `llm`; optional for others | Schema the output must satisfy |
| `route_by` | required when the node has routed out-edges | Top-level field of the output that selects the route. Human nodes default to `choice` |
| `max_visits` | any; required on at least one node of each cycle | Maximum number of times the node may be activated. The activation that would exceed it ends the run with `failed` ("max_visits exceeded") |
| `max_retries` | `llm`, `human` | How many times an output may be rejected and resubmitted before `failed` (default 2: the third rejection fails the node) |
| `join` | any with 2+ incoming edges | Wait until all predecessors that are still active in this run have completed |
| `side_effect` | `function` only | The node changes the outside world. `validate` requires a before-guard, or a human node on every path to it |
| `guards` | all | `{"before": [cmd, ...], "after": [cmd, ...]}` where each `cmd` is a command list |

### function

```json
"check_versions": {
  "type": "function",
  "description": "Check that a breaking release bumps the major version.",
  "inputs": ["version", "commits", "classification"],
  "output_key": "version_check",
  "output_schema": { "type": "object", "required": ["ok"], "properties": { "ok": { "type": "boolean" } } },
  "command": ["python3", "scripts/check_versions.py"]
}
```

The runtime runs `command` itself. stdin is `{"node": "<id>", "inputs": {key: value}, "caller_cwd": "<abs path>"}`; stdout must be JSON. A nonzero exit, invalid JSON, or an `output_schema` violation sets the run to `failed`. `python3` / `python` is replaced by the interpreter running `flow.py`. A function node must be deterministic for the same inputs.

The command runs with cwd = the directory of `workflow.json`, so it cannot tell where the user invoked the skill. `caller_cwd` is the absolute cwd at the time `start` ran. It is stored in `status.json` (not in workflow state), so later `next` / `complete` calls from other directories see the same value. Resolve relative user paths (such as a `repo_path` input) against it. The same value is exported as env var `FLOW_CALLER_CWD`, and the run directory as `FLOW_RUN_DIR`.

### llm

```json
"classify": {
  "type": "llm",
  "description": "Decide whether any commit is a breaking change.",
  "inputs": ["commits", "version"],
  "output_key": "classification",
  "instruction": "Read the commits ({commits}) for release {version}. Set has_breaking to true only if ...",
  "output_schema": {
    "type": "object", "additionalProperties": false, "required": ["has_breaking", "summary"],
    "properties": { "has_breaking": { "type": "boolean" }, "summary": { "type": "string", "maxLength": 300 } }
  },
  "route_by": "has_breaking"
}
```

`{state_key}` in `instruction` is replaced with the value from state (strings raw, other values as JSON). Unknown braces are left as is. The runtime hands this node to Claude through `next`; Claude answers through `complete`. This is ADK's `LlmAgent` with `instruction`, `output_schema`, and `output_key`.

### human

```json
"confirm_publish": {
  "type": "human",
  "description": "The user decides whether the notes go out.",
  "inputs": ["draft", "version"],
  "output_key": "confirmation",
  "prompt": "Publish release {version}? Show the notes first.",
  "options": ["approve", "reject"]
}
```

The output is `{"choice": "<one of options>", "comment": "<optional string>"}`, validated automatically, and `route_by` defaults to `choice`. Claude must ask the user and record the user's own answer. This is ADK tool confirmation (`require_confirmation`) as a graph node.

## Edges and routing

```json
{"from": "START", "to": "gather"}
{"from": "classify", "to": "check_versions", "route": true}
{"from": "classify", "to": "draft", "route": [true, false]}
{"from": "review", "to": "publish", "route": "approve"}
{"from": "review", "to": "draft", "route": "DEFAULT"}
{"from": "publish", "to": "END"}
```

- An edge without `route` always fires when its source completes.
- A routed edge fires when the output's `route_by` field equals the route. JSON equality: `true` does not equal `1`. A list means "any of".
- `"route": "DEFAULT"` fires only if no other routed edge matched (ADK `DEFAULT_ROUTE`). Consequently a literal route value `"DEFAULT"` is not available.
- Several matching edges all fire: fan-out into parallel branches.
- If no edge fires at all, the run fails with "no outgoing edge matched". Add a `DEFAULT` edge when the route field has values you do not enumerate.
- Edges from `START` cannot be routed. `END` has no outgoing edges.
- Execution order among simultaneously ready nodes follows the order of `nodes` in the file.

### Joins

A `join` node runs when every predecessor that is still active has completed. A predecessor is "still active" if it, or a node that can reach it, is ready or awaiting. A branch that was never activated (its route did not match) does not block the join. The join's arrivals reset every time it runs, so in a loop that re-enters only one branch the join does not wait for the other.

### Loops

A loop is a back-edge. `validate` requires, for every cycle:

1. at least one routed edge, so the loop can exit (ADK: a cycle must contain a conditional edge), and
2. at least one node with `max_visits` (ADK does not bound loops itself; this runtime does).

## Guards

`guards.before` run before a node executes or is issued; `guards.after` run after its output exists. A guard is a command list, run with stdin:

```json
{"node": "publish", "phase": "before", "inputs": {}, "output": null, "state": {}, "caller_cwd": "/abs/path"}
```

`output` is present for `after` only. `caller_cwd` and the env vars `FLOW_CALLER_CWD` / `FLOW_RUN_DIR` are the same as for function nodes (guards run with cwd = the `workflow.json` directory). Exit 0 passes; any nonzero exit blocks, with stderr as the reason. A guard that cannot start (missing script, timeout) also blocks (fail closed).

| Guard phase | Node type | On block |
| --- | --- | --- |
| before | any | run `blocked`, reason reported, nothing executed |
| after | `llm`, `human` | output `rejected` with the reason; the caller may retry up to `max_retries` |
| after | `function` | run `blocked` |

See `guardrails.md` for when to use which.

## Schema subset

`output_schema` and state `schema` support exactly: `type` (`object`, `array`, `string`, `number`, `integer`, `boolean`, `null`, or a list of these), `properties`, `required`, `enum`, `items`, `additionalProperties` (boolean), `minLength`, `maxLength`, `minimum`, `maximum`, `minItems`, `maxItems`, plus `description` and `title`. Any other keyword is a `validate` error rather than being silently ignored. Booleans are not integers or numbers.

For routing fields, prefer `{"enum": [...]}` or `{"type": "boolean"}`. `validate` then checks that every route is a legal value, and warns about legal values with no edge.

## Run directory

`start` creates `./.flow-run/<name>/` (or `--run-dir`). To keep runs out of the caller's git repo, `start` also writes `.flow-run/.gitignore` containing `*` in the default location, or `<run dir>/.gitignore` when `--run-dir` is given. An existing `.gitignore` is never overwritten.

| File | Content |
| --- | --- |
| `state.json` | Current state |
| `status.json` | Runtime status: `caller_cwd`, ready and awaiting nodes, visit and retry counters, join arrivals |
| `trace.jsonl` | One event per line: `start`, `node_issued`, `node_completed`, `output_rejected`, `guard_passed`, `guard_blocked`, `routed`, `failed`, `done`. Fields `seq`, `ts` (ISO 8601, millisecond precision), `event`, `node`, plus event details |

Event details:

| Event | Extra fields |
| --- | --- |
| `guard_passed` | `phase` (`before` or `after`), `guard` (script path, or the joined command), `duration_ms` |
| `guard_blocked` | `phase`, `guard`, `duration_ms`, `reason`. An after-guard that rejects an llm output also records this, then `output_rejected` |
| `node_completed` | `output_key`, and `duration_ms` for function nodes |
| `routed` | `route` (the routing value), `targets` |

Never edit these by hand. `check-trace` reads the `node_completed` events as the trajectory. `flow.py report` renders the trace as a flowchart, a Guards table and a timeline.

## Complete example

`assets/examples/release-notes/workflow.json` contains: a function node, an llm node routing on a boolean, a parallel branch (`draft_notes` and `check_versions`), a join (`review`), a bounded revise loop (`max_visits: 3`), an after-guard on an llm node, a human gate, and a side-effect function node with a before-guard.

```mermaid
flowchart TD
    START((START)) --> gather_commits --> classify(["classify"])
    classify -->|"true, false"| draft_notes(["draft_notes (max 3)"])
    classify -->|"true"| check_versions["check_versions"]
    draft_notes --> review(["review (join)"])
    check_versions --> review
    review -->|"approve"| confirm_publish{{"confirm_publish"}}
    review -->|"revise"| draft_notes
    confirm_publish -->|"approve"| publish["publish (side effect, guarded)"]
    confirm_publish -->|"reject"| END((END))
    publish --> END
```

A minimal two-node workflow:

```json
{
  "name": "lint-and-summarize",
  "description": "Run the linter, then have Claude summarize the findings.",
  "state": {
    "path": {"initial": true, "schema": {"type": "string"}},
    "findings": {"schema": {"type": "object"}},
    "summary": {"schema": {"type": "object"}}
  },
  "nodes": {
    "lint": {"type": "function", "inputs": ["path"], "output_key": "findings", "command": ["python3", "scripts/lint.py"]},
    "summarize": {
      "type": "llm", "inputs": ["findings"], "output_key": "summary",
      "instruction": "Summarize the findings ({findings}) in at most three sentences.",
      "output_schema": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string", "maxLength": 500}}}
    }
  },
  "edges": [
    {"from": "START", "to": "lint"},
    {"from": "lint", "to": "summarize"},
    {"from": "summarize", "to": "END"}
  ]
}
```

## What `validate` checks

Errors (exit 1): malformed fields (including a `lang` other than `en` / `ja`); reserved ids; edge endpoints that do not exist; START without out-edges; nodes unreachable from START; nodes from which END is unreachable; cycles without a routed edge or without a `max_visits` node; routed out-edges without `route_by`; routes outside a declared enum or boolean; missing `instruction` / `output_key` / `output_schema` (llm), `command` (function), `prompt` / `options` (human); undeclared state keys; inputs never written before the node on any path; `side_effect` nodes without a before-guard or a human gate; joins with fewer than two incoming edges.

Warnings: enum values with no edge and no `DEFAULT`; routing on a field without an `output_schema`; text that references a state key missing from `inputs`; missing `description`.
