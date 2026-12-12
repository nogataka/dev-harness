# DevHarness

DevHarness は、Claude Code の上で動く開発用のハーネス（AIエージェントに仕事を正しく最後までやらせるための仕組み）です。自然文の依頼を「タスク契約」に書き直して利用者の承認を取り、実装のあと、決まった検査と独立したレビューで完了を判定します。結果は実行ごとにファイルへ残ります。

- サイト: https://nogataka.github.io/dev-harness/
- インストール: https://nogataka.github.io/dev-harness/install.html
- ライセンス: MIT

## できること

| 機能 | 内容 |
|---|---|
| 依頼の下書きと承認 | 自然文の依頼から、目的・変更範囲・受入条件を書いたタスク契約の案を作ります。承認した内容だけを実行します |
| 4つの検査 | lint・型検査・テスト・E2E を外側で実行し、終了コードとログで判定します。通らなければ結果を渡して再試行します（既定は最大3回） |
| 独立レビュー | 実装とは別のコンテキストで、読み取り専用のレビュー担当が受入条件ごとに PASS / FAIL を返します |
| 状態と証拠の記録 | 実行ごとに run ID を発行し、`.harness/runs/<run ID>/` に状態・ログ・差分を残します |
| 保護パス | `.git`・`.claude`・`.harness`・`CLAUDE.md` と、`.env` で始まるファイルへの書き込みを、編集の直前に拒否します |
| 並列実行 | 同じ課題を複数の候補で解いて選ぶ Arena と、課題を分担して統合する Swarm をローカルで実行します |

## 必要なもの

- Claude Code（`claude` コマンド）
- Python 3
- Git

## インストール

Claude Code の入力欄で、次の2行を実行します。

```text
/plugin marketplace add nogataka/dev-harness
/plugin install dev-harness@dev-harness-marketplace
```

リポジトリを取得して読み込む方法もあります。

```bash
git clone https://github.com/nogataka/dev-harness.git ~/dev-harness
cd /path/to/your-project
claude --plugin-dir ~/dev-harness
```

詳しい手順は[インストールガイド](https://nogataka.github.io/dev-harness/install.html)を参照してください。

## 使い方

対象プロジェクトの Git ルートで Claude Code を開き、初期化してから依頼します。

```text
/dev-harness:setup
/dev-harness:request calc.py の double(3) が 5 になります。整数を2倍にする関数に直してください。変更は calc.py だけにしてください。
```

表示されたタスク契約の案を確認し、「この内容で実行してください」と返すと実装と検査が始まります。修正したい場合は会話で伝えると、新しい案が提示されます。結果は次のコマンドで確認できます。

```bash
git diff
python3 -m json.tool ".harness/runs/<run ID>/state.json"
```

初めての方は [docs/QUICKSTART.md](docs/QUICKSTART.md) で、npm プロジェクトを例に初期化から実行までを順に確認できます。

## 資料

| 知りたいこと | 資料 |
|---|---|
| ハーネスとは何か | [サイトのトップページ](https://nogataka.github.io/dev-harness/) |
| 最初のタスクを実行する | [docs/QUICKSTART.md](docs/QUICKSTART.md) |
| コマンドとスキルの一覧 | [サイトのコマンド一覧](https://nogataka.github.io/dev-harness/commands.html) |
| Arena / Swarm の実行 | [docs/ORCHESTRATION.md](docs/ORCHESTRATION.md) |
| 仕様・タスク・スプリントの管理 | [docs/PROJECT_KIT.md](docs/PROJECT_KIT.md) |
| 比較評価 | [docs/EVAL_SUITE.md](docs/EVAL_SUITE.md) |
| ログの秘匿 | [docs/LOG_REDACTION.md](docs/LOG_REDACTION.md) |
| 配布と承認の管理 | [docs/RELEASE_HUB.md](docs/RELEASE_HUB.md)・[docs/GOVERNANCE.md](docs/GOVERNANCE.md)・[docs/MANAGED_POLICY.md](docs/MANAGED_POLICY.md)・[docs/RELEASE_PROOF.md](docs/RELEASE_PROOF.md) |

## テスト

リポジトリのルートで実行します。通常の試験はローカルの模擬 CLI で動くため、Claude の利用料はかかりません。

```bash
python3 -m unittest discover -s tests -v
```

## 注意

- `.harness/arena.json` などの計画ファイルに書いたコマンドは、対象リポジトリで実際に実行されます。内容を確かめていない計画ファイルは実行しないでください。
- 保護パスのフックは早めに止めるための仕組みで、安全の境界ではありません。本当の境界は、サンドボックス・OS の権限・保護ブランチ・CI に置いてください。
- DevHarness は push・PR の作成・マージを自動では行いません。

## ライセンス

[MIT](LICENSE)
