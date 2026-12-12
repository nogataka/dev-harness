import unittest,sys,json
from pathlib import Path
R=Path(__file__).resolve().parents[1];sys.path.insert(0,str(R/'controller'))
from evaluate import summarize
class Upgrade(unittest.TestCase):
 def test_eval(self):
  self.assertEqual(summarize([{'variant':'a','passed':True,'seconds':2},{'variant':'a','passed':False,'seconds':4}])['a'],{'trials':2,'pass_rate':.5,'mean_seconds':3,'mean_cost':None})
 def test_playbooks(self):
  for p in (R/'skills/run/playbooks').glob('*.md'):
   self.assertNotIn('not implemented',p.read_text().lower())
