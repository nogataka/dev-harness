"""Offline integration coverage for the native request-to-run boundary."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUEST = [sys.executable, str(ROOT / "controller" / "request_task.py")]
RUN = [sys.executable, str(ROOT / "controller" / "run.py")]


class RequestTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        subprocess.run([*RUN, "init"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "base"], cwd=self.repo, check=True)
        self.harness = self.repo / ".harness"
        self.config_path = self.harness / "config.json"
        self.original_config = self.config_path.read_bytes()
        self.worker_calls = Path(self.tmp.name) / "worker-calls"
        self.request = {
            "type": "feature",
            "goal": "Add an offline export button for the Reports page. Preserve existing filters and require no network call.",
            "acceptance": [
                "AC-1: Clicking Export downloads one CSV containing the currently visible rows.",
                "AC-2: The export preserves active filters and makes zero network requests.",
                "AC-3: The displayed note '$(touch injected); $HOME && `date`' remains literal text.",
            ],
        }
        self.bin_dir = self.repo / "bin"
        self.bin_dir.mkdir()
        self.fake_claude = self.bin_dir / "claude"
        self._write_fake_claude()
        self.env = dict(os.environ, PATH=str(self.bin_dir) + os.pathsep + os.environ["PATH"])

    def _write_fake_claude(self, delay=0):
        criteria = repr(self.request["acceptance"])
        script = "#!" + sys.executable + "\n" + "\n".join([
            "import json,sys,time",
            "from pathlib import Path",
            f"calls=Path({str(self.worker_calls)!r})",
            f"criteria={criteria}",
            "if '--json-schema' in sys.argv:",
            " reviews=Path(calls.parent/'review-calls')",
            " reviews.write_text(str(int(reviews.read_text())+1) if reviews.exists() else '1')",
            " response={'verdict':'PASS','findings':[],'acceptance':[{'criterion':c,'status':'PASS','evidence':'offline fake review'} for c in criteria]}",
            " print(json.dumps({'result':json.dumps(response)}))",
            "else:",
            " calls.write_text(str(int(calls.read_text())+1) if calls.exists() else '1')",
            f" time.sleep({delay!r})",
            " print(json.dumps({'result':'worker complete'}))",
        ]) + "\n"
        self.fake_claude.write_text(script)
        self.fake_claude.chmod(0o755)

    def _call(self, *args, payload=None):
        return subprocess.run([*REQUEST, *args], cwd=self.repo, env=self.env,
                              input=None if payload is None else json.dumps(payload),
                              text=True, capture_output=True)

    def _draft(self, payload=None):
        result = self._call("draft", payload=self.request if payload is None else payload)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def _enable_passing_gates(self):
        cfg = json.loads(self.config_path.read_text())
        cfg["commands"] = {
            name: [sys.executable, "-c",
                   f"from pathlib import Path; Path({str(Path(self.tmp.name) / ('gate-' + name))!r}).write_text('passed')"]
            for name in ("lint", "typecheck", "test", "e2e")
        }
        self.config_path.write_text(json.dumps(cfg))

    def _set_strict_config(self, exact_mapping):
        self._enable_passing_gates()
        cfg = json.loads(self.config_path.read_text())
        cfg["auto_review"] = True
        cfg["verification"] = {
            "commands": ({criterion: [sys.executable, "-c", "pass"]
                          for criterion in self.request["acceptance"]} if exact_mapping else {}),
            "coverage": {},
        }
        self.config_path.write_text(json.dumps(cfg))

    @staticmethod
    def _simulate_link_published_before_pending_unlink(path, value):
        raw = (json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")) + "\n").encode("utf-8")
        path.write_bytes(raw)
        pending = path.with_name("." + path.name + ".pending")
        os.link(path, pending)
        return pending

    @staticmethod
    def _approved_snapshot_bytes(task):
        approved = {**task, "requires_approval": False}
        return (json.dumps(approved, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")) + "\n").encode("utf-8")

    def test_draft_is_unapproved_and_keeps_scope_as_verifiable_data(self):
        draft = self._draft()

        self.assertEqual(draft["status"], "DRAFT")
        self.assertTrue(draft["id"])
        self.assertRegex(draft["digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(draft["task"]["requires_approval"], True)
        self.assertEqual(draft["task"]["max_attempts"], 3)
        self.assertEqual(draft["task"]["goal"], self.request["goal"])
        self.assertEqual(draft["task"]["acceptance"], self.request["acceptance"])
        self.assertTrue(all(c.startswith("AC-") and ":" in c and len(c) >= 30
                            for c in draft["task"]["acceptance"]))
        self.assertIn("$(touch injected)", draft["task"]["acceptance"][2])
        draft_task_path = self.repo / "draft-task.json"
        draft_task_path.write_text(json.dumps(draft["task"]))
        direct = subprocess.run([*RUN, "run", str(draft_task_path)], cwd=self.repo, env=self.env,
                                text=True, capture_output=True)
        self.assertEqual(direct.returncode, 1)
        self.assertIn("Approval required", direct.stdout)
        self.assertFalse(self.worker_calls.exists())
        self.assertEqual(self.config_path.read_bytes(), self.original_config)

    def test_rejects_invalid_or_injected_request_fields(self):
        invalid_requests = [
            {"type": "feature", "goal": "x", "acceptance": []},
            {"type": "feature", "goal": "x", "acceptance": ["same", "same"]},
            {"type": "shell", "goal": "x", "acceptance": ["AC-1: measurable result"]},
            {**self.request, "command": ["sh", "-c", "touch injected"]},
            {**self.request, "requires_approval": False},
            {**self.request, "max_attempts": 99},
        ]
        for payload in invalid_requests:
            with self.subTest(payload=payload):
                result = self._call("draft", payload=payload)
                self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.repo / "injected").exists())
        self.assertFalse(self.worker_calls.exists())

    def test_revise_and_cancel_invalidate_the_old_digest(self):
        original = self._draft()
        revised_request = dict(self.request, goal=self.request["goal"] + " Use no new dependencies.")
        revised = self._call("revise", original["id"], original["digest"], payload=revised_request)
        self.assertEqual(revised.returncode, 0, revised.stdout + revised.stderr)
        revised = json.loads(revised.stdout)
        self.assertNotEqual(revised["id"], original["id"])
        self.assertNotEqual(revised["digest"], original["digest"])
        self.assertEqual(revised["revises"], original["id"])
        self.assertEqual(revised["task"]["goal"], revised_request["goal"])

        original_path = self.harness / "runs" / ".requests" / original["id"] / "request.json"
        original_record = json.loads(original_path.read_text())
        self.assertEqual(original_record["status"], "REVISED")
        original_record["status"] = "DRAFT"
        original_path.write_text(json.dumps(original_record))
        stale = self._call("execute", original["id"], original["digest"])
        self.assertNotEqual(stale.returncode, 0)
        self.assertFalse(self.worker_calls.exists())

        cancelled = self._call("cancel", revised["id"], revised["digest"])
        self.assertEqual(cancelled.returncode, 0, cancelled.stdout + cancelled.stderr)
        cancelled_path = self.harness / "runs" / ".requests" / revised["id"] / "request.json"
        cancelled_record = json.loads(cancelled_path.read_text())
        cancelled_record["status"] = "DRAFT"
        cancelled_path.write_text(json.dumps(cancelled_record))
        cancelled_execute = self._call("execute", revised["id"], revised["digest"])
        self.assertNotEqual(cancelled_execute.returncode, 0)
        self.assertFalse(self.worker_calls.exists())

    def test_strict_preflight_keeps_draft_retryable_then_exact_mapping_runs_reviews(self):
        self._set_strict_config(exact_mapping=False)
        draft = self._draft()
        config_missing = self.config_path.read_bytes()

        blocked = self._call("execute", draft["id"], draft["digest"])
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("Trusted verification.commands must map every exact acceptance criterion",
                      blocked.stderr)
        request_dir = self.harness / "runs" / ".requests" / draft["id"]
        state = json.loads((request_dir / "request.json").read_text())
        self.assertEqual(state["status"], "DRAFT")
        self.assertFalse((request_dir / "decision.json").exists())
        self.assertFalse((self.harness / "tasks" / f"request-{draft['id']}.json").exists())
        self.assertFalse(self.worker_calls.exists())

        self._set_strict_config(exact_mapping=True)
        config_matching = self.config_path.read_bytes()
        self.assertNotEqual(config_matching, config_missing)
        accepted = self._call("execute", draft["id"], draft["digest"])
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        outcome = json.loads(accepted.stdout)
        self.assertEqual(outcome["controller_exit"], 0)
        saved_outcome = json.loads((request_dir / "outcome.json").read_text())
        self.assertEqual(saved_outcome["run_id"], outcome["run_id"])
        self.assertEqual(saved_outcome["controller_exit"], 0)
        self.assertEqual(self.worker_calls.read_text(), "1")
        self.assertEqual((Path(self.tmp.name) / "review-calls").read_text(), "2")
        self.assertEqual(self.config_path.read_bytes(), config_matching)

        run_dir = self.harness / "runs" / outcome["run_id"]
        run_state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(run_state["phase"], "AWAITING_CI")
        self.assertTrue(run_state["replay"]["passed"])
        self.assertTrue(run_state["impact"]["complete"])
        self.assertTrue((run_dir / "review.log").exists())
        self.assertTrue((run_dir / "counterexample.log").exists())

    def test_interrupted_dispatch_marker_does_not_auto_launch_again(self):
        draft = self._draft()
        request_dir = self.harness / "runs" / ".requests" / draft["id"]
        (request_dir / "decision.json").write_text(json.dumps({
            "id": draft["id"], "digest": draft["digest"], "status": "EXECUTING",
        }))

        retry = self._call("execute", draft["id"], draft["digest"])
        self.assertNotEqual(retry.returncode, 0)
        self.assertIn("outcome is unknown", retry.stderr)
        self.assertIn("do not auto-launch again", retry.stderr)
        self.assertFalse(self.worker_calls.exists())

    def test_matching_decision_hardlink_pending_twin_recovers_without_relaunch(self):
        draft = self._draft()
        request_dir = self.harness / "runs" / ".requests" / draft["id"]
        decision = request_dir / "decision.json"
        pending = self._simulate_link_published_before_pending_unlink(decision, {
            "id": draft["id"], "digest": draft["digest"], "status": "EXECUTING",
        })

        retry = self._call("execute", draft["id"], draft["digest"])
        self.assertNotEqual(retry.returncode, 0)
        self.assertIn("outcome is unknown", retry.stderr)
        self.assertFalse(pending.exists(), "recovery should finish pending-link cleanup")
        self.assertTrue(decision.exists())
        self.assertFalse(self.worker_calls.exists())

    def test_matching_outcome_hardlink_pending_twin_returns_recorded_result(self):
        draft = self._draft()
        request_dir = self.harness / "runs" / ".requests" / draft["id"]
        (request_dir / "decision.json").write_text(json.dumps({
            "id": draft["id"], "digest": draft["digest"], "status": "EXECUTING",
        }))
        outcome = {
            "id": draft["id"], "digest": draft["digest"],
            "status": "CONTROLLER_EXITED", "task_path": ".harness/tasks/request-test.json",
            "controller_exit": 0, "run_id": "a" * 32,
            "controller_stdout": "completed", "controller_stderr": "",
        }
        outcome_path = request_dir / "outcome.json"
        pending = self._simulate_link_published_before_pending_unlink(outcome_path, outcome)

        retry = self._call("execute", draft["id"], draft["digest"])
        self.assertNotEqual(retry.returncode, 0)
        self.assertIn("Request already has a decision", retry.stderr)
        self.assertIn('"run_id": "' + "a" * 32 + '"', retry.stderr)
        self.assertFalse(pending.exists(), "recovery should finish pending-link cleanup")
        self.assertFalse(self.worker_calls.exists())

    def test_preexisting_approved_snapshot_is_reused_and_unsafe_snapshot_is_refused(self):
        self._enable_passing_gates()
        draft = self._draft()
        final = self.harness / "tasks" / f"request-{draft['id']}.json"
        final.write_bytes(self._approved_snapshot_bytes(draft["task"]))

        executed = self._call("execute", draft["id"], draft["digest"])
        self.assertEqual(executed.returncode, 0, executed.stdout + executed.stderr)
        self.assertEqual(self.worker_calls.read_text(), "1")

        for mode in ("mismatch", "symlink"):
            with self.subTest(mode=mode):
                draft = self._draft()
                final = self.harness / "tasks" / f"request-{draft['id']}.json"
                if mode == "mismatch":
                    final.write_text('{"requires_approval":false,"tampered":true}\n')
                else:
                    target = Path(self.tmp.name) / "external-task.json"
                    target.write_text("{}\n")
                    final.symlink_to(target)
                result = self._call("execute", draft["id"], draft["digest"])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unsafe request file" if mode == "symlink"
                              else "Existing execution task", result.stderr)
                self.assertEqual(self.worker_calls.read_text(), "1")

    def test_approved_execute_runs_once_through_controller_and_preserves_config(self):
        self._enable_passing_gates()
        config_before = self.config_path.read_bytes()
        draft = self._draft()

        executed = self._call("execute", draft["id"], draft["digest"])
        self.assertEqual(executed.returncode, 0, executed.stdout + executed.stderr)
        self.assertEqual(self.worker_calls.read_text(), "1")
        self.assertEqual(self.config_path.read_bytes(), config_before)

        state_file = self.harness / "runs" / ".requests" / draft["id"] / "request.json"
        state = json.loads(state_file.read_text())
        self.assertEqual(state["status"], "CONTROLLER_EXITED")
        self.assertEqual(state["task"]["requires_approval"], True)
        decision = json.loads((state_file.parent / "decision.json").read_text())
        self.assertEqual(decision["status"], "EXECUTING")
        final_task_path = self.harness / "tasks" / f"request-{draft['id']}.json"
        final_task = json.loads(final_task_path.read_text())
        self.assertEqual(final_task["requires_approval"], False)
        self.assertEqual(final_task["acceptance"], self.request["acceptance"])
        for gate in ("lint", "typecheck", "test", "e2e"):
            self.assertEqual((Path(self.tmp.name) / f"gate-{gate}").read_text(), "passed")

        replay = self._call("execute", draft["id"], draft["digest"])
        self.assertNotEqual(replay.returncode, 0)
        self.assertEqual(self.worker_calls.read_text(), "1")

    def test_competing_execute_calls_cannot_double_launch(self):
        self._enable_passing_gates()
        self._write_fake_claude(delay=0.4)
        draft = self._draft()
        results = []

        def invoke():
            results.append(self._call("execute", draft["id"], draft["digest"]))

        workers = [threading.Thread(target=invoke) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(sum(result.returncode == 0 for result in results), 1,
                         [(r.returncode, r.stdout, r.stderr) for r in results])
        self.assertEqual(self.worker_calls.read_text(), "1")

    def test_request_tampering_blocks_execution_before_worker(self):
        draft = self._draft()
        state_path = self.harness / "runs" / ".requests" / draft["id"] / "request.json"
        state = json.loads(state_path.read_text())
        state["task"]["goal"] = "tampered goal"
        state_path.write_text(json.dumps(state))

        result = self._call("execute", draft["id"], draft["digest"])
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.worker_calls.exists())
        self.assertFalse((self.harness / "tasks" / f"{draft['id']}.json").exists())

    def test_direct_manual_run_contract_remains_compatible(self):
        self._enable_passing_gates()
        manual_task = self.harness / "tasks" / "manual.json"
        manual_task.write_text(json.dumps({
            "id": "MANUAL-1", "type": "bugfix", "goal": "Fix the report filter.",
            "acceptance": ["AC-1: Filtered rows remain visible after refresh."],
            "requires_approval": False, "max_attempts": 1,
        }))
        result = subprocess.run([*RUN, "run", str(manual_task)], cwd=self.repo, env=self.env,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.worker_calls.exists())
        self.assertEqual(json.loads((self.harness / "config.json").read_text())["commands"].keys(),
                         {"lint", "typecheck", "test", "e2e"})


if __name__ == "__main__":
    unittest.main()
