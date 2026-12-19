# agent-skills

English | [日本語](README.ja.md)

A collection of custom skills for agents such as Claude Code.

## Skills

| Skill | Description |
| --- | --- |
| [pbcopy](skills/pbcopy/SKILL.md) | Picks the part of the previous output the user wants to paste elsewhere (commands, code blocks, PR/MR description drafts, etc.) and copies it to the macOS clipboard |
| [resolve-conflict](skills/resolve-conflict/SKILL.md) | Merges the base branch into the working branch, resolves conflicts, verifies the result, and pushes (never force-pushes) |

## Directory layout

```
skills/
└── <skill-name>/
    ├── SKILL.md      # Skill definition (frontmatter name / description, plus instructions)
    └── scripts/      # Optional helper scripts
```

## Usage

Install with either [`npx skills`](https://github.com/vercel-labs/skills) or [`gh skill`](https://cli.github.com/manual/gh_skill) (GitHub CLI, preview).

### npx skills

```sh
# Pick skills interactively
npx skills add riku929hr/agent-skills

# Install specific skills globally for Claude Code
npx skills add riku929hr/agent-skills -g -a claude-code -s pbcopy -s resolve-conflict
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
