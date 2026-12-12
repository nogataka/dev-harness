#!/usr/bin/env python3
"""mini_harness.py: 学習用の小さなハーネス（DevHarness の考え方を約 190 行で再現）"""
import hashlib
import json
import subprocess
import sys
import uuid
from pathlib import Path

TYPES = {"feature", "bugfix", "refactor"}


# ---- タスク契約 -------------------------------------------------------
def validate_task(task):
    """契約の形が正しければ None、だめなら理由を返す。"""
    if not isinstance(task, dict):
        return "タスクは JSON オブジェクトにしてください"
    if not str(task.get("id", "")).strip():
        return "id がありません"
    if task.get("type") not in TYPES:
        return "type は feature / bugfix / refactor のいずれかです"
    if not str(task.get("goal", "")).strip():
        return "goal がありません"
    acc = task.get("acceptance")
    if not isinstance(acc, list) or not acc or not all(isinstance(a, str) and a.strip() for a in acc):
        return "acceptance は空でない文字列のリストにしてください"
    n = task.get("max_attempts", 3)
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 3:
        return "max_attempts は 1〜3 です"
    return None


# ---- 指紋（改ざん検知） -----------------------------------------------
def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(repo: Path) -> str:
    """Git が追跡しているファイルと未追跡ファイルの中身をまとめたハッシュ。"""
    out = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=repo)
    h = hashlib.sha256()
    for raw in sorted(set(out.split(b"\0")) - {b""}):
        if raw.startswith(b".harness/runs/"):
            continue  # 自分の記録は数えない
        p = repo / raw.decode()
        h.update(raw + b"\0" + (p.read_bytes() if p.is_file() else b"<missing>") + b"\0")
    return h.hexdigest()


# ---- 状態と記録 -------------------------------------------------------
class Run:
    def __init__(self, repo: Path):
        self.repo = repo
        self.dir = repo / ".harness" / "runs" / uuid.uuid4().hex[:12]
        self.dir.mkdir(parents=True)
        self.state = {"run_id": self.dir.name}

    def save(self, phase, **kw):
        """state.json を一時ファイル経由で置き換える（途中で落ちても壊れない）。"""
        self.state.update(kw, phase=phase)
        tmp = self.dir / "state.tmp"
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2))
        tmp.replace(self.dir / "state.json")
        print(f"[{phase}]")

    def block(self, reason):
        self.save("BLOCKED", reason=reason)
        print(f"止めました: {reason}（run: {self.dir.name}）")
        return 1

    def execute(self, argv, name, timeout=300):
        """コマンドを実行し、出力をログに残して終了コードを返す。"""
        with open(self.dir / f"{name}.log", "wb") as log:
            try:
                return subprocess.run(argv, cwd=self.repo, stdout=log,
                                      stderr=subprocess.STDOUT, timeout=timeout).returncode
            except subprocess.TimeoutExpired:
                return 124
            except OSError:
                return 127


def changed_files(repo, base):
    """開始時のコミットから変わったファイル。新しいファイルは .gitignore の対象も含める。"""
    diff = subprocess.check_output(["git", "diff", "--name-only", "-z", base], cwd=repo)
    new = subprocess.check_output(["git", "ls-files", "--others", "-z"], cwd=repo)
    # -z を付けると、特殊な文字を含むパスも引用符なしの元の形で返る
    return [f.decode() for f in (diff + new).split(b"\0") if f]


def fill(argv, prompt):
    """設定のコマンド中の {prompt} を、実際の指示文に置き換える。"""
    return [prompt if a == "{prompt}" else a for a in argv]


# ---- 検査ゲート -------------------------------------------------------
def run_gates(run, commands, attempt):
    results = []
    for name, argv in commands.items():
        code = run.execute(argv, f"{attempt}-{name}")
        results.append({"gate": name, "exit": code, "log": f"{attempt}-{name}.log"})
        print(f"  {name:<6} {'PASS' if code == 0 else 'FAIL'}")
    return results


# ---- 独立レビュー -----------------------------------------------------
REVIEW_PROMPT = """あなたは独立したレビュアーです。ファイルは変更せず、読むだけで確かめてください。
次のタスク契約の受入条件を 1 つずつ確かめ、JSON だけを返してください。
形式: {{"verdict": "PASS か FAIL", "acceptance": [{{"criterion": 条件の原文, "status": "PASS か FAIL", "evidence": 根拠}}]}}
TASK_JSON: {task}"""


def review_passed(log_text, acceptance):
    obj = json.loads(log_text)
    if isinstance(obj, dict) and isinstance(obj.get("result"), str):
        obj = json.loads(obj["result"])  # claude --output-format json の外箱を外す
    rows = obj.get("acceptance", [])
    return (obj.get("verdict") == "PASS"
            and sorted(r.get("criterion") for r in rows) == sorted(acceptance)
            and all(r.get("status") == "PASS" and isinstance(r.get("evidence"), str)
                    and r["evidence"].strip() for r in rows))


def review(run, cfg, task):
    before = fingerprint(run.repo)
    run.save("AWAITING_REVIEW", fingerprint=before)
    prompt = REVIEW_PROMPT.format(task=json.dumps(task, ensure_ascii=False))
    code = run.execute(fill(cfg["reviewer"], prompt), "review")
    if fingerprint(run.repo) != before:
        return run.block("レビューの途中でファイルが変わりました")
    try:
        ok = code == 0 and review_passed((run.dir / "review.log").read_text(), task["acceptance"])
    except (ValueError, AttributeError, TypeError):
        ok = False
    if not ok:
        return run.block("レビューが通りませんでした（review.log を確認）")
    run.save("AWAITING_CI", reason="AI のレビューは通過。人か CI の確認がまだ必要です")
    return 0


# ---- 全体の流れ -------------------------------------------------------
def main(task_path):
    repo = Path.cwd()
    cfg_bytes = (repo / ".harness" / "config.json").read_bytes()
    cfg = json.loads(cfg_bytes)
    task = json.loads(Path(task_path).read_text())
    run = Run(repo)
    run.save("NEW", task_id=task.get("id"))

    error = validate_task(task)
    if error:
        return run.block(error)
    if task.get("requires_approval", True):
        return run.block("承認されていません。契約の requires_approval を false にしてください")
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo).strip():
        return run.block("未コミットの変更があります。きれいな状態から始めてください")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    run.save("PLANNED", base_commit=base, config_digest=digest(cfg_bytes))

    feedback = ""
    for attempt in range(1, task.get("max_attempts", 3) + 1):
        run.save("IMPLEMENTING", attempt=attempt)
        prompt = ("次のタスク契約を満たすように実装してください。\n"
                  + json.dumps(task, ensure_ascii=False) + feedback)
        if run.execute(fill(cfg["agent"], prompt), f"agent-{attempt}", timeout=900) != 0:
            return run.block("エージェントが異常終了しました")
        if digest((repo / ".harness" / "config.json").read_bytes()) != digest(cfg_bytes):
            return run.block("実行中に設定が書き換えられました")
        touched = [f for f in changed_files(repo, base)
                   if any(f == x or f.startswith(x.rstrip("/") + "/") for x in cfg.get("locked", []))]
        if touched:
            return run.block(f"エージェントが検査やレビューの道具を書き換えました: {touched}")

        run.save("VERIFYING")
        before = fingerprint(repo)
        results = run_gates(run, cfg["commands"], attempt)
        run.save("VERIFYING", gates=results)
        if fingerprint(repo) != before:
            return run.block("検査コマンドがファイルを書き換えました")
        if all(r["exit"] == 0 for r in results):
            return review(run, cfg, task)
        failed = [r for r in results if r["exit"] != 0]
        feedback = ("\n\n前回の検査が通りませんでした。ログを読んで直してください: "
                    + json.dumps(failed, ensure_ascii=False) + f"（ログの場所: {run.dir}）")
    return run.block("やり直しの上限に達しました")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
