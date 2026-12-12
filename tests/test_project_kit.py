import json
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
from project_kit import (KitError, carryover, import_spec, init_kit, record_evidence,
                         retrospective, set_task_status, trace, transition)
from verification import snapshot_manifest, snapshot_digest_from_manifest


def fixture_spec(version="1.0", changed=False, spec_id="SPEC-1", story_id="STORY-1", task_prefix="TASK"):
    return {
        "spec_id": spec_id, "version": version,
        "stories": [{"story_id": story_id, "title": "Sample story", "requirements": [{
            "requirement_id": "REQ-1", "text": "Deliver the behavior",
            "acceptance": [
                {"id": "AC-1", "description": "Accept the first behavior", "tests": ["tests/test_first.py"]},
                {"id": "AC-2", "description": "Accept the revised behavior" if changed else "Accept the second behavior", "tests": ["tests/test_second.py"]},
            ],
            "tasks": [
                {"task_id": f"{task_prefix}-1", "type": "feature", "goal": "Implement first", "acceptance": ["AC-1"]},
                {"task_id": f"{task_prefix}-2", "type": "bugfix", "goal": "Implement second", "acceptance": ["AC-2"]},
            ],
        }]}],
    }


def write_spec(repo, spec, name="spec.json"):
    path = repo / name
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def configure_test_replay(repo):
    (repo / "capacity.py").write_text("def capacity(value): return value >= 0\n")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests/test_first.py").write_text("assert True\n")
    (repo / "tests/test_second.py").write_text("assert True\n")
    config_path = repo / ".harness" / "config.json"
    config = json.loads(config_path.read_text())
    config["verification"] = {"paths_by_criterion": {
        "AC-1: Accept the first behavior": ["capacity.py", "tests/test_first.py"],
        "AC-2: Accept the second behavior": ["capacity.py", "tests/test_second.py"],
        "AC-2: Accept the revised behavior": ["capacity.py", "tests/test_second.py"],
    }}
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    return config["verification"]["paths_by_criterion"]


def init_git_repo(repo):
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "README.md").write_text("fixture\n")
    (repo / ".gitignore").write_text(".harness/runs/\n")
    subprocess.run(["git", "add", "README.md", ".gitignore"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)


def make_successful_run(repo, task_id, criterion, run_id="run-1", *, gate_exit=0, replay_passed=True,
                        phase="AWAITING_CI", commit_controller_inputs=True):
    run = repo / ".harness" / "runs" / run_id
    run.mkdir(parents=True, exist_ok=True)
    task_path = repo / ".harness" / "tasks" / f"{task_id}.json"
    task_bytes = task_path.read_bytes()
    task = json.loads(task_bytes)
    acceptance = task["acceptance"]
    (run / "task.json").write_bytes(task_bytes)
    link_src = repo / ".harness" / "kit" / "task-links" / f"{task_id}.json"
    link_bytes = link_src.read_bytes()
    (run / "task-link.json").write_bytes(link_bytes)
    gates = []
    for gate in ("lint", "typecheck", "test", "e2e"):
        log_name = f"1-{gate}.log"
        (run / log_name).write_text("ok\n")
        gates.append({"gate": gate, "exit": gate_exit, "log": log_name})
    acceptance_dir = run / "acceptance"
    acceptance_dir.mkdir()
    replay_log = acceptance_dir / "acceptance-1.log"
    replay_log.write_text("pass\n")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()
    manifest = snapshot_manifest(repo)
    digest = snapshot_digest_from_manifest(manifest)
    result = {"criterion": criterion, "exit_code": 0 if replay_passed else 1,
              "log": "acceptance/acceptance-1.log",
              "log_sha256": hashlib.sha256(replay_log.read_bytes()).hexdigest(), "passed": replay_passed}
    state = {"task_id": task_id, "phase": phase, "base_commit": base, "gates": gates,
             "task_link_digest": hashlib.sha256(link_bytes).hexdigest(),
             "config_digest": hashlib.sha256((repo / ".harness/config.json").read_bytes()).hexdigest(),
             "verification_paths_by_criterion": json.loads((repo / ".harness/config.json").read_text())["verification"]["paths_by_criterion"],
             "replay": {"passed": replay_passed, "source_unchanged": True, "expected_head": base,
                        "snapshot_digest": digest, "snapshot_manifest": manifest,
                        "results": [{**result, "snapshot_digest": digest}]}}
    (run / "state.json").write_text(json.dumps(state))
    if commit_controller_inputs:
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    else:
        subprocess.run(["git", "add", "README.md", ".gitignore", "capacity.py", "tests", "spec.json"],
                       cwd=repo, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-qm", f"apply {task_id}"], cwd=repo, check=True)
    return run


class ProjectKit(unittest.TestCase):
    def test_cli_init_is_idempotent_and_preserves_manual_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            cli = ROOT / "controller" / "project_kit.py"
            subprocess.run([sys.executable, str(cli), "--repo", str(repo), "init"], check=True, capture_output=True, text=True)
            config = repo / ".harness" / "config.json"
            config.write_text('{"manual": true}\n')
            subprocess.run([sys.executable, str(cli), "--repo", str(repo), "init"], check=True, capture_output=True, text=True)
            self.assertEqual(config.read_text(), '{"manual": true}\n')
            project = json.loads((repo / ".harness/kit/project.json").read_text())
            self.assertNotIn("dotnet", project["detected"]["languages"])

    def test_import_generates_contracts_trace_and_only_changed_ac_is_rechecked(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_kit(repo)
            result = import_spec(repo, write_spec(repo, fixture_spec()))
            self.assertEqual(result["tasks"], ["TASK-1", "TASK-2"])
            task = json.loads((repo / ".harness/tasks/TASK-1.json").read_text())
            self.assertEqual(task["acceptance"], ["AC-1: Accept the first behavior"])
            self.assertTrue((repo / ".harness/task.schema.json").exists())
            self.assertEqual(len(trace(repo)), 2)
            self.assertEqual(import_spec(repo, write_spec(repo, fixture_spec()))["new_version"], False)
            changed = fixture_spec(version="1.1", changed=True)
            upgrade = import_spec(repo, write_spec(repo, changed, "spec-v2.json"))
            self.assertEqual(upgrade["recheck_acceptance"], ["AC-2"])
            self.assertEqual(trace(repo, "AC-1")[0]["ac"], "AC-1: Accept the first behavior")
            task2 = json.loads((repo / ".harness/tasks/TASK-2.json").read_text())
            self.assertEqual(task2["acceptance"], ["AC-2: Accept the revised behavior"])

    def test_spec_and_task_identity_collisions_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            collision = fixture_spec(spec_id="SPEC-2", story_id="STORY-2")
            with self.assertRaisesRegex(KitError, "task IDs"):
                import_spec(repo, write_spec(repo, collision, "other.json"))
            story_collision = fixture_spec(spec_id="SPEC-2", story_id="STORY-1", task_prefix="OTHER")
            with self.assertRaisesRegex(KitError, "story IDs"):
                import_spec(repo, write_spec(repo, story_collision, "story-collision.json"))

    def test_operator_approval_fields_do_not_change_immutable_spec_binding(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_git_repo(repo)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            configure_test_replay(repo)
            task_path = repo / ".harness/tasks/TASK-1.json"
            task = json.loads(task_path.read_text())
            task["requires_approval"] = False
            task["max_attempts"] = 1
            task_path.write_text(json.dumps(task, indent=2) + "\n")
            evidence = record_evidence(repo, make_successful_run(
                repo, "TASK-1", "AC-1: Accept the first behavior").name)
            self.assertTrue(evidence["passed"])

    def test_tampered_goal_cannot_be_linked_to_imported_spec(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_git_repo(repo)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            configure_test_replay(repo)
            task_path = repo / ".harness/tasks/TASK-1.json"
            task = json.loads(task_path.read_text())
            task["goal"] = "unrelated change"
            task_path.write_text(json.dumps(task, indent=2) + "\n")
            run = make_successful_run(repo, "TASK-1", "AC-1: Accept the first behavior")
            with self.assertRaisesRegex(KitError, "task/spec link|semantic fields"):
                record_evidence(repo, run.name)

    def test_changed_acceptance_invalidates_old_evidence_but_keeps_unchanged_ac(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_git_repo(repo)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            configure_test_replay(repo)
            for task_id in ("TASK-1", "TASK-2"):
                task_path = repo / ".harness/tasks" / f"{task_id}.json"
                task = json.loads(task_path.read_text())
                task["requires_approval"] = False
                task["max_attempts"] = 1
                task_path.write_text(json.dumps(task, indent=2) + "\n")
            record_evidence(repo, make_successful_run(repo, "TASK-1", "AC-1: Accept the first behavior", "run-1").name)
            record_evidence(repo, make_successful_run(repo, "TASK-2", "AC-2: Accept the second behavior", "run-2").name)
            import_spec(repo, write_spec(repo, fixture_spec(version="1.1", changed=True), "spec-v2.json"))
            rows = trace(repo)
            by_ac = {row["ac_id"]: row for row in rows if row["version"] == "1.1"}
            self.assertEqual(len(by_ac["AC-1"]["evidence"]), 1)
            self.assertEqual(by_ac["AC-2"]["evidence"], [])
            evidence = json.loads((repo / ".harness/kit/evidence.json").read_text())
            self.assertIn("AC-2", next(row for row in evidence if row["task_id"] == "TASK-2")["stale_ac_ids"])
            configure_test_replay(repo)
            artifacts = repo / ".harness/kit/artifacts/STORY-1"
            artifacts.mkdir(parents=True)
            (artifacts / "plan.md").write_text("re-plan")
            transition(repo, "STORY-1", "planned")
            (artifacts / "build.md").write_text("re-build")
            transition(repo, "STORY-1", "building")
            record_evidence(repo, make_successful_run(
                repo, "TASK-2", "AC-2: Accept the revised behavior", "run-2-new").name)
            self.assertEqual(transition(repo, "STORY-1", "operating")["stage"], "operating")

    def test_failed_logs_or_manual_done_do_not_authorize_operating(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_git_repo(repo)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            configure_test_replay(repo)
            (repo / ".harness/kit/artifacts/STORY-1/plan.md").parent.mkdir(parents=True)
            (repo / ".harness/kit/artifacts/STORY-1/plan.md").write_text("plan")
            transition(repo, "STORY-1", "planned")
            (repo / ".harness/kit/artifacts/STORY-1/build.md").write_text("build")
            transition(repo, "STORY-1", "building")
            with self.assertRaisesRegex(KitError, "reviewed"):
                set_task_status(repo, "TASK-1", "done")
            failed = make_successful_run(repo, "TASK-1", "AC-1: Accept the first behavior", gate_exit=1)
            self.assertFalse(record_evidence(repo, failed.name)["passed"])
            blocked = make_successful_run(repo, "TASK-1", "AC-1: Accept the first behavior", "run-blocked", phase="BLOCKED")
            self.assertFalse(record_evidence(repo, blocked.name)["passed"])
            with self.assertRaisesRegex(KitError, "passing gates and acceptance replay"):
                transition(repo, "STORY-1", "operating")

    def test_real_passing_evidence_gates_operating_review_and_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_git_repo(repo)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            configure_test_replay(repo)
            for task_id in ("TASK-1", "TASK-2"):
                task_path = repo / ".harness/tasks" / f"{task_id}.json"
                task = json.loads(task_path.read_text())
                task["requires_approval"] = False
                task["max_attempts"] = 1
                task_path.write_text(json.dumps(task, indent=2) + "\n")
            story_artifacts = repo / ".harness/kit/artifacts/STORY-1"
            story_artifacts.mkdir(parents=True)
            (story_artifacts / "plan.md").write_text("plan")
            transition(repo, "STORY-1", "planned")
            (story_artifacts / "build.md").write_text("build")
            transition(repo, "STORY-1", "building")
            task1 = "AC-1: Accept the first behavior"
            task2 = "AC-2: Accept the second behavior"
            record_evidence(repo, make_successful_run(repo, "TASK-1", task1, "run-1", commit_controller_inputs=False).name)
            record_evidence(repo, make_successful_run(repo, "TASK-2", task2, "run-2", commit_controller_inputs=False).name)
            self.assertEqual(transition(repo, "STORY-1", "operating")["stage"], "operating")
            with self.assertRaisesRegex(KitError, "cannot be done"):
                set_task_status(repo, "TASK-1", "done")
            (story_artifacts / "review.md").write_text("review")
            transition(repo, "STORY-1", "reviewed")
            set_task_status(repo, "TASK-1", "done")
            retrospective(repo, "Keep the evidence linked.")
            self.assertTrue((repo / ".harness/kit/retrospectives/SPRINT-1.md").is_file())

    def test_later_committed_regression_cannot_reuse_historical_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_git_repo(repo)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            configure_test_replay(repo)
            artifacts = repo / ".harness/kit/artifacts/STORY-1"
            artifacts.mkdir(parents=True)
            (artifacts / "plan.md").write_text("plan")
            transition(repo, "STORY-1", "planned")
            (artifacts / "build.md").write_text("build")
            transition(repo, "STORY-1", "building")
            record_evidence(repo, make_successful_run(repo, "TASK-1", "AC-1: Accept the first behavior", "run-1").name)
            record_evidence(repo, make_successful_run(repo, "TASK-2", "AC-2: Accept the second behavior", "run-2").name)
            (repo / "capacity.py").write_text("def capacity(value): return False\n")
            subprocess.run(["git", "add", "capacity.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "introduce regression"], cwd=repo, check=True)
            with self.assertRaisesRegex(KitError, "passing gates and acceptance replay"):
                transition(repo, "STORY-1", "operating")

    def test_carryover_preserves_unfinished_tasks_once(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_kit(repo)
            import_spec(repo, write_spec(repo, fixture_spec()))
            first = carryover(repo)
            self.assertEqual(first["carried_task_ids"], ["TASK-1", "TASK-2"])
            second = carryover(repo)
            self.assertEqual(second["carried_task_ids"], ["TASK-1", "TASK-2"])
            sprint = json.loads((repo / ".harness/kit/sprints/SPRINT-3.json").read_text())
            self.assertEqual(len(sprint["tasks"]), 2)


if __name__ == "__main__":
    unittest.main()
