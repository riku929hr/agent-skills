# agent-skills

[English](README.md) | 日本語

Claude Code などのエージェント向けに作成した自作スキル集。

## スキル一覧

| スキル | 概要 |
| --- | --- |
| [pbcopy](skills/pbcopy/SKILL.md) | 直前の出力のうち、ユーザーが貼り付けたい部分（コマンド、コードブロック、PR/MR 本文の下書きなど）を見極めて macOS のクリップボードにコピーする |
| [resolve-conflict](skills/resolve-conflict/SKILL.md) | 作業ブランチにベースブランチを merge で取り込み、コンフリクトを解決・検証して push する（force-push はしない） |
| [deterministic-skill-builder](skills/deterministic-skill-builder/SKILL.md) | **ADK-inspired Agent Skill Builder。** 複雑・高リスクなタスクを、Google ADK 2.x のグラフワークフローの考え方を設計手法として使い、決定的な制御フローを持つスキルに落とし込む（ADK のインストールは不要）。SKILL.md・workflow.json・スクリプト・テスト・evals を生成する |

## deterministic-skill-builder: ADK-inspired Agent Skill Builder

複雑なフロー、ガードレール、人による承認、テストが必要なタスクは、きちんとエージェントとして設計する必要がある。`deterministic-skill-builder` は Google ADK 2.x の概念（グラフワークフロー、コールバック、セッション状態、trajectory 評価）を設計手法として借り、タスクを、制御フローを LLM ではなくスクリプトで強制するスキルに落とし込む。ADK のインストール、Gemini、API キーは不要。

| ADK の概念 | 生成されるスキルでの対応 |
| --- | --- |
| Graph Workflow（nodes / edges / routes） | `workflow.json`。`scripts/flow.py` が実行する |
| output_schema を持つ LlmAgent | `llm` ノード（Claude）。JSON スキーマで検証する |
| FunctionTool | `function` ノード（スクリプトをランタイムが実行する） |
| Callbacks / Plugins | `before` / `after` のガード（判定できないときは止める＝fail closed） |
| ツール確認（HITL） | `human` ノード |
| Session state | `.flow-run/` の実行状態 |
| `adk eval` の trajectory（EXACT / IN_ORDER / ANY_ORDER） | `flow.py check-trace` と `trace.jsonl` |

生成されるスキルが使えるガードレール:

- **グローバルガード**（`guards_all`）: すべてのノードで、ノード固有のガードより先に実行される。
- **ツールポリシー**: スキル単位の PreToolUse フックで、Claude 自身のツール・MCP 呼び出しを拒否・制限する。制限として、ノード単位ではなくセッション単位で効き、サブエージェントのツール呼び出しは対象外。
- **`on_error`**: 失敗した function ノードをクリーンアップ用ハンドラへ振り分ける。ガードのブロックは強制のままで、振り分けない。
- **LLM-as-judge**: パターンとして用意している。judge の llm ノードが判定の enum を返し、上限付きの修正ループがそれに従う。
- **出力変換**（`guards.transform`）: after ガードの前に、出力を決定的に正規化する（トリム、正準化、既知パターンのマスク）。内容が誤っている場合は修復せず reject する。

流れは、Intake → Decompose → Design（検証と Mermaid 図、ユーザーの承認） → Build（雛形生成） → Verify（単体テスト、evals、トレース）の順。

詳細は [adk-mapping.md](skills/deterministic-skill-builder/references/adk-mapping.md)、例は [release-notes](skills/deterministic-skill-builder/assets/examples/release-notes/) を参照。

設計の考え方は [Google Agent Development Kit (ADK)](https://github.com/google/adk-python)（Apache-2.0）を参考にしている。このリポジトリに ADK のコードは含まれておらず、Google とは関係がなく、Google が承認したものでもない。

## ディレクトリ構成

```
skills/
└── <skill-name>/
    ├── SKILL.md      # スキル定義（frontmatter の name / description と手順）
    ├── scripts/      # 必要に応じて置く補助スクリプト
    └── ...           # 必要に応じて references/・tests/・assets/ など（例: deterministic-skill-builder）
```

## 使い方

[`npx skills`](https://github.com/vercel-labs/skills) または [`gh skill`](https://cli.github.com/manual/gh_skill)（GitHub CLI、プレビュー機能）でインストールする。

### npx skills

```sh
# 対話的にスキルを選ぶ
npx skills add riku929hr/agent-skills

# Claude Code 向けに特定のスキルをグローバルにインストール
npx skills add riku929hr/agent-skills -g -a claude-code -s pbcopy -s resolve-conflict -s deterministic-skill-builder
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
- deterministic-skill-builder: Python 3.10 以上（標準ライブラリのみ）。テストの実行には [uv](https://docs.astral.sh/uv/) が必要: `uv run --with pytest pytest skills/deterministic-skill-builder/tests`

## ライセンス

[MIT](LICENSE)
