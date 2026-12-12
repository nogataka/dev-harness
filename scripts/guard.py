import json,sys
from pathlib import Path
try:
 x=json.load(sys.stdin); root=Path(x['cwd']).resolve(); p=(root/x['tool_input']['file_path']).resolve(); parts=p.relative_to(root).parts
 if any(v in {'.git','.claude','.harness','CLAUDE.md'} or v.startswith('.env') for v in parts): raise ValueError('protected path')
except Exception as e:
 print(str(e),file=sys.stderr);sys.exit(2)
