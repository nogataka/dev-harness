"""練習用の偽エージェント。1 回目はわざと間違え、検査の結果を受け取ると正しく直す。"""
import sys
from pathlib import Path

prompt = sys.argv[1]
if "前回の検査が通りませんでした" in prompt:
    Path("calc.py").write_text("def double(x):\n    return x * 2\n")
    print("検査のログを読み、x * 2 に直しました。")
else:
    Path("calc.py").write_text("def double(x):\n    return x * 3\n")
    print("直しました。完了です。")  # 実はまだ間違っている
