import json
import builtins
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'controller' / 'orchestrate.py'
sys.path.insert(0, str(ROOT / 'controller'))
from orchestrate import Run, Stopped, choose_model, git, metrics
from runtime_adapter import AdapterError, CommandAdapter


class Orchestration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, check=True)
        subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '--allow-empty', '-qm', 'base'], cwd=self.repo, check=True)
        self.mock = self.repo / '.harness' / 'mock.py'
        self.mock.parent.mkdir()
        self.mock.write_text('''import json,sys
from pathlib import Path
role = sys.argv[1]
if role == "worker":
    job = json.loads(sys.argv[2].split(" Job: ", 1)[1])
    if job["id"] == "slow":
        import time
        time.sleep(20)
    Path("shared.txt" if job["id"].startswith("collision") else job["id"] + ".txt").write_text(job["id"])
    if job["id"] == "mutator":
        import subprocess
        subprocess.Popen([sys.executable,"-c","import time;from pathlib import Path;time.sleep(.7);Path('mutator.txt').write_text('changed')"], stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
    print(json.dumps({"ok": True, "cost_usd": None if job["id"] == "unknown" else 1.5 if job["id"] == "expensive" else 0.1,
                      "modelUsage":{"sonnet-observed":{}} if job["id"] == "one" else {}}))
else:
    task = json.loads(sys.argv[2].split("Task: ",1)[1].split("\\nPatch:",1)[0])
    rows = [{"criterion":x,"status":"PASS","evidence":"mock test"} for x in task["acceptance"]]
    if task["goal"] == "emit_extra_ac" and "complete integrated result" in sys.argv[2]:
        rows.append({"criterion":"unsolicited","status":"PASS","evidence":"extra"})
    print(json.dumps({"verdict":"PASS","findings":[],"acceptance":rows,"cost_usd":0.1}))
''')

    def plan(self, mode, jobs):
        gate = [sys.executable, '-c', 'import pathlib,sys;sys.exit(int(pathlib.Path("bad.txt").exists()))']
        return {'mode': mode, 'task': {'goal': 'write candidate files', 'acceptance': ['A'], 'requires_approval': False},
                'jobs': jobs, 'gates': {k: gate for k in ('lint', 'typecheck', 'test', 'e2e')},
                'budget': {'max_parallel': 2, 'max_trials': 2, 'max_seconds': 60, 'call_seconds': 10,
                           'max_cost_usd': 2, 'worker_reservation_usd': 0.5, 'review_reservation_usd': 0.5,
                           'allow_unenforced_cost_cap': True},
                'adapter': {'kind': 'command', 'capabilities': ['launch', 'cancel', 'result', 'capabilities', 'errors'],
                            'worker': [sys.executable, str(self.mock), 'worker', '{prompt}'],
                            'reviewer': [sys.executable, str(self.mock), 'reviewer', '{prompt}']}}

    def start(self, plan, env=None):
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        proc = subprocess.run([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo, env=env,
                              text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run_id = proc.stdout.splitlines()[0]
        directory = self.repo / '.harness' / 'orchestration' / run_id
        return run_id, directory, json.loads((directory / 'state.json').read_text())

    def test_arena_selects_passing_candidate_and_exact_ci(self):
        run_id, directory, state = self.start(self.plan('arena', [{'id': 'bad'}, {'id': 'good'}]))
        self.assertEqual(state['phase'], 'AWAITING_CI')
        self.assertEqual(state['selected'], 'good')
        result = directory / 'trees' / 'result'
        self.assertTrue((result / 'good.txt').exists())
        self.assertFalse((result / 'bad.txt').exists())
        self.assertEqual(subprocess.run([sys.executable, str(ENTRY), 'resume', run_id], cwd=self.repo).returncode, 0)
        self.assertEqual(subprocess.run([sys.executable, str(ENTRY), 'resume', run_id], cwd=self.repo).returncode, 0)
        evidence = self.repo / '.harness' / 'ci.json'
        evidence.write_text(json.dumps({'sha': 'other', 'status': 'success'}))
        self.assertNotEqual(subprocess.run([sys.executable, str(ENTRY), 'ci', run_id, '--evidence', str(evidence)], cwd=self.repo, capture_output=True).returncode, 0)
        evidence.write_text(json.dumps({'sha': state['result_commit'], 'status': 'success'}))
        self.assertEqual(subprocess.run([sys.executable, str(ENTRY), 'ci', run_id, '--evidence', str(evidence)], cwd=self.repo).returncode, 0)
        self.assertEqual(json.loads((directory / 'state.json').read_text())['phase'], 'VERIFIED')
        approval = self.repo / '.harness' / 'approval.json'
        approval.write_text(json.dumps({'operation': 'local_delivery', 'sha': 'wrong', 'approved': True}))
        self.assertNotEqual(subprocess.run([sys.executable, str(ENTRY), 'deliver', run_id,
                                            '--approval', str(approval)], cwd=self.repo, capture_output=True).returncode, 0)
        approval.write_text(json.dumps({'operation': 'local_delivery', 'sha': state['result_commit'], 'approved': True}))
        command = [sys.executable, str(ENTRY), 'deliver', run_id, '--approval', str(approval)]
        self.assertEqual(subprocess.run(command, cwd=self.repo).returncode, 0)
        self.assertEqual(subprocess.run(command, cwd=self.repo).returncode, 0)
        self.assertEqual(json.loads((directory / 'state.json').read_text())['phase'], 'DELIVERED')
        (directory / 'delivery-receipt.json').write_text('{}')
        self.assertNotEqual(subprocess.run(command, cwd=self.repo, capture_output=True).returncode, 0)

    def test_swarm_preserves_both_changes(self):
        _, directory, state = self.start(self.plan('swarm', [{'id': 'one', 'owns': ['one.txt']},
                                                            {'id': 'two', 'owns': ['two.txt']}]))
        self.assertEqual(state['phase'], 'AWAITING_CI')
        self.assertTrue((directory / 'trees' / 'result' / 'one.txt').exists())
        self.assertTrue((directory / 'trees' / 'result' / 'two.txt').exists())

    def test_swarm_partial_jobs_and_global_final_gate(self):
        plan = self.plan('swarm', [
            {'id': 'one', 'owns': ['one.txt'], 'acceptance': ['one file'],
             'gates': {k: [sys.executable, '-c', 'from pathlib import Path;assert Path("one.txt").exists()']
                       for k in ('lint', 'typecheck', 'test', 'e2e')}},
            {'id': 'two', 'owns': ['two.txt'], 'acceptance': ['two file'],
             'gates': {k: [sys.executable, '-c', 'from pathlib import Path;assert Path("two.txt").exists()']
                       for k in ('lint', 'typecheck', 'test', 'e2e')}}])
        plan['task']['acceptance'] = ['both files']
        plan['gates'] = {k: [sys.executable, '-c',
                             'from pathlib import Path;assert Path("one.txt").exists() and Path("two.txt").exists()']
                         for k in ('lint', 'typecheck', 'test', 'e2e')}
        _, directory, state = self.start(plan)
        self.assertEqual(state['phase'], 'AWAITING_CI')
        self.assertEqual(state['jobs']['result']['phase'], 'PASSED')
        self.assertTrue((directory / 'result-reviewer.log').exists())

    def test_final_review_rejects_unsolicited_acceptance(self):
        plan = self.plan('swarm', [{'id': 'one', 'owns': ['one.txt'], 'acceptance': ['one']},
                                   {'id': 'two', 'owns': ['two.txt'], 'acceptance': ['two']}])
        plan['task']['goal'] = 'emit_extra_ac'
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        proc = subprocess.run([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo,
                              text=True, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        directory = self.repo / '.harness' / 'orchestration' / proc.stdout.splitlines()[0]
        state = json.loads((directory / 'state.json').read_text())
        self.assertEqual(state['reason'], 'result_review_failed_or_mutated')
        self.assertFalse(state.get('result_commit'))

    def test_controller_disables_checkout_and_commit_hooks(self):
        hooks = self.repo / '.git' / 'hooks'
        for name in ('post-checkout', 'pre-commit'):
            hook = hooks / name
            hook.write_text('#!/bin/sh\nprintf hook > unverified.txt\ngit add unverified.txt\n')
            hook.chmod(0o755)
        _, directory, state = self.start(self.plan('arena', [{'id': 'one'}, {'id': 'bad'}]))
        result = directory / 'trees' / 'result'
        self.assertFalse((result / 'unverified.txt').exists())
        self.assertEqual(subprocess.check_output(['git', 'rev-parse', 'HEAD^{tree}'], cwd=result,
                                                 text=True).strip(), state['result_tree'])
        self.assertNotIn('unverified.txt', subprocess.check_output(['git', 'ls-tree', '-r', '--name-only',
                                                                     'HEAD'], cwd=result, text=True))

    def test_swarm_dependency_order(self):
        _, directory, state = self.start(self.plan('swarm', [
            {'id': 'later', 'owns': ['later.txt'], 'depends_on': ['first']},
            {'id': 'first', 'owns': ['first.txt']}]))
        self.assertEqual(state['phase'], 'AWAITING_CI')
        self.assertTrue((directory / 'trees' / 'result' / 'first.txt').exists())
        self.assertTrue((directory / 'trees' / 'result' / 'later.txt').exists())

    def test_swarm_path_collision_stops_integration(self):
        plan = self.plan('swarm', [{'id': 'collision1', 'owns': ['shared.*']},
                                   {'id': 'collision2', 'owns': ['*.txt']}])
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        proc = subprocess.run([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo,
                              text=True, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        directory = self.repo / '.harness' / 'orchestration' / proc.stdout.splitlines()[0]
        state = json.loads((directory / 'state.json').read_text())
        self.assertIn('path_collision', state['reason'])
        self.assertFalse((directory / 'trees' / 'result').exists())
        failure = metrics(directory, state)['failures'][-1]
        self.assertIn('path_collision', failure['reason'])
        self.assertTrue(failure['event_id'])
        self.assertTrue(failure['evidence_logs'])

    def test_resume_refuses_uncertain_worker(self):
        run_id, directory, state = self.start(self.plan('swarm', [{'id': 'one', 'owns': ['one.txt']},
                                                                 {'id': 'two', 'owns': ['two.txt']}]))
        state['phase'] = 'BLOCKED'
        state['jobs']['one']['worker_phase'] = 'RUNNING'
        (directory / 'state.json').write_text(json.dumps(state))
        proc = subprocess.run([sys.executable, str(ENTRY), 'resume', run_id], cwd=self.repo, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b'Uncertain side effect', proc.stderr)
        proc = subprocess.run([sys.executable, str(ENTRY), 'resume', run_id], cwd=self.repo, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b'Uncertain side effect', proc.stderr)

    def test_cancel_running_job_and_ignore_stale_pid(self):
        plan = self.plan('swarm', [{'id': 'slow', 'owns': ['slow.txt']},
                                   {'id': 'two', 'owns': ['two.txt']}])
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        process = subprocess.Popen([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        run_id = process.stdout.readline().strip()
        directory = self.repo / '.harness' / 'orchestration' / run_id
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = json.loads((directory / 'state.json').read_text())
            if state['jobs']['slow'].get('worker_pid'):
                break
            time.sleep(0.05)
        else:
            process.kill()
            self.fail('worker did not start')
        self.assertEqual(subprocess.run([sys.executable, str(ENTRY), 'cancel', run_id], cwd=self.repo).returncode, 0)
        process.communicate(timeout=5)
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(json.loads((directory / 'state.json').read_text())['phase'], 'CANCELLED')
        self.assertFalse((directory / 'trees' / 'result').exists())
        victim = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(5)'], start_new_session=True)
        try:
            state = json.loads((directory / 'state.json').read_text())
            state['jobs']['slow']['worker_pid'] = victim.pid
            (directory / 'state.json').write_text(json.dumps(state))
            self.assertEqual(subprocess.run([sys.executable, str(ENTRY), 'cancel', run_id], cwd=self.repo).returncode, 0)
            self.assertIsNone(victim.poll())
        finally:
            victim.terminate()
            victim.wait()

    def test_explicit_approval_and_zero_cost_cap(self):
        plan = self.plan('arena', [{'id': 'one'}, {'id': 'two'}])
        plan['task'].pop('requires_approval')
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        self.assertNotEqual(subprocess.run([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo,
                                           capture_output=True).returncode, 0)
        plan['task']['requires_approval'] = False
        plan['budget']['max_cost_usd'] = 0
        path.write_text(json.dumps(plan))
        proc = subprocess.run([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo,
                              text=True, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        directory = self.repo / '.harness' / 'orchestration' / proc.stdout.splitlines()[0]
        state = json.loads((directory / 'state.json').read_text())
        self.assertEqual(state['trials'], 0)
        self.assertEqual(state['spent_cost_usd'], 0)

    def test_gate_reads_frozen_patch_even_if_worker_tree_changes_later(self):
        plan = self.plan('arena', [{'id': 'mutator'}, {'id': 'bad'}])
        gate = [sys.executable, '-c', 'import time;from pathlib import Path;time.sleep(.3);assert not Path("mutator.txt").exists() or Path("mutator.txt").read_text()=="mutator";assert not Path("bad.txt").exists()']
        plan['gates'] = {k: gate for k in ('lint', 'typecheck', 'test', 'e2e')}
        _, directory, state = self.start(plan)
        self.assertEqual(state['selected'], 'mutator')
        self.assertEqual((directory / 'trees' / 'result' / 'mutator.txt').read_text(), 'mutator')
        self.assertEqual((directory / 'trees' / 'mutator' / 'mutator.txt').read_text(), 'changed')

    def test_gate_logs_are_redacted_before_persistence(self):
        secret = 'DUMMY-SECRET-6789'
        env = dict(os.environ, DUMMY_TOKEN=secret)
        plan = self.plan('arena', [{'id': 'good'}, {'id': 'bad'}])
        gate = [sys.executable, '-c',
                'import os,pathlib,sys;print("note="+os.environ["DUMMY_TOKEN"]);'
                'print("password=other-private");sys.exit(int(pathlib.Path("bad.txt").exists()))']
        plan['gates'] = {k: gate for k in ('lint', 'typecheck', 'test', 'e2e')}
        _, directory, _ = self.start(plan, env=env)
        for name in ('good-lint.log', 'bad-lint.log', 'result-lint.log'):
            saved = (directory / name).read_text()
            self.assertNotIn(secret, saved)
            self.assertNotIn('other-private', saved)
            self.assertIn('[REDACTED]', saved)

    def test_saved_patch_and_review_result_resume_without_replay(self):
        plan = self.plan('arena', [{'id': 'one'}, {'id': 'two'}])
        directory = self.repo / '.harness' / 'orchestration' / ('a' * 32)
        directory.mkdir(parents=True)
        state = {'run_id': 'a' * 32, 'task_id': 'task', 'phase': 'RUNNING',
                 'base_commit': git(self.repo, 'rev-parse', 'HEAD').decode().strip(),
                 'started_at': time.time(), 'trials': 0, 'spent_cost_usd': 0,
                 'observed_cost_usd': 0, 'unknown_cost_calls': 0, 'reserved_cost_usd': 0,
                 'owned_worktrees': [], 'jobs': {'one': {'phase': 'PENDING'}, 'two': {'phase': 'PENDING'}}}
        run = Run(self.repo, directory, plan, state)
        with patch.object(run, 'freeze_candidate', side_effect=Stopped('interrupted')):
            with self.assertRaises(Stopped):
                run.run_job(plan['jobs'][0])
        self.assertEqual(state['jobs']['one']['phase'], 'PATCH_SAVED')
        run.run_job(plan['jobs'][0])
        run.run_job(plan['jobs'][0])
        events = [json.loads(line) for line in (directory / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(sum(e['event'] == 'call_started' and e.get('role') == 'worker' for e in events), 1)
        state['jobs']['one']['phase'] = 'GATED'
        run.run_job(plan['jobs'][0])
        events = [json.loads(line) for line in (directory / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(sum(e['event'] == 'call_started' and e.get('role') == 'reviewer' for e in events), 1)

    def test_actual_cost_over_reservation_blocks_next_call(self):
        plan = self.plan('arena', [{'id': 'expensive'}, {'id': 'two'}])
        plan['budget']['max_parallel'] = 1
        plan['budget']['max_cost_usd'] = 1
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        proc = subprocess.run([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo,
                              text=True, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        directory = self.repo / '.harness' / 'orchestration' / proc.stdout.splitlines()[0]
        state = json.loads((directory / 'state.json').read_text())
        self.assertEqual(state['trials'], 1)
        self.assertEqual(state['spent_cost_usd'], 1.5)
        self.assertFalse(state['cost_cap_enforced'])
        self.assertEqual(state['jobs']['two']['reason'], 'cost_budget')

    def test_unknown_cost_charges_reservation(self):
        plan = self.plan('arena', [{'id': 'unknown'}, {'id': 'two'}])
        plan['budget']['max_parallel'] = 1
        plan['budget']['max_cost_usd'] = 1
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        proc = subprocess.run([sys.executable, str(ENTRY), 'start', str(path)], cwd=self.repo,
                              text=True, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        directory = self.repo / '.harness' / 'orchestration' / proc.stdout.splitlines()[0]
        state = json.loads((directory / 'state.json').read_text())
        self.assertEqual(state['unknown_cost_calls'], 1)
        self.assertEqual(state['spent_cost_usd'], 0.6)
        self.assertEqual(state['observed_cost_usd'], 0.1)
        self.assertEqual(state['trials'], 1)

    def test_model_routing_and_metrics_deduplicate_events(self):
        plan = self.plan('arena', [{'id': 'one'}, {'id': 'two'}])
        plan['routing'] = {'difficulty': 'medium', 'available_models': [
            {'name': 'slow', 'roles': ['worker', 'reviewer'], 'max_difficulty': 'high', 'estimated_cost_usd': .4},
            {'name': 'fast', 'roles': ['worker', 'reviewer'], 'max_difficulty': 'medium', 'estimated_cost_usd': .2}]}
        self.assertEqual(choose_model(plan, plan['jobs'][0], 'worker', .5)[0], 'fast')
        _, directory, state = self.start(plan)
        self.assertEqual(state['jobs']['one']['worker_model'], 'fast')
        self.assertEqual(state['jobs']['one']['worker_observed_models'], ['sonnet-observed'])
        self.assertTrue(state['jobs']['one']['worker_model_discrepancy'])
        first = (directory / 'events.jsonl').read_text().splitlines()[0]
        with open(directory / 'events.jsonl', 'a') as f:
            f.write(first + '\n')
        report = metrics(directory, state)
        self.assertEqual(report['duplicate_events'], 1)
        self.assertEqual(report['unknown_cost_calls'], 0)
        self.assertTrue(report['telemetry_complete'])
        self.assertTrue(any(row['discrepancy'] for row in report['model_observations']))
        original_open = builtins.open
        def broken_open(file, *args, **kwargs):
            if str(file).endswith('events.jsonl'):
                raise OSError('telemetry unavailable')
            return original_open(file, *args, **kwargs)
        run = Run(self.repo, directory, plan, state)
        with patch('builtins.open', side_effect=broken_open):
            run.checkpoint('telemetry_test')
        self.assertFalse(metrics(directory, state)['telemetry_complete'])

    def test_native_adapter_has_per_call_cost_ceiling(self):
        args = CommandAdapter({'kind': 'claude'}).argv('worker', 'task', .5, 'sonnet')
        self.assertEqual(args[args.index('--max-budget-usd') + 1], '0.5')
        self.assertEqual(args[args.index('--model') + 1], 'sonnet')
        reviewer_args = CommandAdapter({'kind': 'claude'}).argv('reviewer', 'task', acceptance=['first', 'second'])
        self.assertEqual(reviewer_args[reviewer_args.index('--permission-mode') + 1], 'dontAsk')
        self.assertEqual(reviewer_args[reviewer_args.index('--allowedTools') + 1], 'Read,Grep,Glob')
        schema = json.loads(reviewer_args[reviewer_args.index('--json-schema') + 1])
        acceptance_schema = schema['properties']['acceptance']
        self.assertEqual(acceptance_schema['minItems'], 2)
        self.assertEqual(acceptance_schema['maxItems'], 2)
        self.assertEqual(acceptance_schema['items']['properties']['criterion']['enum'], ['first', 'second'])

    def test_adapter_contract_errors(self):
        with self.assertRaises(AdapterError):
            CommandAdapter({'kind': 'command', 'capabilities': ['launch'],
                            'worker': ['x'], 'reviewer': ['x']})
        spec = {'kind': 'command', 'capabilities': ['launch', 'cancel', 'result', 'capabilities', 'errors'],
                'worker': [sys.executable, '-c', 'print("invalid json")'],
                'reviewer': [sys.executable, '-c', 'print("invalid json")']}
        adapter = CommandAdapter(spec)
        with self.assertRaisesRegex(AdapterError, 'invalid_response'):
            adapter.launch('worker', 'task', self.repo, self.repo / '.harness' / 'bad.log', 2, lambda _: None)
        spec['worker'] = [sys.executable, '-c', 'import time;time.sleep(2)']
        adapter = CommandAdapter(spec)
        with self.assertRaisesRegex(AdapterError, 'timeout'):
            adapter.launch('worker', 'task', self.repo, self.repo / '.harness' / 'slow.log', .1, lambda _: None)


if __name__ == '__main__':
    unittest.main()
