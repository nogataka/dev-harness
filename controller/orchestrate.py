"""Local, checkpointed Arena/Swarm orchestration. No remote publication."""
import argparse
import fcntl
import fnmatch
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from quality import fingerprint, review_result
from managed_policy import ManagedPolicyError, check_orchestration, load_enforced_policy
from log_redaction import redact_payload, run_redacted
from runtime_adapter import AdapterError, CommandAdapter

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_GATES = ('lint', 'typecheck', 'test', 'e2e')
DIFFICULTY = {'small': 0, 'medium': 1, 'high': 2, 'escalate': 3}


class Stopped(Exception):
    pass


def git(repo, *args, input_bytes=None):
    p = subprocess.run(['git', *args], cwd=repo, input=input_bytes, capture_output=True)
    if p.returncode:
        raise Stopped('git ' + ' '.join(args[:2]) + ': ' + p.stderr.decode(errors='replace').strip())
    return p.stdout


def sha(data):
    return hashlib.sha256(data).hexdigest()


def source_fingerprint(repo):
    """Hash user source, excluding controller-owned .harness state and worktrees."""
    names = git(repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard').split(b'\0')
    digest = hashlib.sha256()
    for raw in sorted(set(names) - {b''}):
        if raw == b'.harness' or raw.startswith(b'.harness/'):
            continue
        path = repo / os.fsdecode(raw)
        digest.update(raw + b'\0')
        if path.is_symlink():
            digest.update(b'L' + os.fsencode(os.readlink(path)))
        elif path.is_file():
            digest.update(b'F' + path.read_bytes() + str(path.stat().st_mode).encode())
        else:
            digest.update(b'M')
        digest.update(b'\0')
    return digest.hexdigest()


def save_json(path, value):
    temp = path.with_suffix('.tmp')
    with open(temp, 'w') as f:
        json.dump(value, f, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def validate(plan):
    if not isinstance(plan, dict) or plan.get('mode') not in ('arena', 'swarm'):
        raise Stopped('mode must be arena or swarm')
    task = plan.get('task')
    if not isinstance(task, dict) or not isinstance(task.get('goal'), str) or not task['goal'].strip() or not isinstance(task.get('acceptance'), list) or not task['acceptance'] or not all(isinstance(x, str) and x.strip() for x in task['acceptance']) or len(set(task['acceptance'])) != len(task['acceptance']) or task.get('requires_approval') is not False:
        raise Stopped('Invalid or approval-required task')
    jobs = plan.get('jobs')
    if not isinstance(jobs, list) or len(jobs) < 2 or len(jobs) > 16:
        raise Stopped('Provide 2 to 16 jobs')
    ids = [j.get('id') for j in jobs if isinstance(j, dict)]
    if len(ids) != len(jobs) or not all(isinstance(x, str) and x and x != 'result' and all(c.isalnum() or c in '-_' for c in x) for x in ids) or len(set(ids)) != len(ids):
        raise Stopped('Job IDs must be unique safe names')
    for j in jobs:
        deps = j.get('depends_on', [])
        owners = j.get('owns', [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps) or len(set(deps)) != len(deps) or any(d not in ids or d == j['id'] for d in deps):
            raise Stopped('Invalid job dependency')
        if plan['mode'] == 'arena' and deps:
            raise Stopped('Arena candidates must share one base')
        if plan['mode'] == 'swarm' and (not isinstance(owners, list) or not owners or not all(isinstance(p, str) and p and not p.startswith(('/', '.harness')) and '..' not in Path(p).parts for p in owners)):
            raise Stopped('Swarm jobs require safe ownership patterns')
        if 'acceptance' in j and (not isinstance(j['acceptance'], list) or not j['acceptance'] or
                                 not all(isinstance(x, str) and x.strip() for x in j['acceptance']) or
                                 len(set(j['acceptance'])) != len(j['acceptance'])):
            raise Stopped('Invalid job acceptance')
        if 'gates' in j and (not isinstance(j['gates'], dict) or any(
                not isinstance(j['gates'].get(k), list) or not j['gates'][k] or
                not all(isinstance(v, str) for v in j['gates'][k]) for k in REQUIRED_GATES)):
            raise Stopped('Invalid job gates')
    if plan['mode'] == 'swarm':
        for a in jobs:
            for b in jobs:
                if a is not b and set(a['owns']) & set(b['owns']):
                    raise Stopped('Overlapping ownership patterns')
    pending = {j['id']: set(j.get('depends_on', [])) for j in jobs}
    ready = set()
    while pending:
        next_ready = {j for j, deps in pending.items() if deps <= ready}
        if not next_ready:
            raise Stopped('Dependency cycle')
        ready |= next_ready
        for j in next_ready:
            del pending[j]
    gates = plan.get('gates')
    if not isinstance(gates, dict) or any(not isinstance(gates.get(k), list) or not gates[k] or not all(isinstance(v, str) for v in gates[k]) for k in REQUIRED_GATES):
        raise Stopped('Four trusted gate argv arrays are required')
    budget = plan.get('budget', {})
    if (not isinstance(budget, dict) or type(budget.get('max_parallel')) is not int or
            not 1 <= budget['max_parallel'] <= 8 or type(budget.get('max_trials')) is not int or
            budget['max_trials'] < len(jobs) or any(type(budget.get(k)) not in (int, float) or
            not math.isfinite(budget[k]) or budget[k] <= 0 for k in ('max_seconds', 'call_seconds'))):
        raise Stopped('Invalid time, parallel or trial budget')
    for key in ('max_cost_usd', 'worker_reservation_usd', 'review_reservation_usd'):
        value = budget.get(key, None if key == 'max_cost_usd' else 0)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise Stopped('Invalid cost budget')
    if budget.get('max_cost_usd') is not None and not budget.get('worker_reservation_usd', 0):
        raise Stopped('Cost limit requires worker reservation')
    if budget.get('max_cost_usd') is not None and not budget.get('review_reservation_usd', 0):
        raise Stopped('Cost limit requires reviewer reservation')
    adapter = CommandAdapter(plan.get('adapter', {'kind': 'claude'}))
    if adapter.kind == 'command' and budget.get('max_cost_usd') is not None and budget.get('allow_unenforced_cost_cap') is not True:
        raise Stopped('Command adapter requires explicit acknowledgement of unenforced cost cap')
    routing = plan.get('routing')
    if routing is not None:
        if (not isinstance(routing, dict) or routing.get('difficulty') not in DIFFICULTY or
                not isinstance(routing.get('available_models'), list) or not routing['available_models']):
            raise Stopped('Invalid model routing')
        for model in routing['available_models']:
            if (not isinstance(model, dict) or not isinstance(model.get('name'), str) or
                    not model['name'] or not isinstance(model.get('roles'), list) or
                    not model['roles'] or any(role not in ('worker', 'reviewer') for role in model['roles']) or
                    model.get('max_difficulty') not in DIFFICULTY or
                    type(model.get('estimated_cost_usd')) not in (int, float) or
                    not math.isfinite(model['estimated_cost_usd']) or model['estimated_cost_usd'] < 0):
                raise Stopped('Invalid available model')
        if any(j.get('difficulty', routing['difficulty']) not in DIFFICULTY for j in jobs):
            raise Stopped('Invalid job difficulty')


def choose_model(plan, job, role, reservation):
    routing = plan.get('routing')
    if routing is None:
        model = plan.get('adapter', {}).get(role + '_model')
        return model, 'Configured ' + role + ' model' if model else 'Adapter default model'
    difficulty = job.get('difficulty', routing['difficulty'])
    candidates = [m for m in routing['available_models'] if role in m['roles'] and
                  DIFFICULTY[m['max_difficulty']] >= DIFFICULTY[difficulty] and
                  (reservation is None or m['estimated_cost_usd'] <= reservation)]
    if not candidates:
        raise Stopped('no_available_model_for_' + role + '_' + difficulty)
    winner = min(candidates, key=lambda m: (m['estimated_cost_usd'], m['name']))
    return winner['name'], ('Available for ' + role + ' at ' + difficulty +
                            '; lowest estimated cost, then name')


def ordered_jobs(jobs):
    """Stable topological order, using manifest order to break ties."""
    remaining = list(jobs)
    ordered = []
    while remaining:
        ready = next((j for j in remaining if set(j.get('depends_on', [])) <= {x['id'] for x in ordered}), None)
        if ready is None:
            raise Stopped('Dependency cycle')
        ordered.append(ready)
        remaining.remove(ready)
    return ordered


class Run:
    def __init__(self, repo, directory, plan, state):
        self.repo, self.directory, self.plan, self.state = repo, directory, plan, state
        self.lock = threading.RLock()
        self.adapter = CommandAdapter(plan.get('adapter', {'kind': 'claude'}))
        self.budget = dict(plan['budget'])
        if state.get('managed_max_seconds') is not None:
            self.budget['max_seconds'] = min(self.budget['max_seconds'], state['managed_max_seconds'])
        if state.get('managed_max_cost_usd') is not None:
            current = self.budget.get('max_cost_usd')
            self.budget['max_cost_usd'] = min(current, state['managed_max_cost_usd']) if current is not None else state['managed_max_cost_usd']
        self.gate_names = tuple(dict.fromkeys((*REQUIRED_GATES, *state.get('managed_required_gates', []))))

    def checkpoint(self, event, **details):
        with self.lock:
            self.state['last_activity_at'] = time.time()
            save_json(self.directory / 'state.json', redact_payload(self.state))
            job_id = details.get('job_id')
            row = {'event_id': uuid.uuid4().hex, 'run_id': self.state['run_id'],
                   'task_id': self.state['task_id'], 'job_id': job_id,
                   'policy_digest': self.state.get('managed_policy_digest'),
                   'attempt': self.state['jobs'].get(job_id, {}).get('attempt'),
                   'at': self.state['last_activity_at'], 'event': event, **details}
            row = redact_payload(row)
            try:
                with open(self.directory / 'events.jsonl', 'a') as f:
                    f.write(json.dumps(row, sort_keys=True) + '\n')
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as exc:
                self.state['telemetry_errors'] = self.state.get('telemetry_errors', 0) + 1
                self.state['last_telemetry_error'] = type(exc).__name__
                save_json(self.directory / 'state.json', redact_payload(self.state))

    def reserve(self, job_id, role):
        with self.lock:
            if self.state.get('cancelled') or self.cancellation_requested():
                raise Stopped('cancelled')
            remaining = self.budget['max_seconds'] - (time.time() - self.state['started_at'])
            if remaining <= 0:
                raise Stopped('time_budget')
            if role == 'worker' and self.state['trials'] >= self.budget['max_trials']:
                raise Stopped('trial_budget')
            cost = self.budget.get(('review' if role == 'reviewer' else role) + '_reservation_usd', 0)
            if self.budget.get('max_cost_usd') is not None and self.state['spent_cost_usd'] + self.state['reserved_cost_usd'] + cost > self.budget['max_cost_usd']:
                raise Stopped('cost_budget')
            self.state['reserved_cost_usd'] += cost
            if role == 'worker':
                self.state['trials'] += 1
            item = self.state['jobs'][job_id]
            if role == 'worker':
                item['attempt'] = self.state['trials']
            item[role + '_phase'] = 'STARTING'
            item[role + '_reservation_usd'] = cost
            self.checkpoint('reserved', job_id=job_id, role=role, cost_reservation_usd=cost)
            return min(remaining, self.budget['call_seconds']), cost

    def finish_call(self, job_id, role, outcome, error=None):
        with self.lock:
            item = self.state['jobs'][job_id]
            reservation = item.pop(role + '_reservation_usd', 0)
            self.state['reserved_cost_usd'] -= reservation
            actual = outcome.get('cost_usd') if outcome else None
            self.state['spent_cost_usd'] += reservation if actual is None else actual
            if actual is None:
                self.state['unknown_cost_calls'] += 1
            else:
                self.state['observed_cost_usd'] += actual
            item[role + '_cost_usd'] = actual
            if outcome:
                item[role + '_observed_models'] = outcome.get('observed_models', [])
                item[role + '_model_discrepancy'] = outcome.get('model_discrepancy', False)
            item[role + '_phase'] = 'DONE' if error is None else 'FAILED'
            item.pop(role + '_pid', None)
            if error:
                item[role + '_error'] = error
            self.checkpoint('call_finished', job_id=job_id, role=role, error=error,
                            cost_usd=actual, elapsed_seconds=outcome.get('elapsed_seconds') if outcome else None,
                            observed_models=outcome.get('observed_models', []) if outcome else [],
                            model_discrepancy=outcome.get('model_discrepancy', False) if outcome else None)

    def call(self, job_id, role, prompt, cwd, acceptance=None):
        job = next((j for j in self.plan['jobs'] if j['id'] == job_id), {'id': 'result'})
        reservation_limit = self.budget.get(('review' if role == 'reviewer' else role) + '_reservation_usd')
        model, rationale = choose_model(self.plan, job, role, reservation_limit)
        timeout, reservation = self.reserve(job_id, role)
        log = self.directory / (job_id + '-' + role + '.log')
        with self.lock:
            self.state['jobs'][job_id][role + '_model'] = model
            self.state['jobs'][job_id][role + '_routing_reason'] = rationale
            self.checkpoint('model_selected', job_id=job_id, role=role, model=model, rationale=rationale)
        def started(pid):
            with self.lock:
                item = self.state['jobs'][job_id]
                item[role + '_pid'] = pid
                item[role + '_phase'] = 'RUNNING'
                self.checkpoint('call_started', job_id=job_id, role=role, pid=pid)
        try:
            cap = reservation if self.budget.get('max_cost_usd') is not None and self.adapter.kind == 'claude' else None
            result = self.adapter.launch(role, prompt, cwd, log, timeout, started, self.cancellation_requested,
                                         max_budget_usd=cap, model=model, acceptance=acceptance)
        except (AdapterError, KeyboardInterrupt) as exc:
            self.finish_call(job_id, role, None, str(exc))
            raise Stopped(str(exc)) from exc
        self.finish_call(job_id, role, result)
        return log

    def tree(self, job_id):
        return self.directory / 'trees' / job_id

    def verified_tree(self, job_id):
        return self.directory / 'verification' / job_id

    def verify_proof(self, job_id):
        item = self.state['jobs'][job_id]
        patch = (self.directory / (job_id + '.patch')).read_bytes()
        if sha(patch) != item['patch_sha256']:
            raise Stopped('patch_changed')
        tree = self.verified_tree(job_id)
        if fingerprint(tree) != item['verified_fingerprint']:
            raise Stopped('verified_tree_changed')
        current = git(tree, 'diff', '--cached', '--binary', item['baseline_tree'])
        if current != patch or git(tree, 'diff', '--binary'):
            raise Stopped('verified_patch_mismatch')
        return tree

    def freeze_candidate(self, job):
        jid = job['id']
        item = self.state['jobs'][jid]
        target = self.verified_tree(jid)
        if target.exists():
            raise Stopped('uncertain_verification_tree')
        item['phase'] = 'FREEZING'
        self.checkpoint('verification_tree_intent', job_id=jid)
        target.parent.mkdir(exist_ok=True)
        git(self.repo, '-c', 'core.hooksPath=/dev/null', 'worktree', 'add', '--detach', str(target), self.state['base_commit'])
        self.state['owned_worktrees'].append(str(target))
        self.checkpoint('verification_tree_created', job_id=jid)
        for dep in job.get('depends_on', []):
            git(target, 'apply', '--index', input_bytes=(self.directory / (dep + '.patch')).read_bytes())
        if git(target, 'write-tree').decode().strip() != item['baseline_tree']:
            raise Stopped('dependency_baseline_changed')
        patch = (self.directory / (jid + '.patch')).read_bytes()
        if sha(patch) != item['patch_sha256']:
            raise Stopped('patch_changed')
        git(target, 'apply', '--index', input_bytes=patch)
        item['verified_fingerprint'] = fingerprint(target)
        if git(target, 'diff', '--cached', '--binary', item['baseline_tree']) != patch:
            raise Stopped('verified_patch_mismatch')
        item['phase'] = 'SNAPSHOTTED'
        self.checkpoint('candidate_frozen', job_id=jid, fingerprint=item['verified_fingerprint'])

    def cancellation_requested(self):
        return (self.directory / 'cancel.request').exists()

    def gate(self, argv, tree, log):
        remaining = self.budget['max_seconds'] - (time.time() - self.state['started_at'])
        if remaining <= 0:
            raise Stopped('time_budget')
        try:
            outcome = run_redacted(argv, tree, log, min(self.budget['call_seconds'], remaining),
                                   should_cancel=self.cancellation_requested)
        except OSError:
            return 127
        if outcome.reason == 'cancelled':
            raise Stopped('cancelled')
        return outcome.returncode

    def changed(self, tree, baseline):
        git(tree, 'add', '-A')
        names = git(tree, 'diff', '--cached', '--name-only', '-z', baseline).split(b'\0')
        paths = [os.fsdecode(x) for x in names if x]
        patch = git(tree, 'diff', '--cached', '--binary', baseline)
        return paths, patch

    def run_job(self, job):
        jid = job['id']
        item = self.state['jobs'][jid]
        tree = self.tree(jid)
        if item['phase'] == 'PENDING':
            if tree.exists():
                raise Stopped('uncertain_worktree_creation')
            tree.parent.mkdir(exist_ok=True)
            git(self.repo, '-c', 'core.hooksPath=/dev/null', 'worktree', 'add', '--detach', str(tree), self.state['base_commit'])
            self.state['owned_worktrees'].append(str(tree))
            item['phase'] = 'CREATING'
            self.checkpoint('worktree_created', job_id=jid)
            if job.get('depends_on'):
                for dep in job['depends_on']:
                    patch = (self.directory / (dep + '.patch')).read_bytes()
                    if patch:
                        git(tree, 'apply', '--index', input_bytes=patch)
            item['baseline_tree'] = git(tree, 'write-tree').decode().strip()
            item['phase'] = 'PREPARED'
            self.checkpoint('worktree_prepared', job_id=jid)
        if item['phase'] == 'PREPARED':
            prompt = ('Implement only this job in this isolated worktree. Do not publish, merge, delete data, or use paid services. '
                      'Respect ownership and acceptance. Task: ' + json.dumps(self.plan['task']) +
                      ' Job: ' + json.dumps(job))
            if item.get('worker_phase') == 'FAILED':
                raise Stopped('worker_failed')
            if item.get('worker_phase') != 'DONE':
                self.call(jid, 'worker', prompt, tree)
            item['phase'] = 'WORKED'
            self.checkpoint('worker_completed', job_id=jid)
        if item['phase'] == 'WORKED':
            item['phase'] = 'SNAPSHOTTING'
            self.checkpoint('snapshot_started', job_id=jid)
            paths, patch = self.changed(tree, item['baseline_tree'])
            if not paths:
                raise Stopped('empty_candidate')
            if any(p.startswith('.harness/') or p == '.harness' or p.startswith('.git/') for p in paths):
                raise Stopped('protected_path')
            if self.plan['mode'] == 'swarm' and any(not any(fnmatch.fnmatchcase(p, pattern) for pattern in job['owns']) for p in paths):
                raise Stopped('ownership_violation')
            item['paths'] = paths
            (self.directory / (jid + '.patch')).write_bytes(patch)
            item['patch_sha256'] = sha(patch)
            item['phase'] = 'PATCH_SAVED'
            self.checkpoint('snapshot', job_id=jid, paths=paths, patch_sha256=sha(patch))
        if item['phase'] == 'PATCH_SAVED':
            self.freeze_candidate(job)
        if item['phase'] == 'SNAPSHOTTED':
            verified = self.verify_proof(jid)
            item['phase'] = 'GATING'
            self.checkpoint('gates_started', job_id=jid)
            gate_results = []
            for name in self.gate_names:
                self.verify_proof(jid)
                log = self.directory / (jid + '-' + name + '.log')
                rc = self.gate(job.get('gates', self.plan['gates'])[name], verified, log)
                self.verify_proof(jid)
                gate_results.append({'gate': name, 'exit': rc, 'log': log.name})
            item['gates'] = gate_results
            item['phase'] = 'GATED'
            self.checkpoint('gates_completed', job_id=jid, gates=gate_results)
        if item['phase'] == 'GATED':
            if any(g['exit'] for g in item['gates']):
                raise Stopped('gate_failed')
            verified = self.verify_proof(jid)
            patch = (self.directory / (jid + '.patch')).read_text(errors='replace')
            review_task = dict(self.plan['task'])
            review_task['acceptance'] = job.get('acceptance', review_task['acceptance'])
            prompt = ('Independently review this candidate against every acceptance criterion. Return exactly '
                      + str(len(review_task['acceptance'])) + ' acceptance entries, one for each supplied criterion '
                      'and no additional entries. Return only JSON '
                      'with verdict PASS or FAIL, findings array, and acceptance array of criterion, status, evidence. '
                      'Findings must contain unresolved defects, concrete counterexamples, or missing proof only; '
                      'put informational context in criterion evidence. Read only. Task: ' +
                      json.dumps(review_task) + '\nPatch:\n' + patch)
            if item.get('reviewer_phase') == 'FAILED':
                raise Stopped('reviewer_failed')
            log = self.directory / (jid + '-reviewer.log')
            if item.get('reviewer_phase') != 'DONE':
                log = self.call(jid, 'reviewer', prompt, verified, acceptance=review_task['acceptance'])
            self.verify_proof(jid)
            if not review_result(log, review_task['acceptance']):
                raise Stopped('review_failed')
            item['phase'] = 'PASSED'
            self.checkpoint('candidate_passed', job_id=jid)
        if item['phase'] != 'PASSED':
            raise Stopped('uncertain_job_phase: ' + item['phase'])
        return jid

    def execute(self):
        jobs = {j['id']: j for j in self.plan['jobs']}
        while True:
            pending = [j for j in self.plan['jobs'] if self.state['jobs'][j['id']]['phase'] not in ('PASSED', 'FAILED')]
            if not pending:
                break
            ready = [j for j in pending if all(self.state['jobs'][d]['phase'] == 'PASSED' for d in j.get('depends_on', []))]
            if not ready:
                break
            with ThreadPoolExecutor(max_workers=self.budget['max_parallel']) as pool:
                futures = {pool.submit(self.run_job, j): j['id'] for j in ready[:self.budget['max_parallel']]}
                for future in as_completed(futures):
                    jid = futures[future]
                    try:
                        future.result()
                    except Exception as exc:
                        with self.lock:
                            item = self.state['jobs'][jid]
                            item['phase'] = 'FAILED'
                            item['reason'] = str(exc)
                            self.checkpoint('candidate_failed', job_id=jid, reason=str(exc))
            if self.state.get('cancelled') or self.cancellation_requested():
                raise Stopped('cancelled')
        passed = [j for j in self.plan['jobs'] if self.state['jobs'][j['id']]['phase'] == 'PASSED']
        if self.plan['mode'] == 'swarm' and len(passed) != len(jobs):
            raise Stopped('swarm_incomplete')
        if self.plan['mode'] == 'arena' and not passed:
            raise Stopped('arena_no_passing_candidate')
        if self.plan['mode'] == 'arena':
            selected = min(passed, key=lambda j: (len(self.state['jobs'][j['id']]['paths']), j['id']))['id']
            rationale = 'All selected gates and independent review passed; fewest changed paths, then job ID.'
            ordered = [selected]
        else:
            ordered = [j['id'] for j in ordered_jobs(self.plan['jobs'])]
            selected = None
            rationale = 'All owned jobs passed gates and review; integrated in dependency and manifest order.'
        self.integrate(ordered, selected, rationale)

    def integrate(self, ordered, selected, rationale):
        if self.cancellation_requested():
            raise Stopped('cancelled')
        paths = {}
        for jid in ordered:
            self.verify_proof(jid)
            for path in self.state['jobs'][jid]['paths']:
                if path in paths:
                    raise Stopped('path_collision: ' + path + ' (' + paths[path] + ', ' + jid + ')')
                paths[path] = jid
        result = self.tree('result')
        if self.state['phase'] != 'INTEGRATING':
            self.state['phase'] = 'INTEGRATING'
            self.state['selected'] = selected
            self.state['selection_rationale'] = rationale
            self.checkpoint('integration_started', selected=selected, rationale=rationale)
        if not result.exists():
            git(self.repo, '-c', 'core.hooksPath=/dev/null', 'worktree', 'add', '--detach', str(result), self.state['base_commit'])
            self.state['owned_worktrees'].append(str(result))
            self.checkpoint('result_worktree_created')
        # A resume never reapplies an uncertain patch. A partial integration is held for inspection.
        if self.state.get('integration_started'):
            raise Stopped('uncertain_integration')
        self.state['integration_started'] = True
        self.checkpoint('integration_apply_intent')
        for jid in ordered:
            patch = (self.directory / (jid + '.patch')).read_bytes()
            if sha(patch) != self.state['jobs'][jid]['patch_sha256']:
                raise Stopped('patch_changed')
            git(result, 'apply', '--index', input_bytes=patch)
        fingerprint_before = fingerprint(result)
        index_before = git(result, 'write-tree')
        gates = []
        for name in self.gate_names:
            log = self.directory / ('result-' + name + '.log')
            rc = self.gate(self.plan['gates'][name], result, log)
            if (fingerprint(result) != fingerprint_before or git(result, 'write-tree') != index_before or
                    git(result, 'diff', '--binary')):
                raise Stopped('result_gate_mutated_tree')
            gates.append({'gate': name, 'exit': rc, 'log': log.name})
        self.state['result_gates'] = gates
        self.checkpoint('result_gates_completed', gates=gates)
        if any(x['exit'] for x in gates):
            raise Stopped('result_gate_failed')
        if self.cancellation_requested():
            raise Stopped('cancelled')
        self.state['jobs'].setdefault('result', {'phase': 'GATED'})
        result_patch = git(result, 'diff', '--cached', '--binary', self.state['base_commit']).decode(errors='replace')
        prompt = ('Independently review the complete integrated result against every global acceptance criterion. '
                  'Return exactly ' + str(len(self.plan['task']['acceptance'])) +
                  ' acceptance entries, one for each supplied criterion and no additional entries. '
                  'Return only JSON with verdict PASS or FAIL, findings array, and acceptance array of criterion, '
                  'status, evidence. Findings are unresolved defects or missing proof only. Read only. Task: ' +
                  json.dumps(self.plan['task']) + '\nPatch:\n' + result_patch)
        before = fingerprint(result)
        before_index = git(result, 'write-tree')
        review_log = self.call('result', 'reviewer', prompt, result,
                               acceptance=self.plan['task']['acceptance'])
        if (fingerprint(result) != before or git(result, 'write-tree') != before_index or
                git(result, 'diff', '--binary') or
                not review_result(review_log, self.plan['task']['acceptance'])):
            raise Stopped('result_review_failed_or_mutated')
        self.state['jobs']['result']['phase'] = 'PASSED'
        self.checkpoint('result_review_passed', job_id='result')
        # The result commit is local to this owned worktree; no branch, push, or PR is created.
        verified_index_tree = git(result, 'write-tree').decode().strip()
        git(result, '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
            '-c', 'user.name=DevHarness', '-c', 'user.email=devharness@invalid.local',
            'commit', '-qm', 'DevHarness verified result')
        self.state['result_commit'] = git(result, 'rev-parse', 'HEAD').decode().strip()
        if git(result, 'rev-parse', 'HEAD^{tree}').decode().strip() != verified_index_tree:
            raise Stopped('result_commit_tree_mismatch')
        self.state['result_tree'] = verified_index_tree
        self.state['phase'] = 'AWAITING_CI'
        self.checkpoint('result_verified', result_commit=self.state['result_commit'])


def load_run(repo, run_id, enforce_head=True):
    if len(run_id) != 32 or any(x not in '0123456789abcdef' for x in run_id):
        raise Stopped('Invalid run ID')
    directory = repo / '.harness' / 'orchestration' / run_id
    plan = json.loads((directory / 'plan.json').read_text())
    state = json.loads((directory / 'state.json').read_text())
    validate(plan)
    if sha((directory / 'plan.json').read_bytes()) != state['plan_sha256']:
        raise Stopped('Plan changed')
    state.setdefault('task_id', plan['task'].get('id') or 'task-' + sha(json.dumps(plan['task'], sort_keys=True).encode())[:12])
    state.setdefault('observed_cost_usd', 0)
    state.setdefault('unknown_cost_calls', 0)
    if enforce_head and git(repo, 'rev-parse', 'HEAD').decode().strip() != state['base_commit']:
        raise Stopped('Repository HEAD changed')
    return Run(repo, directory, plan, state)


def metrics(directory, state):
    events = []
    seen = set()
    duplicates = 0
    complete = state.get('telemetry_errors', 0) == 0
    try:
        lines = (directory / 'events.jsonl').read_text().splitlines()
    except (OSError, UnicodeError):
        lines = []
        complete = False
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            complete = False
            continue
        eid = event.get('event_id')
        if not isinstance(eid, str):
            complete = False
            continue
        if eid in seen:
            duplicates += 1
            continue
        seen.add(eid)
        events.append(event)
    failures = []
    for event in events:
        if event.get('event') not in ('candidate_failed', 'run_blocked'):
            continue
        jid = event.get('job_id')
        logs = sorted(p.name for p in directory.glob((jid + '-*.log') if isinstance(jid, str) else '*.log'))
        failures.append({'event_id': event['event_id'], 'job_id': jid,
                         'reason': event.get('reason'), 'evidence_logs': logs})
    model_observations = []
    for jid, item in state['jobs'].items():
        for role in ('worker', 'reviewer'):
            if item.get(role + '_phase') not in ('DONE', 'FAILED'):
                continue
            requested = item.get(role + '_model')
            observed = item.get(role + '_observed_models', [])
            model_observations.append({'job_id': jid, 'role': role, 'requested': requested,
                                       'observed': observed,
                                       'discrepancy': item.get(role + '_model_discrepancy'),
                                       'identity_unknown': bool(requested and not observed)})
    return {'run_id': state['run_id'], 'task_id': state.get('task_id'), 'phase': state['phase'],
            'duration_seconds': max(0, (time.time() if state['phase'] in ('RUNNING', 'INTEGRATING')
                                        else state.get('last_activity_at', time.time())) - state['started_at']),
            'worker_attempts': state['trials'], 'event_count': len(events),
            'duplicate_events': duplicates, 'telemetry_complete': complete,
            'telemetry_errors': state.get('telemetry_errors', 0),
            'observed_cost_usd': state.get('observed_cost_usd', 0),
            'accounted_cost_usd': state['spent_cost_usd'],
            'unknown_cost_calls': state.get('unknown_cost_calls', 0),
            'reserved_cost_usd': state['reserved_cost_usd'],
            'candidate_passed': sum(x['phase'] == 'PASSED' for k, x in state['jobs'].items() if k != 'result'),
            'candidate_failed': sum(x['phase'] == 'FAILED' for k, x in state['jobs'].items() if k != 'result'),
            'failures': failures, 'model_observations': model_observations}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('start', 'resume', 'cancel', 'ci', 'deliver', 'status', 'metrics'))
    parser.add_argument('value')
    parser.add_argument('--evidence', help='CI JSON for exact result SHA')
    parser.add_argument('--approval', help='Local delivery approval JSON bound to result SHA')
    args = parser.parse_args(argv)
    repo = Path.cwd().resolve()
    lock_file = None
    try:
        git(repo, 'rev-parse', '--show-toplevel')
        if args.action == 'start':
            plan_bytes = Path(args.value).read_bytes()
            plan = json.loads(plan_bytes)
            validate(plan)
            managed = check_orchestration(load_enforced_policy(repo), plan)
            status = git(repo, 'status', '--porcelain', '--untracked-files=all').decode().splitlines()
            if any(not row[3:].startswith('.harness/') for row in status):
                raise Stopped('Start requires a clean source worktree outside .harness')
            run_id = uuid.uuid4().hex
            directory = repo / '.harness' / 'orchestration' / run_id
            directory.mkdir(parents=True)
            lock_file = open(directory / 'lock', 'a+b')
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (directory / 'plan.json').write_bytes(plan_bytes)
            state = {'run_id': run_id, 'phase': 'RUNNING', 'base_commit': git(repo, 'rev-parse', 'HEAD').decode().strip(),
                     'source_fingerprint': source_fingerprint(repo), 'plan_sha256': sha(plan_bytes), 'started_at': time.time(),
                     'task_id': plan['task'].get('id') or 'task-' + sha(json.dumps(plan['task'], sort_keys=True).encode())[:12],
                     'trials': 0, 'spent_cost_usd': 0, 'observed_cost_usd': 0, 'unknown_cost_calls': 0,
                     'reserved_cost_usd': 0, 'owned_worktrees': [],
                     'cost_cap_enforced': plan.get('adapter', {'kind': 'claude'}).get('kind', 'claude') == 'claude',
                     'managed_policy_digest': managed['policy_digest'],
                     'managed_required_gates': managed['required_gates'],
                     'managed_max_seconds': managed['max_wall_seconds'],
                     'managed_max_cost_usd': managed['max_cost_usd'],
                     'jobs': {j['id']: {'phase': 'PENDING'} for j in plan['jobs']}}
            run = Run(repo, directory, plan, state)
            run.checkpoint('run_started')
            print(run_id, flush=True)
        else:
            if len(args.value) != 32 or any(x not in '0123456789abcdef' for x in args.value):
                raise Stopped('Invalid run ID')
            if args.action == 'cancel':
                directory = repo / '.harness' / 'orchestration' / args.value
                if not (directory / 'state.json').is_file():
                    raise Stopped('Run not found')
                try:
                    with open(directory / 'cancel.request', 'x') as request:
                        request.write('cancel\n')
                        request.flush()
                        os.fsync(request.fileno())
                except FileExistsError:
                    pass
                return 0
            if args.action in ('status', 'metrics'):
                directory = repo / '.harness' / 'orchestration' / args.value
                state = json.loads((directory / 'state.json').read_text())
                print(json.dumps(redact_payload(state if args.action == 'status' else metrics(directory, state)), indent=2))
                return 0
            lock_file = open(repo / '.harness' / 'orchestration' / args.value / 'lock', 'a+b')
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run = load_run(repo, args.value)
            managed = check_orchestration(load_enforced_policy(repo), run.plan)
            if (run.state.get('managed_policy_digest') != managed['policy_digest'] or
                    run.state.get('managed_required_gates', []) != managed['required_gates'] or
                    run.state.get('managed_max_seconds') != managed['max_wall_seconds'] or
                    run.state.get('managed_max_cost_usd') != managed['max_cost_usd']):
                raise ManagedPolicyError('managed policy changed since this run began')
            if args.action == 'ci':
                if run.state['phase'] != 'AWAITING_CI' or not args.evidence:
                    raise Stopped('Result or CI evidence unavailable')
                if git(run.tree('result'), 'rev-parse', 'HEAD').decode().strip() != run.state['result_commit']:
                    raise Stopped('Local result commit changed')
                evidence_bytes = Path(args.evidence).read_bytes()
                evidence = json.loads(evidence_bytes)
                if evidence.get('sha') != run.state['result_commit'] or evidence.get('status') != 'success':
                    raise Stopped('CI not successful for exact result commit')
                run.state['phase'] = 'VERIFIED'
                run.state['ci_evidence'] = {'sha': evidence['sha'], 'status': evidence['status'],
                                            'input_sha256': sha(evidence_bytes), 'source': 'operator_provided_json'}
                run.checkpoint('ci_verified', sha=evidence['sha'])
                return 0
            if args.action == 'deliver':
                if run.state['phase'] == 'DELIVERED':
                    if json.loads((run.directory / 'delivery-receipt.json').read_text()) != run.state.get('delivery_receipt'):
                        raise Stopped('Delivery receipt changed')
                    print('DELIVERED')
                    return 0
                if run.state['phase'] != 'VERIFIED' or not args.approval:
                    raise Stopped('Verified result and explicit approval required')
                if git(run.tree('result'), 'rev-parse', 'HEAD').decode().strip() != run.state['result_commit']:
                    raise Stopped('Local result commit changed')
                approval_bytes = Path(args.approval).read_bytes()
                approval = json.loads(approval_bytes)
                if approval != {'operation': 'local_delivery', 'sha': run.state['result_commit'], 'approved': True}:
                    raise Stopped('Approval does not match exact local delivery')
                receipt = {'operation': 'local_delivery', 'sha': run.state['result_commit'],
                           'approval_sha256': sha(approval_bytes)}
                receipt_path = run.directory / 'delivery-receipt.json'
                if receipt_path.exists():
                    if json.loads(receipt_path.read_text()) != receipt:
                        raise Stopped('Existing delivery receipt differs')
                else:
                    save_json(receipt_path, receipt)
                run.state['delivery_receipt'] = receipt
                run.state['phase'] = 'DELIVERED'
                run.checkpoint('local_delivery_recorded', sha=receipt['sha'])
                return 0
            if run.state['phase'] in ('VERIFIED', 'DELIVERED', 'AWAITING_CI'):
                print(run.state['phase'])
                return 0
            if run.cancellation_requested():
                run.state['cancelled'] = True
                run.state['phase'] = 'CANCELLED'
                run.checkpoint('cancelled')
                raise Stopped('cancelled')
            if run.state.get('cancelled') or run.state.get('integration_started') or any(item['phase'] in ('CREATING', 'SNAPSHOTTING', 'FREEZING', 'GATING') or any(item.get(role + '_phase') in ('STARTING', 'RUNNING') for role in ('worker', 'reviewer')) for item in run.state['jobs'].values()):
                raise Stopped('Uncertain side effect: inspect run; no automatic replay')
            if source_fingerprint(repo) != run.state['source_fingerprint']:
                raise Stopped('Source worktree changed')
            run.state['phase'] = 'RUNNING'
            run.checkpoint('resumed')
        run.execute()
        print(run.state['phase'])
        return 0
    except (Stopped, AdapterError, ManagedPolicyError, OSError, ValueError, KeyError) as exc:
        if 'run' in locals() and args.action in ('start', 'resume'):
            run.state['phase'] = 'CANCELLED' if run.cancellation_requested() else 'BLOCKED'
            run.state['reason'] = str(exc)
            run.checkpoint('run_blocked', reason=str(exc))
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        if lock_file is not None:
            lock_file.close()


if __name__ == '__main__':
    sys.exit(main())
