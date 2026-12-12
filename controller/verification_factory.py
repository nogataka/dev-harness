"""Bounded state-transition verification suite generator and adapter runner."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import signal
import subprocess
import time
from collections import deque
from pathlib import Path


class ContractError(ValueError):
    pass


def _output_schema_ok(value, schema):
    if not isinstance(value, dict) or not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    properties = schema.get("properties")
    required = schema.get("required")
    if not isinstance(properties, dict) or not isinstance(required, list) or not set(required) <= set(value):
        return False
    if schema.get("additionalProperties") is False and set(value) - set(properties):
        return False
    for key, item in value.items():
        prop = properties.get(key)
        if prop is None:
            continue
        kind = prop.get("type") if isinstance(prop, dict) else None
        if kind == "boolean" and type(item) is not bool:
            return False
        if kind == "string" and not isinstance(item, str):
            return False
        if kind == "integer" and (not isinstance(item, int) or isinstance(item, bool)):
            return False
        if kind == "number" and (not isinstance(item, (int, float)) or isinstance(item, bool)):
            return False
        if kind == "object" and not isinstance(item, dict):
            return False
        if kind == "array" and not isinstance(item, list):
            return False
        if isinstance(prop, dict) and "enum" in prop and item not in prop["enum"]:
            return False
    return True


def generate_suite(contract):
    """Generate positive and negative traces, checking declared invariants."""
    if not isinstance(contract, dict):
        raise ContractError("contract must be an object")
    if set(contract) - {"initial", "events", "transitions", "invariants", "bounds", "output_schema"}:
        raise ContractError("contract contains unknown fields")
    initial = contract.get("initial")
    events = contract.get("events")
    transitions = contract.get("transitions")
    invariants = contract.get("invariants", [])
    bounds = contract.get("bounds")
    if not isinstance(initial, str) or not initial.strip():
        raise ContractError("initial state is required")
    if not isinstance(events, list) or not events or any(not isinstance(e, str) or not e.strip() for e in events) or len(set(events)) != len(events):
        raise ContractError("events must be unique nonempty strings")
    if not isinstance(transitions, list) or not transitions:
        raise ContractError("transitions are required")
    if not isinstance(invariants, list) or any(not isinstance(i, dict) or not isinstance(i.get("id"), str) or not i["id"].strip() or not isinstance(i.get("forbidden_states"), list) for i in invariants):
        raise ContractError("invariants require id and forbidden_states")
    if not isinstance(bounds, dict):
        raise ContractError("explicit exploration bounds are required")
    max_depth, max_cases = bounds.get("max_depth"), bounds.get("max_cases")
    if not isinstance(max_depth, int) or isinstance(max_depth, bool) or max_depth < 1 or not isinstance(max_cases, int) or isinstance(max_cases, bool) or max_cases < 1:
        raise ContractError("bounds require positive integer max_depth and max_cases")
    table = {}
    states = {initial}
    for row in transitions:
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip() for k in ("from", "event", "to")):
            raise ContractError("each transition requires from, event, and to strings")
        if row["event"] not in events:
            raise ContractError(f"transition uses undeclared event: {row['event']}")
        key = (row["from"], row["event"])
        if key in table:
            raise ContractError(f"duplicate transition for state/event: {key}")
        table[key] = row["to"]
        states.update((row["from"], row["to"]))
    forbidden = {}
    for invariant in invariants:
        for state in invariant["forbidden_states"]:
            forbidden.setdefault(state, []).append(invariant["id"])
    if any(not isinstance(state, str) for invariant in invariants for state in invariant["forbidden_states"]):
        raise ContractError("forbidden states must be strings")
    output_schema = contract.get("output_schema", {
        "type": "object", "required": ["accepted", "state", "events_applied"],
        "properties": {"accepted": {"type": "boolean"}, "state": {"type": "string"}, "events_applied": {"type": "integer"}},
    })
    schema_error = None
    schema_properties = output_schema.get("properties", {}) if isinstance(output_schema, dict) else {}
    schema_required = output_schema.get("required", []) if isinstance(output_schema, dict) else []
    if not isinstance(schema_required, list):
        schema_error = "caller output_schema required must be an array"
        schema_required = []
    for key, kind in (("accepted", "boolean"), ("state", "string"), ("events_applied", "integer")):
        prop = schema_properties.get(key) if isinstance(schema_properties, dict) else None
        if not isinstance(prop, dict) or prop.get("type") != kind or key not in schema_required:
            schema_error = "caller output_schema must require compatible accepted/state/events_applied witness fields"

    cases, queue, reached, violations = [], deque([(initial, [], [initial])]), set(), []
    truncated = False
    while queue:
        state, prefix, state_path = queue.popleft()
        marker = (state, tuple(prefix))
        if marker in reached:
            continue
        reached.add(marker)
        for reached_state in state_path:
            for invariant_id in forbidden.get(reached_state, []):
                violations.append({"invariant": invariant_id, "trace": list(prefix), "state": reached_state})
        for event in events:
            target = table.get((state, event))
            if target is not None:
                trace = prefix + [event]
                if len(cases) >= max_cases:
                    truncated = True
                    break
                cases.append({"id": f"positive-{len(cases)+1}", "kind": "positive", "initial": initial, "events": trace, "expected": {"accepted": True, "state": target, "events_applied": len(trace)}})
                for invariant_id in forbidden.get(target, []):
                    violations.append({"invariant": invariant_id, "trace": list(trace), "state": target})
                if len(trace) < max_depth:
                    queue.append((target, trace, state_path + [target]))
            else:
                trace = prefix + [event]
                if len(cases) >= max_cases:
                    truncated = True
                    break
                cases.append({"id": f"negative-{len(cases)+1}", "kind": "negative", "initial": initial, "events": trace, "expected": {"accepted": False, "state": state, "events_applied": len(prefix)}})
        if truncated:
            break
    has_positive = any(case["kind"] == "positive" for case in cases)
    has_negative = any(case["kind"] == "negative" for case in cases)
    if not has_positive or not has_negative:
        schema_error = schema_error or "both positive and negative witness classes are required"
    if schema_error is None and any(not _output_schema_ok(case["expected"], output_schema) for case in cases):
        schema_error = "caller output_schema cannot represent all generated witness values"
    canonical = {"initial": initial, "events": events, "transitions": transitions, "invariants": invariants, "bounds": bounds, "output_schema": output_schema}
    blockers = [schema_error] if schema_error else []
    return {
        "schema_version": 1,
        "source_contract": canonical,
        "contract_sha256": hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "bounds": {"max_depth": max_depth, "max_cases": max_cases, "cases_generated": len(cases), "paths_explored": len(reached), "truncated": truncated},
        "invariant_violations": violations,
        "output_schema": output_schema,
        "blockers": blockers,
        "complete_within_bounds": not truncated and not violations and not blockers,
        "cases": cases,
    }


def run_suite(suite, command, log_dir, timeout=300, *, expected_contract_sha256=None):
    """Run a configured adapter per trace; each JSON result must match the oracle."""
    if not isinstance(suite, dict):
        return {"passed": False, "blockers": ["suite must be an object"], "results": []}
    if not isinstance(command, list) or not command or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command):
        raise ContractError("adapter command must be a nonempty argv array")
    if not suite.get("complete_within_bounds"):
        return {"passed": False, "blockers": ["generated suite is truncated or violates an invariant"], "results": []}
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        return {"passed": False, "blockers": ["suite timeout must be positive"], "results": []}
    if not isinstance(expected_contract_sha256, str) or not hmac.compare_digest(suite.get("contract_sha256", ""), expected_contract_sha256):
        return {"passed": False, "blockers": ["source contract hash is missing or does not match the pinned value"], "results": []}
    source_contract = suite.get("source_contract")
    if not isinstance(source_contract, dict):
        return {"passed": False, "blockers": ["suite does not contain its source contract"], "results": []}
    regenerated = generate_suite(source_contract)
    if json.dumps(regenerated, sort_keys=True, separators=(",", ":")) != json.dumps(suite, sort_keys=True, separators=(",", ":")):
        return {"passed": False, "blockers": ["suite differs from regenerated source contract"], "results": []}
    kinds = {case.get("kind") for case in suite.get("cases", []) if isinstance(case, dict)}
    if kinds != {"positive", "negative"} or not suite.get("cases"):
        return {"passed": False, "blockers": ["suite requires nonempty positive and negative witnesses"], "results": []}
    root = Path(log_dir)
    root.mkdir(parents=True, exist_ok=True)
    started, results, blockers = time.monotonic(), [], []
    for case in suite["cases"]:
        log = root / f"{case['id']}.log"
        code = 127
        response = None
        remaining = timeout - (time.monotonic() - started)
        with log.open("wb") as output:
            if remaining > 0:
                try:
                    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
                    try:
                        stdout, _ = process.communicate(json.dumps({"initial": case["initial"], "events": case["events"]}).encode(), timeout=remaining)
                        output.write(stdout or b"")
                        code = process.returncode
                        if stdout:
                            response = json.loads(stdout)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        stdout, _ = process.communicate()
                        output.write(stdout or b"")
                        code = 124
                except OSError as exc:
                    output.write((str(exc) + "\n").encode())
                except (ValueError, json.JSONDecodeError):
                    code = 65
        actual = response if isinstance(response, dict) else None
        passed = code == 0 and _output_schema_ok(actual, suite.get("output_schema", {})) and all(actual.get(key) == value for key, value in case["expected"].items())
        row = {"case_id": case["id"], "kind": case["kind"], "exit_code": code, "expected": case["expected"], "actual": actual, "log": str(log), "passed": passed}
        results.append(row)
        if not passed:
            blockers.append(f"{case['id']}: adapter result differs from oracle")
        if time.monotonic() - started >= timeout:
            blockers.append("suite timeout exhausted")
            break
    return {"passed": not blockers and len(results) == len(suite["cases"]), "blockers": blockers, "suite_sha256": hashlib.sha256(json.dumps(suite, sort_keys=True, separators=(",", ":")).encode()).hexdigest(), "results": results}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Generate or run a bounded state-transition suite")
    sub = parser.add_subparsers(dest="action", required=True)
    generate = sub.add_parser("generate")
    generate.add_argument("contract")
    generate.add_argument("--output", required=True)
    run = sub.add_parser("run")
    run.add_argument("suite")
    run.add_argument("--adapter-command-json", required=True, help="trusted argv array; never interpreted by a shell")
    run.add_argument("--output-dir", required=True)
    run.add_argument("--timeout", type=float, default=300)
    run.add_argument("--expected-contract-sha256", required=True)
    args = parser.parse_args()
    if args.action == "generate":
        suite = generate_suite(json.loads(Path(args.contract).read_text()))
        Path(args.output).write_text(json.dumps(suite, indent=2))
    else:
        result = run_suite(json.loads(Path(args.suite).read_text()), json.loads(args.adapter_command_json), args.output_dir, args.timeout, expected_contract_sha256=args.expected_contract_sha256)
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result["passed"] else 1)
