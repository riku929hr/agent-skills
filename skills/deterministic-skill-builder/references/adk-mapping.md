# Mapping Google ADK 2.x concepts to the generated skill

ADK is used as a **design method** only. Nothing here installs ADK, calls Gemini, or needs an API key. This project contains no ADK code, is not API-compatible with ADK, and is not affiliated with or endorsed by Google. The generated skill emulates the parts of ADK 2.x that make behavior predictable, using `scripts/flow.py` (Python standard library) and Claude as the only model.

## Why this method

A plain skill is a prose procedure that the LLM follows. For complex or high-stakes tasks that fails in predictable ways: steps skipped or reordered, loops that do not end, guardrails ignored, results invented. ADK 2.x separates what code decides (graph structure, routing, callbacks, evaluation) from what the model decides (the work inside LLM nodes). Moving ordering, routing, bounds, and checks into a runtime makes the behavior deterministic and therefore testable.

## Concept table

| ADK 2.x concept | Generated-skill component | Rationale |
| --- | --- | --- |
| Graph-based `Workflow` (nodes and edges) | `workflow.json` and the `flow.py` runtime | The flow is data that can be validated, drawn, and replayed, not prose |
| Node kinds: agents, tools, human input, code functions | `type`: `llm`, `function`, `human` | Three kinds are enough: judgment, code, and a person |
| `START` keyword | Edges from `"START"` | Fixed entry point |
| Node emits `Event(route=...)`; edge maps route values to targets | Node output field named by `route_by`; edge `route` | The route is computed from a small structured value, not from prose |
| `DEFAULT_ROUTE` | `"route": "DEFAULT"` | Fallback so an unexpected value cannot strand the run |
| Route values may be str, int, bool; a list dispatches to several branches | `route` may be any JSON scalar, or a list meaning "any of"; several matching edges fan out | Same semantics |
| Fan-out and join | Parallel branches; node with `join: true` | Independent work runs side by side, a join waits for the active branches |
| Loops are back-edges; a cycle needs a routed edge; loops are not bounded automatically | `validate` requires a routed edge and a `max_visits` node in every cycle; the runtime enforces `max_visits` | ADK leaves bounding to the author, so the design tool and runtime make it mandatory |
| `SequentialAgent`, `ParallelAgent`, `LoopAgent` (deprecated in favor of graph workflows) | Not used. Sequence, parallel, and loop are all expressed as graph edges | Follow the current ADK direction |
| `LlmAgent.instruction` with `{state_key}` injection | `instruction` / `prompt` with `{state_key}` interpolation | Same templating from state |
| `LlmAgent.output_schema` | `output_schema` (JSON-schema subset), validated on `complete` | Structured output is the contract that makes routing safe |
| `LlmAgent.output_key` | `output_key` | Final output is saved to state under a key |
| `LlmAgent.tools` / `FunctionTool` | `function` nodes executed by the runtime | Deterministic work is code that the runtime calls, so the LLM cannot skip or fake it |
| Session state; prefixes `user:`, `app:`, `temp:` | `state` declared in `workflow.json`, kept in `state.json` of the run | One run is one session; cross-run persistence is a function node writing files |
| State written via `output_key`, `context.state`, `state_delta` | Written only by `finish_node` through `output_key` | Single writer per key keeps data flow checkable (`validate` checks inputs are written before use) |
| `before_agent_callback`, `before_tool_callback` | `guards.before` | Returning a value short-circuits in ADK; here a nonzero exit blocks the node |
| `before_tool_callback` for tools the model calls itself | `tool_policy` rules enforced by a PreToolUse hook (`hooks/tool_guard.py`) | Closest analogue for Claude's own Write / Bash / MCP calls; exit 2 blocks the call. Session-wide, no subagent coverage; also guards `.flow-run` best-effort (see `guardrails.md`) |
| `after_agent_callback`, `after_model_callback`, `after_tool_callback` | `guards.after` | Inspect the result; on an llm node a failure triggers a retry |
| `on_model_error`, `on_tool_error` | On a function node, `on_error` routes a failure (nonzero exit, bad JSON, schema violation) to a handler function node and records `last_error`. Everywhere else (llm nodes, guards) an error sets the run `failed` with a reason | Errors stay visible in the trace (`error_routed`). Guard blocks are never routed, and handlers cannot chain |
| Callbacks that return a value (for example `after_model_callback` returning a modified response) | `guards.transform` (node-level) | A narrow analogue: restricted to the node's output, deterministic (a command, no model), re-validated against `output_schema`, and run before the after-guards. ADK callbacks can also replace requests and tool arguments; transforms cannot |
| Plugins (global callbacks, run before agent callbacks) | `guards_all` (top-level `before` / `after` lists) | Runs on every node, before the node's own guards; trace events carry `scope: global` |
| `before_model_callback` | A before-guard on an `llm` node; its payload carries the interpolated `instruction` | Still not a model-call hook: the runtime sees the task it hands out, not the model request, and cannot see Claude's retries inside the node. Claude's own tool calls are covered separately by `tool_policy` |
| Tool confirmation `require_confirmation` (human in the loop) | `human` node, plus a before-guard re-checking the approval on the side-effect node | The confirmation is part of the graph and visible in the diagram |
| Evaluation: `*.test.json` / `*.evalset.json` with `eval_cases` | `evals/evals.json` (skill-creator compatible, with trajectory) | One file per skill |
| `tool_trajectory_avg_score` with `EXACT`, `IN_ORDER`, `ANY_ORDER` | `trace.jsonl` plus `flow.py check-trace --expected` with the same three match types | Trajectories become assertions |
| `response_match_score`, `final_response_match_v2`, `rubric_based_*` | `final_state` checks and free-text `expectations` | Structured outputs are compared exactly; prose goes to a judge |
| `adk web` / `adk run` | `flow.py mermaid`, `status`, and `trace` | Inspect the graph and a run without a UI |

## Where this deliberately differs from ADK

- ADK runs the LLM nodes itself; here Claude is the caller, so the runtime cannot run an llm node. It hands the node out through `next` and takes the result through `complete`, validating schema and guards on the way in. Determinism is preserved for everything except the content of llm outputs, and that content is constrained by schemas and guards.
- ADK's graph has no built-in retry accounting for LLM output; `max_retries` is added because Claude's outputs are submitted through a CLI that can reject them.
- ADK callbacks wrap every model and tool call inside the framework. Here Claude's own tool calls are visible only through Claude Code hooks: `tool_policy` adds a PreToolUse hook that is scoped to the session (not to a node) and consults the run's `awaiting` list to apply node-specific rules. The hook matcher is derived from the rules, and `path_regex` inspects every string field of the tool input. ADK keeps callback state in-process, whereas here run state is a directory the agent can reach: the built-in `.flow-run` denies and the active-run marker are best-effort, not a boundary. Model calls (`before_model_callback`) and subagent tool calls remain out of reach.
- ADK graph state and events are richer (streaming, `state_delta`, plugins). Only the subset needed for deterministic control flow is emulated.
- The JSON-schema validator supports a small subset on purpose (see `workflow-spec.md`) so that `flow.py` stays standard-library only.

## Sources (verified against adk.dev)

- Graph workflows (nodes, edges, START, loops, fan-out, join): https://adk.dev/graphs/
- Routes (`Event(route=...)`, `DEFAULT_ROUTE`, route value types, list dispatch): https://adk.dev/graphs/routes/
- Workflow agents (`SequentialAgent`, `ParallelAgent`, `LoopAgent`, deprecation notice): https://adk.dev/agents/workflow-agents/
- LLM agents (`instruction`, `output_schema`, `output_key`, `tools`): https://adk.dev/agents/llm-agents/
- Callbacks (before/after agent, model, tool; error hooks; short-circuit by returning a value): https://adk.dev/callbacks/types-of-callbacks/
- Plugins (global callbacks): https://adk.dev/plugins/
- Tool confirmation (`require_confirmation`): https://adk.dev/tools-custom/confirmation/
- Session state and prefixes (`user:`, `app:`, `temp:`): https://adk.dev/sessions/state/
- Evaluation and test files: https://adk.dev/evaluate/
- Evaluation criteria and metrics (`tool_trajectory_avg_score`, `response_match_score`, rubric and judge metrics): https://adk.dev/evaluate/criteria/
