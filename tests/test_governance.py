import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
from governance import authorize_effect, bootstrap_checkpoint, record_recovered_effect


class Governance(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.trust = self.base / "trust"
        (self.trust / "approvals").mkdir(parents=True)
        self.checkpoint = self.base / "checkpoint.json"
        self.key = b"test-only-local-integrity-key-at-least-32-bytes"
        expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.evidence = self.base / "external-evidence.json"
        self.evidence.write_text('{"change":"reviewed"}')
        evidence_hash = hashlib.sha256(self.evidence.read_bytes()).hexdigest()
        scope = {"org_id": "org-a", "project_id": "app-a", "operation": "deploy", "version": "v1.2.3", "cost_currency": "USD", "target_id": "plugin-main", "artifact_sha256": "a" * 64, "operation_id": "operation-001"}
        approver_uid = os.geteuid() + 1
        policy = {"schema_version": 1, **{k: v for k, v in scope.items() if k not in ("operation", "target_id", "artifact_sha256", "operation_id")}, "allowed_operations": ["deploy", "rollback"], "allowed_targets": ["plugin-main"], "allowed_artifact_sha256s": ["a" * 64], "executor_id": f"uid:{os.geteuid()}", "executor_uid": os.geteuid(), "approver_id": "approver-uid", "authorized_approver_uid": approver_uid, "max_budget_seconds": 120, "max_budget_cost": 5, "expires_at": expiry, "revoked": False, "revoked_approval_ids": []}
        approval = {"approval_id": "approval-1", "approved_by": "approver-uid", "approver_uid": approver_uid, **scope, "budget_seconds": 60, "budget_cost": 2, "expires_at": expiry, "evidence_sha256": evidence_hash}
        (self.trust / "policy.json").write_text(json.dumps(policy))
        (self.trust / "approvals/approval-1.json").write_text(json.dumps(approval))
        approval_two = dict(approval, approval_id="approval-2", operation_id="operation-002")
        (self.trust / "approvals/approval-2.json").write_text(json.dumps(approval_two))
        import governance
        original_reader = governance._read_regular_nofollow
        def owner_reader(path):
            data, info = original_reader(path)
            uid = approver_uid if Path(path).parent.name == "approvals" else os.geteuid()
            return data, SimpleNamespace(st_uid=uid, st_mode=info.st_mode)
        self.owner_patch = patch.object(governance, "_read_regular_nofollow", side_effect=owner_reader)
        self.approvals_patch = patch.object(governance, "_approvals_dir_owner", return_value=approver_uid)
        self.approval_file_patch = patch.object(governance, "_approval_owner", return_value=(approver_uid, 0o100600))
        self.owner_patch.start(); self.approvals_patch.start(); self.approval_file_patch.start()
        self.addCleanup(self.owner_patch.stop); self.addCleanup(self.approvals_patch.stop); self.addCleanup(self.approval_file_patch.stop)
        bootstrap_checkpoint(self.trust, self.checkpoint, key=self.key, operator_id="trust-admin")
        self.request = {"approval_id": "approval-1", **scope, "budget_seconds": 30, "budget_cost": 1.25}
        self.request_two = dict(self.request, approval_id="approval-2", operation_id="operation-002")

    def test_scoped_approval_audits_before_effect_and_redacts_return(self):
        called = []
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: called.append(True) or {"api_key": "do-not-return", "status": "ok"}, key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["authorized"])
        self.assertNotIn("result", result)
        self.assertEqual(called, [True])
        lines = self.checkpoint.with_suffix(".json.audit.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["event"]["action"] for line in lines[-2:]], ["pre_effect", "effect_result"])
        self.assertNotIn("do-not-return", "\n".join(lines))

    def test_denied_scope_evidence_or_identity_never_calls_effect(self):
        called = []
        request = dict(self.request, project_id="other-app")
        result = authorize_effect(self.trust, self.checkpoint, request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "denied")
        approval_path = self.trust / "approvals/approval-1.json"
        approval = json.loads(approval_path.read_text())
        approval["approver_uid"] = os.geteuid()
        approval_path.write_text(json.dumps(approval))
        from governance import refresh_checkpoint
        refresh_checkpoint(self.trust, self.checkpoint, key=self.key, operator_id="trust-admin", reason="test wrong approver principal")
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "denied")
        self.evidence.write_text("tampered")
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "denied")
        self.assertEqual(called, [])

    def test_trust_modification_and_audit_truncation_fail_closed(self):
        called = []
        (self.trust / "policy.json").write_text('{"revoked":false}')
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "integrity_failure")
        self.assertEqual(called, [])

    def test_truncated_audit_and_missing_key_fail_closed(self):
        audit = self.checkpoint.with_suffix(".json.audit.jsonl")
        audit.write_text("")
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: self.fail("effect must not run"), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "integrity_failure")
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: self.fail("effect must not run"), evidence_path=self.evidence)
        self.assertEqual(result["status"], "integrity_failure")

    def test_concurrent_effects_are_serialized_and_audit_chain_remains_valid(self):
        results = []
        barrier = threading.Barrier(3)

        def invoke(request):
            barrier.wait()
            results.append(authorize_effect(self.trust, self.checkpoint, request, lambda: "ok", key=self.key, evidence_path=self.evidence))

        workers = [threading.Thread(target=invoke, args=(request,)) for request in (self.request, self.request_two)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join()
        self.assertEqual([row["status"] for row in results], ["complete", "complete"])
        replay = authorize_effect(self.trust, self.checkpoint, self.request, lambda: self.fail("replay must not execute"), key=self.key, evidence_path=self.evidence)
        self.assertEqual(replay["status"], "denied")

    def test_operation_id_is_single_use_and_nonfinite_budget_is_denied(self):
        called = []
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "complete")
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "denied")
        self.assertEqual(len(called), 1)
        request = dict(self.request, operation_id="operation-NaN", budget_cost=float("nan"))
        (self.trust / "approvals/approval-1.json").write_text((self.trust / "approvals/approval-1.json").read_text().replace('"operation-001"', '"operation-NaN"'))
        from governance import refresh_checkpoint
        refresh_checkpoint(self.trust, self.checkpoint, key=self.key, operator_id="trust-admin", reason="update test approval scope")
        result = authorize_effect(self.trust, self.checkpoint, request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "denied")
        self.assertEqual(len(called), 1)

    def test_malformed_policy_revocation_flag_fails_closed(self):
        policy_path = self.trust / "policy.json"
        policy = json.loads(policy_path.read_text())
        policy["revoked"] = "false"
        policy_path.write_text(json.dumps(policy))
        from governance import refresh_checkpoint
        refresh_checkpoint(self.trust, self.checkpoint, key=self.key, operator_id="trust-admin", reason="test malformed revocation schema")
        called = []
        result = authorize_effect(self.trust, self.checkpoint, self.request, lambda: called.append(True), key=self.key, evidence_path=self.evidence)
        self.assertEqual(result["status"], "denied")
        self.assertEqual(called, [])

    def test_recovery_records_one_terminal_result_for_authorized_intent(self):
        with self.assertRaises(SystemExit):
            authorize_effect(self.trust, self.checkpoint, self.request,
                             lambda: (_ for _ in ()).throw(SystemExit("simulated crash")),
                             key=self.key, evidence_path=self.evidence)
        recovery = {"operation": self.request["operation"], "project_id": self.request["project_id"],
                    "version": self.request["version"], "target_id": self.request["target_id"],
                    "artifact_sha256": self.request["artifact_sha256"], "generation_id": "generation-1",
                    "install_generation": "install-1", "plugin_name": "dev-harness",
                    "plugin_version": "1.0.0", "receipt_sha256": "c" * 64}
        first = record_recovered_effect(self.trust, self.checkpoint, self.request, recovery, key=self.key)
        self.assertEqual(first["status"], "recovered")
        second = record_recovered_effect(self.trust, self.checkpoint, self.request, recovery, key=self.key)
        self.assertEqual(second, first)
        conflicting = dict(recovery, receipt_sha256="d" * 64)
        self.assertEqual(record_recovered_effect(self.trust, self.checkpoint, self.request, conflicting, key=self.key)["status"], "conflicting_terminal_record")


if __name__ == "__main__":
    unittest.main()
