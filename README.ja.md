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

[`npx skills`](https://github.com/vercel-labs/skills) または [`gh skill`](https://cli.github.com/manual/gh_skill)（GitHub CLI、プレビュー機能）でインストールする。

### npx skills

```sh
# 対話的にスキルを選ぶ
npx skills add riku929hr/agent-skills

# Claude Code 向けに特定のスキルをグローバルにインストール
npx skills add riku929hr/agent-skills -g -a claude-code -s pbcopy -s resolve-conflict
```

### gh skill

```sh
# 対話的にスキルを選ぶ
gh skill install riku929hr/agent-skills

# Claude Code 向けに特定のスキルをユーザースコープにインストール
gh skill install riku929hr/agent-skills pbcopy --agent claude-code --scope user

# すべてのスキルをインストール
gh skill install riku929hr/agent-skills --all --agent claude-code --scope user
```

各スキルは `SKILL.md` の `description` に書かれた依頼内容に当てはまると自動で呼び出される。

## 動作環境

- pbcopy: macOS（`pbcopy` コマンドが必要）
- resolve-conflict: git リポジトリ上で使用
