"""Capture subprocess output in memory and redact it before any persistent write."""
from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


MAX_OUTPUT_BYTES = 8 * 1024 * 1024
SECRET_ENV = re.compile(r'(?:SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL|AUTH)', re.I)
OPERATOR_SECRET_ENV = re.compile(r'^DEVHARNESS_(?:GOVERNANCE_KEY|(?:RELEASE|OPERATOR)_.*(?:SECRET|TOKEN|KEY|PASSWORD|CREDENTIAL))$', re.I)
SECRET_FIELD = re.compile(r'^(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|client[_-]?secret|password|passwd|authorization|credential|private[_-]?key)$', re.I)
QUOTED_FIELD = re.compile(r'\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|authorization|credential|private[_-]?key)\b(\s*[:=]\s*)(["\'])(.*?)\3', re.I | re.S)
PLAIN_FIELD = re.compile(r'\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|authorization|credential|private[_-]?key)\b(\s*[:=]\s*)([^\s,;}]+)', re.I)


@dataclass(frozen=True)
class ProcessOutcome:
    returncode: int
    reason: str | None
    elapsed_seconds: float


def known_secrets(env=None) -> list[str]:
    source = os.environ if env is None else env
    return sorted({value for key, value in source.items() if (SECRET_ENV.search(key) or OPERATOR_SECRET_ENV.fullmatch(key)) and isinstance(value, str) and value},
                  key=len, reverse=True)


def _redact_string(value: str, secrets: list[str]) -> str:
    if value[:1] in ('{', '['):
        try:
            nested = json.loads(value)
        except ValueError:
            pass
        else:
            if isinstance(nested, (dict, list)):
                return json.dumps(redact_payload(nested, secrets), ensure_ascii=False)
    for secret in secrets:
        value = value.replace(secret, '[REDACTED]')
        escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
        if escaped != secret:
            value = value.replace(escaped, '[REDACTED]')
    value = QUOTED_FIELD.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + '[REDACTED]' + m.group(3), value)
    value = PLAIN_FIELD.sub(lambda m: m.group(1) + m.group(2) + '[REDACTED]', value)
    return value


def redact_payload(value, secrets=None):
    """Redact known secret values and credential-named fields in JSON-like data."""
    secrets = known_secrets() if secrets is None else secrets
    if isinstance(value, dict):
        return {key: ('[REDACTED]' if SECRET_FIELD.fullmatch(str(key)) else redact_payload(item, secrets))
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact_payload(item, secrets) for item in value]
    if isinstance(value, str):
        return _redact_string(value, secrets)
    return value


def redact_text(text: str, env=None) -> str:
    secrets = known_secrets(env)
    try:
        parsed = json.loads(text)
    except ValueError:
        lines = []
        for line in text.splitlines(keepends=True):
            ending = '\n' if line.endswith('\n') else ''
            try:
                parsed_line = json.loads(line)
            except ValueError:
                lines.append(_redact_string(line, secrets))
            else:
                lines.append(json.dumps(redact_payload(parsed_line, secrets), ensure_ascii=False) + ending)
        return ''.join(lines)
    return json.dumps(redact_payload(parsed, secrets), ensure_ascii=False) + '\n'


def run_redacted(argv, cwd, log, timeout, *, on_start=None, should_cancel=None, env=None) -> ProcessOutcome:
    """Run one process group. Raw output never reaches a file, even on timeout."""
    started = time.monotonic()
    parent_env = dict(os.environ if env is None else env)
    child_env = {key: value for key, value in parent_env.items() if not OPERATOR_SECRET_ENV.fullmatch(key)}
    process = subprocess.Popen(argv, cwd=cwd, env=child_env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, start_new_session=True)
    captured = bytearray()
    os.set_blocking(process.stdout.fileno(), False)
    selected = selectors.DefaultSelector()
    selected.register(process.stdout, selectors.EVENT_READ)
    reason = None
    exited_at = None

    def stop_owned_group():
        # Do not signal after poll/wait has reaped the leader: its PID could be reused.
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                if process.poll() is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass

    try:
        if on_start is not None:
            on_start(process.pid)
        while True:
            now = time.monotonic()
            rc = process.poll()
            if rc is None and should_cancel is not None and should_cancel():
                reason = 'cancelled'
                stop_owned_group()
            elif rc is None and now - started >= timeout:
                reason = 'timeout'
                stop_owned_group()
            if rc is not None and exited_at is None:
                exited_at = now
            if rc is not None and not selected.get_map():
                break
            # A detached descendant may retain stdout. Drain briefly, then close
            # our nonblocking descriptor rather than waiting on an unowned child.
            if exited_at is not None and now - exited_at >= .2:
                break
            wait = min(.05, max(0, timeout - (now - started))) if rc is None else .05
            for key, _ in selected.select(wait):
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selected.unregister(key.fileobj)
                    continue
                if len(captured) + len(chunk) > MAX_OUTPUT_BYTES:
                    reason = 'output_limit'
                    stop_owned_group()
                    break
                captured.extend(chunk)
            if reason == 'output_limit':
                break
    except BaseException:
        stop_owned_group()
        raise
    finally:
        selected.close()
        process.stdout.close()
        if process.poll() is None:
            stop_owned_group()
        process.wait()
    if reason == 'output_limit':
        safe = '[OUTPUT_LIMIT_EXCEEDED]\n'
    else:
        safe = redact_text(captured.decode('utf-8', errors='replace'), parent_env)
    Path(log).write_text(safe)
    rc = 125 if reason == 'output_limit' else 124 if reason == 'timeout' else 130 if reason == 'cancelled' else process.returncode
    return ProcessOutcome(rc, reason, time.monotonic() - started)
