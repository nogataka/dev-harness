import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
from release_proof import build_proof


class ReleaseProof(unittest.TestCase):
    def test_missing_linked_evidence_hub_and_pinned_eval_forces_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=Proof", "-c", "user.email=proof@example.invalid", "commit", "--allow-empty", "-qm", "base"], cwd=root, check=True)
            report = build_proof(repo=root, hub_root=Path(tmp) / "hub", project_id="app-a",
                                 ci={"sha": "missing", "status": "success", "run_id": "run-a", "spec_id": "spec-a", "task_id": "task-a"},
                                 run_id="run-a", receipt={"operation_id": "operation-a"},
                                 trust_dir=Path(tmp) / "trust", checkpoint=Path(tmp) / "checkpoint.json",
                                 evidence_path=Path(tmp) / "evidence.json")
            self.assertEqual(report["status"], "hold")
            self.assertFalse(report["gates"]["operator_ci"])
            self.assertFalse(report["gates"]["kit_run"])
            self.assertFalse(report["gates"]["hub_governance"])
            self.assertFalse(report["gates"]["evaluation"])


if __name__ == "__main__":
    unittest.main()
