import unittest,tempfile,subprocess,sys,json,os
from pathlib import Path
R=Path(__file__).resolve().parents[1];sys.path.insert(0,str(R/'controller'))
from quality import fingerprint,review_result,execute
class Quality(unittest.TestCase):
 def test_review(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'review';r={'verdict':'PASS','findings':[],'acceptance':[{'criterion':'A','status':'PASS','evidence':'test_a'}]};p.write_text(json.dumps({'result':json.dumps(r)}));self.assertTrue(review_result(p,['A']));self.assertFalse(review_result(p,['A','B']));r['findings']=['risk'];p.write_text(json.dumps(r));self.assertFalse(review_result(p,['A']))
   r['findings']=[];p.write_text(json.dumps({'structured_output':r}));self.assertTrue(review_result(p,['A']))
 def test_fingerprint(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);subprocess.run(['git','init','-q'],cwd=p,check=True);(p/'a').write_text('a');a=fingerprint(p);(p/'a').write_text('b');self.assertNotEqual(a,fingerprint(p));b=fingerprint(p);(p/'.harness/runs/x').mkdir(parents=True);(p/'.harness/runs/x/log').write_text('log');self.assertEqual(b,fingerprint(p))
 def test_timeout(self):
  with tempfile.TemporaryDirectory() as d:
   self.assertEqual(execute([sys.executable,'-c','import time;time.sleep(10)'],Path(d),Path(d)/'log',.1),124)
 def test_mock_workflow(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);subprocess.run(['git','init','-q'],cwd=p,check=True);subprocess.run(['git','-c','user.name=Test','-c','user.email=test@example.invalid','commit','--allow-empty','-qm','base'],cwd=p,check=True)
   cmd=[sys.executable,str(R/'controller/run.py')];subprocess.run(cmd+['init'],cwd=p,check=True);h=p/'.harness';cfg=json.loads((h/'config.json').read_text());cfg.update(auto_review=True,commands={k:[sys.executable,'-c','pass'] for k in ['lint','typecheck','test','e2e']});(h/'config.json').write_text(json.dumps(cfg));task=h/'tasks/example.json';t=json.loads(task.read_text());t['requires_approval']=False;task.write_text(json.dumps(t));bin=p/'bin';bin.mkdir();fake=bin/'claude';fake.write_text('#!'+sys.executable+'\nimport sys,json\nif "--output-format" in sys.argv: print(json.dumps({"result":json.dumps({"verdict":"PASS","findings":[],"acceptance":[{"criterion":"AC-1: describe expected behavior","status":"PASS","evidence":"mock"}]})}))\n');fake.chmod(0o755);env=dict(os.environ,PATH=str(bin)+os.pathsep+os.environ['PATH']);subprocess.run(cmd+['run',str(task)],cwd=p,env=env,check=True);run=next((h/'runs').iterdir());self.assertEqual(json.loads((run/'state.json').read_text())['phase'],'AWAITING_CI')
