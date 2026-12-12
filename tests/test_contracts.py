import json
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, str(ROOT / "controller/run.py")]
sys.path.insert(0, str(ROOT / "controller"))
from run import usage_record


class Contracts(unittest.TestCase):
    def test_usage_capture_uses_reported_cost_and_keeps_unknown_as_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "claude.json"
            log.write_text(json.dumps({"total_cost_usd": 0.012, "usage": {"input_tokens": 15, "output_tokens": 5}}))
            row = usage_record(log, "agent-1", "model-x")
            self.assertEqual(row["cost_usd"], 0.012)
            self.assertEqual(row["tokens"]["input_tokens"], 15)
            log.write_text("no structured usage data")
            row = usage_record(log, "agent-1")
            self.assertIsNone(row["cost_usd"])
            self.assertEqual(row["usage_status"], "unavailable")
            log.write_text(json.dumps({"modelUsage": {"claude-sonnet-5-5": {"costUSD": 0.02}}}))
            row = usage_record(log, "review", "haiku", "haiku")
            self.assertEqual(row["observed_models"], ["claude-sonnet-5-5"])
            self.assertTrue(row["model_mismatch"])

    def test_legacy_review_checkpoint_resume_does_not_repeat_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            harness = self.setup_repo(repo)
            config = json.loads((harness / "config.json").read_text())
            config["commands"] = {key: [sys.executable, "-c", "pass"] for key in ("lint", "typecheck", "test", "e2e")}
            (harness / "config.json").write_text(json.dumps(config))
            task_path = harness / "tasks/example.json"
            task = json.loads(task_path.read_text())
            task["requires_approval"] = False
            task_path.write_text(json.dumps(task))
            marker = Path(tmp) / "worker_calls"
            bin_dir = repo / "bin"
            bin_dir.mkdir()
            fake = bin_dir / "claude"
            fake.write_text("#!" + sys.executable + "\nfrom pathlib import Path\np=Path(" + repr(str(marker)) + ")\np.write_text(str(int(p.read_text())+1) if p.exists() else '1')\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
            first = subprocess.run([*CLI, "run", str(task_path)], cwd=repo, env=env, text=True, capture_output=True)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            run_id = Path(first.stdout.strip()).name
            state_path = harness / "runs" / run_id / "state.json"
            legacy = json.loads(state_path.read_text())
            self.assertEqual(legacy["phase"], "AWAITING_REVIEW")
            for key in ("task_link_digest", "approval_digest", "semantic_task_digest", "managed_policy_digest", "operator_digest", "verification_baseline", "baseline_digest", "verification_paths_by_criterion", "verification_coverage"):
                legacy.pop(key, None)
            state_path.write_text(json.dumps(legacy))
            resumed = subprocess.run([*CLI, "resume", run_id], cwd=repo, env=env, text=True, capture_output=True)
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertEqual(marker.read_text(), "1")
            self.assertEqual(json.loads(state_path.read_text())["phase"], "AWAITING_REVIEW")

    def test_strict_review_failure_resume_replays_without_duplicate_worker_and_rejects_config_tamper(self):
        for tamper in (None, "config", "missing_config_digest"):
            with self.subTest(tamper=tamper), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / "repo"
                repo.mkdir()
                harness = self.setup_repo(repo)
                ac = "AC: preserve behavior"
                config = json.loads((harness / "config.json").read_text())
                config.update(auto_review=True, commands={key: [sys.executable, "-c", "pass"] for key in ("lint", "typecheck", "test", "e2e")})
                config["verification"] = {"commands": {ac: [sys.executable, "-c", "pass"]}, "coverage": {}}
                (harness / "config.json").write_text(json.dumps(config))
                task_path = harness / "tasks/strict.json"
                task = {"id": "STRICT-RESUME", "type": "feature", "goal": "preserve behavior", "acceptance": [ac], "requires_approval": False, "max_attempts": 1}
                task_path.write_text(json.dumps(task))
                links = harness / "kit/task-links"
                links.mkdir(parents=True)
                semantic = {key: task[key] for key in ("id", "type", "goal", "acceptance")}
                link = {"schema_version": "1.0", "task_id": task["id"], "spec_id": "SPEC-RESUME", "spec_version": "1.0", "spec_sha256": "a" * 64, "contract_sha256": hashlib.sha256(json.dumps(semantic, sort_keys=True, separators=(",", ":")).encode()).hexdigest(), "acceptance_map": {ac: "AC-1"}, "ac_signatures": {"AC-1": "b" * 64}}
                (links / "STRICT-RESUME.json").write_text(json.dumps(link))
                worker_calls, review_calls = Path(tmp) / "workers", Path(tmp) / "reviews"
                bin_dir = repo / "bin"
                bin_dir.mkdir()
                fake = bin_dir / "claude"
                script = "#!" + sys.executable + "\nimport json,sys\nfrom pathlib import Path\nworkers=Path(" + repr(str(worker_calls)) + ")\nreviews=Path(" + repr(str(review_calls)) + ")\nif '--json-schema' not in sys.argv:\n workers.write_text(str(int(workers.read_text())+1) if workers.exists() else '1')\nelse:\n n=int(reviews.read_text())+1 if reviews.exists() else 1\n reviews.write_text(str(n))\n prompt=sys.argv[sys.argv.index('-p')+1]\n finding=['unproven'] if n==1 else []\n if 'Adversarially' in prompt: finding=[]\n response={'verdict':'PASS','findings':finding,'acceptance':[{'criterion':'AC: preserve behavior','status':'PASS','evidence':'tests/test_contracts.py'}]}\n print(json.dumps({'result':json.dumps(response)}))\n"
                fake.write_text(script)
                fake.chmod(0o755)
                env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
                first = subprocess.run([*CLI, "run", str(task_path)], cwd=repo, env=env, text=True, capture_output=True)
                self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
                self.assertIn("review failed or incomplete", first.stdout)
                run_id = first.stdout.rstrip().split("run: ")[-1].rstrip(")")
                state_path = harness / "runs" / run_id / "state.json"
                self.assertEqual(json.loads(state_path.read_text())["phase"], "AWAITING_REVIEW")
                self.assertEqual(worker_calls.read_text(), "1")
                if tamper == "config":
                    config["operator_note"] = "changed after checkpoint"
                    (harness / "config.json").write_text(json.dumps(config))
                    resumed = subprocess.run([*CLI, "resume", run_id], cwd=repo, env=env, text=True, capture_output=True)
                    self.assertEqual(resumed.returncode, 1)
                    self.assertIn("Resume refused", resumed.stdout)
                    self.assertEqual(review_calls.read_text(), "1")
                elif tamper == "missing_config_digest":
                    saved = json.loads(state_path.read_text())
                    saved.pop("config_digest")
                    state_path.write_text(json.dumps(saved))
                    resumed = subprocess.run([*CLI, "resume", run_id], cwd=repo, env=env, text=True, capture_output=True)
                    self.assertEqual(resumed.returncode, 1)
                    self.assertIn("Resume refused", resumed.stdout)
                    self.assertEqual(review_calls.read_text(), "1")
                else:
                    resumed = subprocess.run([*CLI, "resume", run_id], cwd=repo, env=env, text=True, capture_output=True)
                    self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
                    self.assertEqual(worker_calls.read_text(), "1")
                    self.assertEqual(review_calls.read_text(), "3")
                    self.assertEqual(json.loads(state_path.read_text())["phase"], "AWAITING_CI")

    def setup_repo(self, path):
        subprocess.run([*CLI, "init"], cwd=path, check=True, capture_output=True)
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "base"], cwd=path, check=True)
        return path / ".harness"

    def test_init_twice_preserves_edited_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness = self.setup_repo(repo)
            config = harness / "config.json"
            task = harness / "tasks/example.json"
            config.write_text('{"version":"0.1.0","edited":true}\n')
            task.write_text('{"id":"CUSTOM","edited":true}\n')
            expected = (config.read_bytes(), task.read_bytes())
            subprocess.run([*CLI, "init"], cwd=repo, check=True, capture_output=True)
            self.assertEqual((config.read_bytes(), task.read_bytes()), expected)

    def test_task_link_semantics_survive_separate_operator_approval_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness = self.setup_repo(repo)
            task_file = harness / "tasks/linked.json"
            task = {"id": "LINKED", "type": "feature", "goal": "linked task", "acceptance": ["AC-1: expected behavior"], "requires_approval": True}
            semantic = {key: task[key] for key in ("id", "type", "goal", "acceptance")}
            task["requires_approval"] = False
            task["max_attempts"] = 1
            raw = json.dumps(task, separators=(",", ":")).encode()
            task_file.write_bytes(raw)
            links = harness / "kit/task-links"
            links.mkdir(parents=True)
            link = {"schema_version": "1.0", "task_id": "LINKED", "spec_id": "spec-a", "spec_version": "1.0", "spec_sha256": "a" * 64, "contract_sha256": hashlib.sha256(json.dumps(semantic, sort_keys=True, separators=(",", ":")).encode()).hexdigest(), "acceptance_map": {task["acceptance"][0]: "AC-1"}, "ac_signatures": {"AC-1": "b" * 64}}
            (links / "LINKED.json").write_text(json.dumps(link))
            result = subprocess.run([*CLI, "run", str(task_file)], cwd=repo, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("Invalid task sidecar", result.stdout)
            self.assertNotIn("Approval required", result.stdout)
            run_id = result.stdout.rstrip().split("run: ")[-1].rstrip(")")
            run_dir = harness / "runs" / run_id
            self.assertEqual((run_dir / "task.json").read_bytes(), raw)
            self.assertEqual((run_dir / "task-link.json").read_bytes(), (links / "LINKED.json").read_bytes())
            self.assertEqual(json.loads((run_dir / "state.json").read_text())["task_link_digest"], hashlib.sha256((run_dir / "task-link.json").read_bytes()).hexdigest())
            self.assertEqual(json.loads((run_dir / "state.json").read_text())["approval_digest"], hashlib.sha256(json.dumps({"requires_approval": False, "max_attempts": 1}, sort_keys=True, separators=(",", ":")).encode()).hexdigest())

    def test_legacy_unsafe_task_id_skips_sidecar_path_lookup_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness = self.setup_repo(repo)
            task_file = repo / "unsafe-id.json"
            task_file.write_text(json.dumps({"id": "../escape", "type": "feature", "goal": "legacy metadata", "acceptance": ["criterion"], "requires_approval": True}))
            result = subprocess.run([*CLI, "run", str(task_file)], cwd=repo, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Approval required", result.stdout)
            self.assertFalse((repo / "escape.json").exists())
            run_id = result.stdout.rstrip().split("run: ")[-1].rstrip(")")
            state = json.loads((harness / "runs" / run_id / "state.json").read_text())
            self.assertEqual(state["task_id"], "../escape")

    def test_task_link_rejects_goal_or_acceptance_semantic_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness = self.setup_repo(repo)
            task = {"id": "LINKED", "type": "feature", "goal": "original", "acceptance": ["AC-1"], "requires_approval": False}
            semantic = {key: task[key] for key in ("id", "type", "goal", "acceptance")}
            link_dir = harness / "kit/task-links"
            link_dir.mkdir(parents=True)
            link = {"schema_version": "1.0", "task_id": "LINKED", "spec_id": "spec-a", "spec_version": "1.0", "spec_sha256": "a" * 64, "contract_sha256": hashlib.sha256(json.dumps(semantic, sort_keys=True, separators=(",", ":")).encode()).hexdigest(), "acceptance_map": {"AC-1": "AC-1"}, "ac_signatures": {"AC-1": "b" * 64}}
            (link_dir / "LINKED.json").write_text(json.dumps(link))
            task["goal"] = "changed goal"
            task_file = repo / "task.json"
            task_file.write_text(json.dumps(task))
            result = subprocess.run([*CLI, "run", str(task_file)], cwd=repo, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("does not match the immutable task semantics", result.stdout)

    def test_contract_failures_are_logged_by_run_id_before_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness = self.setup_repo(repo)
            bin_dir = repo / "bin"
            bin_dir.mkdir()
            marker = repo / "worker-started"
            fake = bin_dir / "claude"
            fake.write_text("#!" + sys.executable + "\nfrom pathlib import Path\nPath(" + repr(str(marker)) + ").touch()\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
            example = json.loads((harness / "tasks/example.json").read_text())
            for name, change, expected in [
                ("unknown", {"type": "unknown", "requires_approval": False}, "Unsupported task type"),
                ("empty-acceptance", {"acceptance": [], "requires_approval": False}, "Acceptance"),
                ("missing-approval", {"requires_approval": None}, "requires_approval"),
                ("approval", {"requires_approval": True}, "Approval required"),
                ("investigation", {"type": "investigation", "requires_approval": False}, "read-only"),
            ]:
                task = dict(example)
                task.update(change)
                file = repo / (name + ".json")
                file.write_text(json.dumps(task))
                result = subprocess.run([*CLI, "run", str(file)], cwd=repo, env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)
                run_id = result.stdout.rstrip().split("run: ")[-1].rstrip(")")
                run_dir = harness / "runs" / run_id
                self.assertTrue((run_dir / "state.json").exists())
                self.assertTrue((run_dir / "controller.log").exists())
                self.assertEqual(json.loads((run_dir / "state.json").read_text())["phase"], "BLOCKED")
            self.assertFalse(marker.exists())

    def test_supported_types_select_their_matching_playbooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness = self.setup_repo(repo)
            config_file = harness / "config.json"
            config = json.loads(config_file.read_text())
            config["commands"] = {key: [sys.executable, "-c", "pass"] for key in ["lint", "typecheck", "test", "e2e"]}
            config_file.write_text(json.dumps(config))
            bin_dir = repo / "bin"
            bin_dir.mkdir()
            seen = repo / "playbook-seen"
            fake = bin_dir / "claude"
            fake.write_text("#!" + sys.executable + "\nimport sys\nfrom pathlib import Path\nprompt=sys.argv[sys.argv.index('-p')+1]\nif '--output-format' not in sys.argv:\n Path(" + repr(str(seen)) + ").write_text(prompt.splitlines()[0])\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
            for kind in ("feature", "bugfix", "refactor"):
                task = {"id": kind, "type": kind, "goal": "change", "acceptance": ["works"], "requires_approval": False, "max_attempts": 1}
                task_file = repo / (kind + ".json")
                task_file.write_text(json.dumps(task))
                result = subprocess.run([*CLI, "run", str(task_file)], cwd=repo, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(seen.read_text(), "# " + kind)

    def strict_fixture(self, repo, adversarial=False, replay_exit=0, wrong_usage_call=None):
        harness = self.setup_repo(repo)
        config_file = harness / "config.json"
        criterion = "AC: visible behavior"
        config = json.loads(config_file.read_text())
        config.update(auto_review=True, commands={key: [sys.executable, "-c", "pass"] for key in ["lint", "typecheck", "test", "e2e"]})
        config["verification"] = {"commands": {criterion: [sys.executable, "-c", f"raise SystemExit({replay_exit})"]}, "coverage": {}}
        if wrong_usage_call:
            config.update(capture_usage=True, require_fixed_model=True, expected_model="haiku", worker_model="haiku", review_model="haiku", counterexample_model="haiku")
        config_file.write_text(json.dumps(config))
        task_file = harness / "tasks/strict.json"
        task_file.write_text(json.dumps({"id": "STRICT", "type": "feature", "goal": "exercise strict QA", "acceptance": [criterion], "requires_approval": False, "max_attempts": 1}))
        bin_dir = repo / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "claude"
        finding = ["counterexample"] if adversarial else []
        if wrong_usage_call:
            script = "#!" + sys.executable + "\nimport json,sys\nmodel='claude-sonnet-5-5' if (" + repr(wrong_usage_call) + "=='worker' and '--json-schema' not in sys.argv or " + repr(wrong_usage_call) + "=='reviewer' and '--json-schema' in sys.argv) else 'claude-haiku-4-5'\nusage={'modelUsage':{model:{'costUSD':0.001,'inputTokens':10,'outputTokens':4}}}\nif '--json-schema' in sys.argv:\n prompt=sys.argv[sys.argv.index('-p')+1]\n findings=" + repr(finding) + " if 'Adversarially' in prompt else []\n result={'verdict':'PASS','findings':findings,'acceptance':[{'criterion':'AC: visible behavior','status':'PASS','evidence':'tests/test_contracts.py'}]}\n usage['result']=json.dumps(result)\nprint(json.dumps(usage))\n"
        else:
            script = "#!" + sys.executable + "\nimport json,sys\nif '--output-format' in sys.argv:\n prompt=sys.argv[sys.argv.index('-p')+1]\n findings=" + repr(finding) + " if 'Adversarially' in prompt else []\n result={'verdict':'PASS','findings':findings,'acceptance':[{'criterion':'AC: visible behavior','status':'PASS','evidence':'tests/test_contracts.py'}]}\n print(json.dumps({'result':json.dumps(result)}))\n"
        fake.write_text(script)
        fake.chmod(0o755)
        env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
        return harness, task_file, env

    def test_strict_counterexample_finding_blocks_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness, task, env = self.strict_fixture(repo, adversarial=True)
            result = subprocess.run([*CLI, "run", str(task)], cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("counterexample failed", result.stdout)
            run_id = result.stdout.rstrip().split("run: ")[-1].rstrip(")")
            state = json.loads((harness / "runs" / run_id / "state.json").read_text())
            self.assertEqual(state["phase"], "BLOCKED")
            self.assertTrue((harness / "runs" / run_id / "review.log").exists())
            self.assertTrue((harness / "runs" / run_id / "counterexample.log").exists())

    def test_strict_pass_records_impact_replay_and_two_reviews(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness, task, env = self.strict_fixture(repo)
            result = subprocess.run([*CLI, "run", str(task)], cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            run_id = Path(result.stdout.strip()).name
            run_dir = harness / "runs" / run_id
            state = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(state["phase"], "AWAITING_CI")
            self.assertTrue(state["replay"]["passed"])
            self.assertIn("impact", state)
            self.assertEqual(state["verification_paths_by_criterion"], {})
            self.assertTrue((run_dir / "review.log").exists())
            self.assertTrue((run_dir / "counterexample.log").exists())

    def test_strict_acceptance_replay_failure_blocks_before_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness, task, env = self.strict_fixture(repo, replay_exit=7)
            result = subprocess.run([*CLI, "run", str(task)], cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Acceptance replay failed", result.stdout)
            run_id = result.stdout.rstrip().split("run: ")[-1].rstrip(")")
            run_dir = harness / "runs" / run_id
            state = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(state["phase"], "BLOCKED")
            self.assertEqual(state["replay"]["results"][0]["exit_code"], 7)
            self.assertFalse((run_dir / "review.log").exists())

    def test_fixed_model_mismatch_blocks_worker_and_reviewer_calls(self):
        for wrong_call, expected_log in (("worker", "agent-1.log"), ("reviewer", "review.log")):
            with self.subTest(call=wrong_call), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                harness, task, env = self.strict_fixture(repo, wrong_usage_call=wrong_call)
                result = subprocess.run([*CLI, "run", str(task)], cwd=repo, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Requested model does not match", result.stdout)
                run_id = result.stdout.rstrip().split("run: ")[-1].rstrip(")")
                run_dir = harness / "runs" / run_id
                state = json.loads((run_dir / "state.json").read_text())
                self.assertEqual(state["phase"], "BLOCKED")
                if wrong_call == "worker":
                    self.assertTrue((run_dir / expected_log).exists())
                    self.assertFalse((run_dir / "1-lint.log").exists())
                else:
                    self.assertTrue((run_dir / expected_log).exists())
                    self.assertFalse((run_dir / "counterexample.log").exists())


if __name__ == "__main__":
    unittest.main()
