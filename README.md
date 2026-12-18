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

Place (or symlink) the skill directories you want under `~/.claude/skills/`.

```sh
ln -s "$(pwd)/skills/pbcopy" ~/.claude/skills/pbcopy
ln -s "$(pwd)/skills/resolve-conflict" ~/.claude/skills/resolve-conflict
```

Each skill is invoked automatically when a request matches the `description` in its `SKILL.md`.

## Requirements

- pbcopy: macOS (requires the `pbcopy` command)
- resolve-conflict: used inside a git repository
