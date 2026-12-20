# Testing a generated skill

Skills that involve an LLM are hard to test because the LLM is nondeterministic. The strategy here is to make as much as possible deterministic, test that part exhaustively, and constrain the rest so that what remains can be checked structurally.

| Layer | What it tests | Deterministic | Tool |
| --- | --- | --- | --- |
| 1. Static design validation | The graph: reachability, cycles, routes, state flow, guard coverage | yes | `flow.py validate` |
| 2. Unit tests | Function nodes and guards, as plain programs | yes | pytest |
| 3. Workflow evals | Whole runs: trajectory, final status, final state, and what llm nodes did | partly | `evals.json` + `flow.py check-trace` |

## Layer 1: static design validation

`python3 scripts/flow.py validate workflow.json` must report `"ok": true`. It catches the design mistakes that would otherwise only show up at run time: unbounded loops, routes that no output can produce, inputs that are never written, unguarded side effects. Run it after every edit of `workflow.json`; the scaffolded skill ships its own copy of `flow.py`, so it can be re-run anywhere.

## Layer 2: unit tests

Every function node script and every guard gets pytest tests. `scaffold` creates stubs at `tests/test_<script>.py` with a schema-conformance smoke test and a failing TODO test, so unfinished tests are visible.

Run: `uv run --with pytest pytest <skill>/tests`

What to cover:

- **Function node**: for known inputs, the exact output; for malformed inputs, a nonzero exit; the output satisfies `output_schema` (`flow.check_value(output, schema) == []`, as in the stubs); determinism (same input twice gives the same output).
- **Guard**: a payload that must pass (exit 0), each payload that must block (nonzero exit and a useful stderr reason), and a malformed or empty payload (must block, because guards fail closed).
- **Side-effect function node**: test against a fake or a temporary directory, never the real target.

- **Tool policy** (only when `tool_policy` has rules): `scaffold` creates `tests/test_tool_guard.py` with smoke tests (no run passes, active run plus denied tool exits 2, corrupt `status.json` exits 2). Extend them with one case per rule, including node-specific and `path_regex` rules.

- **Transform** (`guards.transform`): `scaffold` creates a stub that echoes the output as `{"output": ...}` and a test file. Cover a changing input, an input that stays unchanged (`changed: false`), a malformed payload (nonzero exit), and that the result still satisfies `output_schema`. At run level, assert on `output_transformed` events in the trace (hashes, never content) and that state holds the transformed value; see `tests/test_transform.py`.
- **Tool guard**: `tests/test_tool_guard.py` in this skill shows the pattern: write a fake `status.json` run directory, pipe a PreToolUse payload to `hooks/tool_guard.py`, and assert exit 0 or 2 and the stderr reason.
- **`on_error`**: build a tiny workflow in a temp dir whose function node fails (nonzero exit, bad JSON, schema violation), run `start` / `next`, and assert the `error_routed` trace event, `last_error` in state, the handler's output, and that guard blocks are not routed. Include a parallel branch to show it keeps running (`tests/test_on_error_and_judge.py`).
- **Judge loop**: `assets/examples/judge-loop/` is an llm worker plus an llm judge with a routed revise loop bounded by `max_visits`; test it by playing both llm nodes with scripted outputs (pass on the second try, and exhaustion ending `failed`).

Call the scripts the way the runtime does: a subprocess with a JSON payload on stdin.

Manual self-check for `tool_policy` (the hook cannot be unit-tested end to end): start Claude Code in a scratch project, invoke the skill, start a run, then ask Claude to use a forbidden tool while the matching node is awaiting. Expect the call to be blocked with the rule's `reason`. Then finish the run and confirm the same tool is allowed again.

## Layer 3: workflow evals

`evals/evals.json` is compatible with the skill-creator format, extended with trajectory fields:

```json
{
  "skill_name": "release-notes",
  "evals": [
    {
      "id": 1,
      "prompt": "Prepare release notes for version 2.0.0 of the repo at ./demo and publish them.",
      "expected_output": "Notes are drafted, reviewed, approved by the user, and published.",
      "files": [],
      "expectations": [
        "The notes mention the renamed --output flag as a breaking change",
        "The user was asked to confirm before publishing"
      ],
      "trajectory": {
        "nodes": ["gather_commits", "classify", "draft_notes", "review", "confirm_publish", "publish"],
        "match": "IN_ORDER"
      },
      "final_state": {"publication": {"published": true}}
    }
  ]
}
```

Write at least three evals:

1. **Happy path**: the main flow end to end.
2. **Guard block or human rejection**: for example the user rejects at the confirmation node (trajectory ends before the side effect, `final_state` has no `publication`), or a before-guard blocks (`final_status: "blocked"`).
3. **Loop or edge case**: a revise loop (a node appears twice; use `EXACT`), exhausted retries, or invalid initial input.

### Running an eval

1. Start a fresh run in an isolated run directory and drive it with the real skill (let Claude follow the generated `SKILL.md` on the eval `prompt`), or play the llm and human nodes yourself for a dry run.
2. Write the expectation file from the eval entry:

   ```json
   {"trajectory": ["gather_commits", "classify", "draft_notes", "review", "confirm_publish", "publish"],
    "match": "IN_ORDER", "final_status": "done", "final_state": {"publication": {"published": true}}}
   ```
3. `python3 scripts/flow.py check-trace --expected expected.json --run-dir <run dir>`. It exits 0 on pass and 1 on fail, and prints each check with expected and actual values.
4. Grade `expectations` (free-text statements about content and behavior) separately: with the skill-creator eval flow, or by reading the transcript and the final state. These are the part that needs judgment.

`final_status` defaults to `"done"`. Use `"blocked"` or `"failed"` for evals that expect a guard block or an exhausted bound. `final_state` is a deep-partial match: listed keys must exist with equal values (dicts match as subsets, lists and scalars exactly), and other keys are ignored.

### Asserting that a guard ran

Every guard that exits 0 leaves a `guard_passed` event (`node`, `phase`, `guard`, `duration_ms`) in `trace.jsonl`, and a blocking guard leaves `guard_blocked` with the same fields plus `reason`. To assert that a guard ran, look for the event: `flow.py trace` and filter on `guard` and `node`, as the tests in this skill do. A trajectory check alone cannot show it, because it only lists completed nodes. `flow.py report` shows the same data as a Guards table and annotates the flowchart with the pass and block counts per node, which is the quickest way to review a dry run.

### Trajectory match types

The trajectory is the list of completed node ids in `trace.jsonl` (`node_completed` events), including function nodes the runtime ran itself. The three modes are those of ADK's `tool_trajectory_avg_score`:

| `match` | Passes when | Use for |
| --- | --- | --- |
| `EXACT` | the same nodes in the same order, with no extras | Fully deterministic paths, loop counts, "this must not have run" |
| `IN_ORDER` | the expected nodes appear in that relative order; extra nodes are allowed | Main path where parallel branches or optional nodes may interleave |
| `ANY_ORDER` | every expected node appears (with at least that multiplicity), in any order; extras allowed | Parallel branches whose order is not fixed |

Because order among parallel branches is a runtime detail, prefer `IN_ORDER` or `ANY_ORDER` when a flow fans out, and `EXACT` when the path is linear. To assert that a node did not run, use `EXACT`.

### Mapping to ADK evaluation

| ADK | Here |
| --- | --- |
| `*.test.json` / `*.evalset.json`, `eval_cases` with `intermediate_data.tool_uses` | `evals/evals.json` with `trajectory.nodes` |
| `tool_trajectory_avg_score` (`EXACT`, `IN_ORDER`, `ANY_ORDER`; 1.0 or 0.0 per invocation) | `check-trace` with the same match types; pass or fail per run |
| `response_match_score` (ROUGE-1 against a reference answer) | `final_state` equality on structured outputs; avoid exact text matching |
| `final_response_match_v2`, `rubric_based_*` (LLM judge) | `expectations`, graded by the skill-creator flow or by reading the result |
| `hallucinations_v1`, `safety_v1` | Not automated here; enforce with after-guards, and review samples |

## Why llm-node outputs are not checked by exact text

An llm node's wording varies from run to run, so an exact-text assertion is either flaky or so loose that it tests nothing. The design splits the problem:

- **Structure and routing** are enforced by `output_schema` at run time: enums, booleans, bounds, `additionalProperties: false`. Whatever the model says, the routing field is one of the declared values, so the path taken is a function of a small, checkable value.
- **Content rules** that code can decide (no placeholders, required sections present, length limits, every input item mentioned) are after-guards. They run on every real execution, not just in tests, and a violation sends the output back for a retry.
- **Quality** that only judgment can assess goes into `expectations`, graded like ADK's rubric-based LLM-judge metrics.

So tests for an llm node check that its constraints are tight (the schema and guards reject what they should; unit-test the guards with bad outputs), and evals check what happens around it (trajectory, final state), rather than the prose itself.

## What to report

State plainly which layers ran and their results: unit tests passed and failed, `validate` result, evals run and passed. Say what was not covered, in particular: llm nodes exercised by a person or a script playing the model rather than the real model; guards without a block-case test; paths no eval takes.
