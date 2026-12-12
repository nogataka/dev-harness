import json
import hashlib
import os
import shutil
import sys
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
import release_hub as hub


def policy():
    return {
        "schema_version": "1.0", "org_id": "internal",
        "controller_schemas": ["0.1.0"],
        "organization": {"required_gates": ["test"], "allowed_types": ["feature", "bugfix"],
                         "max_wall_seconds": 300, "budget_cost": 0, "cost_currency": "USD",
                         "allow_run": True, "require_review": True},
        "projects": {
            "project-a": {"required_gates": ["lint"], "allowed_types": ["feature"], "max_wall_seconds": 200},
            "project-b": {"required_gates": ["e2e"], "allowed_types": ["bugfix"], "max_wall_seconds": 250},
        },
    }


def make_plugin(parent: Path, version: str, *, managed=True) -> Path:
    source = parent / f"plugin-source-{version}"
    (source / ".claude-plugin").mkdir(parents=True)
    (source / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "dev-harness", "version": version}))
    (source / "skills/run").mkdir(parents=True)
    (source / "skills/run/SKILL.md").write_text(f"plugin version {version}\n")
    if managed:
        (source / "controller").mkdir()
        (source / "controller/managed_policy.py").write_text("def load_enforced_policy(): return {}\ndef check_core(): return True\ndef check_orchestration(): return True\n")
        (source / "controller/run.py").write_text("from managed_policy import load_enforced_policy, check_core\n")
        (source / "controller/orchestrate.py").write_text("from managed_policy import load_enforced_policy, check_orchestration\n")
    output = parent / f"dev-harness-{version}.zip"
    hub.build_plugin_zip(source, output)
    return output


def target_repo(root: Path, project_id: str) -> Path:
    target = root / project_id
    (target / ".harness").mkdir(parents=True)
    (target / ".harness/config.json").write_text(json.dumps({"version": "0.1.0"}))
    (target / ".harness/tasks").mkdir()
    (target / ".harness/tasks/in-progress.json").write_text('{"keep":"task"}\n')
    (target / ".harness/runs/current").mkdir(parents=True)
    (target / ".harness/runs/current/state.json").write_text('{"keep":"run"}\n')
    return target


def fake_authorizer(*args, **kwargs):
    effect = args[5]
    effect()
    return {"authorized": True, "status": "complete"}


def context(target):
    return {"trust_dir": Path("/protected/trust"), "checkpoint_path": Path("/protected/checkpoint.json"),
            "evidence_path": Path("/protected/approval.json"), "approval_id": "APP-1",
            "target_id": hub.target_identifier(target), "operation_id": "OP-1"}


def make_governance_store(base, target, package, version, operation, operation_id, approval_id, approver_uid):
    trust = base / f"trust-{operation_id}"
    (trust / "approvals").mkdir(parents=True)
    checkpoint = base / f"checkpoint-{operation_id}.json"
    evidence = base / f"evidence-{operation_id}.json"
    evidence.write_text('{"change":"approved"}')
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    scope = {"org_id": "internal", "project_id": "project-a", "operation": operation,
             "version": version, "cost_currency": "USD", "target_id": hub.target_identifier(target),
             "artifact_sha256": package["package_digest"], "operation_id": operation_id}
    policy_record = {"schema_version": 1, "org_id": "internal", "project_id": "project-a",
                     "version": version, "cost_currency": "USD", "allowed_operations": [operation],
                     "allowed_targets": [scope["target_id"]],
                     "allowed_artifact_sha256s": [package["package_digest"]],
                     "executor_id": f"uid:{os.geteuid()}", "executor_uid": os.geteuid(),
                     "approver_id": "approved-maintainer", "authorized_approver_uid": approver_uid,
                     "max_budget_seconds": 0, "max_budget_cost": 0, "expires_at": expiry,
                     "revoked": False, "revoked_approval_ids": []}
    approval = {"approval_id": approval_id, "approved_by": "approved-maintainer",
                "approver_uid": approver_uid, **scope, "budget_seconds": 0, "budget_cost": 0,
                "expires_at": expiry, "evidence_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
    (trust / "policy.json").write_text(json.dumps(policy_record))
    (trust / "approvals" / f"{approval_id}.json").write_text(json.dumps(approval))
    (trust / "approvals").chmod(0o700)
    key = b"local-governance-recovery-key-at-least-32-bytes"
    return {"trust_dir": trust, "checkpoint_path": checkpoint, "evidence_path": evidence,
            "approval_id": approval_id, "target_id": scope["target_id"],
            "operation_id": operation_id, "key": key, "scope": scope}


def patched_trust_reader(governance_module, approver_uid):
    original = governance_module._read_regular_nofollow
    def read(path):
        data, info = original(path)
        owner = approver_uid if Path(path).parent.name == "approvals" else os.geteuid()
        return data, SimpleNamespace(st_uid=owner, st_mode=info.st_mode)
    return patch.object(governance_module, "_read_regular_nofollow", side_effect=read)


class ReleaseHub(unittest.TestCase):
    def test_policy_inheritance_is_project_scoped_and_rejects_relaxation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "hub"
            hub.init_hub(root, "internal")
            hub.publish_release(root, "0.5.0-preview.2", policy(), make_plugin(Path(temp), "0.5.0-preview.2"))
            package = hub.verify_package(root, "0.5.0-preview.2")
            a = hub.resolve_policy(package["policy"], "project-a")
            b = hub.resolve_policy(package["policy"], "project-b")
            self.assertEqual(a["required_gates"], ["lint", "test"])
            self.assertEqual(a["allowed_types"], ["feature"])
            self.assertEqual(a["budget_cost"], 0)
            self.assertEqual(b["required_gates"], ["e2e", "test"])
            with self.assertRaises(hub.PolicyConflict):
                hub.resolve_policy(package["policy"], "project-a", {"max_wall_seconds": 400})
            with self.assertRaises(hub.PolicyConflict):
                hub.resolve_policy(package["policy"], "project-a", {"allow_run": "false"})
            with self.assertRaises(hub.PolicyConflict):
                hub.resolve_policy(package["policy"], "project-a", {"require_review": None})

    def test_non_boolean_policy_flags_are_rejected_before_effects(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "hub"
            hub.init_hub(root, "internal")
            plugin_zip = make_plugin(Path(temp), "0.5.0-preview.2")
            for field, value in (("allow_run", "false"), ("allow_run", None),
                                 ("require_review", "true"), ("require_review", 1)):
                candidate = policy()
                candidate["organization"][field] = value
                with self.assertRaises(hub.HubError):
                    hub.publish_release(root, f"invalid-{field}-{str(value)}", candidate,
                                        plugin_zip)

    def test_package_digest_tamper_and_plugin_identity_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "hub"
            hub.init_hub(root, "internal")
            artifact = make_plugin(Path(temp), "0.5.0-preview.2")
            hub.publish_release(root, "0.5.0-preview.2", policy(), artifact)
            plugin_zip = root / "packages/0.5.0-preview.2/plugin.zip"
            plugin_zip.write_bytes(plugin_zip.read_bytes() + b"tamper")
            with self.assertRaisesRegex(hub.HubError, "digest mismatch"):
                hub.verify_package(root, "0.5.0-preview.2")
            with self.assertRaises(hub.HubError):
                hub.publish_release(root, "0.5.0-preview.3", policy(), make_plugin(Path(temp), "bad/name"))

    def test_deploy_rollback_and_failed_update_preserve_task_and_run_state(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            projects = base / "projects"
            projects.mkdir()
            target = target_repo(projects, "project-a")
            before_task = (target / ".harness/tasks/in-progress.json").read_bytes()
            before_run = (target / ".harness/runs/current/state.json").read_bytes()
            hub.init_hub(hub_root, "internal")
            hub.publish_release(hub_root, "0.5.0-preview.2", policy(), make_plugin(base, "0.5.0-preview.2"))
            hub.publish_release(hub_root, "0.5.0-preview.3", policy(), make_plugin(base, "0.5.0-preview.3"))
            governance = context(target)
            with patch.object(hub, "_audit_reference", return_value={"audit_count": 1, "audit_head": "a" * 64}), \
                 patch.object(hub, "_authorize", side_effect=fake_authorizer) as authorize:
                old = hub.deploy(hub_root, target, "0.5.0-preview.2", "project-a", "Pilot owner", governance=governance)
                old_active = json.loads((target / ".harness/hub/active.json").read_text())
                with self.assertRaisesRegex(hub.HubError, "active version restored"):
                    hub.deploy(hub_root, target, "0.5.0-preview.3", "project-a", "Pilot owner",
                               governance={**governance, "operation_id": "OP-FAIL"}, fail_at="after_stage")
                self.assertEqual(json.loads((target / ".harness/hub/active.json").read_text())["package_digest"], old["package_digest"])
                self.assertEqual((target / ".harness/tasks/in-progress.json").read_bytes(), before_task)
                self.assertEqual((target / ".harness/runs/current/state.json").read_bytes(), before_run)
                new = hub.deploy(hub_root, target, "0.5.0-preview.3", "project-a", "Pilot owner",
                                 governance={**governance, "operation_id": "OP-NEW"})
                self.assertNotEqual(new["package_digest"], old["package_digest"])
                self.assertTrue(Path(new["plugin_dir"]).joinpath(".claude-plugin/plugin.json").is_file())
                active_policy = hub.load_active_policy(target, "project-a")
                self.assertEqual(active_policy["required_gates"], ["lint", "test"])
                rolled = hub.rollback(hub_root, target, "project-a", "Pilot owner",
                                      governance={**governance, "operation_id": "OP-ROLLBACK"})
                self.assertEqual(rolled["to_version"], "0.5.0-preview.2")
                self.assertEqual(rolled["package_digest"], old_active["package_digest"])
                self.assertEqual((target / ".harness/tasks/in-progress.json").read_bytes(), before_task)
                self.assertEqual((target / ".harness/runs/current/state.json").read_bytes(), before_run)
                self.assertEqual(authorize.call_count, 4)

    def test_reconcile_needs_a_binding_match_or_audited_intent(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            projects = base / "projects"
            projects.mkdir()
            target = target_repo(projects, "project-a")
            hub.init_hub(hub_root, "internal")
            hub.publish_release(hub_root, "0.5.0-preview.2", policy(), make_plugin(base, "0.5.0-preview.2"))
            hub.publish_release(hub_root, "0.5.0-preview.3", policy(), make_plugin(base, "0.5.0-preview.3"))
            governance = context(target)
            with patch.object(hub, "_audit_reference", return_value={"audit_count": 1, "audit_head": "a" * 64}), \
                 patch.object(hub, "_authorize", side_effect=fake_authorizer):
                hub.deploy(hub_root, target, "0.5.0-preview.2", "project-a", "Pilot owner", governance=governance)
                old_active = json.loads((target / ".harness/hub/active.json").read_text())
                hub.deploy(hub_root, target, "0.5.0-preview.3", "project-a", "Pilot owner",
                           governance={**governance, "operation_id": "OP-NEW"})
                before_binding = (hub_root / "bindings/project-a.json").read_bytes()
                ledger_path = hub_root / "ledger.json"
                ledger = json.loads(ledger_path.read_text())
                ledger["projects"].pop("project-a")
                ledger_path.write_text(json.dumps(ledger))
                repaired = hub.reconcile(hub_root, {"project-a": (target, "Pilot owner")})
                self.assertEqual(repaired["project-a"], "0.5.0-preview.3")
                self.assertEqual(json.loads(ledger_path.read_text())["projects"]["project-a"]["version"], "0.5.0-preview.3")
                # A workspace-selected old, otherwise valid generation must not rewrite protected trust.
                (target / ".harness/hub/active.json").write_text(json.dumps(old_active))
                outcome = hub.reconcile(hub_root, {"project-a": (target, "Pilot owner")})
                self.assertTrue(str(outcome["project-a"]).startswith("blocked:"))
                self.assertEqual((hub_root / "bindings/project-a.json").read_bytes(), before_binding)

    def test_reconcile_recovers_only_a_matching_authorized_intent(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            projects = base / "projects"
            projects.mkdir()
            target = target_repo(projects, "project-a")
            original_task = (target / ".harness/tasks/in-progress.json").read_bytes()
            original_run = (target / ".harness/runs/current/state.json").read_bytes()
            hub.init_hub(hub_root, "internal")
            hub.publish_release(hub_root, "0.5.0-preview.2", policy(), make_plugin(base, "0.5.0-preview.2"))
            hub.publish_release(hub_root, "0.5.0-preview.3", policy(), make_plugin(base, "0.5.0-preview.3"))
            governance = context(target)
            with patch.object(hub, "_audit_reference", return_value={"audit_count": 1, "audit_head": "a" * 64}), \
                 patch.object(hub, "_authorize", side_effect=fake_authorizer):
                hub.deploy(hub_root, target, "0.5.0-preview.2", "project-a", "Pilot owner", governance=governance)
                with self.assertRaises(SystemExit):
                    hub.deploy(hub_root, target, "0.5.0-preview.3", "project-a", "Pilot owner",
                               governance={**governance, "operation_id": "OP-CRASH"}, fail_at="crash_after_switch")
                intent_path = hub_root / "intents/project-a.json"
                active = json.loads((target / ".harness/hub/active.json").read_text())
                self.assertEqual(active["version"], "0.5.0-preview.3")
                self.assertTrue(intent_path.is_file())
                def fake_recovery(hub_root_arg, intent, active_arg):
                    result, recovery_sha = hub._recovery_material(intent, active_arg)
                    return {"receipt_sha256": result["receipt_sha256"], "recovery_sha256": recovery_sha,
                            "audit_count": 3, "audit_head": "b" * 64}
                with patch.object(hub, "_authorized_intent", return_value=True), \
                     patch.object(hub, "_record_recovered_effect", side_effect=fake_recovery):
                    recovered = hub.reconcile(hub_root, {"project-a": (target, "Pilot owner")})
                self.assertEqual(recovered["project-a"]["status"], "recovered")
                self.assertFalse(intent_path.exists())
                receipt = json.loads((hub_root / "receipts/OP-CRASH.json").read_text())
                self.assertEqual(receipt["approval_id"], "APP-1")
                self.assertEqual(receipt["operation_id"], "OP-CRASH")
                self.assertEqual(receipt["status"], "recovered")
                self.assertEqual(receipt["recovery_sha256"], hub._recovery_material(
                    json.loads((hub_root / "receipts/OP-CRASH.json").read_text()), active)[1])
                self.assertEqual((target / ".harness/tasks/in-progress.json").read_bytes(), original_task)
                self.assertEqual((target / ".harness/runs/current/state.json").read_bytes(), original_run)

    def test_managed_launcher_sets_protected_binding_and_fails_if_removed(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            target = target_repo(base / "projects", "project-a")
            hub.init_hub(hub_root, "internal")
            hub.publish_release(hub_root, "0.5.0-preview.2", policy(), make_plugin(base, "0.5.0-preview.2"))
            with patch.object(hub, "_audit_reference", return_value={"audit_count": 1, "audit_head": "a" * 64}), \
                 patch.object(hub, "_authorize", side_effect=fake_authorizer):
                hub.deploy(hub_root, target, "0.5.0-preview.2", "project-a", "Pilot owner", governance=context(target))
            launched = []
            def fake_exec(binary, argv, env):
                plugin_dir = Path(argv[2])
                subprocess.run([sys.executable, "-c", "import run"], cwd=plugin_dir / "controller",
                               env=env, check=True, capture_output=True, text=True)
                launched.append((binary, argv, env))
            with patch.object(hub.os, "execvpe", side_effect=fake_exec):
                hub.exec_managed(hub_root, target, "project-a", ["--model", "haiku"])
            binary, argv, env = launched[0]
            self.assertEqual(binary, "claude")
            self.assertEqual(argv[1], "--plugin-dir")
            self.assertEqual(argv[-2:], ["--model", "haiku"])
            binding = env["DEVHARNESS_MANAGED_POLICY_BINDING"]
            self.assertEqual(Path(binding), (hub_root / "bindings/project-a.json").resolve())
            self.assertNotIn("DEVHARNESS_GOVERNANCE_KEY", env)
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(hub.load_active_release(hub_root, target, "project-a")["active"]["version"], "0.5.0-preview.2")
            (hub_root / "bindings/project-a.json").unlink()
            with self.assertRaisesRegex(hub.HubError, "protected managed binding"):
                hub.exec_managed(hub_root, target, "project-a", [])

    def test_legacy_release_can_be_restored_but_not_executed_managed(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            target = target_repo(base / "projects", "project-a")
            hub.init_hub(hub_root, "internal")
            legacy = make_plugin(base, "0.5.0-preview.2", managed=False)
            hub.publish_release(hub_root, "0.5.0-preview.2", policy(), legacy)
            hub.publish_release(hub_root, "0.5.0-preview.3", policy(), make_plugin(base, "0.5.0-preview.3"))
            with patch.object(hub, "_audit_reference", return_value={"audit_count": 1, "audit_head": "a" * 64}), \
                 patch.object(hub, "_authorize", side_effect=fake_authorizer):
                inert_deploy = hub.deploy(hub_root, target, "0.5.0-preview.2", "project-a", "Pilot owner",
                                          governance=context(target))
                self.assertEqual(inert_deploy["status"], "deployed_inert")
                with self.assertRaisesRegex(hub.HubError, "lacks managed-policy support"):
                    hub.exec_managed(hub_root, target, "project-a", [])
                hub.deploy(hub_root, target, "0.5.0-preview.3", "project-a", "Pilot owner",
                           governance={**context(target), "operation_id": "OP-MANAGED"})
                inert = hub.rollback(hub_root, target, "project-a", "Pilot owner",
                                     governance={**context(target), "operation_id": "OP-LEGACY-ROLLBACK"})
            self.assertEqual(inert["status"], "rolled_back_inert")
            self.assertEqual(hub.preflight(hub_root, target, "0.5.0-preview.2", "project-a")["managed_launch_supported"], False)
            with self.assertRaisesRegex(hub.HubError, "lacks managed-policy support"):
                hub.exec_managed(hub_root, target, "project-a", [])

    def test_concurrent_project_deploys_keep_both_ledger_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            projects = base / "projects"
            projects.mkdir()
            targets = {name: target_repo(projects, name) for name in ("project-a", "project-b")}
            hub.init_hub(hub_root, "internal")
            hub.publish_release(hub_root, "0.5.0-preview.2", policy(), make_plugin(base, "0.5.0-preview.2"))
            barrier = threading.Barrier(3)
            failures = []
            def worker(name):
                gov = context(targets[name])
                gov["operation_id"] = f"OP-{name}"
                try:
                    barrier.wait()
                    hub.deploy(hub_root, targets[name], "0.5.0-preview.2", name, "Pilot owner", governance=gov)
                except Exception as exc:
                    failures.append(exc)
            with patch.object(hub, "_audit_reference", return_value={"audit_count": 1, "audit_head": "a" * 64}), \
                 patch.object(hub, "_authorize", side_effect=fake_authorizer):
                threads = [threading.Thread(target=worker, args=(name,)) for name in targets]
                for thread in threads:
                    thread.start()
                barrier.wait()
                for thread in threads:
                    thread.join()
            self.assertEqual(failures, [])
            ledger = json.loads((hub_root / "ledger.json").read_text())
            self.assertEqual(set(ledger["projects"]), {"project-a", "project-b"})

    def test_deploy_runs_once_under_real_governance_and_receipt_binds_audit(self):
        import governance
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            target = target_repo(base / "projects", "project-a")
            hub.init_hub(hub_root, "internal")
            artifact = make_plugin(base, "0.5.0-preview.3")
            package = hub.publish_release(hub_root, "0.5.0-preview.3", policy(), artifact)
            trust = base / "trust"
            (trust / "approvals").mkdir(parents=True)
            checkpoint = base / "checkpoint.json"
            evidence = base / "approval-evidence.json"
            evidence.write_text('{"change":"reviewed"}')
            evidence_sha = hashlib.sha256(evidence.read_bytes()).hexdigest()
            expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            target_id = hub.target_identifier(target)
            scope = {"org_id": "internal", "project_id": "project-a", "operation": "hub_deploy",
                     "version": "0.5.0-preview.3", "cost_currency": "USD", "target_id": target_id,
                     "artifact_sha256": package["package_digest"], "operation_id": "OP-REAL"}
            approver_uid = os.geteuid() + 1
            trust_policy = {"schema_version": 1, "org_id": "internal", "project_id": "project-a",
                            "version": "0.5.0-preview.3", "cost_currency": "USD",
                            "allowed_operations": ["hub_deploy"], "allowed_targets": [target_id],
                            "allowed_artifact_sha256s": [package["package_digest"]],
                            "executor_id": f"uid:{os.geteuid()}", "executor_uid": os.geteuid(),
                            "approver_id": "approved-maintainer", "authorized_approver_uid": approver_uid,
                            "max_budget_seconds": 0, "max_budget_cost": 0, "expires_at": expiry,
                            "revoked": False, "revoked_approval_ids": []}
            approval = {"approval_id": "APP-REAL", "approved_by": "approved-maintainer",
                        "approver_uid": approver_uid, **scope, "budget_seconds": 0,
                        "budget_cost": 0, "expires_at": expiry, "evidence_sha256": evidence_sha}
            (trust / "policy.json").write_text(json.dumps(trust_policy))
            (trust / "approvals/APP-REAL.json").write_text(json.dumps(approval))
            (trust / "approvals").chmod(0o700)
            key = b"local-governance-test-key-at-least-32-bytes"
            with patched_trust_reader(governance, approver_uid), \
                 patch.object(governance, "_approvals_dir_owner", return_value=approver_uid), \
                 patch.object(governance, "_approval_owner", return_value=(approver_uid, 0o100600)), \
                 patch.dict(os.environ, {"DEVHARNESS_GOVERNANCE_KEY": key.decode()}):
                governance.bootstrap_checkpoint(trust, checkpoint, key=key, operator_id="trust-admin")
                result = hub.deploy(hub_root, target, "0.5.0-preview.3", "project-a", "Pilot owner",
                                    governance={"trust_dir": trust, "checkpoint_path": checkpoint,
                                                "evidence_path": evidence, "approval_id": "APP-REAL",
                                                "target_id": target_id, "operation_id": "OP-REAL"})
            receipt = json.loads(Path(result["receipt"]).read_text())
            audit_path = checkpoint.with_suffix(".json.audit.jsonl")
            events = [json.loads(line) for line in audit_path.read_text().splitlines()]
            self.assertEqual(result["authorization"], "complete")
            self.assertEqual(receipt["status"], "committed")
            self.assertEqual(receipt["audit_count"], 2)
            self.assertEqual(receipt["audit_head"], events[1]["mac"])
            self.assertEqual(events[1]["event"]["action"], "pre_effect")
            self.assertEqual(events[-1]["event"]["status"], "complete")

    def test_interrupted_switch_gets_authenticated_recovered_terminal_event(self):
        import governance
        from governance import bootstrap_checkpoint
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            hub_root = base / "hub"
            target = target_repo(base / "projects", "project-a")
            hub.init_hub(hub_root, "internal")
            old_package = hub.publish_release(hub_root, "0.5.0-preview.2", policy(),
                                              make_plugin(base, "0.5.0-preview.2", managed=False))
            current_package = hub.publish_release(hub_root, "0.5.0-preview.3", policy(),
                                                  make_plugin(base, "0.5.0-preview.3"))
            approver_uid = os.geteuid() + 1
            old_auth = make_governance_store(base, target, old_package, "0.5.0-preview.2",
                                             "hub_deploy", "OP-OLD", "APP-OLD", approver_uid)
            recovery_auth = make_governance_store(base, target, current_package, "0.5.0-preview.3",
                                                  "hub_deploy", "OP-RECOVER", "APP-RECOVER", approver_uid)
            owner = lambda path: approver_uid if Path(path).parent.name == "approvals" else os.geteuid()
            with patched_trust_reader(governance, approver_uid), \
                 patch.object(governance, "_approvals_dir_owner", return_value=approver_uid), \
                 patch.object(governance, "_approval_owner", return_value=(approver_uid, 0o100600)):
                bootstrap_checkpoint(old_auth["trust_dir"], old_auth["checkpoint_path"],
                                     key=old_auth["key"], operator_id="trust-admin")
                with patch.dict(os.environ, {"DEVHARNESS_GOVERNANCE_KEY": old_auth["key"].decode()}):
                    old = hub.deploy(hub_root, target, "0.5.0-preview.2", "project-a", "Pilot owner",
                                     governance={k: v for k, v in old_auth.items() if k != "key"})
                self.assertEqual(old["status"], "deployed_inert")
                bootstrap_checkpoint(recovery_auth["trust_dir"], recovery_auth["checkpoint_path"],
                                     key=recovery_auth["key"], operator_id="trust-admin")
                with patch.dict(os.environ, {"DEVHARNESS_GOVERNANCE_KEY": recovery_auth["key"].decode()}):
                    with self.assertRaises(SystemExit):
                        hub.deploy(hub_root, target, "0.5.0-preview.3", "project-a", "Pilot owner",
                                   governance={k: v for k, v in recovery_auth.items() if k != "key"},
                                   fail_at="crash_after_switch")
                    intent = json.loads((hub_root / "intents/project-a.json").read_text())
                    self.assertEqual(intent["operation_id"], "OP-RECOVER")
                    result = hub.reconcile(hub_root, {"project-a": (target, "Pilot owner")})
                    self.assertEqual(result["project-a"]["status"], "recovered")
                    receipt = json.loads((hub_root / "receipts/OP-RECOVER.json").read_text())
                    audit = recovery_auth["checkpoint_path"].with_suffix(".json.audit.jsonl")
                    events = [json.loads(line) for line in audit.read_text().splitlines()]
                    terminal = next(row["event"] for row in events if row["event"].get("action") == "effect_result")
                    self.assertEqual(terminal["status"], "recovered")
                    self.assertEqual(receipt["status"], "recovered")
                    self.assertEqual(receipt["recovery_sha256"], terminal["recovery_sha256"])
                    self.assertEqual(receipt["authorization_audit_count"], intent["audit_count"])
                    self.assertEqual(hub.load_active_release(hub_root, target, "project-a")["active"]["version"],
                                     "0.5.0-preview.3")


if __name__ == "__main__":
    unittest.main()
