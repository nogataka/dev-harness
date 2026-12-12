# ローカル実行: Arena / Swarm

`controller/orchestrate.py` は既存の `controller/run.py` と別の入口です。Gitリポジトリのルートから実行します。Python 3、Git、Claude Code CLI（既定adapter）が必要です。外部へのpush、PR作成、マージは行いません。検証済みの成果は `.harness/orchestration/<run_id>/trees/result` のローカルworktreeと、その中のローカルコミットに残ります。元の作業木は変更しません。

Hubで管理されたリポジトリでは、[管理ポリシーの実行時適用](MANAGED_POLICY.md)に従い、信頼済み起動環境からbindingを指定します。

## 操作

```sh
python3 /絶対パス/dev-harness/controller/orchestrate.py start .harness/arena.json
python3 /絶対パス/dev-harness/controller/orchestrate.py status RUN_ID
python3 /絶対パス/dev-harness/controller/orchestrate.py resume RUN_ID
python3 /絶対パス/dev-harness/controller/orchestrate.py cancel RUN_ID
python3 /絶対パス/dev-harness/controller/orchestrate.py metrics RUN_ID
python3 /絶対パス/dev-harness/controller/orchestrate.py ci RUN_ID --evidence .harness/ci.json
python3 /絶対パス/dev-harness/controller/orchestrate.py deliver RUN_ID --approval .harness/approval.json
```

`start` はrun IDを最初の行に返します。`resume` は保存済みの成功済み工程を再実行しません。開始済みの呼出しや統合が中断された場合は不確定として停止し、自動再試行をしません。`cancel` は中断要求を記録します。実行中のControllerは要求を確認し、自分が起動したプロセスだけを停止します。Controllerが既に終了している場合、古いPIDへ信号は送らず、次の`resume`でCANCELLEDを記録します。runに属するworktreeは、診断のため自動削除しません。既存の利用者worktreeを削除する処理はありません。

## 計画ファイル

このファイルは**信頼できる運用者が作成する実行許可**です。`gates` と `adapter` のargvは対象リポジトリで実際に起動します。未知の計画ファイルを実行しないでください。Claude workerも対象リポジトリのコードを実行できるため、使い捨ての信頼済みリポジトリで試してください。実行前に元の作業木は `.harness/` 以外がクリーンである必要があります。`requires_approval` は明示的に `false` とします。

```json
{
  "mode": "arena",
  "task": {
    "goal": "対象の不具合を修正する",
    "acceptance": ["テストAが成功する", "既存の操作Bが維持される"],
    "requires_approval": false
  },
  "jobs": [{"id": "candidate_a"}, {"id": "candidate_b"}],
  "gates": {
    "lint": ["python3", "-m", "ruff", "check", "."],
    "typecheck": ["python3", "-m", "mypy", "."],
    "test": ["python3", "-m", "pytest", "-q"],
    "e2e": ["python3", "-m", "pytest", "tests/e2e", "-q"]
  },
  "budget": {
    "max_parallel": 2,
    "max_trials": 2,
    "max_seconds": 3600,
    "call_seconds": 900,
    "max_cost_usd": 10,
    "worker_reservation_usd": 2,
    "review_reservation_usd": 1
  },
  "adapter": {"kind": "claude", "worker_model": "sonnet", "reviewer_model": "sonnet"}
}
```

Swarmでは `mode` を `swarm` にし、各jobへ `owns` と必要なら `depends_on` を設定します。例: `{"id":"api","owns":["src/api/**"]}` と `{"id":"ui","owns":["src/ui/**"],"depends_on":["api"]}`。依存先のパッチは後続jobのworktreeへ適用されます。各jobが新たに変更したパスだけを担当範囲と照合します。合格した全jobを依存順に統合し、同一パスの変更は衝突として停止します。各担当の部分成果だけでは全体の受入条件を満たせない場合、job固有の `acceptance` 配列と4種類の `gates` を指定できます。統合後は計画全体の4ゲートと独立レビューを必ず行います。

同じベースのArenaは2候補以上を実行し、全4ゲートと独立レビューを通った候補から変更パス数が最小の候補を選びます。同数ならIDの辞書順です。選択理由と各候補の証拠はstateとeventsへ記録します。失敗候補の差分は統合しません。候補の保存パッチを別の検証用worktreeへ固定し、その木で各ゲートとレビューを行います。worker側の木が後から変わっても検証対象は変わりません。レビューは各受入条件と同数の項目だけを要求し、追加の項目は不合格です。統合後のresult木で4ゲートと全体レビューを再実行し、全成功時だけローカルコミットを作ります。Controllerが作るworktreeとコミットではGit hookを無効にし、コミットのtree IDを検証済みindexのtree IDと照合します。

`adapter.kind` は `claude` または `command` です。`command` はテストやローカル代替Runtime向けで、`worker` と `reviewer` のargv配列、および `capabilities: ["launch","cancel","result","capabilities","errors"]` を指定します。`{prompt}` を各引数内で展開します。workerはstdoutへ `{"ok":true,"cost_usd":0.1}`、reviewerは `{"verdict":"PASS","findings":[],"acceptance":[{"criterion":"受入条件と完全一致","status":"PASS","evidence":"証拠"}],"cost_usd":0.1}` を出力します。Claude adapterはClaude CLIのJSON envelopeを読みます。異常終了、時間切れ、不正JSON、能力不足は停止理由として記録します。

`routing` を使う場合は `difficulty` を `small` / `medium` / `high` / `escalate` とし、`available_models` に `{"name":"sonnet","roles":["worker","reviewer"],"max_difficulty":"high","estimated_cost_usd":1}` のような候補を列挙します。job単位の `difficulty` は全体値を上書きできます。役割・難度・予約費用に合う候補から見積費用が最小のものを選び、理由をstateとeventsへ残します。

`max_seconds` は開始から再開までを含む経過時間です。`max_trials` はworker起動回数です。`max_cost_usd` は省略または `null` の場合だけ無制限、`0` はゼロ上限です。次の呼出し前に見積上限を予約し、結果に費用があれば実測値を計上します。費用が返らなければ予約額を計上し、実測費用は不明として記録します。Claude adapterでは呼出しごとに `--max-budget-usd` を渡します。任意のcommand adapterには費用上限の強制能力を保証できません。費用上限を設定したcommand adapterを使う場合は `allow_unenforced_cost_cap: true` を明示し、実際の課金を伴わないテスト用途に限定してください。通信断後に不確定な有料呼出しを再発行しません。

`state.json`、`events.jsonl`、各jobのpatch・ログ・ゲート結果が証拠です。`metrics` はevent IDで重複を除外し、run/task/job/attempt、費用の既知・不明、失敗理由と該当ログ、要求モデルと応答から確認したモデルの食い違いを示します。イベント記録先が故障してもstateへ欠測を記録し、実行結果と計測欠損を区別します。Runtimeと検査コマンドの出力はメモリ上で[既知の秘密値とcredential fieldを秘匿](LOG_REDACTION.md)してからログへ保存します。これであらゆる秘密を検出できるわけではないため、秘密情報を出力するコマンドは使わないでください。

CI証拠は `{"sha":"<result_commit>","status":"success"}` のJSONを用意します。`ci` はresultの正確なSHAとsuccessだけを照合し、VERIFIEDへ進めます。現時点ではこのファイルの出所を認証しません。実際のCIサービスから取得した結果を運用者が確認して入力してください。`deliver` は `{"operation":"local_delivery","sha":"<result_commit>","approved":true}` の承認JSONがある場合だけローカルの受領記録を1回作ります。再実行は同じ結果を返します。PR作成・マージなどの外部副作用は実装対象外です。
