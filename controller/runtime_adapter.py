"""Small, replaceable boundary for local worker and reviewer processes."""
import json
import math
import os
import signal
from log_redaction import run_redacted


class AdapterError(Exception):
    pass


class CommandAdapter:
    def __init__(self, spec):
        if not isinstance(spec, dict):
            raise AdapterError('Adapter must be an object')
        self.spec = spec
        self.kind = spec.get('kind', 'claude')
        if self.kind not in ('claude', 'command'):
            raise AdapterError('Unsupported adapter')
        if any(key in spec and (not isinstance(spec[key], str) or not spec[key])
               for key in ('worker_model', 'reviewer_model')):
            raise AdapterError('Invalid model name')
        required = {'launch', 'cancel', 'result', 'capabilities', 'errors'}
        capabilities = spec.get('capabilities', [])
        if self.kind == 'command' and (not isinstance(capabilities, list) or
                                       not all(isinstance(c, str) for c in capabilities) or
                                       not required.issubset(set(capabilities)) or
                                       not all(isinstance(spec.get(k), list) and spec[k] and
                                               all(isinstance(v, str) for v in spec[k]) for k in ('worker', 'reviewer'))):
            raise AdapterError('Command adapter lacks required capabilities or commands')

    def capabilities(self):
        return ['launch', 'cancel', 'result', 'capabilities', 'errors']

    def argv(self, role, prompt, max_budget_usd=None, model=None, acceptance=None):
        if self.kind == 'claude':
            if role == 'worker':
                args = ['claude', '-p', prompt, '--output-format', 'json', '--permission-mode', 'acceptEdits']
            else:
                if not isinstance(acceptance, list) or not acceptance or not all(isinstance(x, str) for x in acceptance):
                    raise AdapterError('Reviewer requires exact acceptance criteria')
                args = ['claude', '-p', prompt, '--output-format', 'json', '--tools', 'Read,Grep,Glob',
                        '--allowedTools', 'Read,Grep,Glob', '--permission-mode', 'dontAsk']
                schema = {'type': 'object', 'additionalProperties': False,
                          'required': ['verdict', 'findings', 'acceptance'],
                          'properties': {'verdict': {'type': 'string', 'enum': ['PASS', 'FAIL']},
                                         'findings': {'type': 'array', 'items': {'type': 'string'}},
                                         'acceptance': {'type': 'array', 'minItems': len(acceptance),
                                             'maxItems': len(acceptance), 'items': {'type': 'object',
                                             'additionalProperties': False,
                                             'required': ['criterion', 'status', 'evidence'],
                                             'properties': {'criterion': {'type': 'string', 'enum': acceptance},
                                                            'status': {'type': 'string', 'enum': ['PASS', 'FAIL']},
                                                            'evidence': {'type': 'string'}}}}}}
                args += ['--json-schema', json.dumps(schema)]
            model = model or self.spec.get(role + '_model')
            if model:
                args += ['--model', model]
            if max_budget_usd is not None:
                args += ['--max-budget-usd', str(max_budget_usd)]
            return args
        return [part.replace('{prompt}', prompt).replace('{max_budget_usd}', str(max_budget_usd))
                for part in self.spec[role]]

    def launch(self, role, prompt, cwd, log, timeout, on_start, should_cancel=lambda: False,
               max_budget_usd=None, model=None, acceptance=None):
        """Run a bounded process; on_start persists the PID before waiting."""
        try:
            outcome = run_redacted(self.argv(role, prompt, max_budget_usd, model, acceptance),
                                   cwd, log, timeout, on_start=on_start, should_cancel=should_cancel)
        except OSError as exc:
            raise AdapterError('launch_failed: ' + str(exc)) from exc
        if outcome.reason:
            raise AdapterError(outcome.reason)
        if outcome.returncode:
            raise AdapterError('exit_' + str(outcome.returncode))
        try:
            envelope = json.loads(log.read_text())
        except (UnicodeError, ValueError) as exc:
            raise AdapterError('invalid_response') from exc
        if not isinstance(envelope, dict) or envelope.get('is_error') is True:
            raise AdapterError('invalid_response')
        if self.kind == 'command' and envelope.get('ok') is not True and role == 'worker':
            raise AdapterError('invalid_response')
        if self.kind == 'claude' and not (isinstance(envelope.get('result'), str) or
                                         isinstance(envelope.get('structured_output'), dict)):
            raise AdapterError('invalid_response')
        cost = envelope.get('total_cost_usd', envelope.get('cost_usd'))
        if cost is not None and (type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0):
            raise AdapterError('invalid_cost')
        usage = envelope.get('modelUsage', envelope.get('model_usage', {}))
        observed = sorted(usage) if isinstance(usage, dict) else []
        if not observed and isinstance(envelope.get('model'), str):
            observed = [envelope['model']]
        requested = model or self.spec.get(role + '_model')
        mismatch = bool(requested and observed and not any(requested.lower() in item.lower() for item in observed))
        return {'elapsed_seconds': outcome.elapsed_seconds, 'cost_usd': cost,
                'observed_models': observed, 'model_discrepancy': mismatch,
                'envelope': envelope}

    @staticmethod
    def cancel(pid):
        """Only call for a process started and still owned by the current controller."""
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
