"""PreToolUse フック: 守りたい場所への書き込みを、編集の直前に拒否する。"""
import json
import sys
from pathlib import Path

PROTECTED = {".git", ".claude", ".harness", "claude.md"}  # 小文字でそろえて比べる

try:
    event = json.load(sys.stdin)                       # Claude Code から渡される JSON
    root = Path(event["cwd"]).resolve()
    args = event["tool_input"]
    target = (root / (args.get("file_path") or args["notebook_path"])).resolve()
    parts = target.relative_to(root).parts            # プロジェクトの外なら ValueError
    if any(p.casefold() in PROTECTED or p.casefold().startswith(".env") for p in parts):
        raise ValueError(f"保護された場所です: {target}")
except Exception as e:
    print(str(e), file=sys.stderr)                     # 理由は Claude に伝わる
    sys.exit(2)                                        # 2 = この操作を止める
