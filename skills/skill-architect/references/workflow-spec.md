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
| `guards` | all | `{"before": [cmd, ...], "after": [cmd, ...], "transform": [cmd, ...]}` where each `cmd` is a command list. `transform` is node-level only (not in `guards_all`) |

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

#### `guards.transform`

An optional `"transform": [cmd, ...]` under a node's `guards` (any node that produces an output) normalizes the output deterministically. Order of events when an output arrives (llm/human via `complete`, function after it runs): `output_schema` check -> transforms in order -> re-validation against `output_schema` -> `guards_all.after` and the node's `after` guards -> write to state.

- Each transform gets the after-guard payload with `"phase": "transform"` (`node`, `inputs`, `output`, `state`, `caller_cwd`; `output` is the result of the previous transform) and must exit 0 and print `{"output": <new output>}`. That value replaces the output for the next transform.
- Fail closed: a nonzero exit, a timeout, stdout that is not JSON, or JSON without an `output` key is handled like a failing after-guard: `rejected` on llm/human nodes (counts against `max_retries`), `blocked` on function nodes. A transformed output that no longer satisfies `output_schema` is rejected on llm/human nodes and ends a function node `failed`.
- After-guards see the transformed output, and the transformed output is what lands in state and drives routing. A transform never overrides a failing guard: if an after-guard rejects, the node is rejected or blocked as usual.
- Transform failures on a function node are not routed by `on_error` (they are enforcement, like guard blocks).
- Trace: one `output_transformed` event per transform with `node`, `guard`, `duration_ms`, `changed` and `before_sha256` / `after_sha256` (sha256 of the canonical JSON: sorted keys, compact separators). Content is never traced. `report` lists transforms in the Guards table with phase `transform`.
- Not available in `guards_all`, and `before` / `after` guards keep ignoring stdout.

#### `on_error`

An optional `"on_error": "<node-id>"` on a function node routes a failure to a handler instead of ending the run `failed`. It applies when the command cannot run, exits nonzero, prints invalid JSON, or violates `output_schema`. The runtime then writes `{"node": "<failing id>", "reason": "<text>"}` into state key `last_error`, traces `error_routed` (node, handler, reason), and activates the handler. The failing node's normal out-edges are not activated, and its `output_key` is not written.

- `last_error` must be declared in `state` whenever any `on_error` exists. The handler lists it in `inputs` to read it.
- The handler must be a `function` node (not the failing node, no `join`) and is otherwise a normal node: give it edges to `END` or elsewhere. `validate` treats `on_error` as an edge from the node to the handler, so the handler counts as reachable and a cycle through it still needs a routed edge and a `max_visits` node.
- Guard blocks are not routed. A before-guard or after-guard block still ends the run `blocked`, because guards are enforcement. Only function failures are routed. `on_error` is rejected on llm and human nodes.
- No chaining: if the handler itself fails, the run ends `failed`. `validate` rejects a handler that has its own `on_error`.
- If other parallel branches are still active when the error is routed, they keep running.
- Pattern: notify or clean up, then end with a routed status, for example `gather --on_error--> cleanup -> END`, where `cleanup` reads `last_error` and reports it.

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

`output` is present for `after` only. For `before` guards two more keys carry the text Claude is about to see, so a guard can inspect or stop it before it is handed out: `instruction` on `llm` nodes and `prompt` on `human` nodes, both already interpolated with the current state (the same text `next` returns in the task). The keys that existed before (`node`, `phase`, `inputs`, `output`, `state`, `caller_cwd`) are unchanged. `caller_cwd` and the env vars `FLOW_CALLER_CWD` / `FLOW_RUN_DIR` are the same as for function nodes (guards run with cwd = the `workflow.json` directory). Exit 0 passes; any nonzero exit blocks, with stderr as the reason. A guard that cannot start (missing script, timeout) also blocks (fail closed).

| Guard phase | Node type | On block |
| --- | --- | --- |
| before | any | run `blocked`, reason reported, nothing executed |
| after | `llm`, `human` | output `rejected` with the reason; the caller may retry up to `max_retries` |
| after | `function` | run `blocked` |

### Global guards (`guards_all`)

An optional top-level `guards_all` has the same shape as a node's `guards`: `{"before": [cmd, ...], "after": [cmd, ...]}`. It applies to every node (the ADK Plugins analogue). For each phase the runtime runs `guards_all` first, then the node's own guards, in order; the first failure stops the chain and blocks (or rejects) exactly as a node guard would. The payload is the same as for node guards. `validate` rejects a `guards_all` that is not an object, has keys other than `before` / `after`, or holds anything but non-empty string lists. A non-empty `guards_all.before` satisfies the rule that a `side_effect` node needs a before-guard.

Every `guard_passed` / `guard_blocked` event carries `scope`: `global` for `guards_all`, `node` for the node's own guards. `report` marks global guards in the Guards table with `[global]` (`[全体]` for `lang: ja`) in front of the guard name.

See `guardrails.md` for when to use which.

### Tool policy (`tool_policy`)

Optional top-level object that restricts the tools Claude itself calls (Write, Bash, MCP tools, ...). Guards cannot see those calls; this can.

```json
"tool_policy": {
  "disallowed_tools": ["WebFetch"],
  "allowed_tools": ["Read"],
  "hooks": { "matcher": "mcp__.*" },
  "rules": [
    { "node": "draft_email", "tools": "mcp__.*", "action": "deny", "reason": "No MCP while drafting" },
    { "node": "*", "tools": "Bash", "path_regex": "rm\\s+-rf", "action": "deny", "reason": "No rm -rf" }
  ]
}
```

- `disallowed_tools` / `allowed_tools`: lists of strings; an empty list is valid and the same as omitting the key (no frontmatter key emitted). Emitted by `scaffold` as the `disallowed-tools` / `allowed-tools` frontmatter lists of the generated `SKILL.md`. `disallowed-tools` denies the tool while the skill is active; `allowed-tools` only pre-approves (no enforcement).
- `hooks.matcher`: matcher of the PreToolUse hook entry. When omitted, `scaffold` derives it as the union of the built-in tools `Write|Edit|MultiEdit|NotebookEdit|Bash` (needed by the `.flow-run` protection below) and every rule's `tools` (literal names flattened, other regexes wrapped as `(?:...)`, deduplicated), e.g. `Write|Edit|MultiEdit|NotebookEdit|Bash|(?:mcp__.*)`. A rule can therefore never be unreachable. When set, it is combined with the built-in tools instead of replacing them, because the `.flow-run` protection must always be installed: the built-in names come first, then the custom matcher (an exact-alternatives matcher is flattened into names, any other regex is wrapped as `(?:...)`, duplicates are dropped; `""` or `"*"` stays `*`). A custom matcher can therefore only widen coverage, never narrow it, and one that omits the built-ins is not an error. `validate` checks rule coverage against this final combined matcher using Claude Code's matcher semantics (only letters/digits/`_`/`-`/space/`,`/`|` => exact-match alternatives; anything else => unanchored regex search): a rule whose `tools` is a plain `A|B` list of names not matched by it is an error; a regex-style `tools` that is not literally one of the alternatives gets a warning (coverage cannot be proven). The hook command is `python3 "${CLAUDE_PLUGIN_ROOT}/hooks/tool_guard.py"`, `timeout: 10`, `onFailure: block` (without it a crashing hook fails open).
- `rules` (only emitted/enforced when present): `node` is `"*"` or an `llm` / `human` node id; the rule applies when that node is in the run's `awaiting` list. `tools` is a regex matched with `re.fullmatch` on the tool name. `action` is `deny` only; `reason` is printed to stderr and shown to Claude. Optional `path_regex` is matched with `re.search` against every string candidate of `tool_input`: `file_path`, `notebook_path`, `path`, `url`, `command`, `pattern`, then any other top-level string value; the rule applies if any candidate matches. If `tool_input` yields no string candidate (or is not an object), the rule is applied (fail closed).
- `scripts/tool_guard.py` is copied to `<skill>/hooks/tool_guard.py` together with `tests/test_tool_guard.py`. At run time it finds the run via `$FLOW_RUN_DIR`, else `<CLAUDE_PROJECT_DIR or hook cwd>/.flow-run/<name>/status.json`. No run, or status other than `running` / `awaiting` (done, blocked, failed): exit 0. Active run with unreadable `status.json` or `workflow.json`: exit 2 (fail closed). A matching deny rule: exit 2.
- Built-in protection of run state (active whenever the rules exist and a `.flow-run` directory exists, whatever the run status; skipped when there is no `.flow-run` at all): Write/Edit/MultiEdit/NotebookEdit whose target is inside this workflow's `.flow-run` files are denied, and a Bash command is denied when a shell segment mentions `.flow-run` without invoking `python3 .../flow.py`. This is a best-effort heuristic; shell obfuscation (`$'\x2e'flow-run`, variables, globbing, scripts that write the files) evades it. `flow.py` also keeps a marker `.flow-run/.flow-active-<name>` while a run is `running` / `awaiting` (removed on done/failed/blocked); marker present but `status.json` missing => exit 2 (fail closed against deleting run state). The marker sits where the agent can reach it too, so this raises the cost of accidental or naive bypass; it is not a security boundary (see `guardrails.md`).
- Limits: the hook is session-wide once the skill was invoked, does not cover subagents, and `${CLAUDE_PLUGIN_ROOT}` expanding in a standalone skill is undocumented (verified on Claude Code 2.1.353). See `guardrails.md`.
- `validate` rejects a non-object `tool_policy`, unknown keys, non-string lists, regexes that do not compile, a `node` that is not `"*"` or an existing llm/human node, an `action` other than `deny`, and a missing `reason`, and (custom `hooks.matcher` only) a rule whose literal tool names the matcher cannot match.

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
| `guard_passed` | `phase` (`before` or `after`), `scope` (`global` or `node`), `guard` (script path, or the joined command), `duration_ms` |
| `guard_blocked` | `phase`, `scope`, `guard`, `duration_ms`, `reason`. An after-guard that rejects an llm output also records this, then `output_rejected` |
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

Errors (exit 1): malformed fields (including a `lang` other than `en` / `ja`); reserved ids; edge endpoints that do not exist; START without out-edges; nodes unreachable from START; nodes from which END is unreachable; cycles without a routed edge or without a `max_visits` node; routed out-edges without `route_by`; routes outside a declared enum or boolean; missing `instruction` / `output_key` / `output_schema` (llm), `command` (function), `prompt` / `options` (human); undeclared state keys; inputs never written before the node on any path; `side_effect` nodes without a before-guard or a human gate; joins with fewer than two incoming edges; a malformed `tool_policy` (see above); a malformed `guards` (phases other than `before` / `after` / `transform` on a node, `before` / `after` only in `guards_all`, or a non-list of commands); a malformed `on_error` (not on a function node, handler missing, not a function, the node itself, a join, itself carrying `on_error`, or `last_error` not declared in state).

Warnings: enum values with no edge and no `DEFAULT`; routing on a field without an `output_schema`; text that references a state key missing from `inputs`; missing `description`.
