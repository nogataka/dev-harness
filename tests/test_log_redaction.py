import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'controller'))
from log_redaction import redact_payload, redact_text, run_redacted
from runtime_adapter import CommandAdapter


class LogRedaction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.secret = 'SECRET-12345-SPLIT'
        self.env = dict(os.environ, DEVHARNESS_TEST_TOKEN=self.secret)

    def test_json_output_keeps_shape_and_scrubs_nonsecret_field(self):
        script = ('import json,os;print(json.dumps({'
                  '"note":os.environ["DEVHARNESS_TEST_TOKEN"],'
                  '"api_key":"another-private-value",'
                  '"result":json.dumps({"evidence":os.environ["DEVHARNESS_TEST_TOKEN"],'
                  '"password":"other-private-value"})}))')
        log = self.directory / 'worker.log'
        result = run_redacted([sys.executable, '-c', script], self.directory, log, 5, env=self.env)
        self.assertEqual(result.returncode, 0)
        saved = log.read_text()
        self.assertNotIn(self.secret, saved)
        self.assertNotIn('another-private-value', saved)
        self.assertNotIn('other-private-value', saved)
        obj = json.loads(saved)
        self.assertEqual(obj['note'], '[REDACTED]')
        self.assertEqual(obj['api_key'], '[REDACTED]')
        self.assertEqual(json.loads(obj['result'])['password'], '[REDACTED]')

    def test_split_output_marker_and_plain_credential(self):
        script = ('import os,sys,time;value=os.environ["DEVHARNESS_TEST_TOKEN"];'
                  'sys.stdout.write("note="+value[:8]);sys.stdout.flush();time.sleep(.1);'
                  'sys.stdout.write(value[8:]+"\\npassword=exposed_value\\n");sys.stdout.flush()')
        log = self.directory / 'gate.log'
        result = run_redacted([sys.executable, '-c', script], self.directory, log, 5, env=self.env)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(self.secret, log.read_text())
        self.assertNotIn('exposed_value', log.read_text())
        self.assertIn('[REDACTED]', log.read_text())

    def test_runtime_adapter_persists_only_sanitized_response(self):
        script = ('import json,os;print(json.dumps({'
                  '"ok":True,"cost_usd":0,"note":os.environ["DEVHARNESS_TEST_TOKEN"]}))')
        adapter = CommandAdapter({'kind': 'command', 'capabilities': ['launch', 'cancel', 'result',
                                                                       'capabilities', 'errors'],
                                  'worker': [sys.executable, '-c', script],
                                  'reviewer': [sys.executable, '-c', script]})
        log = self.directory / 'agent.log'
        old = os.environ.get('DEVHARNESS_TEST_TOKEN')
        os.environ['DEVHARNESS_TEST_TOKEN'] = self.secret
        try:
            result = adapter.launch('worker', 'prompt', self.directory, log, 5, lambda _: None)
        finally:
            if old is None:
                del os.environ['DEVHARNESS_TEST_TOKEN']
            else:
                os.environ['DEVHARNESS_TEST_TOKEN'] = old
        self.assertEqual(result['cost_usd'], 0)
        self.assertNotIn(self.secret, log.read_text())

    def test_metrics_payload_redacts_secret_even_in_ordinary_field(self):
        self.assertEqual(redact_payload({'reason': self.secret}, [self.secret])['reason'], '[REDACTED]')

    def test_operator_credentials_are_stripped_but_claude_runtime_auth_remains(self):
        env = {"DEVHARNESS_GOVERNANCE_KEY": "operator-secret-value",
               "DEVHARNESS_RELEASE_TOKEN": "release-secret-value",
               "DEVHARNESS_RELEASE_CHANNEL": "internal",
               "ANTHROPIC_API_KEY": "claude-runtime-value"}
        script = ('import json,os;print(json.dumps({'
                  '"governance":os.getenv("DEVHARNESS_GOVERNANCE_KEY"),'
                  '"release_token":os.getenv("DEVHARNESS_RELEASE_TOKEN"),'
                  '"channel":os.getenv("DEVHARNESS_RELEASE_CHANNEL"),'
                  '"claude_auth":os.getenv("ANTHROPIC_API_KEY")}))')
        log = self.directory / "operator-secret.log"
        result = run_redacted([sys.executable, "-c", script], self.directory, log, 5, env=env)
        self.assertEqual(result.returncode, 0)
        data = json.loads(log.read_text())
        self.assertIsNone(data["governance"])
        self.assertIsNone(data["release_token"])
        self.assertEqual(data["channel"], "internal")
        self.assertEqual(data["claude_auth"], "[REDACTED]")

    def test_json_lines_are_redacted_even_after_plain_log_line(self):
        saved = redact_text('note=' + self.secret + '\n{"token":"inline-secret"}\n', self.env)
        self.assertNotIn(self.secret, saved)
        self.assertNotIn('inline-secret', saved)
        self.assertEqual(json.loads(saved.splitlines()[1])['token'], '[REDACTED]')

    def test_detached_child_holding_pipe_does_not_extend_completed_call(self):
        script = ('import subprocess,sys;'
                  'subprocess.Popen([sys.executable,"-c","import time;time.sleep(1.5)"],'
                  'stdout=sys.stdout,stderr=sys.stderr,start_new_session=True);'
                  'print("completed")')
        log = self.directory / 'detached.log'
        started = time.monotonic()
        result = run_redacted([sys.executable, '-c', script], self.directory, log, 3, env=self.env)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(result.returncode, 0)
        self.assertIn('completed', log.read_text())

    def test_stderr_failure_is_redacted_with_exit_code_preserved(self):
        script = ('import sys;sys.stderr.write("authorization=private-value\\n");sys.exit(3)')
        log = self.directory / 'failed.log'
        result = run_redacted([sys.executable, '-c', script], self.directory, log, 3, env=self.env)
        self.assertEqual(result.returncode, 3)
        self.assertNotIn('private-value', log.read_text())


if __name__ == '__main__':
    unittest.main()
