import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'controller'))
from managed_policy import (ENV_BINDING, ManagedPolicyError, check_core,
                            check_orchestration, load_enforced_policy)
from release_hub import build_plugin_zip, init_hub, publish_policy, resolve_policy


def raw_json(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ManagedPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'target'
        self.repo.mkdir()
        self.hub = self.root / 'hub'
        init_hub(self.hub, 'org')
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, check=True)
        subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '--allow-empty', '-qm', 'base'], cwd=self.repo, check=True)

    def install(self, organization, project_id='proj', projects=None):
        release_version = '1.0'
        policy = {'schema_version': '1.0', 'org_id': 'org', 'organization': organization,
                  'projects': projects or {}}
        plugin = self.root / 'plugin' / '.claude-plugin'
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / 'plugin.json').write_text(json.dumps({'name': 'fixture', 'version': release_version}))
        archive = self.root / 'plugin.zip'
        build_plugin_zip(plugin.parent, archive)
        package = publish_policy(self.hub, release_version, policy, archive)
        generation = self.repo / '.harness' / 'hub' / 'generations' / 'gen1'
        generation.mkdir(parents=True)
        for name in ('manifest.json', 'policy.json'):
            shutil.copyfile(Path(package['path']) / name, generation / name)
        effective = resolve_policy(policy, project_id)
        effective_bytes = raw_json(effective)
        (generation / 'effective-policy.json').write_bytes(effective_bytes)
        active = {'project_id': project_id, 'version': release_version, 'generation_id': 'gen1',
                  'package_digest': package['package_digest'], 'controller_schema': '0.1.0'}
        active_bytes = raw_json(active)
        (self.repo / '.harness' / 'hub' / 'active.json').write_bytes(active_bytes)
        binding_dir = self.hub / 'bindings'
        binding_dir.mkdir(mode=0o700, exist_ok=True)
        binding_dir.chmod(0o700)
        binding = binding_dir / (project_id + '.json')
        binding.write_bytes(raw_json({'schema_version': '1.0', 'target': str(self.repo),
                                      'project_id': project_id, 'generation_id': 'gen1',
                                      'package_digest': package['package_digest'],
                                      'active_sha256': digest(active_bytes),
                                      'effective_sha256': digest(effective_bytes)}))
        binding.chmod(0o600)
        return binding

    def test_core_enforces_deny_review_types_gates_and_wall(self):
        binding = self.install({'allow_run': True, 'allowed_types': ['feature', 'bugfix'],
                                'require_review': True, 'required_gates': ['security'],
                                'max_wall_seconds': 50}, projects={'proj': {'allowed_types': ['feature']}})
        with patch.dict(os.environ, {ENV_BINDING: str(binding)}):
            policy = load_enforced_policy(self.repo)
            cfg = {'max_wall_seconds': 300, 'auto_review': True,
                   'commands': {g: ['true'] for g in ('lint', 'typecheck', 'test', 'e2e', 'security')}}
            result = check_core(policy, {'type': 'feature', 'managed': {'allowed_types': ['feature', 'bugfix']}},
                                cfg, ['lint', 'typecheck', 'test', 'e2e'])
            self.assertEqual(result['max_wall_seconds'], 50)
            self.assertIn('security', result['required_gates'])
            self.assertTrue(result['policy_digest'])
            with self.assertRaisesRegex(ManagedPolicyError, 'task type'):
                check_core(policy, {'type': 'bugfix'}, cfg, ['test'])
            cfg['auto_review'] = False
            with self.assertRaisesRegex(ManagedPolicyError, 'review'):
                check_core(policy, {'type': 'feature'}, cfg, ['test'])
            cfg['auto_review'] = True
            del cfg['commands']['security']
            with self.assertRaisesRegex(ManagedPolicyError, 'gate'):
                check_core(policy, {'type': 'feature'}, cfg, ['test'])

    def test_protected_binding_detects_removed_or_corrupt_workspace_pointer(self):
        binding = self.install({'allow_run': False})
        with patch.dict(os.environ, {ENV_BINDING: str(binding)}):
            policy = load_enforced_policy(self.repo)
            with self.assertRaisesRegex(ManagedPolicyError, 'denies'):
                check_core(policy, {'type': 'feature'}, {'max_wall_seconds': 10}, [])
            (self.repo / '.harness' / 'hub' / 'active.json').unlink()
            with self.assertRaises(ManagedPolicyError):
                load_enforced_policy(self.repo)
        with patch.dict(os.environ, {ENV_BINDING: str(binding)}):
            with self.assertRaises(ManagedPolicyError):
                load_enforced_policy(self.repo)

    def test_binding_outside_repo_and_unchanged_effective_policy_required(self):
        binding = self.install({'allow_run': True, 'required_gates': ['test']})
        with patch.dict(os.environ, {ENV_BINDING: str(binding)}):
            self.assertIsNotNone(load_enforced_policy(self.repo))
            effective = self.repo / '.harness' / 'hub' / 'generations' / 'gen1' / 'effective-policy.json'
            effective.write_text('{}')
            with self.assertRaisesRegex(ManagedPolicyError, 'effective policy'):
                load_enforced_policy(self.repo)
        unsafe = self.repo / '.harness' / 'binding.json'
        unsafe.write_bytes(binding.read_bytes())
        with patch.dict(os.environ, {ENV_BINDING: str(unsafe)}):
            with self.assertRaisesRegex(ManagedPolicyError, 'outside'):
                load_enforced_policy(self.repo)
        with patch.dict(os.environ, {ENV_BINDING: str(binding)}):
            binding.chmod(0o666)
            with self.assertRaisesRegex(ManagedPolicyError, 'unsafe'):
                load_enforced_policy(self.repo)
        binding.chmod(0o600)
        alias = self.root / 'alias'
        alias.symlink_to(binding.parent, target_is_directory=True)
        with patch.dict(os.environ, {ENV_BINDING: str(alias / binding.name)}):
            with self.assertRaisesRegex(ManagedPolicyError, 'symlink'):
                load_enforced_policy(self.repo)

    def test_unmanaged_standalone_and_corrupt_visible_active_pointer(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(load_enforced_policy(self.repo))
            active = self.repo / '.harness' / 'hub' / 'active.json'
            active.parent.mkdir(parents=True)
            active.write_text('{}')
            with self.assertRaises(ManagedPolicyError):
                load_enforced_policy(self.repo)

    def test_managed_cost_is_fail_closed_for_unbounded_core_and_command_adapter(self):
        binding = self.install({'allow_run': True, 'budget_cost': 2})
        with patch.dict(os.environ, {ENV_BINDING: str(binding)}):
            policy = load_enforced_policy(self.repo)
        with self.assertRaisesRegex(ManagedPolicyError, 'Core cannot enforce'):
            check_core(policy, {'type': 'feature'}, {'max_wall_seconds': 10}, [])
        plan = {'task': {'type': 'feature'}, 'jobs': [{'id': 'a'}, {'id': 'b'}],
                'gates': {}, 'budget': {'max_seconds': 10, 'max_cost_usd': 3,
                                         'worker_reservation_usd': 1, 'review_reservation_usd': 1},
                'adapter': {'kind': 'command'}}
        with self.assertRaisesRegex(ManagedPolicyError, 'native bounded'):
            check_orchestration(policy, plan)
        plan['adapter']['kind'] = 'claude'
        self.assertEqual(check_orchestration(policy, plan)['max_cost_usd'], 2)

    def test_orchestration_checks_policy_before_any_worker_or_gate(self):
        binding = self.install({'allow_run': False})
        marker = self.root / 'called'
        script = self.root / 'adapter.py'
        script.write_text('from pathlib import Path\nPath(' + repr(str(marker)) + ').write_text("called")\n')
        gate = [sys.executable, str(script)]
        plan = {'mode': 'arena', 'task': {'type': 'feature', 'goal': 'test', 'acceptance': ['A'],
                                           'requires_approval': False},
                'jobs': [{'id': 'a'}, {'id': 'b'}],
                'gates': {k: gate for k in ('lint', 'typecheck', 'test', 'e2e')},
                'budget': {'max_parallel': 2, 'max_trials': 2, 'max_seconds': 30, 'call_seconds': 5},
                'adapter': {'kind': 'command', 'capabilities': ['launch', 'cancel', 'result',
                                                               'capabilities', 'errors'],
                            'worker': gate, 'reviewer': gate}}
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        env = dict(os.environ, **{ENV_BINDING: str(binding)})
        result = subprocess.run([sys.executable, str(ROOT / 'controller' / 'orchestrate.py'),
                                 'start', str(path)], cwd=self.repo, env=env, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())
        self.assertFalse((self.repo / '.harness' / 'orchestration').exists())

    def test_orchestration_runs_managed_extra_gate_and_rechecks_on_resume(self):
        binding = self.install({'allow_run': True, 'allowed_types': ['feature'],
                                'required_gates': ['security'], 'max_wall_seconds': 25})
        script = self.root / 'adapter.py'
        script.write_text('''import json,sys
from pathlib import Path
if sys.argv[1] == 'worker':
    job = json.loads(sys.argv[2].split(' Job: ', 1)[1])
    Path(job['id'] + '.txt').write_text(job['id'])
    print(json.dumps({'ok': True, 'cost_usd': 0}))
else:
    task = json.loads(sys.argv[2].split('Task: ', 1)[1].split('\\nPatch:', 1)[0])
    print(json.dumps({'verdict':'PASS','findings':[],
                      'acceptance':[{'criterion':x,'status':'PASS','evidence':'mock'} for x in task['acceptance']],
                      'cost_usd':0}))
''')
        gate = [sys.executable, '-c', 'pass']
        plan = {'mode': 'arena', 'task': {'type': 'feature', 'goal': 'test', 'acceptance': ['A'],
                                           'requires_approval': False},
                'jobs': [{'id': 'a'}, {'id': 'b'}],
                'gates': {k: gate for k in ('lint', 'typecheck', 'test', 'e2e', 'security')},
                'budget': {'max_parallel': 2, 'max_trials': 2, 'max_seconds': 40, 'call_seconds': 5},
                'adapter': {'kind': 'command', 'capabilities': ['launch', 'cancel', 'result',
                                                               'capabilities', 'errors'],
                            'worker': [sys.executable, str(script), 'worker', '{prompt}'],
                            'reviewer': [sys.executable, str(script), 'reviewer', '{prompt}']}}
        path = self.repo / '.harness' / 'plan.json'
        path.write_text(json.dumps(plan))
        env = dict(os.environ, **{ENV_BINDING: str(binding)})
        entry = [sys.executable, str(ROOT / 'controller' / 'orchestrate.py')]
        result = subprocess.run(entry + ['start', str(path)], cwd=self.repo, env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.splitlines()[0]
        run_dir = self.repo / '.harness' / 'orchestration' / run_id
        state = json.loads((run_dir / 'state.json').read_text())
        self.assertEqual(state['managed_max_seconds'], 25)
        self.assertEqual(len(state['result_gates']), 5)
        for name in ('a-security.log', 'b-security.log', 'result-security.log'):
            self.assertTrue((run_dir / name).exists(), name)
        (self.repo / '.harness' / 'hub' / 'active.json').write_text('{}')
        resumed = subprocess.run(entry + ['resume', run_id], cwd=self.repo, env=env,
                                 capture_output=True, text=True)
        self.assertNotEqual(resumed.returncode, 0)
        self.assertIn('managed', resumed.stderr.lower())


if __name__ == '__main__':
    unittest.main()
