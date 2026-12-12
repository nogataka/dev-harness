# mini-harness

DevHarness のサイトにある学習ページ「ハーネスを学ぶ」で作る、学習用の小さなハーネスです。
解説: https://nogataka.github.io/dev-harness/learn.html

練習用の偽エージェントと偽レビュアーを使うので、AI の利用料はかかりません。

```bash
cp -R examples/mini-harness ~/mini-harness
cd ~/mini-harness
git init
git add .
git commit -m "mini-harness"
python3 mini_harness.py .harness/tasks/double.json
```

1回目の実装は検査で落ち、2回目で検査とレビューに通って `AWAITING_CI` で止まります。
記録は `.harness/runs/<run ID>/` に残ります。
もう一度動かすときは、`git restore calc.py` でバグ入りの状態に戻してから実行します。

学習用のサンプルです。実際の開発には DevHarness 本体を使ってください。
