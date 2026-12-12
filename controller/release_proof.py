"""Read-only cross-layer proof for an internal Kit → CI → Hub release."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from eval_suite import evaluate as evaluate_suite
from governance import _get_key, _load_and_verify
from project_kit import _ac_signature, _run_passes, _spec_digest, _task_semantic_digest
from release_hub import load_active_release, target_identifier, verify_package


def _read(path):
    value = json.loads(Path(path).read_text())
    if not isinstance(value, dict):
        raise ValueError(f"{Path(path).name} must be a JSON object")
    return value


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _audit_operation(trust_dir, checkpoint, receipt, evidence_path):
    key = os.environ.get("DEVHARNESS_GOVERNANCE_KEY")
    if not key:
        raise ValueError("governance key unavailable")
    checkpoint = Path(checkpoint).resolve()
    audit = checkpoint.with_suffix(checkpoint.suffix + ".audit.jsonl")
    state = _load_and_verify(Path(trust_dir), checkpoint, audit, _get_key(key))
    auth_count = receipt.get("authorization_audit_count", receipt.get("audit_count", 0))
    auth_head = receipt.get("authorization_audit_head", receipt.get("audit_head"))
    if type(auth_count) is not int or auth_count < 1 or state["audit_count"] < auth_count + 1:
        raise ValueError("receipt audit sequence is absent")
    entries = [json.loads(line) for line in audit.read_text().splitlines()]
    if not isinstance(auth_head, str):
        raise ValueError("receipt audit reference is malformed")
    index = auth_count - 1
    if index < 0 or index >= len(entries):
        raise ValueError("receipt does not link both authorization and effect records")
    pre = entries[index]
    event = pre.get("event", {})
    if pre.get("mac") != auth_head:
        raise ValueError("receipt audit head mismatch")
    outcome = next((row for row in entries[index + 1:] if row.get("event", {}).get("action") == "effect_result" and row.get("event", {}).get("operation_id") == receipt.get("operation_id")), None)
    result = outcome.get("event", {}) if outcome else {}
    scope = event.get("scope", {})
    expected = {"approval_id": receipt.get("approval_id"), "operation_id": receipt.get("operation_id"),
                "operation": receipt.get("operation"), "project_id": receipt.get("project_id"),
                "version": receipt.get("version"), "target_id": receipt.get("target_id"),
                "artifact_sha256": receipt.get("package_digest")}
    actual = {"approval_id": event.get("approval_id"), "operation_id": event.get("operation_id"),
              "operation": scope.get("operation"), "project_id": scope.get("project_id"),
              "version": scope.get("version"), "target_id": scope.get("target_id"),
              "artifact_sha256": scope.get("artifact_sha256")}
    if event.get("action") != "pre_effect" or event.get("status") != "authorized" or actual != expected:
        raise ValueError("authorized audit event does not match the release receipt")
    if (event.get("policy_sha256") != _sha(Path(trust_dir) / "policy.json") or
        event.get("approval_sha256") != _sha(Path(trust_dir) / "approvals" / f"{receipt['approval_id']}.json")):
        raise ValueError("current trusted policy/approval bytes differ from the audited authorization")
    if result.get("status") == "complete":
        allowed_terminal = receipt.get("status") == "committed"
    elif result.get("status") == "recovered":
        core_receipt = {key: receipt.get(key) for key in ("schema_version", "status", "approval_id", "operation_id", "target", "target_id", "project_id", "version", "package_digest", "generation_id", "install_generation", "plugin_name", "plugin_version")}
        receipt_hash = hashlib.sha256(json.dumps(core_receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        recovery_result = {"operation": receipt.get("operation"), "project_id": receipt.get("project_id"),
                           "version": receipt.get("version"), "target_id": receipt.get("target_id"),
                           "artifact_sha256": receipt.get("package_digest"), "generation_id": receipt.get("generation_id"),
                           "install_generation": receipt.get("install_generation"), "plugin_name": receipt.get("plugin_name"),
                           "plugin_version": receipt.get("plugin_version"), "receipt_sha256": receipt_hash}
        recovery_hash = hashlib.sha256(json.dumps(recovery_result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        allowed_terminal = (receipt.get("status") == "recovered" and receipt.get("receipt_sha256") == receipt_hash and
                            isinstance(result.get("recovery_sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", result["recovery_sha256"]) is not None and
                            result["recovery_sha256"] == receipt.get("recovery_sha256") == recovery_hash)
        if receipt.get("recovery_audit_count") is not None and (receipt.get("recovery_audit_count") != outcome.get("seq") or receipt.get("recovery_audit_head") != outcome.get("mac")):
            allowed_terminal = False
    else:
        allowed_terminal = False
    if result.get("action") != "effect_result" or not allowed_terminal or result.get("operation_id") != receipt.get("operation_id"):
        raise ValueError("governed release effect has no matching completion audit")
    if evidence_path and event.get("evidence_sha256") != _sha(evidence_path):
        raise ValueError("external approval evidence digest does not match the audit")
    return {"audit_count": state["audit_count"], "audit_head": state["audit_head"],
            "authorization_seq": pre["seq"], "completion_seq": outcome["seq"]}


def build_proof(*, repo, hub_root, project_id, ci, run_id, receipt, trust_dir,
                checkpoint, evidence_path, ci_path=None, expected_ci_sha256=None, eval_manifest=None, eval_trials=None,
                eval_manifest_sha256=None, eval_trials_sha256=None, eval_artifact_root=None):
    """Return evidence gates without changing any target, Hub, or trust files."""
    repo, hub_root = Path(repo).resolve(), Path(hub_root).resolve()
    gates, details = {}, {}
    try:
        head = __import__("subprocess").run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
        ci_file = _read(ci_path) if ci_path else None
        ci_digest = _sha(ci_path) if ci_path else None
        ci_ok = (ci_file == ci and isinstance(expected_ci_sha256, str) and ci_digest == expected_ci_sha256 and
                 ci.get("status") == "success" and ci.get("sha") == head and ci.get("run_id") == run_id)
        gates["operator_ci"] = ci_ok
        details["ci"] = {"sha": ci.get("sha"), "status": ci.get("status"), "run_id": ci.get("run_id"), "head": head, "sha256": ci_digest}
    except (OSError, ValueError, KeyError):
        gates["operator_ci"] = False
        details["ci"] = {"error": "CI result or repository HEAD could not be verified"}

    try:
        evidence_rows = json.loads((repo / ".harness/kit/evidence.json").read_text())
        if not isinstance(evidence_rows, list):
            raise ValueError("Kit evidence must be an array")
    except (OSError, ValueError, TypeError):
        evidence_rows = []
    matching_evidence = [row for row in evidence_rows if isinstance(row, dict) and row.get("run_id") == run_id]
    run_evidence = matching_evidence[0] if len(matching_evidence) == 1 else None
    try:
        if not isinstance(run_evidence, dict) or not run_evidence.get("passed"):
            raise ValueError("accepted Kit run evidence missing or not passing")
        if run_evidence.get("task_id") != ci.get("task_id") or run_evidence.get("spec_id") != ci.get("spec_id"):
            raise ValueError("CI task/spec identity differs from Kit evidence")
        run_dir = repo / ".harness" / "runs" / run_id
        state_path, task_path, link_path = run_dir / "state.json", run_dir / "task.json", run_dir / "task-link.json"
        if any(path.is_symlink() or not path.is_file() for path in (state_path, task_path, link_path)):
            raise ValueError("run state, task, or task/spec link is missing or unsafe")
        state, task, link = _read(state_path), _read(task_path), _read(link_path)
        specs = json.loads((repo / ".harness/kit/specs.json").read_text())
        spec = next((row for row in specs if row.get("spec_id") == link.get("spec_id") and row.get("version") == link.get("spec_version") and _spec_digest(row) == link.get("spec_sha256")), None)
        if (spec is None or state.get("task_link_digest") != _sha(link_path) or
            link.get("contract_sha256") != _task_semantic_digest(task) or task.get("id") != run_evidence.get("task_id")):
            raise ValueError("pinned task/spec link no longer matches the imported spec")
        expected_ac = {}
        linked_task = None
        for story in spec.get("stories", []):
            for requirement in story.get("requirements", []):
                linked_task = linked_task or next((row for row in requirement.get("tasks", []) if row.get("task_id") == task.get("id")), None)
                for ac in requirement.get("acceptance", []):
                    expected_ac[ac["id"]] = ac
        acceptance_map = link.get("acceptance_map", {})
        linked_ac_ids = [acceptance_map.get(text) for text in task.get("acceptance", [])]
        signatures = {ac_id: _ac_signature(expected_ac[ac_id]) for ac_id in linked_ac_ids if ac_id in expected_ac}
        if (linked_task is None or task.get("type") != linked_task.get("type") or task.get("goal") != linked_task.get("goal") or
            linked_ac_ids != linked_task.get("acceptance") or linked_ac_ids != run_evidence.get("ac_ids") or
            signatures != link.get("ac_signatures") or run_evidence.get("ac_signatures") != signatures):
            raise ValueError("task acceptance IDs/signatures differ from the pinned spec")
        trace = json.loads((repo / ".harness/kit/trace.json").read_text())
        linked_acs = {row.get("ac_id") for row in trace if isinstance(row, dict) and row.get("spec_id") == run_evidence.get("spec_id") and row.get("version") == run_evidence.get("version") and run_evidence.get("task_id") in row.get("task_ids", []) and row.get("ac_id") in expected_ac and row.get("ac") == f"{row.get('ac_id')}: {expected_ac[row['ac_id']]['description']}" and row.get("signature") == _ac_signature(expected_ac[row["ac_id"]]) and any(ev.get("run_id") == run_id and ev.get("passed") is True for ev in row.get("evidence", []) if isinstance(ev, dict))}
        if not set(run_evidence.get("ac_ids", [])) <= linked_acs:
            raise ValueError("Kit trace does not connect every accepted AC to this task/run")
        if not _run_passes(repo, run_evidence):
            raise ValueError("Kit run no longer matches its verified snapshot/logs")
        if state.get("result_commit", head) != ci.get("sha"):
            raise ValueError("CI SHA differs from the run's committed result")
        gates["kit_run"] = True
        details["kit"] = {"run_id": run_id, "spec_id": run_evidence["spec_id"], "task_id": run_evidence["task_id"],
                          "ac_ids": run_evidence["ac_ids"], "base_commit": state.get("base_commit"),
                          "result_commit": state.get("result_commit", head), "task_link_sha256": run_evidence.get("task_link_sha256")}
    except (OSError, ValueError, KeyError, TypeError):
        gates["kit_run"] = False
        details["kit"] = {"error": "spec/AC-linked Core run or snapshot proof is invalid"}

    saved_receipt = None
    try:
        if not isinstance(receipt.get("operation_id"), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", receipt["operation_id"]):
            raise ValueError("operation ID is invalid")
        receipt_path = hub_root / "receipts" / f"{receipt['operation_id']}.json"
        saved_receipt = _read(receipt_path)
        active_release = load_active_release(hub_root, repo, project_id)
        active = active_release["active"]
        binding = _read(hub_root / "bindings" / f"{project_id}.json")
        ledger = _read(hub_root / "ledger.json").get("projects", {}).get(project_id, {})
        package = verify_package(hub_root, saved_receipt["version"])
        target_id = target_identifier(repo)
        fields = ("approval_id", "operation_id", "operation", "target_id", "project_id", "version", "package_digest", "generation_id", "install_generation", "plugin_name", "plugin_version")
        selected = [key for key in fields if key in receipt and receipt[key] is not None]
        if "operation_id" not in selected or any(saved_receipt.get(key) != receipt.get(key) for key in selected):
            raise ValueError("operator receipt does not match selected operation")
        if saved_receipt.get("status") not in {"committed", "recovered"} or saved_receipt.get("target") != str(repo) or saved_receipt.get("target_id") != target_id:
            raise ValueError("Hub receipt target or committed status mismatch")
        if (saved_receipt.get("checkpoint_path") != str(Path(checkpoint).resolve()) or
            saved_receipt.get("evidence_path") != str(Path(evidence_path).resolve())):
            raise ValueError("Hub receipt trust or evidence paths differ from selected proof inputs")
        if package.get("package_digest") != saved_receipt.get("package_digest") or any(active.get(key) != saved_receipt.get(key) for key in ("project_id", "version", "package_digest", "generation_id", "install_generation", "plugin_name", "plugin_version")):
            raise ValueError("active Hub package differs from its immutable receipt")
        if receipt.get("approval_id") and saved_receipt.get("approval_id") != receipt["approval_id"]:
            raise ValueError("Hub approval ID differs from requested operation")
        if binding.get("generation_id") != active.get("generation_id") or binding.get("package_digest") != active.get("package_digest") or binding.get("active_sha256") != _sha(repo / ".harness/hub/active.json"):
            raise ValueError("external managed binding does not match active pointer")
        if any(ledger.get(key) != active.get(key) for key in ("generation_id", "version", "package_digest")):
            raise ValueError("Hub ledger differs from active receipt")
        audit = _audit_operation(trust_dir, checkpoint, saved_receipt, evidence_path)
        gates["hub_governance"] = True
        details["hub"] = {"operation_id": saved_receipt["operation_id"], "operation": saved_receipt["operation"],
                          "version": saved_receipt["version"], "package_digest": saved_receipt["package_digest"],
                          "generation_id": saved_receipt["generation_id"], **audit}
    except (OSError, ValueError, KeyError, TypeError):
        gates["hub_governance"] = False
        details["hub"] = {"error": "Hub package, receipt, binding, ledger, or governance audit failed verification"}

    if eval_manifest and eval_trials and eval_manifest_sha256 and eval_trials_sha256 and eval_artifact_root:
        try:
            evaluation = evaluate_suite(json.loads(Path(eval_manifest).read_text()), json.loads(Path(eval_trials).read_text()),
                                        expected_manifest_sha256=eval_manifest_sha256, expected_trials_sha256=eval_trials_sha256,
                                        artifact_root=eval_artifact_root)
            release_scope = json.loads(Path(eval_manifest).read_text()).get("release_scope", {})
            scope_matches = all(release_scope.get(k) == v for k, v in {
                "project_id": project_id, "package_sha256": saved_receipt["package_digest"],
                "spec_id": run_evidence["spec_id"], "spec_version": run_evidence["version"]}.items())
            gates["evaluation"] = evaluation["release_decision"] == "eligible" and scope_matches
            details["evaluation"] = {"decision": evaluation["release_decision"], "manifest_sha256": evaluation["manifest_sha256"],
                                     "trial_bundle_sha256": evaluation["trial_bundle_sha256"], "scope_matches": scope_matches, "gates": evaluation["gates"]}
        except (OSError, ValueError, KeyError, TypeError):
            gates["evaluation"] = False
            details["evaluation"] = {"decision": "hold", "error": "pinned evaluation inputs could not be verified"}
    else:
        gates["evaluation"] = False
        details["evaluation"] = {"decision": "hold", "reason": "pinned manifest, trial bundle, and artifacts are required"}

    return {"schema_version": "1.0", "project_id": project_id, "run_id": run_id,
            "status": "eligible" if gates and all(gates.values()) else "hold", "gates": gates, "details": details}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Kit-to-CI-to-Hub release proof")
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--hub", type=Path, required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--ci-result", type=Path, required=True)
    parser.add_argument("--ci-sha256", required=True, help="independently pinned CI result file digest")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--trust-dir", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--trials", type=Path)
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--trials-sha256")
    parser.add_argument("--artifact-root", type=Path)
    args = parser.parse_args(argv)
    receipt = {"operation_id": args.operation_id}
    report = build_proof(repo=args.repo, hub_root=args.hub, project_id=args.project_id,
                         ci=_read(args.ci_result), run_id=args.run_id, receipt=receipt, ci_path=args.ci_result, expected_ci_sha256=args.ci_sha256,
                         trust_dir=args.trust_dir, checkpoint=args.checkpoint, evidence_path=args.evidence,
                         eval_manifest=args.manifest, eval_trials=args.trials,
                         eval_manifest_sha256=args.manifest_sha256, eval_trials_sha256=args.trials_sha256,
                         eval_artifact_root=args.artifact_root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "eligible" else 1


if __name__ == "__main__":
    raise SystemExit(main())
