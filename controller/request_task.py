"""Operator-reviewed natural-language task drafts for the existing Core runner.

This local CLI records a chat-boundary approval decision. It is not an
authentication boundary against another process running as the same user.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KINDS = {'feature', 'bugfix', 'refactor'}
INPUT_KEYS = {'type', 'goal', 'acceptance'}
GATES = ('lint', 'typecheck', 'test', 'e2e')


class RequestError(ValueError):
    pass


def canonical(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':')) + '\n').encode('utf-8')


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise RequestError('Duplicate JSON key: ' + key)
        result[key] = value
    return result


def parse_json(raw: bytes) -> object:
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RequestError('Input must be valid UTF-8 JSON: ' + str(exc)) from exc


def requested_fields() -> dict:
    raw = sys.stdin.buffer.read(131073)
    if len(raw) > 131072:
        raise RequestError('Request input exceeds 128 KiB')
    value = parse_json(raw)
    if not isinstance(value, dict) or set(value) != INPUT_KEYS:
        raise RequestError('Request must contain exactly type, goal, acceptance')
    if value['type'] not in KINDS:
        raise RequestError('Type must be feature, bugfix, or refactor')
    goal = value['goal']
    if not isinstance(goal, str) or not goal.strip() or '\0' in goal or len(goal) > 16000:
        raise RequestError('Goal must be nonempty text of at most 16000 characters')
    ac = value['acceptance']
    if (not isinstance(ac, list) or not 1 <= len(ac) <= 30 or
            any(not isinstance(item, str) or not item.strip() or '\0' in item or
                len(item) > 4000 for item in ac) or len(set(ac)) != len(ac)):
        raise RequestError('Acceptance must have 1-30 unique nonempty text criteria')
    return value


def safe_id(request_id: str) -> None:
    if (not isinstance(request_id, str) or len(request_id) != 36 or
            not request_id.startswith('REQ-') or
            any(char not in '0123456789abcdef' for char in request_id[4:])):
        raise RequestError('Invalid request ID')


def safe_directory(path: Path, create: bool = False) -> None:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise RequestError('Unsafe request directory: ' + str(path))


def request_root(repo: Path) -> Path:
    harness = repo / '.harness'
    runs = harness / 'runs'
    requests = runs / '.requests'  # Excluded by the runner's existing fingerprint.
    for path in (harness, runs, requests):
        safe_directory(path, create=True)
    return requests


def checked_file(path: Path, max_links: int = 1) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_nlink <= max_links or info.st_size > 1048576:
        raise RequestError('Unsafe request file: ' + str(path))
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_ino != info.st_ino or
                not 1 <= opened.st_nlink <= max_links):
            raise RequestError('Request file changed while opening')
        return os.read(descriptor, 1048577)
    finally:
        os.close(descriptor)


def checked_published(repo: Path, path: Path) -> bytes:
    """Finish a publication interrupted after its hard link became visible."""
    if path.lstat().st_nlink == 2:
        pending = path.with_name('.' + path.name + '.pending')
        if (tracked(repo, pending) or pending.lstat().st_ino != path.lstat().st_ino or
                checked_file(path, max_links=2) != checked_file(pending, max_links=2)):
            raise RequestError('Published request file has an unsafe second link')
        pending.unlink()
    return checked_file(path)


def tracked(repo: Path, path: Path) -> bool:
    relative = path.relative_to(repo).as_posix()
    return subprocess.run(['git', 'ls-files', '--error-unmatch', '--', relative],
                          cwd=repo, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def exclusive_write(repo: Path, path: Path, raw: bytes) -> None:
    if tracked(repo, path):
        raise RequestError('Refusing to overwrite a tracked file: ' + str(path))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, 'wb', closefd=False) as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
    finally:
        os.close(descriptor)


def atomic_new_file(repo: Path, path: Path, raw: bytes) -> None:
    """Publish complete bytes without replacing an existing path."""
    temp = path.with_name('.' + path.name + '.pending')
    if temp.exists() or temp.is_symlink():
        if tracked(repo, temp) or checked_file(temp, max_links=2) != raw:
            raise RequestError('Pending publication differs from approved bytes')
    else:
        exclusive_write(repo, temp, raw)
    try:
        if tracked(repo, path):
            raise RequestError('Refusing to overwrite a tracked file: ' + str(path))
        if not path.exists() and not path.is_symlink():
            os.link(temp, path, follow_symlinks=False)
        if path.lstat().st_ino != temp.lstat().st_ino or checked_file(path, max_links=2) != raw:
            raise RequestError('Published file differs from approved bytes')
    finally:
        if temp.exists() and path.exists() and temp.lstat().st_ino == path.lstat().st_ino:
            temp.unlink()


def save_record(repo: Path, path: Path, record: dict) -> None:
    if path.exists() or path.is_symlink():
        checked_file(path)
    temp = path.with_name('.' + uuid.uuid4().hex + '.tmp')
    exclusive_write(repo, temp, canonical(record))
    if tracked(repo, path):
        temp.unlink()
        raise RequestError('Refusing to overwrite tracked request state')
    os.replace(temp, path)


def load_record(root: Path, request_id: str, supplied_digest: str) -> tuple[Path, dict]:
    safe_id(request_id)
    if (len(supplied_digest) != 64 or
            any(char not in '0123456789abcdef' for char in supplied_digest)):
        raise RequestError('Invalid preview digest')
    directory = root / request_id
    safe_directory(directory)
    decision_path = directory / 'decision.json'
    if decision_path.exists() or decision_path.is_symlink():
        # A terminal decision cannot be undone by editing request.json alone.
        raise RequestError('Request already has a recorded decision')
    path = directory / 'request.json'
    record = parse_json(checked_file(path))
    if (not isinstance(record, dict) or set(record) != {'id', 'digest', 'status', 'task'} or
            record['id'] != request_id or not isinstance(record['task'], dict) or
            record['digest'] != sha(canonical(record['task'])) or
            record['digest'] != supplied_digest):
        raise RequestError('Saved preview does not match the selected digest')
    task = record['task']
    if (set(task) != {'id', 'type', 'goal', 'acceptance', 'requires_approval', 'max_attempts'} or
            task['id'] != request_id or task['type'] not in KINDS or
            not isinstance(task['goal'], str) or not task['goal'].strip() or
            not isinstance(task['acceptance'], list) or not task['acceptance'] or
            any(not isinstance(item, str) or not item.strip() for item in task['acceptance']) or
            len(set(task['acceptance'])) != len(task['acceptance']) or
            task['requires_approval'] is not True or task['max_attempts'] != 3):
        raise RequestError('Saved preview contract is invalid')
    return path, record


def draft(repo: Path, root: Path, fields: dict) -> dict:
    request_id = 'REQ-' + uuid.uuid4().hex
    directory = root / request_id
    safe_directory(directory, create=True)
    task = {'id': request_id, **fields, 'requires_approval': True, 'max_attempts': 3}
    record = {'id': request_id, 'digest': sha(canonical(task)),
              'status': 'DRAFT', 'task': task}
    exclusive_write(repo, directory / 'request.json', canonical(record))
    return {**record, 'request_path': str(directory / 'request.json'),
            'execution_change': {'requires_approval': False}}


def preflight(repo: Path, task: dict) -> None:
    from run import validate_task

    runnable = {**task, 'requires_approval': False}
    validation_error = validate_task(runnable)
    if validation_error:
        raise RequestError('Invalid runnable task: ' + validation_error)
    root = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=repo,
                          text=True, capture_output=True)
    if root.returncode or Path(root.stdout.strip()).resolve() != repo:
        raise RequestError('Run from the root of a Git repository')
    dirty = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'],
                           cwd=repo, text=True, capture_output=True)
    if dirty.returncode or dirty.stdout.strip():
        raise RequestError('Tracked working tree must be clean before execution')
    if not shutil.which('claude'):
        raise RequestError('Claude CLI is not installed')
    config_path = repo / '.harness' / 'config.json'
    if config_path.is_symlink():
        raise RequestError('Trusted configuration cannot be a symbolic link')
    try:
        config = parse_json(checked_file(config_path))
    except FileNotFoundError as exc:
        raise RequestError('Trusted .harness/config.json is missing; run setup and configure gates') from exc
    if not isinstance(config, dict) or config.get('version') != '0.1.0':
        raise RequestError('Trusted configuration has an invalid version')
    commands = config.get('commands')
    if (not isinstance(commands, dict) or any(
            not isinstance(commands.get(gate), list) or not commands[gate] or
            any(not isinstance(arg, str) or not arg or '\0' in arg for arg in commands[gate])
            for gate in GATES)):
        raise RequestError('Trusted lint, typecheck, test, and e2e gate commands must be configured')
    if 'verification' not in config or config['verification'] is None:
        return
    verification = config['verification']
    if not isinstance(verification, dict) or config.get('auto_review') is not True:
        raise RequestError('Strict verification requires a trusted mapping and auto_review=true')
    mapping = verification.get('commands')
    if not isinstance(mapping, dict) or set(mapping) != set(task['acceptance']):
        raise RequestError('Trusted verification.commands must map every exact acceptance criterion; configure the operator-owned mapping before execution')
    if any(not isinstance(argv, list) or not argv or
           any(not isinstance(arg, str) or not arg or '\0' in arg for arg in argv)
           for argv in mapping.values()):
        raise RequestError('Trusted acceptance commands must be nonempty argv arrays')
    coverage = verification.get('coverage')
    if not isinstance(coverage, dict):
        raise RequestError('Strict verification requires trusted impact coverage')
    paths = verification.get('paths_by_criterion', {})
    if not isinstance(paths, dict) or set(paths) - set(task['acceptance']):
        raise RequestError('Trusted verification path mapping is invalid')


def execute(repo: Path, root: Path, request_id: str, supplied_digest: str) -> tuple[dict, int]:
    path, record = load_record(root, request_id, supplied_digest)
    if record['status'] != 'DRAFT':
        raise RequestError('Request is no longer pending: ' + record['status'])
    preflight(repo, record['task'])
    tasks = repo / '.harness' / 'tasks'
    safe_directory(tasks, create=True)
    final_task = {**record['task'], 'requires_approval': False}
    final_path = tasks / ('request-' + request_id + '.json')
    final_bytes = canonical(final_task)
    if final_path.exists() or final_path.is_symlink():
        pending = final_path.with_name('.' + final_path.name + '.pending')
        if pending.exists() or pending.is_symlink():
            atomic_new_file(repo, final_path, final_bytes)
        if tracked(repo, final_path) or checked_file(final_path) != final_bytes:
            raise RequestError('Existing execution task is not the exact approved snapshot')
    else:
        atomic_new_file(repo, final_path, final_bytes)
    # Consume approval before the subprocess starts. A crash cannot launch twice.
    atomic_new_file(repo, path.parent / 'decision.json', canonical({
        'id': request_id, 'digest': supplied_digest, 'status': 'EXECUTING'}))
    record['status'] = 'EXECUTING'
    save_record(repo, path, record)
    return {'id': request_id, 'digest': supplied_digest, 'status': 'EXECUTING',
            'task_path': str(final_path), 'task': final_task}, 0


def core_run_id(output: str) -> str | None:
    match = re.search(r'(?:run: |[/\\])([0-9a-f]{32})(?:\)|\s|$)', output)
    return match.group(1) if match else None


def previous_dispatch(repo: Path, root: Path, request_id: str, digest: str) -> dict | None:
    safe_id(request_id)
    directory = root / request_id
    safe_directory(directory)
    marker = directory / 'decision.json'
    if not marker.exists() and not marker.is_symlink():
        return None
    decision = parse_json(checked_published(repo, marker))
    if (not isinstance(decision, dict) or decision.get('id') != request_id or
            decision.get('digest') != digest):
        raise RequestError('Recorded decision does not match selected preview')
    if decision.get('status') in ('REVISED', 'CANCELLED'):
        return {'id': request_id, 'digest': digest, 'status': decision['status'],
                'error': 'Request was ' + decision['status'].lower() + '; create or select a new draft.'}
    if decision.get('status') != 'EXECUTING':
        raise RequestError('Recorded decision status is invalid')
    outcome_path = directory / 'outcome.json'
    if outcome_path.exists() or outcome_path.is_symlink():
        outcome = parse_json(checked_published(repo, outcome_path))
        if isinstance(outcome, dict) and outcome.get('id') == request_id and outcome.get('digest') == digest:
            return outcome
        raise RequestError('Recorded controller outcome is invalid')
    return {'id': request_id, 'digest': digest, 'status': 'UNKNOWN',
            'error': 'Approval was dispatched, but the outcome is unknown. Inspect .harness/runs for this task ID; do not auto-launch again.'}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('draft', 'revise', 'cancel', 'execute'))
    parser.add_argument('id', nargs='?')
    parser.add_argument('digest', nargs='?')
    args = parser.parse_args()
    if (args.action == 'draft' and (args.id or args.digest)) or (args.action != 'draft' and (not args.id or not args.digest)):
        parser.error('draft takes no arguments; other actions need ID and digest')
    repo = Path.cwd().resolve()
    try:
        root = request_root(repo)
        if args.action in ('draft', 'revise'):
            fields = requested_fields()
        lock_path = root / '.lock'
        if lock_path.is_symlink() or tracked(repo, lock_path):
            raise RequestError('Unsafe request lock')
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise RequestError('Unsafe request lock')
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            if args.action == 'draft':
                result = draft(repo, root, fields)
            else:
                previous = previous_dispatch(repo, root, args.id, args.digest)
                if previous is not None:
                    print(json.dumps({'error': 'Request already has a decision', **previous},
                                     ensure_ascii=False), file=sys.stderr)
                    return 1
                path, record = load_record(root, args.id, args.digest)
                if record['status'] != 'DRAFT':
                    raise RequestError('Request is no longer pending: ' + record['status'])
                if args.action == 'cancel':
                    exclusive_write(repo, path.parent / 'decision.json', canonical({
                        'id': args.id, 'digest': args.digest, 'status': 'CANCELLED'}))
                    record['status'] = 'CANCELLED'
                    save_record(repo, path, record)
                    result = {'id': args.id, 'digest': args.digest, 'status': 'CANCELLED'}
                elif args.action == 'revise':
                    exclusive_write(repo, path.parent / 'decision.json', canonical({
                        'id': args.id, 'digest': args.digest, 'status': 'REVISED'}))
                    record['status'] = 'REVISED'
                    save_record(repo, path, record)
                    result = draft(repo, root, fields)
                    result['revises'] = args.id
                else:
                    result, _ = execute(repo, root, args.id, args.digest)
        finally:
            os.close(descriptor)
        if args.action == 'execute':
            completed = subprocess.run([sys.executable, str(ROOT / 'controller' / 'run.py'),
                                        'run', result['task_path']], cwd=repo,
                                       text=True, capture_output=True, check=False)
            result['status'] = 'CONTROLLER_EXITED'
            result['controller_exit'] = completed.returncode
            result['controller_stdout'] = completed.stdout
            result['controller_stderr'] = completed.stderr
            result['run_id'] = core_run_id(completed.stdout)
            outcome = {key: result[key] for key in ('id', 'digest', 'status',
                       'task_path', 'controller_exit', 'run_id')}
            outcome['controller_stdout'] = completed.stdout[-16000:]
            outcome['controller_stderr'] = completed.stderr[-16000:]
            descriptor = os.open(lock_path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                atomic_new_file(repo, root / args.id / 'outcome.json', canonical(outcome))
                record_path = root / args.id / 'request.json'
                saved = parse_json(checked_file(record_path))
                if (not isinstance(saved, dict) or saved.get('digest') != args.digest or
                        saved.get('status') != 'EXECUTING'):
                    raise RequestError('Saved request changed during controller execution')
                saved['status'] = 'CONTROLLER_EXITED'
                save_record(repo, record_path, saved)
            finally:
                os.close(descriptor)
            print(json.dumps(result, ensure_ascii=False))
            return completed.returncode
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
