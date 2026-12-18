# agent-skills

[English](README.md) | 日本語

Claude Code などのエージェント向けに作成した自作スキル集。

## スキル一覧

| スキル | 概要 |
| --- | --- |
| [pbcopy](skills/pbcopy/SKILL.md) | 直前の出力のうち、ユーザーが貼り付けたい部分（コマンド、コードブロック、PR/MR 本文の下書きなど）を見極めて macOS のクリップボードにコピーする |
| [resolve-conflict](skills/resolve-conflict/SKILL.md) | 作業ブランチにベースブランチを merge で取り込み、コンフリクトを解決・検証して push する（force-push はしない） |

## ディレクトリ構成

```
skills/
└── <skill-name>/
    ├── SKILL.md      # スキル定義（frontmatter の name / description と手順）
    └── scripts/      # 必要に応じて置く補助スクリプト
```

## 使い方

使いたいスキルのディレクトリを `~/.claude/skills/` に配置（またはシンボリックリンク）する。

```sh
ln -s "$(pwd)/skills/pbcopy" ~/.claude/skills/pbcopy
ln -s "$(pwd)/skills/resolve-conflict" ~/.claude/skills/resolve-conflict
```

各スキルは `SKILL.md` の `description` に書かれた依頼内容に当てはまると自動で呼び出される。

## 動作環境

- pbcopy: macOS（`pbcopy` コマンドが必要）
- resolve-conflict: git リポジトリ上で使用
