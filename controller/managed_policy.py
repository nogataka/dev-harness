"""Fail-closed runtime binding for locally deployed Hub policy."""
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from pathlib import Path


ENV_BINDING = 'DEVHARNESS_MANAGED_POLICY_BINDING'


class ManagedPolicyError(ValueError):
    pass


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _read_json(path: Path) -> tuple[dict, bytes]:
    raw = path.read_bytes()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ManagedPolicyError(f'{path.name} must be an object')
    return value, raw


def _secure_binding_path(path: Path, repo: Path) -> None:
    if not path.is_absolute():
        raise ManagedPolicyError('managed binding path must be absolute')
    if path == repo or repo in path.parents:
        raise ManagedPolicyError('managed binding must be outside the target repository')
    allowed_owners = {0, os.geteuid()}
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ManagedPolicyError('managed binding path contains a symlink')
        if info.st_uid not in allowed_owners:
            raise ManagedPolicyError('managed binding path has an unexpected owner')
        if component == path:
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
                raise ManagedPolicyError('managed binding file is unsafe')
        elif not stat.S_ISDIR(info.st_mode):
            raise ManagedPolicyError('managed binding ancestor is not a directory')
        elif info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise ManagedPolicyError('managed binding ancestor is writable by others')


def _no_symlinks_below(repo: Path, path: Path) -> None:
    try:
        relative = path.relative_to(repo)
    except ValueError as exc:
        raise ManagedPolicyError('managed workspace path escapes the target') from exc
    current = repo
    for part in relative.parts:
        current = current / part
        if stat.S_ISLNK(current.lstat().st_mode):
            raise ManagedPolicyError('managed workspace path contains a symlink')


def _active_policy(repo: Path, project_id: str) -> dict:
    try:
        from release_hub import load_active_policy
        return load_active_policy(repo, project_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ManagedPolicyError('active Hub policy is missing or corrupt: ' + str(exc)) from exc


def load_enforced_policy(repo: Path) -> dict | None:
    """Return effective restrictions; env binding makes missing workspace state fatal."""
    repo = Path(repo).resolve()
    active_path = repo / '.harness' / 'hub' / 'active.json'
    configured = os.environ.get(ENV_BINDING)
    if configured is None:
        if not active_path.exists() and not active_path.is_symlink():
            return None  # Explicitly unmanaged standalone repository.
        try:
            _no_symlinks_below(repo, active_path)
            active, _ = _read_json(active_path)
            project_id = active['project_id']
            effective = _active_policy(repo, project_id)
            return {'effective': effective, 'digest': _sha(_canonical(effective)),
                    'project_id': project_id, 'binding': 'workspace_active_unprotected'}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ManagedPolicyError('active Hub policy is missing or corrupt: ' + str(exc)) from exc
    if not configured:
        raise ManagedPolicyError('managed binding path is empty')
    binding_path = Path(configured)
    try:
        _secure_binding_path(binding_path, repo)
        binding, _ = _read_json(binding_path)
        expected_keys = {'schema_version', 'target', 'project_id', 'generation_id',
                         'package_digest', 'active_sha256', 'effective_sha256'}
        if set(binding) != expected_keys or binding['schema_version'] != '1.0':
            raise ManagedPolicyError('managed binding schema is invalid')
        if binding['target'] != str(repo):
            raise ManagedPolicyError('managed binding targets another repository')
        if any(not isinstance(binding[k], str) or not binding[k]
               for k in ('project_id', 'generation_id', 'package_digest')):
            raise ManagedPolicyError('managed binding identity is invalid')
        if any(not isinstance(binding[k], str) or len(binding[k]) != 64 or
               any(c not in '0123456789abcdef' for c in binding[k])
               for k in ('active_sha256', 'effective_sha256')):
            raise ManagedPolicyError('managed binding digest is invalid')
        _no_symlinks_below(repo, active_path)
        active, active_raw = _read_json(active_path)
        if _sha(active_raw) != binding['active_sha256']:
            raise ManagedPolicyError('active pointer differs from managed binding')
        if any(active.get(k) != binding[k] for k in ('project_id', 'generation_id', 'package_digest')):
            raise ManagedPolicyError('active release identity differs from managed binding')
        generation = repo / '.harness' / 'hub' / 'generations' / binding['generation_id']
        if '/' in binding['generation_id'] or '..' in binding['generation_id']:
            raise ManagedPolicyError('unsafe generation')
        effective_path = generation / 'effective-policy.json'
        for path in (effective_path, generation / 'policy.json', generation / 'manifest.json'):
            _no_symlinks_below(repo, path)
        stored, effective_raw = _read_json(effective_path)
        if _sha(effective_raw) != binding['effective_sha256']:
            raise ManagedPolicyError('effective policy differs from managed binding')
        effective = _active_policy(repo, binding['project_id'])
        if _canonical(effective) != _canonical(stored):
            raise ManagedPolicyError('active policy resolution differs from pinned effective policy')
        return {'effective': effective, 'digest': _sha(_canonical(effective)),
                'project_id': binding['project_id'], 'binding': str(binding_path)}
    except ManagedPolicyError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ManagedPolicyError('managed binding is missing or corrupt: ' + str(exc)) from exc


def _constraints(policy: dict | None) -> dict | None:
    if policy is None:
        return None
    if not isinstance(policy, dict) or not isinstance(policy.get('effective'), dict):
        raise ManagedPolicyError('managed policy envelope is invalid')
    effective = policy['effective']
    if type(effective.get('allow_run')) is not bool or type(effective.get('require_review')) is not bool:
        raise ManagedPolicyError('managed run/review flags are invalid')
    gates = effective.get('required_gates')
    if not isinstance(gates, list) or any(not isinstance(g, str) or not g for g in gates):
        raise ManagedPolicyError('managed gates are invalid')
    types = effective.get('allowed_types')
    if types is not None and (not isinstance(types, list) or not types or
                              any(not isinstance(t, str) or not t for t in types)):
        raise ManagedPolicyError('managed task types are invalid')
    for key in ('max_wall_seconds', 'budget_cost'):
        value = effective.get(key)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
            raise ManagedPolicyError('managed ' + key + ' is invalid')
    return effective


def check_core(policy: dict | None, task: dict, cfg: dict, required_gates: list[str]) -> dict:
    """Return safe Core gate/time constraints, or refuse before any worker/gate."""
    effective = _constraints(policy)
    if type(cfg.get('max_wall_seconds')) not in (int, float) or not math.isfinite(cfg['max_wall_seconds']) or cfg['max_wall_seconds'] <= 0:
        raise ManagedPolicyError('Core wall budget is invalid')
    if effective is None:
        return {'required_gates': list(required_gates),
                'max_wall_seconds': cfg['max_wall_seconds'], 'policy_digest': None}
    if effective['allow_run'] is False:
        raise ManagedPolicyError('managed policy denies execution')
    if 'allowed_types' in effective and task.get('type') not in effective['allowed_types']:
        raise ManagedPolicyError('task type is not allowed by managed policy')
    if effective['require_review'] and cfg.get('auto_review') is not True:
        raise ManagedPolicyError('managed policy requires independent review')
    if effective.get('budget_cost') is not None:
        raise ManagedPolicyError('Core cannot enforce cumulative managed cost; use bounded orchestration')
    gates = sorted(set(required_gates) | set(effective['required_gates']))
    commands = cfg.get('commands', {})
    if not isinstance(commands, dict) or any(not isinstance(commands.get(g), list) or not commands[g] or
                                             not all(isinstance(v, str) and v for v in commands[g]) for g in gates):
        raise ManagedPolicyError('managed required gate command is missing')
    wall = cfg['max_wall_seconds']
    if effective.get('max_wall_seconds') is not None:
        wall = min(wall, effective['max_wall_seconds'])
    return {'required_gates': gates, 'max_wall_seconds': wall, 'policy_digest': policy['digest']}


def check_orchestration(policy: dict | None, plan: dict) -> dict:
    """Return policy caps for local orchestration, preserving mandatory restrictions."""
    effective = _constraints(policy)
    if effective is None:
        return {'required_gates': [], 'max_wall_seconds': None,
                'max_cost_usd': None, 'policy_digest': None}
    if effective['allow_run'] is False:
        raise ManagedPolicyError('managed policy denies execution')
    if 'allowed_types' in effective and plan['task'].get('type') not in effective['allowed_types']:
        raise ManagedPolicyError('task type is not allowed by managed policy')
    # Orchestration always reviews every candidate and the integrated result.
    gates = effective['required_gates']
    def valid_gate(commands, name):
        return (isinstance(commands, dict) and isinstance(commands.get(name), list) and
                bool(commands[name]) and all(isinstance(arg, str) and arg for arg in commands[name]))
    if any(not valid_gate(plan['gates'], g) for g in gates):
        raise ManagedPolicyError('managed required gate command is missing')
    for job in plan['jobs']:
        job_gates = job.get('gates', plan['gates'])
        if any(not valid_gate(job_gates, g) for g in gates):
            raise ManagedPolicyError('managed required job gate command is missing')
    cost = effective.get('budget_cost')
    if cost is not None and plan.get('adapter', {}).get('kind', 'claude') != 'claude':
        raise ManagedPolicyError('managed cost cap requires native bounded Claude adapter')
    wall = effective.get('max_wall_seconds')
    if cost is not None and plan['budget'].get('max_cost_usd') is None:
        # The run uses the mandatory lower cap; reservations remain required.
        if not plan['budget'].get('worker_reservation_usd') or not plan['budget'].get('review_reservation_usd'):
            raise ManagedPolicyError('managed cost cap requires per-call reservations')
    return {'required_gates': sorted(set(gates)), 'max_wall_seconds': wall,
            'max_cost_usd': cost, 'policy_digest': policy['digest']}
