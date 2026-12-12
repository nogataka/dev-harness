import subprocess
import sys
import tempfile
import unittest
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
from verification import impact_report, replay_acceptance, changed_paths, verification_baseline, _run


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()


def init_repo(repo):
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("base\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "base")
    return git(repo, "rev-parse", "HEAD")


class ImpactAnalysis(unittest.TestCase):
    def test_common_module_finds_both_callers(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_repo(repo)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("")
            (repo / "pkg/common.py").write_text("def value(): return 1\n")
            (repo / "caller_a.py").write_text("from pkg.common import value\n")
            (repo / "caller_b.py").write_text("import pkg.common\n")
            git(repo, "add", "pkg", "caller_a.py", "caller_b.py")
            git(repo, "commit", "-qm", "fixture")
            base = git(repo, "rev-parse", "HEAD")
            (repo / "pkg/common.py").write_text("def value(): return 2\n")

            report = impact_report(repo, base)

            self.assertEqual(report["changed_paths"], ["pkg/common.py"])
            self.assertEqual(report["impacted_paths"]["pkg/common.py"],
                             ["caller_a.py", "caller_b.py", "pkg/common.py"])
            self.assertEqual(report["coverage"]["caller_a.py"]["status"], "uncovered")
            self.assertFalse(report["complete"])

    def test_unknown_and_uncovered_impacts_are_explicit(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            base = init_repo(repo)
            (repo / "dynamic.py").write_text("import importlib\nimportlib.import_module(name)\n")
            (repo / "asset.txt").write_text("changed\n")
            git(repo, "add", "dynamic.py", "asset.txt")
            git(repo, "commit", "-qm", "inputs")
            (repo / "dynamic.py").write_text("import importlib\nimportlib.import_module(name)\n# edit\n")
            (repo / "asset.txt").write_text("changed again\n")

            report = impact_report(repo, base)

            self.assertIn("asset.txt", report["changed_paths"])
            reasons = " ".join(row["reason"] for row in report["unknown_impacts"])
            self.assertIn("non-Python", reasons)
            self.assertIn("dynamic import", reasons)
            self.assertFalse(report["complete"])
            covered = {path: {"excluded_reason": "Not part of the supported runtime"}
                       for path in report["coverage"]}
            self.assertTrue(impact_report(repo, base, covered)["complete"])

    def test_changed_list_excludes_run_artifacts(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            base = init_repo(repo)
            run_log = repo / ".harness/runs/one/log.txt"
            run_log.parent.mkdir(parents=True)
            run_log.write_text("generated")
            self.assertEqual(changed_paths(repo, base), [])

    def test_pre_worker_baseline_excludes_unchanged_controller_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            init_repo(repo)
            (repo / "app.py").write_text("def value(): return 1\n")
            (repo / ".harness/tasks").mkdir(parents=True)
            (repo / ".harness/config.json").write_text("{}\n")
            (repo / ".harness/tasks/task.json").write_text("{}\n")
            git(repo, "add", "app.py", ".harness")
            git(repo, "commit", "-qm", "inputs")
            base = git(repo, "rev-parse", "HEAD")
            baseline = verification_baseline(repo)
            (repo / "app.py").write_text("def value(): return 2\n")
            report = impact_report(repo, base, {"app.py": {"excluded_reason": "fixture"}}, baseline)
            self.assertEqual(report["changed_paths"], ["app.py"])


class AcceptanceReplay(unittest.TestCase):
    def _repo(self, temp):
        repo = Path(temp)
        head = init_repo(repo)
        (repo / "README.md").write_text("dirty tracked snapshot\n")
        (repo / "new.py").write_text("fixture = True\n")
        return repo, head

    def test_replays_configured_argv_against_dirty_and_untracked_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, head = self._repo(temp)
            log_dir = repo.parent / "logs"
            criterion = "AC-1"
            command = [sys.executable, "-c",
                       "from pathlib import Path; assert Path('README.md').read_text().startswith('dirty'); assert Path('new.py').exists()"]

            result = replay_acceptance(repo, head, [criterion], {criterion: command},
                                       paths_by_criterion={criterion: ["new.py"]}, log_dir=log_dir)

            self.assertTrue(result["passed"], result["blockers"])
            self.assertEqual(result["results"][0]["exit_code"], 0)
            self.assertTrue((log_dir / "acceptance-1.log").exists())
            self.assertEqual((repo / "README.md").read_text(), "dirty tracked snapshot\n")

    def test_rejects_wrong_revision_absent_path_nonzero_and_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, head = self._repo(temp)
            command = [sys.executable, "-c", "pass"]
            wrong = replay_acceptance(repo, "0" * 40, ["AC"], {"AC": command})
            absent = replay_acceptance(repo, head, ["AC"], {"AC": command},
                                       paths_by_criterion={"AC": ["missing.py"]})
            failed = replay_acceptance(repo, head, ["AC"],
                                       {"AC": [sys.executable, "-c", "raise SystemExit(3)"]})
            mutated = replay_acceptance(repo, head, ["AC"],
                                        {"AC": [sys.executable, "-c", "from pathlib import Path; Path('new.py').write_text('tampered')"]})

            self.assertFalse(wrong["passed"])
            self.assertIn("wrong HEAD", wrong["blockers"][0])
            self.assertFalse(absent["passed"])
            self.assertIn("absent", absent["blockers"][0])
            self.assertFalse(failed["passed"])
            self.assertIn("exited 3", failed["blockers"][0])
            self.assertFalse(mutated["passed"])
            self.assertIn("mutated", mutated["blockers"][0])

    def test_report_text_cannot_replace_exact_configured_commands(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, head = self._repo(temp)
            result = replay_acceptance(repo, head, ["AC-1", "AC-2"],
                                       {"AC-1": [sys.executable, "-c", "pass"]})
            self.assertFalse(result["passed"])
            self.assertIn("cover each acceptance ID", result["blockers"][0])

    def test_all_acceptance_commands_share_one_wall_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, head = self._repo(temp)
            command = [sys.executable, "-c", "import time; time.sleep(.12)"]
            result = replay_acceptance(repo, head, ["AC-1", "AC-2"],
                                       {"AC-1": command, "AC-2": command}, timeout=.19)
            self.assertFalse(result["passed"])
            self.assertTrue(any("exited 124" in reason for reason in result["blockers"]))

    def test_replay_logs_redact_environment_and_credential_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "secret.log"
            key, old = "DEVHARNESS_TEST_SECRET", os.environ.get("DEVHARNESS_TEST_SECRET")
            os.environ[key] = "must-not-persist"
            try:
                code = "import os; print(os.environ['DEVHARNESS_TEST_SECRET']); print('{\\\"token\\\":\\\"inline-secret\\\"}')"
                self.assertEqual(_run([sys.executable, "-c", code], Path(temp), log, 2), 0)
                stored = log.read_text()
                self.assertNotIn("must-not-persist", stored)
                self.assertNotIn("inline-secret", stored)
                self.assertIn("[REDACTED]", stored)
            finally:
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old


if __name__ == "__main__":
    unittest.main()
