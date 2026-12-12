# DevHarness v1.1.0で最初のタスクを実行する

この例では、既存のnpmプロジェクトのREADMEに検査コマンドを追記します。ターミナルは対象アプリのGitルートで開きます。Claude Code、Python 3、Git、プロジェクトの依存関係が必要です。

## 1. 対象プロジェクトを初期化する

`PROJECT_DIR` を実際のパスに置き換えます。`DEVHARNESS_DIR` はDevHarness本体の展開先です。

```bash
export DEVHARNESS_DIR="$HOME/dev-harness"   # git clone した場所
PROJECT_DIR="$HOME/your-project"          # 対象プロジェクトのGitルート
cd "$PROJECT_DIR" && cd "$(git rev-parse --show-toplevel)"
claude --version
claude auth status
git status --short
```

ログインが必要な場合は `claude auth login` を実行します。対象プロジェクトに作業中の変更があれば先に整理し、初回用のブランチを作ります。

```bash
git switch -c chore/devharness-first-run
python3 "$DEVHARNESS_DIR/controller/run.py" init
```

初期化すると `.harness/config.json` と `.harness/tasks/example.json` ができます。Claude Codeを先に開く場合は `claude --plugin-dir "$DEVHARNESS_DIR"` で起動し、入力欄で `/dev-harness:setup` を実行しても同じです。初期化はどちらか1回で十分です。

## 2. 4つの検査コマンドを登録する

```bash
npm run
nano .harness/config.json
```

次は `package.json` に `lint`、`typecheck`、`test`、`test:e2e` がある場合の例です。左側のキーは固定し、右側をそのプロジェクトのCIで実際に使う、1回で終了するコマンドに合わせます。

```json
{
  "version": "0.1.0",
  "max_wall_seconds": 900,
  "auto_review": true,
  "commands": {
    "lint": ["npm", "run", "lint"],
    "typecheck": ["npm", "run", "typecheck"],
    "test": ["npm", "test"],
    "e2e": ["npm", "run", "test:e2e"]
  }
}
```

`version` は設定形式の版なので、DevHarness v1.1.0でも `0.1.0` を指定します。`auto_review` を有効にすると、検査の後に別のClaudeセッションがレビューします。

## 3. 初回設定を保存する

タスクの実行は追跡ファイルがクリーンな状態で始めます。設定を確認してコミットしてください。

```bash
grep -qxF '/.harness/runs/' .gitignore 2>/dev/null ||
  printf '\n/.harness/runs/\n' >> .gitignore
git add -- .gitignore .harness/config.json
git diff --cached
```

```bash
git commit -m "Configure DevHarness checks"
git status --short --untracked-files=no
```

## 4. 自然文で依頼し、内容を確認して実行する

ターミナルで、対象アプリのルートから起動します。セットアップ済みのプロジェクトではここから始められます。Release Hubで管理するプロジェクトは、このページの `run-managed` の起動例を使用します。

```bash
claude --plugin-dir "$DEVHARNESS_DIR"
```

**Claude Codeの入力欄**に、やりたいことを書きます。

```text
/dev-harness:request README.mdに開発時の確認手順を追加してください。package.jsonの検査コマンドと用途を説明し、変更はREADME.mdだけにしてください。
```

Claude Codeは依頼をタスクJSONにまとめ、目的と受入条件を提示します。たとえば「READMEに既存の4つの検査コマンドと用途が載っている」「README以外の追跡ファイルに差分がない」という案なら、次のように返せます。

| 判断 | 返答例 |
|---|---|
| 表示された案を実行する | 「この内容で実行してください」 |
| 修正して見直す | 「初回セットアップの説明も受入条件に追加して、もう一度案を見せてください」 |
| 作業を取りやめる | 「この依頼は取り消してください」 |

下書きは `.harness/runs/.requests/<依頼ID>/request.json` に保存されます。承認すると、確認した内容を `.harness/tasks/request-<依頼ID>.json` に保存し、そのまま既存のControllerが実行します。修正後は新しい内容を確認してから承認します。実装・外部公開・課金に関する既存の権限と、登録した検査コマンドは引き続き適用されます。厳格モード（`verification`）を有効にしている場合に限り、受入条件の文言と運用者が設定済みの検証コマンドを一致させてください。中断後に状態が `UNKNOWN` と表示された場合は、再度依頼する前に `.harness/runs/` の記録を確認してください。

手書きの契約やKitが生成した契約を使う場合は、従来どおりパスを指定します。次は承認済みの `DOC-001.json` がある場合の例です。

<details>
<summary>手書きのタスクJSONを準備する例</summary>

新しいタスクファイルを作る場合は、以下のID・目的・受入条件を確認し、承認する内容を保存します。既存の同名ファイルがある場合は、新しいIDとファイル名を指定します。

```bash
cat > .harness/tasks/DOC-001.json <<'JSON'
{
  "id": "DOC-001",
  "type": "feature",
  "goal": "README.md の「開発時の確認」節に検査コマンドを追記または整理してください。変更対象は README.md だけです。",
  "acceptance": [
    "「開発時の確認」節に npm run lint、npm run typecheck、npm test、npm run test:e2e と、それぞれの用途が記載されています。",
    "README.md 以外の追跡ファイルは変更されていません。"
  ],
  "requires_approval": false,
  "max_attempts": 1
}
JSON
```

</details>

```text
/dev-harness:run .harness/tasks/DOC-001.json
```

## 5. 差分と状態を確認する

実行後、同じプロジェクトのルートで差分と状態を確認します。`RUN_ID` は画面に表示された32桁のIDに置き換えます。

```bash
git diff --name-only
git diff -- README.md
RUN_ID="画面に表示された32桁のID"
python3 -m json.tool ".harness/runs/$RUN_ID/state.json"
```

| 状態 | 確認すること |
|---|---|
| `AWAITING_CI` | 4つの検査と独立レビューが通りました。READMEの差分を確認し、プロジェクトのCIに進みます。 |
| `AWAITING_REVIEW` | レビュー待ちです。`state.json` の `reason` と、生成されていれば同じディレクトリの `review.log` を確認します。 |
| `BLOCKED` | 実行が停止しました。`reason` と、失敗したゲートの `log` に記録されたファイルを確認します。 |

この例はローカル導入用です。すでにRelease Hubが管理するプロジェクトは、配布済みのPluginと組織ポリシーを使うため、登録されたHubパス・プロジェクトIDで起動します。

```bash
python3 "$DEVHARNESS_DIR/controller/release_hub.py" --hub "/path/to/release-hub" \
  run-managed "$PWD" "登録済みプロジェクトID"
```
