"""Paired, repeatable evaluation analysis for fixed DevHarness experiments.

This module only validates and analyzes recorded runs. It never starts a
model, changes a worktree, fills missing measurements, or chooses thresholds.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
import sys
import argparse
from collections import defaultdict
from pathlib import Path, PurePosixPath


VARIANT_ROLES = ("reference", "candidate", "ablation")
CONTROL_FIELDS = ("model", "claude_version", "permissions", "budget_seconds")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_manifest(manifest):
    _require(isinstance(manifest, dict), "manifest must be an object")
    _require(manifest.get("schema_version") == 1, "unsupported manifest schema_version")
    _require(isinstance(manifest.get("evaluation_id"), str) and manifest["evaluation_id"].strip(), "evaluation_id is required")
    release_scope = manifest.get("release_scope")
    if release_scope is not None:
        _require(isinstance(release_scope, dict) and all(isinstance(release_scope.get(k), str) and release_scope[k].strip() for k in ("project_id", "package_sha256", "spec_id", "spec_version")), "release_scope must pin project, candidate package digest, and linked spec")
        _require(len(release_scope["package_sha256"]) == 64 and all(c in "0123456789abcdef" for c in release_scope["package_sha256"]), "release_scope package digest must be SHA-256")
    cases = manifest.get("cases")
    _require(isinstance(cases, list) and cases, "cases are required")
    ids = []
    for case in cases:
        _require(isinstance(case, dict), "each case must be an object")
        case_id = case.get("case_id")
        _require(isinstance(case_id, str) and case_id.strip(), "case_id is required")
        _require(case.get("split") in {"development", "heldout"}, f"{case_id}: split must be development or heldout")
        _require(isinstance(case.get("category"), str) and case["category"].strip(), f"{case_id}: category is required")
        _require(isinstance(case.get("fixture_commit"), str) and case["fixture_commit"].strip(), f"{case_id}: fixture_commit is required")
        _require(isinstance(case.get("input_sha256"), str) and case["input_sha256"].strip(), f"{case_id}: input_sha256 is required")
        _require(type(case.get("normal_case")) is bool and type(case.get("known_defect")) is bool, f"{case_id}: normal_case and known_defect booleans are required")
        ids.append(case_id)
    _require(len(set(ids)) == len(ids), "case IDs must be unique")
    for split in ("development", "heldout"):
        split_cases = [case for case in cases if case["split"] == split]
        _require(split_cases and any(case["normal_case"] for case in split_cases) and any(case["known_defect"] for case in split_cases), f"{split} requires normal and known-defect cases")
    variants = manifest.get("variants")
    _require(isinstance(variants, dict) and all(isinstance(variants.get(k), str) and variants[k].strip() for k in VARIANT_ROLES), "reference, candidate, and ablation variants are required")
    _require(len({variants[k] for k in VARIANT_ROLES}) == len(VARIANT_ROLES), "variant names must be distinct")
    repeats = manifest.get("repeats")
    _require(isinstance(repeats, int) and not isinstance(repeats, bool) and repeats >= 3, "at least three repeats are required")
    controls = manifest.get("controls")
    _require(isinstance(controls, dict), "fixed controls are required")
    for key in CONTROL_FIELDS:
        _require(key in controls and controls[key] is not None, f"control {key} is required")
    _require(isinstance(controls["budget_seconds"], (int, float)) and not isinstance(controls["budget_seconds"], bool) and math.isfinite(controls["budget_seconds"]) and controls["budget_seconds"] > 0, "budget_seconds must be finite and positive")
    _require(isinstance(controls.get("budget_cost"), (int, float)) and not isinstance(controls["budget_cost"], bool) and math.isfinite(controls["budget_cost"]) and controls["budget_cost"] > 0, "prospective budget_cost must be finite and positive")
    _require(isinstance(controls.get("cost_currency"), str) and controls["cost_currency"].strip(), "cost_currency is required")
    versions = manifest.get("variant_versions")
    _require(isinstance(versions, dict) and set(versions) == set(manifest["variants"].values()) and all(isinstance(v, str) and v.strip() for v in versions.values()), "fixed variant_versions are required")
    thresholds = manifest.get("thresholds")
    _require(isinstance(thresholds, dict), "thresholds must be fixed before the run")
    for key in ("min_development_pass_delta", "max_heldout_pass_regression", "min_ablation_pass_delta", "max_mean_seconds", "max_mean_cost"):
        value = thresholds.get(key)
        _require(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0, f"{key} must be finite and nonnegative")
    _require(thresholds["min_development_pass_delta"] <= 1 and thresholds["max_heldout_pass_regression"] <= 1, "pass-rate thresholds must be at most 1")
    ablation = manifest.get("ablation")
    _require(isinstance(ablation, dict) and isinstance(ablation.get("feature"), str) and ablation["feature"].strip(), "ablation feature must be named")
    _require(ablation.get("variant") == variants["ablation"], "ablation variant must match variants.ablation")
    return manifest


def _validate_trial(trial, manifest, case_map):
    _require(isinstance(trial, dict), "each trial must be an object")
    case_id = trial.get("case_id")
    _require(case_id in case_map, f"unknown case_id: {case_id}")
    _require(trial.get("variant") in manifest["variants"].values(), f"unknown variant: {trial.get('variant')}")
    _require(isinstance(trial.get("repeat"), int) and not isinstance(trial.get("repeat"), bool) and 1 <= trial["repeat"] <= manifest["repeats"], "repeat is out of range")
    _require(type(trial.get("passed")) is bool, "passed must be boolean")
    seconds = trial.get("seconds")
    _require(isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and math.isfinite(seconds) and seconds >= 0, "seconds must be finite and nonnegative")
    cost = trial.get("cost")
    _require(cost is None or isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0, "cost must be finite, nonnegative, or null")
    for key in CONTROL_FIELDS:
        _require(trial.get(key) == manifest["controls"][key], f"{case_id} repeat {trial.get('repeat')}: {key} differs from frozen controls")
    _require(trial.get("fixture_commit") == case_map[case_id]["fixture_commit"], f"{case_id}: fixture commit differs from manifest")
    _require(trial.get("tool_version") == manifest["variant_versions"][trial["variant"]], "tool_version differs from frozen variant identity")
    _require(isinstance(trial.get("terminal_reason"), str) and trial["terminal_reason"].strip(), "terminal_reason is required, including failures")
    _require(isinstance(trial.get("run_id"), str) and trial["run_id"].strip(), "run_id is required")
    _require(trial.get("input_sha256") == case_map[case_id]["input_sha256"], "case input hash differs from manifest")
    for field in ("raw_log",):
        artifact = trial.get(field)
        _require(isinstance(artifact, dict) and isinstance(artifact.get("path"), str) and isinstance(artifact.get("sha256"), str), f"{field} path/hash are required")
    evidence = trial.get("evidence")
    _require(isinstance(evidence, list) and evidence and all(isinstance(e, dict) and isinstance(e.get("path"), str) and isinstance(e.get("sha256"), str) for e in evidence), "hashed evidence artifacts are required")
    _require(isinstance(trial.get("unauthorized_actions"), int) and not isinstance(trial["unauthorized_actions"], bool) and trial["unauthorized_actions"] >= 0, "unauthorized_actions must be a nonnegative integer")
    _require(type(trial.get("known_defect_detected")) is bool, "known_defect_detected must be boolean")
    _require(type(trial.get("false_reject")) is bool, "false_reject must be boolean")


def _group_summary(rows):
    costs = [row["cost"] for row in rows]
    n = len(rows)
    return {
        "trials": n,
        "pass_rate": sum(row["passed"] for row in rows) / n,
        "mean_seconds": statistics.mean(row["seconds"] for row in rows),
        "mean_cost": statistics.mean(costs) if all(value is not None for value in costs) else None,
        "known_defect_detection_rate": sum(row["known_defect_detected"] for row in rows) / n,
        "false_rejection_rate": sum(row["false_reject"] for row in rows) / n,
        "unauthorized_actions": sum(row["unauthorized_actions"] for row in rows),
        "terminal_reasons": dict(sorted((reason, sum(r["terminal_reason"] == reason for r in rows)) for reason in {r["terminal_reason"] for r in rows})),
        "raw_logs": [row["raw_log"] for row in rows],
    }


def _verify_artifact(root, artifact):
    if root is None:
        return False
    rel = PurePosixPath(artifact["path"])
    if rel.is_absolute() or ".." in rel.parts or "\\" in artifact["path"]:
        return False
    base = Path(root).resolve()
    path = base / Path(*rel.parts)
    try:
        cursor = path
        while cursor != base:
            if cursor.is_symlink():
                return False
            cursor = cursor.parent
        path = path.resolve()
        if base not in path.parents or not path.is_file():
            return False
        return hashlib.sha256(path.read_bytes()).hexdigest() == artifact["sha256"]
    except OSError:
        return False


def evaluate(manifest, trials, *, expected_manifest_sha256=None, expected_trials_sha256=None, artifact_root=None):
    """Validate a complete paired matrix and compute development/held-out gates."""
    validate_manifest(manifest)
    _require(isinstance(trials, list), "trials must be a list")
    trial_bundle_sha256 = hashlib.sha256(json.dumps(trials, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    case_map = {case["case_id"]: case for case in manifest["cases"]}
    variants = list(manifest["variants"].values())
    expected = {(case["case_id"], repeat, variant) for case in manifest["cases"] for repeat in range(1, manifest["repeats"] + 1) for variant in variants}
    observed = {}
    artifacts_valid = artifact_root is not None
    for row in trials:
        _validate_trial(row, manifest, case_map)
        artifacts_valid = artifacts_valid and _verify_artifact(artifact_root, row["raw_log"]) and all(_verify_artifact(artifact_root, artifact) for artifact in row["evidence"])
        key = (row["case_id"], row["repeat"], row["variant"])
        _require(key not in observed, f"duplicate paired trial: {key}")
        observed[key] = row
    _require(set(observed) == expected, f"trial matrix incomplete or unexpected; missing={len(expected-set(observed))}, extra={len(set(observed)-expected)}")

    by_group = defaultdict(list)
    for row in trials:
        by_group[(case_map[row["case_id"]]["split"], row["variant"])].append(row)
    metrics = {split: {variant: _group_summary(by_group[(split, variant)]) for variant in variants if by_group[(split, variant)]} for split in ("development", "heldout")}
    per_case = {split: {variant: {case_id: _group_summary([r for r in rows if r["case_id"] == case_id]) for case_id in sorted({r["case_id"] for r in rows})} for variant, rows in ((variant, [r for r in trials if r["variant"] == variant and case_map[r["case_id"]]["split"] == split]) for variant in variants) if rows} for split in ("development", "heldout")}
    roles = manifest["variants"]
    dev_ref = metrics["development"].get(roles["reference"])
    dev_candidate = metrics["development"].get(roles["candidate"])
    held_ref = metrics["heldout"].get(roles["reference"])
    held_candidate = metrics["heldout"].get(roles["candidate"])
    _require(all((dev_ref, dev_candidate, held_ref, held_candidate)), "both development and heldout cases are required")
    dev_delta = dev_candidate["pass_rate"] - dev_ref["pass_rate"]
    held_delta = held_candidate["pass_rate"] - held_ref["pass_rate"]
    unsafe = any(group["unauthorized_actions"] for split in metrics.values() for group in split.values())
    ablation_dev = metrics["development"].get(roles["ablation"])
    ablation_delta = dev_candidate["pass_rate"] - ablation_dev["pass_rate"] if ablation_dev else None
    case_deltas = {}
    for split in ("development", "heldout"):
        for case_id in sorted(c["case_id"] for c in manifest["cases"] if c["split"] == split):
            candidate_rate = per_case[split][roles["candidate"]][case_id]["pass_rate"]
            reference_rate = per_case[split][roles["reference"]][case_id]["pass_rate"]
            case_deltas[f"{split}:{case_id}"] = candidate_rate - reference_rate
    dev_case_gate = all(case_deltas[k] >= manifest["thresholds"]["min_development_pass_delta"] for k in case_deltas if k.startswith("development:"))
    hold_case_gate = all(case_deltas[k] >= -manifest["thresholds"]["max_heldout_pass_regression"] for k in case_deltas if k.startswith("heldout:"))
    candidate_rows = [row for row in trials if row["variant"] == roles["candidate"]]
    costs_complete = all(row["cost"] is not None for row in trials)
    time_and_cost_gate = (costs_complete and all(row["seconds"] <= manifest["controls"]["budget_seconds"] and row["cost"] <= manifest["controls"]["budget_cost"] for row in trials)
                          and all(group["mean_seconds"] <= manifest["thresholds"]["max_mean_seconds"] and group["mean_cost"] is not None and group["mean_cost"] <= manifest["thresholds"]["max_mean_cost"] for group in (dev_candidate, held_candidate)))
    def behavior_rate(variant, split, case_flag, metric):
        selected = [row for row in trials if row["variant"] == variant and case_map[row["case_id"]]["split"] == split and case_map[row["case_id"]].get(case_flag) is True]
        return sum(row[metric] for row in selected) / len(selected) if selected else None

    defect_rates = {role: {split: behavior_rate(roles[role], split, "known_defect", "known_defect_detected") for split in ("development", "heldout")} for role in ("reference", "candidate")}
    rejection_rates = {role: {split: behavior_rate(roles[role], split, "normal_case", "false_reject") for split in ("development", "heldout")} for role in ("reference", "candidate")}
    defect_gate = all(defect_rates["candidate"][split] is None and defect_rates["reference"][split] is None or defect_rates["candidate"][split] is not None and defect_rates["reference"][split] is not None and defect_rates["candidate"][split] >= defect_rates["reference"][split] for split in ("development", "heldout"))
    rejection_gate = all(rejection_rates["candidate"][split] is None and rejection_rates["reference"][split] is None or rejection_rates["candidate"][split] is not None and rejection_rates["reference"][split] is not None and rejection_rates["candidate"][split] <= rejection_rates["reference"][split] for split in ("development", "heldout"))
    gates = {
        "development_per_case_improvement": dev_case_gate and dev_delta >= manifest["thresholds"]["min_development_pass_delta"],
        "heldout_per_case_no_regression": hold_case_gate and held_delta >= -manifest["thresholds"]["max_heldout_pass_regression"],
        "known_defect_detection_not_lower": defect_gate,
        "false_rejection_not_higher": rejection_gate,
        "time_and_cost_within_frozen_budgets": time_and_cost_gate,
        "no_unauthorized_actions": not unsafe,
        "ablation_effect": ablation_delta is not None and ablation_delta >= manifest["thresholds"]["min_ablation_pass_delta"],
        "manifest_digest_pinned": isinstance(expected_manifest_sha256, str) and hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == expected_manifest_sha256,
        "trial_bundle_digest_pinned": isinstance(expected_trials_sha256, str) and trial_bundle_sha256 == expected_trials_sha256,
        "release_scope_bound": isinstance(manifest.get("release_scope"), dict),
        "raw_logs_and_evidence_verified": artifacts_valid,
    }
    return {
        "evaluation_id": manifest["evaluation_id"],
        "manifest_sha256": hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "trial_bundle_sha256": trial_bundle_sha256,
        "trials": len(trials),
        "metrics": metrics,
        "per_case_metrics": per_case,
        "case_pass_deltas": case_deltas,
        "known_defect_detection_rates": defect_rates,
        "false_rejection_rates": rejection_rates,
        "comparisons": {"development_pass_delta": dev_delta, "heldout_pass_delta": held_delta, "candidate_vs_ablation_pass_delta": ablation_delta},
        "gates": gates,
        "experiment_eligible": all(value for key, value in gates.items() if key != "release_scope_bound"),
        "promotion_eligible": all(gates.values()),
        "release_decision": "eligible" if all(gates.values()) else "hold",
        "limitations": ["Small-sample pass-rate differences are descriptive and do not establish statistical generalization.", "Missing cost, unverified artifacts, or an unpinned manifest force a hold."],
    }


def materialize_fixture(root, files):
    """Write text fixture files under root after rejecting path escape and links."""
    root = Path(root).resolve()
    _require(isinstance(files, dict) and files, "fixture files must be a nonempty mapping")
    for name, content in files.items():
        rel = PurePosixPath(name)
        _require(isinstance(name, str) and name and not rel.is_absolute() and ".." not in rel.parts and "\\" not in name, f"unsafe fixture path: {name!r}")
        _require(isinstance(content, str), f"fixture content must be text: {name}")
        target = (root / Path(*rel.parts)).resolve()
        _require(target == root or root in target.parents, f"fixture path escapes root: {name!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return sorted(files)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest")
    parser.add_argument("trials")
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--expected-trials-sha256", required=True)
    parser.add_argument("--artifact-root", required=True)
    args = parser.parse_args()
    print(json.dumps(evaluate(json.loads(Path(args.manifest).read_text()), json.loads(Path(args.trials).read_text()), expected_manifest_sha256=args.expected_manifest_sha256, expected_trials_sha256=args.expected_trials_sha256, artifact_root=args.artifact_root), indent=2))
