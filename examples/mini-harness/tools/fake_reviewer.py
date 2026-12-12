"""練習用の偽レビュアー。ファイルは書き換えず、別のプロセスで関数を呼んで受入条件を確かめる。"""
import json
import subprocess
import sys

task = json.loads(sys.argv[1].split("TASK_JSON:", 1)[1])


def call(expr):
    """確かめる対象のコードは別プロセスで動かし、このプロセスの出力に混ぜない。"""
    p = subprocess.run([sys.executable, "-B", "-c", f"from calc import double; print(repr({expr}))"],
                       capture_output=True, text=True, timeout=30)
    lines = p.stdout.strip().splitlines()
    return lines[-1] if p.returncode == 0 and lines else None


checks = {"double(3) が 6 を返します。": call("double(3)") == "6",
          "double(0) が 0 を返します。": call("double(0)") == "0"}
rows = [{"criterion": c, "status": "PASS" if checks.get(c) else "FAIL",
         "evidence": f"別プロセスで calc.double を呼んで確認: {c}"} for c in task["acceptance"]]
verdict = "PASS" if all(r["status"] == "PASS" for r in rows) else "FAIL"
print(json.dumps({"verdict": verdict, "acceptance": rows}, ensure_ascii=False))
