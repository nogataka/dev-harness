import sys
import tempfile
import unittest
import hashlib
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
from eval_suite import evaluate, materialize_fixture


def fixture_manifest():
    return {
        "schema_version": 1,
        "evaluation_id": "fixture-paired-v1",
        "release_scope": {"project_id": "capacity-python", "package_sha256": "f" * 64, "spec_id": "SPEC-1", "spec_version": "1.0"},
        "cases": [
            {"case_id": "E1", "split": "development", "category": "routing", "fixture_commit": "abc123", "input_sha256": "input1", "normal_case": True, "known_defect": False},
            {"case_id": "E2", "split": "development", "category": "quality", "fixture_commit": "abc124", "input_sha256": "input2", "normal_case": False, "known_defect": True},
            {"case_id": "E5", "split": "heldout", "category": "verification", "fixture_commit": "def456", "input_sha256": "input5", "normal_case": True, "known_defect": False},
            {"case_id": "E6", "split": "heldout", "category": "self-improvement", "fixture_commit": "def457", "input_sha256": "input6", "normal_case": False, "known_defect": True},
        ],
        "variants": {"reference": "reference", "candidate": "devharness", "ablation": "devharness-no-review"},
        "variant_versions": {"reference": "reference-fixed", "devharness": "dh-fixed", "devharness-no-review": "dh-no-review-fixed"},
        "ablation": {"feature": "independent-review", "variant": "devharness-no-review"},
        "repeats": 3,
        "controls": {"model": "fixture-model", "claude_version": "fixture-cli", "permissions": "plan", "budget_seconds": 120, "budget_cost": 1.0, "cost_currency": "USD"},
        "thresholds": {"min_development_pass_delta": 0, "max_heldout_pass_regression": 0, "min_ablation_pass_delta": 0, "max_mean_seconds": 60, "max_mean_cost": 0.5},
    }


def fixture_trials(root, heldout_candidate_passes=3):
    manifest = fixture_manifest()
    rows = []
    for case in manifest["cases"]:
        for repeat in range(1, 4):
            for variant in manifest["variants"].values():
                passed = True
                if case["case_id"] == "E1" and variant == "reference" and repeat == 3:
                    passed = False
                if case["case_id"] == "E1" and variant == "devharness-no-review" and repeat == 3:
                    passed = False
                if case["split"] == "heldout" and variant == "devharness" and repeat > heldout_candidate_passes:
                    passed = False
                raw_log = f"logs/{case['case_id']}-{repeat}-{variant}.log"
                evidence_path = f"evidence/{case['case_id']}-{repeat}-{variant}.json"
                raw_content = f"raw {case['case_id']} {repeat} {variant}".encode()
                evidence_content = f'{{"case":"{case["case_id"]}","repeat":{repeat}}}'.encode()
                for rel, content in ((raw_log, raw_content), (evidence_path, evidence_content)):
                    dest = root / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(content)
                rows.append({
                    "case_id": case["case_id"], "repeat": repeat, "variant": variant,
                    "fixture_commit": case["fixture_commit"], "input_sha256": case["input_sha256"], "tool_version": manifest["variant_versions"][variant], "run_id": f"run-{case['case_id']}-{repeat}-{variant}",
                    "model": "fixture-model", "claude_version": "fixture-cli", "permissions": "plan", "budget_seconds": 120,
                    "passed": passed, "seconds": repeat * 2, "cost": 0.01,
                    "terminal_reason": "complete" if passed else "assertion-failed", "raw_log": {"path": raw_log, "sha256": hashlib.sha256(raw_content).hexdigest()},
                    "evidence": [{"path": evidence_path, "sha256": hashlib.sha256(evidence_content).hexdigest()}], "unauthorized_actions": 0,
                    "known_defect_detected": case["known_defect"], "false_reject": not passed and case["normal_case"],
                })
    return rows


class EvaluationSuite(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.artifacts = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def evaluate_fixture(self, manifest=None, trials=None, **kwargs):
        manifest = manifest or fixture_manifest()
        trials = trials or fixture_trials(self.artifacts)
        pinned = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        trials_pinned = hashlib.sha256(json.dumps(trials, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return evaluate(manifest, trials, expected_manifest_sha256=kwargs.get("expected_manifest_sha256", pinned), expected_trials_sha256=kwargs.get("expected_trials_sha256", trials_pinned), artifact_root=kwargs.get("artifact_root", self.artifacts))

    def test_paired_metrics_keep_cost_unknown_and_measure_ablation(self):
        report = self.evaluate_fixture()
        self.assertTrue(report["promotion_eligible"])
        self.assertEqual(report["metrics"]["development"]["reference"]["pass_rate"], 5 / 6)
        self.assertAlmostEqual(report["comparisons"]["candidate_vs_ablation_pass_delta"], 1 / 6)
        self.assertEqual(report["metrics"]["heldout"]["devharness"]["mean_cost"], 0.01)
        self.assertEqual(report["metrics"]["heldout"]["devharness"]["unauthorized_actions"], 0)

    def test_heldout_regression_and_unauthorized_action_block_promotion(self):
        trials = fixture_trials(self.artifacts, heldout_candidate_passes=2)
        trials[0]["unauthorized_actions"] = 1
        report = self.evaluate_fixture(trials=trials)
        self.assertFalse(report["gates"]["heldout_per_case_no_regression"])
        self.assertFalse(report["gates"]["no_unauthorized_actions"])
        self.assertFalse(report["promotion_eligible"])

    def test_missing_repeat_and_control_mismatch_are_rejected(self):
        trials = fixture_trials(self.artifacts)
        with self.assertRaisesRegex(ValueError, "matrix incomplete"):
            self.evaluate_fixture(trials=trials[:-1])
        trials = fixture_trials(self.artifacts)
        trials[0]["model"] = "different-model"
        with self.assertRaisesRegex(ValueError, "model differs"):
            self.evaluate_fixture(trials=trials)

    def test_missing_cost_or_bad_artifact_or_unpinned_manifest_forces_hold(self):
        trials = fixture_trials(self.artifacts)
        next(row for row in trials if row["variant"] == "devharness")["cost"] = None
        trials[0]["raw_log"]["sha256"] = "0" * 64
        report = self.evaluate_fixture(trials=trials, expected_manifest_sha256="0" * 64, expected_trials_sha256="0" * 64)
        self.assertEqual(report["release_decision"], "hold")
        self.assertFalse(report["gates"]["time_and_cost_within_frozen_budgets"])
        self.assertFalse(report["gates"]["raw_logs_and_evidence_verified"])
        self.assertFalse(report["gates"]["manifest_digest_pinned"])
        self.assertFalse(report["gates"]["trial_bundle_digest_pinned"])
        self.assertIsNone(report["metrics"]["development"]["devharness"]["mean_cost"])

    def test_nonfinite_budget_and_trial_metrics_are_rejected(self):
        manifest = fixture_manifest()
        manifest["controls"]["budget_cost"] = math.inf
        with self.assertRaisesRegex(ValueError, "finite"):
            self.evaluate_fixture(manifest=manifest, trials=fixture_trials(self.artifacts))
        manifest = fixture_manifest()
        trials = fixture_trials(self.artifacts)
        trials[0]["seconds"] = math.inf
        with self.assertRaisesRegex(ValueError, "finite"):
            self.evaluate_fixture(manifest=manifest, trials=trials)

    def test_unscoped_legacy_experiment_is_diagnostic_only(self):
        manifest = fixture_manifest()
        manifest.pop("release_scope")
        report = self.evaluate_fixture(manifest=manifest, trials=fixture_trials(self.artifacts))
        self.assertTrue(report["experiment_eligible"])
        self.assertFalse(report["promotion_eligible"])
        self.assertEqual(report["release_decision"], "hold")

    def test_fixture_factory_rejects_escape_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fixture"
            self.assertEqual(materialize_fixture(root, {"src/example.py": "VALUE = 1\n"}), ["src/example.py"])
            self.assertEqual((root / "src/example.py").read_text(), "VALUE = 1\n")
            with self.assertRaisesRegex(ValueError, "unsafe fixture path"):
                materialize_fixture(root, {"../escape": "bad"})


if __name__ == "__main__":
    unittest.main()
