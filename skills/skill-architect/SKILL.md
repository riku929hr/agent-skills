---
name: skill-architect
description: Design and build an Agent Skill for a complex or high-stakes task that needs real agent design, guardrails, deterministic control flow, and tests. It uses Google ADK 2.x graph-workflow concepts as a design method only (no ADK install, no Gemini, no API keys) and produces a skill (SKILL.md, workflow.json, scripts, tests, evals) whose ordering, routing, loop bounds, and guardrails are enforced by a script instead of by the LLM. Use this for requests like "design a skill with ADK concepts", "I want a skill with guardrails", "make the skill behave deterministically", "turn this complex task into a skill", "design the agent, then make it a skill" (e.g. 「ADKベースでスキル設計」「ガードレール付きのスキルを作りたい」「決定的に動くスキルにしたい」「複雑なタスクをスキル化」「エージェント設計してスキルにして」). Do not use it for simple single-step or low-risk skills; for those, use skill-creator directly.
---

# skill-architect: ADK-inspired Agent Skill Maker

Turn a complex task into a Claude Agent Skill whose control flow is **deterministic**. The method comes from Google ADK 2.x graph workflows: nodes plus routed edges, callbacks as guardrails, and trajectory-based evaluation. The runtime is `scripts/flow.py` (Python 3.10+, standard library only), which this skill copies into every generated skill.

How the generated skill works: its `SKILL.md` tells Claude to loop `flow.py next` and `flow.py complete`. The runtime decides ordering, routing, loop bounds, and guardrails. It runs deterministic **function** nodes itself, and hands only **llm** (judgment) and **human** (confirmation) nodes to Claude. Every step lands in `trace.jsonl`, so a run's trajectory can be tested.

ADK is a design method here. Do not install ADK, call Gemini, or ask for API keys.

## References (read when needed)

| File | Read when |
| --- | --- |
| `references/workflow-spec.md` | Writing or editing `workflow.json` (full field spec, routing rules, examples) |
| `references/guardrails.md` | Choosing guards for a risk (decision table, patterns, guard protocol) |
| `references/testing.md` | Phase 5: unit tests, evals format, running `check-trace` |
| `references/adk-mapping.md` | The user asks why it is built this way, or you need the ADK concept behind a component |
| `assets/examples/release-notes/` | You want a working example (parallel branch, join, loop, human gate, guarded side effect) |

## Phase 1: Intake

Interview the user to fill the brief below. Use AskUserQuestion when it is available; otherwise ask in plain text. Ask 2-4 questions at a time and infer what you can from the conversation instead of asking.

- **Goal**: what the skill achieves, in one sentence
- **Trigger**: what requests or situations should invoke it
- **Inputs / outputs**: what the user provides and what must come out (files, messages, state changes)
- **Side effects**: what changes in the outside world (sends, writes, deploys, deletes) and whether each is reversible
- **Risks and failure modes**: what could go wrong, and what the worst outcome is
- **Success criteria**: how anyone can tell a run was correct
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
- Push as much as possible into `function` nodes. Every judgment you move into code is one less thing to test with an LLM.
- Map every risk from the brief to a guard (before/after) or a human node. Read `references/guardrails.md` for the patterns. A risk with no mapping is a design gap.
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
5. Ask for approval or changes. Revise and re-validate until approved.

**Do not scaffold before the user approves the design.**

## Phase 4: Build

1. Ask where to place the generated skill. Default: `./skills/<name>/` if the current directory is a skills repository, otherwise `~/.claude/skills/<name>/`.
2. Scaffold it: `python3 scripts/flow.py scaffold workflow.json <out_dir>`. It creates `SKILL.md`, `workflow.json`, `scripts/flow.py`, stub scripts for every function node and guard, pytest stubs, and `evals/evals.json`. It never overwrites existing files unless `--force`.
3. Implement every function-node script and guard. The protocol is JSON on stdin and JSON on stdout (guards: exit 0 to pass, nonzero with the reason on stderr to block). Make function nodes deterministic and guards fail closed.
4. Refine each `llm` node's `instruction` in `workflow.json`: say what to look at and what each output field means. The generated `SKILL.md` is derived from `workflow.json`, so keep the two consistent. Re-run `scaffold --force` only if nobody has hand-edited the generated files.
5. Replace the `description` placeholder in the generated `SKILL.md` with a real one: what the skill does, when to use it, and trigger phrases. If `lang` is `ja`, write the description in Japanese and include trigger phrases in both English and Japanese.

## Phase 5: Verify

Read `references/testing.md` first. Three layers, all required.

1. **Unit tests** (deterministic): fill in the pytest stubs so every function node and every guard has real cases (valid input, invalid input, edge case). Run them:
   `uv run --with pytest pytest <out_dir>/tests`
2. **Static design check**: `python3 <out_dir>/scripts/flow.py validate <out_dir>/workflow.json` must report ok.
3. **Workflow evals**: write at least 3 evals in `<out_dir>/evals/evals.json`:
   - the happy path
   - a guard block or a human rejection
   - a loop (revise) or an edge case (bad input, exhausted retries)

   Each eval carries the expected trajectory (node ids), the match type (`EXACT`, `IN_ORDER`, or `ANY_ORDER`), the expected final status, and `final_state`.
4. **Dry run** with sample inputs through `start`, `next`, and `complete`, playing the llm and human nodes yourself with realistic outputs. Then check the trajectory:
   `python3 <out_dir>/scripts/flow.py check-trace --expected expected.json --run-dir <dir>`
   Then run `python3 <out_dir>/scripts/flow.py report --run-dir <dir>` and confirm in the Guards table that every guard you expected actually ran (a `passed` or `blocked` row for each).
   If the skill-creator skill is available, use its eval flow to run the prompts with the real skill, then run `check-trace` on each resulting run directory.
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

## Common mistakes

- Making a node `llm` when code could do it. The LLM is the unreliable part; use it only for judgment.
- Routing on free text. Route on an enum or a boolean in `output_schema`.
- Putting the only protection for an irreversible step in an `instruction`. Instructions are advice; guards and human nodes are enforcement.
- Writing a guard that passes when its input is missing. Guards must fail closed.
- With `lang: ja`, translating `options` or enum values into Japanese. Routing identifiers stay ASCII; put the Japanese display wording in the `prompt` or `instruction`.
- Scaffolding before the user approved the design, or reporting "tests pass" when only the stubs ran.
