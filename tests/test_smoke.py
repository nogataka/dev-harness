import unittest,tempfile,subprocess,json,sys
from pathlib import Path
R=Path(__file__).resolve().parents[1]
class Smoke(unittest.TestCase):
 def test_init_and_block(self):
  with tempfile.TemporaryDirectory() as d:
   cmd=[sys.executable,str(R/'controller/run.py')];subprocess.run(cmd+['init'],cwd=d,check=True);self.assertEqual(subprocess.run(cmd+['run','.harness/tasks/example.json'],cwd=d).returncode,1)
 def test_guard(self):
  with tempfile.TemporaryDirectory() as d:
   for path,code in [('src/a.py',0),('.harness/config.json',2),('../escape',2)]:
    self.assertEqual(subprocess.run([sys.executable,str(R/'scripts/guard.py')],input=json.dumps({'cwd':d,'tool_input':{'file_path':path}}),text=True).returncode,code)
 def test_catalog(self):self.assertEqual(len(list((R/'skills/run/playbooks').glob('*.md'))),22)
