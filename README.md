# agent-skills

English | [日本語](README.ja.md)

A collection of custom skills for agents such as Claude Code.

## Skills

| Skill | Description |
| --- | --- |
| [pbcopy](skills/pbcopy/SKILL.md) | Picks the part of the previous output the user wants to paste elsewhere (commands, code blocks, PR/MR description drafts, etc.) and copies it to the macOS clipboard |
| [resolve-conflict](skills/resolve-conflict/SKILL.md) | Merges the base branch into the working branch, resolves conflicts, verifies the result, and pushes (never force-pushes) |
| [skill-architect](skills/skill-architect/SKILL.md) | **ADK-inspired Agent Skill Maker.** Designs a complex or high-stakes task as a Skill with deterministic control flow, using Google ADK 2.x graph-workflow concepts as a method (no ADK install). Produces SKILL.md, workflow.json, scripts, tests, and evals |

## skill-architect: ADK-inspired Agent Skill Maker

Many skills need real agent design: multi-step flows, guardrails, human approval, and tests. `skill-architect` borrows Google ADK 2.x concepts (graph workflows, callbacks, session state, trajectory evaluation) as a design method and turns a task into a Skill whose control flow is enforced by a script, not by the LLM. No ADK install, Gemini, or API keys are needed.

| ADK concept | In the generated skill |
| --- | --- |
| Graph Workflow (nodes / edges / routes) | `workflow.json`, run by `scripts/flow.py` |
| LlmAgent with `output_schema` | `llm` node (Claude), validated against a JSON schema |
| FunctionTool | `function` node (a script, run by the runtime) |
| Callbacks / Plugins | `before` / `after` guards (fail closed) |
| Tool confirmation (HITL) | `human` node |
| Session state | run state in `.flow-run/` |
| `adk eval` trajectory (EXACT / IN_ORDER / ANY_ORDER) | `flow.py check-trace` and `trace.jsonl` |

The flow is: Intake → Decompose → Design (validate + Mermaid diagram, user approval) → Build (scaffold) → Verify (unit tests, evals, trace).

See [adk-mapping.md](skills/skill-architect/references/adk-mapping.md) for details and [release-notes](skills/skill-architect/assets/examples/release-notes/) for an example.

Inspired by the design concepts of [Google Agent Development Kit (ADK)](https://github.com/google/adk-python) (Apache-2.0). This project contains no ADK code and is not affiliated with or endorsed by Google.

## Directory layout

```
skills/
└── <skill-name>/
    ├── SKILL.md      # Skill definition (frontmatter name / description, plus instructions)
    ├── scripts/      # Optional helper scripts
    └── ...           # Optional references/, tests/, assets/ (e.g. skill-architect)
```

## Usage

Install with either [`npx skills`](https://github.com/vercel-labs/skills) or [`gh skill`](https://cli.github.com/manual/gh_skill) (GitHub CLI, preview).

### npx skills

```sh
# Pick skills interactively
npx skills add riku929hr/agent-skills

# Install specific skills globally for Claude Code
npx skills add riku929hr/agent-skills -g -a claude-code -s pbcopy -s resolve-conflict -s skill-architect
```

### gh skill

```sh
# Pick skills interactively
gh skill install riku929hr/agent-skills

# Install a specific skill at user scope for Claude Code
gh skill install riku929hr/agent-skills pbcopy --agent claude-code --scope user

# Install all skills
gh skill install riku929hr/agent-skills --all --agent claude-code --scope user
```

Each skill is invoked automatically when a request matches the `description` in its `SKILL.md`.

## Requirements

- pbcopy: macOS (requires the `pbcopy` command)
- resolve-conflict: used inside a git repository
- skill-architect: Python 3.10+ (standard library only). [uv](https://docs.astral.sh/uv/) to run its tests: `uv run --with pytest pytest skills/skill-architect/tests`

## License

[MIT](LICENSE)
