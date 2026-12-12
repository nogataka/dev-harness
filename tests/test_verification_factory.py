import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
from verification_factory import ContractError, generate_suite, run_suite


CONTRACT = {
    "initial": "idle",
    "events": ["start", "stop"],
    "transitions": [
        {"from": "idle", "event": "start", "to": "active"},
        {"from": "active", "event": "stop", "to": "idle"},
    ],
    "invariants": [{"id": "never-corrupt", "forbidden_states": ["corrupt"]}],
    "bounds": {"max_depth": 3, "max_cases": 100},
}


class VerificationFactory(unittest.TestCase):
    def adapter(self, buggy=False):
        bug = "if state == 'idle' and event == 'stop': state='corrupt'; applied+=1; continue\n" if buggy else ""
        body = "import json,sys\nx=json.load(sys.stdin); state=x['initial']; applied=0\nfor event in x['events']:\n" + bug + " if state == 'idle' and event == 'start': state='active'\n elif state == 'active' and event == 'stop': state='idle'\n else: print(json.dumps({'accepted':False,'state':state,'events_applied':applied})); raise SystemExit(0)\n applied+=1\nprint(json.dumps({'accepted':True,'state':state,'events_applied':applied}))\n"
        return [sys.executable, "-c", body]

    def test_generates_positive_and_negative_traces_and_runs_fixed_adapter(self):
        suite = generate_suite(CONTRACT)
        self.assertTrue(suite["complete_within_bounds"])
        self.assertTrue(any(case["kind"] == "positive" for case in suite["cases"]))
        self.assertTrue(any(case["kind"] == "negative" for case in suite["cases"]))
        with tempfile.TemporaryDirectory() as tmp:
            result = run_suite(suite, self.adapter(), Path(tmp) / "logs", timeout=10, expected_contract_sha256=suite["contract_sha256"])
            self.assertTrue(result["passed"], result["blockers"])
            self.assertTrue(all(Path(row["log"]).is_file() for row in result["results"]))

    def test_faulty_adapter_counterexample_and_contract_invariant_block(self):
        suite = generate_suite(CONTRACT)
        with tempfile.TemporaryDirectory() as tmp:
            result = run_suite(suite, self.adapter(buggy=True), Path(tmp) / "logs", timeout=10, expected_contract_sha256=suite["contract_sha256"])
            self.assertFalse(result["passed"])
            self.assertTrue(any(row["kind"] == "negative" and not row["passed"] for row in result["results"]))
        broken = dict(CONTRACT)
        broken["transitions"] = CONTRACT["transitions"] + [{"from": "idle", "event": "stop", "to": "corrupt"}]
        broken_suite = generate_suite(broken)
        self.assertFalse(broken_suite["complete_within_bounds"])
        self.assertTrue(any(row["invariant"] == "never-corrupt" for row in broken_suite["invariant_violations"]))

    def test_exploration_truncation_is_not_reported_as_complete(self):
        limited = dict(CONTRACT)
        limited["bounds"] = {"max_depth": 3, "max_cases": 1}
        suite = generate_suite(limited)
        self.assertFalse(suite["complete_within_bounds"])

    def test_missing_witness_class_or_incompatible_output_schema_blocks(self):
        total = dict(CONTRACT)
        total["transitions"] = [
            {"from": "idle", "event": "start", "to": "active"},
            {"from": "idle", "event": "stop", "to": "idle"},
            {"from": "active", "event": "start", "to": "active"},
            {"from": "active", "event": "stop", "to": "idle"},
        ]
        suite = generate_suite(total)
        self.assertFalse(suite["complete_within_bounds"])
        self.assertIn("positive and negative", suite["blockers"][0])
        incompatible = dict(CONTRACT)
        incompatible["output_schema"] = {"type": "object", "required": ["accepted", "state", "events_applied", "proof"], "properties": {"accepted": {"type": "boolean"}, "state": {"type": "string"}, "events_applied": {"type": "integer"}, "proof": {"type": "string"}}}
        self.assertFalse(generate_suite(incompatible)["complete_within_bounds"])

    def test_tampered_or_unpinned_generated_suite_never_runs(self):
        suite = generate_suite(CONTRACT)
        suite["cases"] = []
        with tempfile.TemporaryDirectory() as tmp:
            result = run_suite(suite, self.adapter(), Path(tmp) / "logs", expected_contract_sha256=suite["contract_sha256"])
        self.assertFalse(result["passed"])
        self.assertIn("differs from regenerated", result["blockers"][0])
        fresh = generate_suite(CONTRACT)
        with tempfile.TemporaryDirectory() as tmp:
            result = run_suite(fresh, self.adapter(), Path(tmp) / "logs", expected_contract_sha256="0" * 64)
        self.assertFalse(result["passed"])
        self.assertIn("pinned", result["blockers"][0])


if __name__ == "__main__":
    unittest.main()
