# Guardrail patterns

A guardrail is enforcement the LLM cannot talk its way around. An `instruction` is advice; a guard, a schema, a loop bound, or a human node is enforcement. Design rule: **every risk in the brief maps to at least one enforced mechanism below.**

## Choosing a guardrail

| Risk | Mechanism | Where | ADK analogue |
| --- | --- | --- | --- |
| The LLM returns malformed or out-of-range output | `output_schema` (enum, bounds, `additionalProperties: false`) | llm node | `output_schema` |
| The output is well formed but semantically wrong (placeholder text, banned content, missing item) | after-guard that inspects the output | llm node | `after_model_callback` / `after_agent_callback` |
| An action must not run in the current state (bad input, failed prior check, missing approval) | before-guard | any node | `before_tool_callback` / `before_agent_callback` returning a value to short-circuit |
| An irreversible or external action (send, publish, deploy, delete, pay) | human node before it, plus a before-guard that re-checks the approval | function node with `side_effect: true` | `FunctionTool(require_confirmation=True)` |
| The intent is ambiguous or only the user can decide | human node | graph | Human input node |
| A loop could run forever | `max_visits` on a node in the cycle, a routed exit edge | cycle | Graph loops are not bounded by ADK; the runtime adds the bound |
| The LLM keeps producing invalid output | `max_retries`, then `failed` | llm node | (no direct analogue) |
| The LLM skips or reorders steps | The runtime owns ordering; Claude cannot choose the next node | whole flow | Workflow Runtime |
| The LLM invents a function result | The runtime executes function nodes; Claude never sees a way to supply their output | function nodes | Code function nodes |
| The output is right in substance but needs deterministic normalization (surrounding whitespace, key order, known secret patterns) | `guards.transform` on the node; runs after the schema check and before the after-guards; the output is re-validated | any node with an output | Value-returning callback (restricted; see `adk-mapping.md`) |
| A rule applies to every node (secrets, path allow-list, audit) | `guards_all` in `workflow.json`; it runs before each node's own guards | all nodes | Plugins (global callbacks) |
| The text handed to Claude must be inspected or stopped before it is issued (injected state, forbidden content) | before-guard on the llm / human node; the payload carries the interpolated `instruction` / `prompt` | llm / human node | `before_model_callback` (approximation: Claude is the caller, so this inspects the task, not a model call) |
| Claude calls a tool or MCP server itself during an llm node (Write, Bash, `mcp__*`) | `tool_policy.rules` + the generated PreToolUse hook (enforced, exit 2 blocks the call); deny a tool outright with `disallowed_tools` | llm / human node | `before_tool_callback` for tools the model calls |
| A function step may fail and cleanup or notification is required | `on_error` on the function node routing to a handler function node (reads `last_error`, then edges to `END`); guard blocks are never routed | function node | `on_tool_error` (function nodes only) |
| An unexpected route value | `DEFAULT` edge, or enum + `validate` checks | edges | `DEFAULT_ROUTE` |

## Guard protocol

A guard is any command, usually a Python script, listed under `guards.before` or `guards.after` (a `guards.transform` command uses the same stdin payload with `"phase": "transform"` but must print `{"output": ...}`; see below):

- stdin: `{"node": "<id>", "phase": "before"|"after", "inputs": {...}, "output": ..., "state": {...}, "caller_cwd": "<abs path>"}` (`output` for `after` only; before-guards on an llm node also get `instruction`, on a human node `prompt`, both interpolated)
- `caller_cwd` is the absolute cwd where the user ran `start`; the script itself runs with cwd = the `workflow.json` directory, so resolve relative paths against `caller_cwd`. The env vars `FLOW_CALLER_CWD` and `FLOW_RUN_DIR` carry the same information
- exit 0: pass
- nonzero exit: block, and stderr is the reason shown to the caller

Outcomes:

| Phase | Node type | Result |
| --- | --- | --- |
| before | any | `blocked` (run stops; nothing ran) |
| after | llm / human | `rejected`; Claude sees the reason and may resubmit, up to `max_retries` |
| after | function | `blocked` |

Guards run in order: `guards_all` first, then the node's own; the first failure wins. Write the reason so that Claude (for llm after-guards) or the user can act on it: say what is wrong and what to change.

## Writing good guards

- **Fail closed.** Missing field, malformed input, and script crashes must block, never pass. The runtime already blocks when a guard cannot start; make the script do the same for bad input.
- **Be deterministic and fast.** No network, no clocks, no randomness unless that is the point.
- **Check facts in code, not opinions.** A guard that asks an LLM "is this safe?" is another judgment node, not a guardrail.
- **One concern per guard.** Small guards are easy to unit test and to name in the design review.
- **Re-check approvals.** The before-guard of a side-effect node should verify the human node's recorded choice from `inputs`, even though the graph already routes through it. This is defense in depth against a future edge change.
- **Prefer the narrowest place.** A schema bound beats an after-guard; a before-guard on the dangerous node beats a check three nodes earlier.

## Patterns

### Gate an irreversible action

```
... -> confirm (human: approve/reject) -approve-> act (function, side_effect, before-guard) -> END
                                        -reject--> END
```

`act`'s before-guard receives `confirmation` and any prior check results in `inputs` and blocks unless the human approved and the checks passed. `validate` rejects a `side_effect` node that has neither the before-guard nor a human node on every path to it.

### Normalize an output (`guards.transform`)

Use a transform for changes a script can make with no judgment: trimming, canonicalizing (key order, casing of an enum-like field, date format), redacting secret patterns you can name by regex. Do not use it to repair semantically wrong LLM output: that stays an after-guard that rejects, so the model retries. A transform never overrides a failing guard, since after-guards run on the transformed output.

```json
"guards": {"transform": [["python3", "scripts/redact_secrets.py"]], "after": [["python3", "scripts/no_placeholders.py"]]}
```

The script reads the after-guard payload and prints `{"output": <new output>}`. It fails closed (nonzero exit, bad JSON, or no `output` key rejects an llm/human output and blocks a function node), and the result must still match `output_schema`. The trace records only hashes of the output before and after each transform. Honest limits: redaction by pattern misses secrets it does not name, and a transform changes what the model wrote, so keep each one small and test it (including the no-op case).

### Constrain an llm node's output

Use the smallest schema that works:

```json
"output_schema": {
  "type": "object", "additionalProperties": false, "required": ["verdict", "feedback"],
  "properties": {"verdict": {"enum": ["approve", "revise"]}, "feedback": {"type": "string", "maxLength": 500}}
}
```

Add an after-guard for rules a schema cannot express (no placeholders, every input item mentioned, length relative to the input).

### Bounded revise loop

```
draft (max_visits: 3) -> review -revise-> draft
                                -approve-> next
```

Decide what happens when the bound is hit. By default the run ends `failed` with "max_visits exceeded" and the caller reports it to the user. If you want a graceful exit instead (for example hand the best draft to a human), route through a counter in a function node and let it emit an `exhausted` route before `max_visits` triggers.

### Validate input before spending effort

First function node validates the user's initial inputs (existence, format, permissions) and routes on `ok`; the failure branch goes to `END` with an explanatory output. This keeps llm nodes from running on bad input.

### Parallel checks, then join

Run independent function checks (lint, tests, version check) in parallel with the drafting node and let a `join` node consume all results. Fan-out is implicit: two edges that match the same route.

### Read-only first

Order the graph so that read-only and reversible steps come first, and the single irreversible step is last and gated. If a side effect has to be undone on failure, add an explicit rollback function node on the failure branch rather than relying on Claude to remember it.

## Review checklist

Before presenting a design to the user, check:

- [ ] Every risk from the brief maps to a mechanism in the table above.
- [ ] Every `side_effect` node has a before-guard, and an irreversible one also has a human node.
- [ ] Every cycle has a routed exit and a `max_visits`.
- [ ] Every routing field is an enum or a boolean.
- [ ] Every llm node has `additionalProperties: false` and bounded strings.
- [ ] Every guard fails closed, and each has a unit test for the block case.
- [ ] No important rule lives only in an `instruction`.

## Limits of `tool_policy`

- Scope is the session: once the skill has been invoked, its frontmatter hooks stay active for the rest of the session, not only during the run. The generated `tool_guard.py` therefore passes (exit 0) whenever no run is active (none started, done, blocked, failed).
- Subagents are not covered: tool calls made by a subagent did not trigger the hook (Claude Code 2.1.353, one observation).
- Run state is reachable by the agent: `tool_guard.py` has built-in denies for Write/Edit/NotebookEdit into `.flow-run` and Bash commands that mention `.flow-run` without calling `flow.py`, plus a fail-closed marker (`.flow-run/.flow-active-<name>`, active run but missing `status.json` => deny). These are best-effort: a determined agent can evade the Bash heuristic with shell obfuscation or by running a script that edits the files, and the marker lives where the agent can also reach it. They raise the cost of accidental or naive bypass; they are not a security boundary. The real boundary is the user's own Claude Code permission rules.
- Recommendation: for irreversible actions rely on guards, a human node and the user's own permission rules (for example `deny` rules on `.flow-run/**` and on the dangerous tools), not on `tool_policy` alone.
- The hook matcher decides which tools the hook sees at all. By default `scaffold` derives it from the rules (plus `Write|Edit|MultiEdit|NotebookEdit|Bash` for the protection above); a custom `hooks.matcher` is always widened with those built-in tools because the `.flow-run` protection must be installed, so it can add coverage but never remove it, and one that still misses a rule's tool makes `validate` fail, and regex rules it cannot verify give a warning.
- `path_regex` is checked against all string fields of `tool_input` (`file_path`, `notebook_path`, `path`, `url`, `command`, `pattern`, other top-level strings); with no string at all the rule fails closed. It is still a regex over text, not a parse of what the tool will do.
- If Claude never starts a run, the hook enforces nothing. The runtime protocol, not the hook, is what makes Claude start one.
- Without `onFailure: block` a missing, crashing or timed-out hook fails open. `scaffold` always emits it. Verified on 2.1.353: with it, a missing script, exit 1, exit 127 and a timeout all fail closed; without it, all four fail open.
- `${CLAUDE_PLUGIN_ROOT}` expanding to the skill directory in a standalone skill is undocumented behavior (`${CLAUDE_SKILL_DIR}` does not expand in hook commands). Re-check after Claude Code upgrades.
- `disallowed-tools` applies while the skill is active; `allowed-tools` only pre-approves. On 2.1.353 `disallowed-tools` denied the tool while the skill was active but did not persist to a separate later invocation.
- Verified on Claude Code 2.1.353 (standalone skill, `claude -p`, one real MCP server): PreToolUse fires for `mcp__<server>__<tool>`; a deny rule with the matcher `mcp__.*` blocks the call (exit 2, shown to the model as an error); editing a rule in the skill's `workflow.json` took effect on the next run without re-scaffolding, because `tool_guard.py` reads `workflow.json` at run time.
- Untested: subagent calls (not covered in 1 observed run), interactive mode, behavior after context compaction, and other Claude Code versions.

### Cleanup on failure (`on_error`)

```
fetch (function, on_error: cleanup) -> process -> END
cleanup (function, inputs: [last_error]) -> END
```

If `fetch` fails (cannot run, nonzero exit, bad JSON, schema violation), the runtime stores `{"node", "reason"}` in `last_error` and runs `cleanup`, which can notify, remove partial output, and end with a routed status. Guards stay out of this path: a guard block is enforcement and always ends the run `blocked`. `on_error` exists only on function nodes; an llm node's bad output is handled by `max_retries`. A failing handler ends the run `failed` (no chaining).

### LLM-as-judge

```
draft (llm, max_visits: 3) -> judge (llm, route_by: verdict) -pass-> next
                                                             -fail-> draft
```

- `judge` is a separate llm node, never the author of the draft. Its `output_schema` is `{verdict: enum pass|fail, reasons: string}` with `route_by: "verdict"`; the routed edges send `pass` forward and `fail` back to `draft`.
- The verdict must be an enum so that `validate` can check the routes and the runtime can route on it. Free-text judgments cannot be routed.
- Bound the loop with `max_visits` on the draft (and make `reasons` an input of `draft` so the revision can use them). When the bound is hit the run ends `failed` instead of looping forever.
- A judge is advice-grade: it is another LLM and can be wrong or flattered. It never replaces a guard or a human gate before an irreversible action. Put the deterministic checks in guards, and keep a human node plus a before-guard in front of any `side_effect` node.
- See `assets/examples/judge-loop/`.
