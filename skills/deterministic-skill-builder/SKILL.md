---
name: deterministic-skill-builder
description: Design and generate a deterministic Agent Skill for complex or high-risk tasks, where ordering, routing, loop bounds, and guardrails are enforced by a script instead of the LLM. Uses ADK 2.x graph-workflow concepts as a design method only. Use for requests like "design a skill with guardrails", "make the skill behave deterministically", 「ガードレール付きのスキルを作りたい」「決定的に動くスキルにしたい」. Not for simple, low-risk, single-step skills; use skill-creator for those.
---

# deterministic-skill-builder: ADK-inspired Agent Skill Builder

Turn a complex task into a Claude Agent Skill whose control flow is **deterministic**. The method comes from Google ADK 2.x graph workflows: nodes plus routed edges, callbacks as guardrails, and trajectory-based evaluation. The runtime is `scripts/flow.py` (Python 3.10+, standard library only), which this skill copies into every generated skill.

How the generated skill works: its `SKILL.md` tells Claude to loop `flow.py next` and `flow.py complete`. The runtime decides ordering, routing, loop bounds, and guardrails. It runs deterministic **function** nodes itself, and hands only **llm** (judgment) and **human** (confirmation) nodes to Claude. Every step lands in `trace.jsonl`, so a run's trajectory can be tested.

ADK is a design method here. Do not install ADK, call Gemini, or ask for API keys. This skill contains no ADK code and is not affiliated with or endorsed by Google.

## References (read when needed)

| File | Read when |
| --- | --- |
| `references/workflow-spec.md` | Writing or editing `workflow.json` (full field spec, routing rules, examples) |
| `references/guardrails.md` | Choosing guards for a risk (decision table, patterns, guard protocol) |
| `references/testing.md` | Phase 5: unit tests, evals format, running `check-trace` |
| `references/adk-mapping.md` | The user asks why it is built this way, or you need the ADK concept behind a component |
| `assets/examples/release-notes/` | You want a working example (parallel branch, join, loop, human gate, guarded side effect) |
| `assets/examples/judge-loop/` | You want the LLM-as-judge pattern: draft, separate judge, bounded revise loop |

## Phase 1: Intake

Interview the user to fill the brief below. Use AskUserQuestion when it is available; otherwise ask in plain text. Ask 2-4 questions at a time, and do not ask for anything you can infer from the conversation.

- **Basics** (one line each is enough): goal, trigger, inputs/outputs, success criteria
- **Side effects**: what changes in the outside world (sends, writes, deploys, deletes), and whether each is **reversible**
- **Risks and failure modes**: what could go wrong, and the **worst outcome**
- **Confirmation**: who must confirm what, and when
- **Language**: the language the skill's users work in (e.g. `en`, `ja`). Infer it from the conversation instead of asking.

Talk to the user in their language, and write the Phase 3 design presentation (node table, guardrail list, and so on) in that language too.

If the task is simple and low-risk (a single step, no external side effects, nothing to bound), say so, recommend a plain skill built with skill-creator, and stop. Do not build machinery the task does not need.

## Phase 2: Decompose

List the steps of the task, then classify each step with this decision rule.

| The step... | Node type |
| --- | --- |
| can be written as code with known input and output (parse, fetch, compute, validate, write a file, call an API) | `function` |
| needs language understanding or judgment (classify, summarize, draft, review) | `llm`, with the smallest possible `output_schema` |
| is irreversible, external, or depends on intent the agent cannot know | a `human` node placed before it |

Rules of thumb:

- Anything that drives routing must be an enum or a boolean in the `output_schema`, never free text.
- Map every risk from the brief to a guard (before/after) or a human node. Read `references/guardrails.md` for the patterns. A risk with no mapping is a design gap.
- A rule that must hold on every node goes in top-level `guards_all`, not copied onto each node. To inspect the text Claude will see, use a before-guard on the llm/human node (its payload has `instruction` / `prompt`).
- Output that is correct but needs mechanical normalization (trim, canonical form, redacting known patterns) can use a node-level `guards.transform`; wrong content is never fixed there, it stays a rejecting after-guard.
- Bound every loop: it needs a routed (conditional) edge and `max_visits` on a node in the cycle.
- Independent steps become parallel branches; a node that needs all of them is a `join`.

## Phase 3: Design

1. Write `workflow.json` in a working directory. Read `references/workflow-spec.md` for the format. If the user works in Japanese, set `"lang": "ja"` and write `description`, each llm node's `instruction`, and each human node's `prompt` in Japanese. Keep node ids, state keys, `options` values, and `output_schema` enum values in ASCII English: they are routing identifiers.
2. Run `python3 scripts/flow.py validate workflow.json` until it reports `"ok": true`. Treat warnings as questions to answer, not noise.
3. Run `python3 scripts/flow.py mermaid workflow.json`.
4. Present the design to the user:
   - the Mermaid diagram
   - a node table: id, type, purpose, output, guards
   - the list of guardrails (each risk and the guard or human gate that covers it)
   - the loop bounds (`max_visits`, `max_retries`)
5. If Claude itself might call a tool or MCP server that the guards cannot see (writing files, `mcp__*`), add `tool_policy` (rules plus hook, `disallowed_tools`); see `references/workflow-spec.md` and the limits in `references/guardrails.md`.
6. Ask for approval or changes. Revise and re-validate until approved.

**Do not scaffold before the user approves the design.**

## Phase 4: Build

1. Ask where to place the generated skill. Default: `./skills/<name>/` if the current directory is a skills repository, otherwise `~/.claude/skills/<name>/`.
2. Scaffold it: `python3 scripts/flow.py scaffold workflow.json <out_dir>`. It creates `SKILL.md`, `workflow.json`, `scripts/flow.py`, stub scripts for every function node and guard, pytest stubs, and `evals/evals.json`. It never overwrites existing files unless `--force`.
3. Implement every function-node script and guard. The protocol is JSON on stdin and JSON on stdout (guards: exit 0 to pass, nonzero with the reason on stderr to block). Make function nodes deterministic and guards fail closed.
4. Refine each `llm` node's `instruction` in `workflow.json`: say what to look at and what each output field means. The generated `SKILL.md` is derived from `workflow.json`, so keep the two consistent. Re-run `scaffold --force` only if nobody has hand-edited the generated files.
5. The generated `SKILL.md` `description` is the workflow `description` followed by a `TODO:` marker. Replace the marker with when to use the skill and trigger phrases (the description must contain no TODO before you finish). If `lang` is `ja`, write the description in Japanese and include trigger phrases in both English and Japanese.

## Phase 5: Verify

Read `references/testing.md` first. Three layers, all required.

1. **Unit tests** (deterministic): fill in the pytest stubs so every function node and every guard has real cases (valid input, invalid input, edge case). Run them with
   `uv run --with pytest pytest <out_dir>/tests`; if `uv` is not installed, use `python3 -m pytest <out_dir>/tests`.
2. **Static design check**: `python3 <out_dir>/scripts/flow.py validate <out_dir>/workflow.json` must report ok. Also `grep -n TODO <out_dir>/SKILL.md` must show nothing in the frontmatter.
3. **Workflow evals**: write at least 3 evals in `<out_dir>/evals/evals.json`:
   - the happy path
   - a guard block or a human rejection
   - a loop (revise) or an edge case (bad input, exhausted retries)

   Each eval carries the expected trajectory (node ids), the match type (`EXACT`, `IN_ORDER`, or `ANY_ORDER`), the expected final status, and `final_state`.
4. **Dry run** with sample inputs through `start`, `next`, and `complete`, playing the llm and human nodes yourself with realistic outputs. Then check the trajectory:
   `python3 <out_dir>/scripts/flow.py check-trace --expected expected.json --run-dir <dir>`
   Then run `python3 <out_dir>/scripts/flow.py report --run-dir <dir>` and confirm in the Guards table that every guard you expected actually ran (a `passed` or `blocked` row for each).
   If the skill-creator skill is available, use its eval flow to run the prompts with the real skill, then run `check-trace` on each resulting run directory. If it is not available, do the manual dry run only, and say so in the step 5 report.
5. **Report honestly**: which layers ran, how many tests and evals passed or failed, what was not exercised (for example, the real behavior of an llm node under the actual model), and any guard you could not test.

Finish by telling the user where the skill lives and how to invoke it.

## Quick command reference

```bash
python3 scripts/flow.py validate workflow.json
python3 scripts/flow.py mermaid workflow.json
python3 scripts/flow.py scaffold workflow.json <out_dir> [--force]

# runtime (inside a generated skill; --workflow and --run-dir are optional)
python3 scripts/flow.py start --input key=value --input other=@file.json [--reset]
python3 scripts/flow.py next
python3 scripts/flow.py complete <node> --output '<json>'
python3 scripts/flow.py status | trace
python3 scripts/flow.py check-trace --expected expected.json
python3 scripts/flow.py report [--format markdown|html] [--out FILE]   # flowchart + guards + timeline of a run
```

Exit codes: 0 ok, 1 usage or validation error, 2 output rejected (retry), 3 blocked by a guard, 4 failed.

## Gotchas

- Route on an enum or a boolean in `output_schema`, never on free text.
- Do not put the only protection for an irreversible step in an `instruction`. Instructions are advice; guards and human nodes are enforcement.
- Guards must fail closed: a guard that passes when its input is missing is a bug.
- With `lang: ja`, keep `options` and enum values in ASCII. They are routing identifiers; put the Japanese display wording in the `prompt` or `instruction`.
- Guard and function scripts run with cwd = the directory containing `workflow.json`, not the user's cwd. Resolve user-relative paths against `caller_cwd` in the payload (or env `FLOW_CALLER_CWD`).
- A failing after-guard yields `rejected` on `llm`/`human` nodes (Claude sees the reason and may resubmit up to `max_retries`; exit 2) but `blocked` on `function` nodes (exit 3). A before-guard always yields `blocked`.
- `scaffold --force` overwrites hand-edited scripts, tests, and `SKILL.md`. Do not use it after hand-editing.
- The generated `SKILL.md` is derived from `workflow.json`. To change an `instruction` or `prompt`, edit `workflow.json`.
- `tool_policy` hooks are session-wide once the skill is invoked (they pass when no run is active), do not cover subagents, and rely on the undocumented `${CLAUDE_PLUGIN_ROOT}` expansion; the `.flow-run` protection is best-effort (not a security boundary: recommend the user's own permission rules for irreversible actions). Tell the user these limits.
- Before reporting "tests pass", check that no stub TODO tests remain. Stubs fail on purpose (`pytest.fail`).
