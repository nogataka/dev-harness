"""Local project Kit for specification, task, sprint, and evidence links."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from verification import snapshot_digest_from_manifest
from verification import snapshot_manifest


class KitError(ValueError):
    pass


MUTABLE_CONTROLLER_STATE = (
    ".harness/runs/", ".harness/kit/evidence.json", ".harness/kit/trace.json",
    ".harness/kit/stories.json", ".harness/kit/sprints/", ".harness/kit/retrospectives/",
    ".harness/kit/artifacts/",
    ".harness/hub/",
)
NON_PRODUCT_CONTROLLER_INPUTS = (
    ".harness/config.json", ".harness/task.schema.json", ".harness/tasks/",
    ".harness/kit/project.json", ".harness/kit/specs.json", ".harness/kit/task-links/",
)


def _is_mutable_controller_state(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix) for prefix in MUTABLE_CONTROLLER_STATE)


def _is_non_product_controller_input(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix) for prefix in NON_PRODUCT_CONTROLLER_INPUTS)


def _committed_snapshot_matches(repo: Path, base_commit: str, replay: dict, state: dict) -> bool:
    """Find a descendant commit with this exact replay product snapshot."""
    manifest = replay.get("snapshot_manifest")
    try:
        snapshot_digest = snapshot_digest_from_manifest(manifest)
        if snapshot_digest != replay.get("snapshot_digest"):
            return False
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                              capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["git", "cat-file", "-e", f"{base_commit}^{{commit}}"], cwd=repo,
                       capture_output=True, check=True)
        if subprocess.run(["git", "merge-base", "--is-ancestor", base_commit, head], cwd=repo,
                          capture_output=True).returncode != 0:
            return False
        if manifest.get(".harness/config.json", {}).get("sha256") != state.get("config_digest"):
            return False
        expected = {path: row for path, row in manifest.items()
                    if not _is_mutable_controller_state(path) and not _is_non_product_controller_input(path)}
        current = {path: row for path, row in snapshot_manifest(repo).items()
                   if not _is_mutable_controller_state(path) and not _is_non_product_controller_input(path)}
        current_files = {path: row for path, row in current.items() if row.get("kind") == "file"}
        current_head = _tree_manifest(repo, head)
        if current_files != current_head:
            return False
        candidates = [base_commit]
        descendants = subprocess.run(["git", "rev-list", "--ancestry-path", "--reverse", f"{base_commit}..{head}"],
                                     cwd=repo, capture_output=True, text=True, check=True).stdout.splitlines()
        candidates.extend(descendants)
        expected_files = {path: row for path, row in expected.items() if row.get("kind") == "file"}
        for commit in candidates:
            if _tree_manifest(repo, commit) == expected_files:
                return True
        return False
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return False


def _tree_manifest(repo: Path, commit: str) -> dict[str, dict]:
    tree = subprocess.run(["git", "ls-tree", "-rz", "--full-tree", commit], cwd=repo,
                          capture_output=True, check=True).stdout
    result = {}
    for raw in tree.split(b"\0"):
        if not raw:
            continue
        metadata, raw_path = raw.split(b"\t", 1)
        mode, kind, oid = metadata.split(b" ", 2)
        path = os.fsdecode(raw_path)
        if _is_mutable_controller_state(path) or _is_non_product_controller_input(path):
            continue
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise KitError("committed snapshot contains unsupported non-file content")
        blob = subprocess.run(["git", "cat-file", "blob", oid.decode()], cwd=repo,
                              capture_output=True, check=True).stdout
        result[path] = {"kind": "file", "sha256": hashlib.sha256(blob).hexdigest(),
                        "mode": 0o755 if mode == b"100755" else 0o644}
    return result


def _criterion_snapshot_matches(repo: Path, state: dict, replay: dict, criterion: str) -> bool:
    path_map = state.get("verification_paths_by_criterion")
    if path_map is None:
        config_path = repo / ".harness" / "config.json"
        if not config_path.is_file() or hashlib.sha256(config_path.read_bytes()).hexdigest() != state.get("config_digest"):
            return False
        config = _read(config_path, {})
        path_map = config.get("verification", {}).get("paths_by_criterion", {})
    paths = path_map.get(criterion) if isinstance(path_map, dict) else None
    if not isinstance(paths, list) or not paths:
        return False
    run_manifest = replay.get("snapshot_manifest", {})
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    current_tree = _tree_manifest(repo, head)
    for rel in paths:
        if not isinstance(rel, str) or not rel or rel.startswith("/") or ".." in Path(rel).parts or "\\" in rel:
            return False
        expected = run_manifest.get(rel)
        if not isinstance(expected, dict) or expected.get("kind") != "file":
            return False
        if current_tree.get(rel) != expected:
            return False
    return True


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(_pretty_json(value))
    tmp.replace(path)


def _pretty_json(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _safe_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value):
        raise KitError(f"invalid identifier: {value!r}")
    return value


def _detect(repo: Path) -> dict:
    found = []
    markers = {
        "python": ["pyproject.toml", "setup.py", "requirements.txt"],
        "javascript": ["package.json"], "rust": ["Cargo.toml"],
        "go": ["go.mod"], "java": ["pom.xml", "build.gradle"],
        "dotnet": ["*.sln", "*.csproj"],
    }
    for language, names in markers.items():
        if any((repo / name).exists() for name in names if not name.startswith("*")) or any(
            any(repo.glob(pattern)) for pattern in names if pattern.startswith("*")
        ):
            found.append(language)
    return {"languages": found, "has_tests": any((repo / n).exists() for n in ("tests", "test", "spec"))}


def init_kit(repo: Path) -> dict:
    repo = Path(repo).resolve()
    kit = repo / ".harness" / "kit"
    tasks = repo / ".harness" / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    for path, payload in [
        (repo / ".harness" / "config.json", {"version": "0.1.0", "max_wall_seconds": 1800, "commands": {}}),
        (repo / ".harness" / "task.schema.json", {
            "$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
            "additionalProperties": False,
            "required": ["id", "type", "goal", "acceptance", "requires_approval"],
            "properties": {"id": {"type": "string", "minLength": 1},
                           "type": {"enum": ["feature", "bugfix", "refactor", "investigation"]},
                           "goal": {"type": "string", "minLength": 1},
                           "acceptance": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
                           "requires_approval": {"type": "boolean"},
                           "max_attempts": {"type": "integer", "minimum": 1, "maximum": 3}},
        }),
    ]:
        if not path.exists():
            _write(path, payload)
    project_path = kit / "project.json"
    project = _read(project_path, None)
    if project is None:
        project = {"schema_version": "0.6.0", "detected": _detect(repo),
                   "current_sprint": "SPRINT-1", "created_at": datetime.now(timezone.utc).isoformat()}
        _write(project_path, project)
    sprint_path = kit / "sprints" / f"{project['current_sprint']}.json"
    if not sprint_path.exists():
        _write(sprint_path, {"id": project["current_sprint"], "tasks": [], "status": "active", "carried_from": None})
    for filename, default in [("specs.json", []), ("stories.json", {}), ("evidence.json", []), ("trace.json", [])]:
        path = kit / filename
        if not path.exists():
            _write(path, default)
    return project


def _validate_spec(spec: object) -> dict:
    if not isinstance(spec, dict):
        raise KitError("specification must be a JSON object")
    spec_id = _safe_id(spec.get("spec_id"))
    version = _safe_id(spec.get("version"))
    stories = spec.get("stories")
    if not isinstance(stories, list) or not stories:
        raise KitError("specification must contain stories")
    seen = set()
    for story in stories:
        if not isinstance(story, dict):
            raise KitError("story must be an object")
        story_id = _safe_id(story.get("story_id"))
        if story_id in seen:
            raise KitError(f"duplicate ID: {story_id}")
        seen.add(story_id)
        if not isinstance(story.get("title"), str) or not story["title"].strip():
            raise KitError(f"{story_id}: title is required")
        requirements = story.get("requirements")
        if not isinstance(requirements, list) or not requirements:
            raise KitError(f"{story_id}: requirements are required")
        for req in requirements:
            req_id = _safe_id(req.get("requirement_id"))
            if req_id in seen:
                raise KitError(f"duplicate ID: {req_id}")
            seen.add(req_id)
            acceptance = req.get("acceptance")
            tasks = req.get("tasks")
            if not isinstance(req.get("text"), str) or not req["text"].strip() or not isinstance(acceptance, list) or not acceptance:
                raise KitError(f"{req_id}: text and acceptance are required")
            if not isinstance(tasks, list) or not tasks:
                raise KitError(f"{req_id}: at least one task is required")
            ac_ids = set()
            for ac in acceptance:
                ac_id = _safe_id(ac.get("id"))
                if ac_id in seen or ac_id in ac_ids:
                    raise KitError(f"duplicate ID: {ac_id}")
                ac_ids.add(ac_id)
                seen.add(ac_id)
                if not isinstance(ac.get("description"), str) or not ac["description"].strip():
                    raise KitError(f"{ac_id}: description is required")
                tests = ac.get("tests", [])
                if not isinstance(tests, list) or not all(isinstance(p, str) and p.strip() for p in tests):
                    raise KitError(f"{ac_id}: tests must be a list of paths")
            task_ids = set()
            for task in tasks:
                task_id = _safe_id(task.get("task_id"))
                if task_id in seen or task_id in task_ids:
                    raise KitError(f"duplicate ID: {task_id}")
                task_ids.add(task_id)
                seen.add(task_id)
                if task.get("type") not in {"feature", "bugfix", "refactor"}:
                    raise KitError(f"{task_id}: unsupported task type")
                if not isinstance(task.get("goal"), str) or not task["goal"].strip():
                    raise KitError(f"{task_id}: goal is required")
                refs = task.get("acceptance")
                if not isinstance(refs, list) or not refs or not set(refs) <= ac_ids:
                    raise KitError(f"{task_id}: acceptance must reference known AC IDs")
    return spec


def _rebuild_trace(repo: Path) -> list[dict]:
    kit = Path(repo) / ".harness" / "kit"
    specs = _read(kit / "specs.json", [])
    evidences = _read(kit / "evidence.json", [])
    rows = []
    for spec in specs:
        for story in spec["stories"]:
            for req in story["requirements"]:
                for ac in req["acceptance"]:
                    ac_text = f"{ac['id']}: {ac['description']}"
                    task_ids = [task["task_id"] for task in req["tasks"] if ac["id"] in task["acceptance"]]
                    signature = _ac_signature(ac)
                    linked = [ev for ev in evidences if ev.get("spec_id") == spec["spec_id"]
                              and ev.get("task_id") in task_ids and ac["id"] in ev.get("ac_ids", [])
                              and ev.get("ac_signatures", {}).get(ac["id"]) == signature
                              and ac["id"] not in ev.get("stale_ac_ids", [])
                              and ac_text in ev.get("acceptance", [])]
                    rows.append({"spec_id": spec["spec_id"], "version": spec["version"],
                                 "story_id": story["story_id"], "requirement_id": req["requirement_id"],
                                 "ac_id": ac["id"], "ac": ac_text, "task_ids": task_ids,
                                 "tests": ac.get("tests", []), "signature": signature, "evidence": linked})
    _write(kit / "trace.json", rows)
    return rows


def _ac_signature(ac: dict) -> str:
    import hashlib
    payload = json.dumps({"description": ac["description"], "tests": ac.get("tests", [])},
                         sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _spec_digest(spec: dict) -> str:
    normalized = {k: v for k, v in spec.items() if k != "_kit_imported_at"}
    return hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _task_semantic_digest(task: dict) -> str:
    semantic = {key: task.get(key) for key in ("id", "type", "goal", "acceptance")}
    return hashlib.sha256(json.dumps(semantic, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def import_spec(repo: Path, input_path: Path) -> dict:
    repo = Path(repo).resolve()
    init_kit(repo)
    try:
        incoming = _validate_spec(json.loads(Path(input_path).read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise KitError(f"cannot read specification: {exc}") from exc
    kit = repo / ".harness" / "kit"
    specs = _read(kit / "specs.json", [])
    incoming_tasks = {task["task_id"] for story in incoming["stories"] for req in story["requirements"] for task in req["tasks"]}
    for stored in specs:
        if stored["spec_id"] == incoming["spec_id"]:
            continue
        existing_tasks = {task["task_id"] for story in stored["stories"] for req in story["requirements"] for task in req["tasks"]}
        collisions = incoming_tasks & existing_tasks
        if collisions:
            raise KitError(f"task IDs already belong to another specification: {', '.join(sorted(collisions))}")
        existing_stories = {story["story_id"] for story in stored["stories"]}
        story_collisions = {story["story_id"] for story in incoming["stories"]} & existing_stories
        if story_collisions:
            raise KitError(f"story IDs already belong to another specification: {', '.join(sorted(story_collisions))}")
    previous = [s for s in specs if s["spec_id"] == incoming["spec_id"]]
    same_version = next((s for s in previous if s["version"] == incoming["version"]), None)
    if same_version and {k: v for k, v in same_version.items() if k != "_kit_imported_at"} != incoming:
        raise KitError("spec changed without a version increment")
    if not same_version:
        if previous:
            old_version, new_version = previous[-1]["version"], incoming["version"]
            if re.fullmatch(r"\d+(?:\.\d+)*", old_version) and re.fullmatch(r"\d+(?:\.\d+)*", new_version):
                old_key = tuple(int(part) for part in old_version.split("."))
                new_key = tuple(int(part) for part in new_version.split("."))
                width = max(len(old_key), len(new_key))
                if (old_key + (0,) * (width - len(old_key))) >= (new_key + (0,) * (width - len(new_key))):
                    raise KitError("spec version must increase monotonically")
        old_ac = {a["id"]: a for s in previous[-1:] for story in s["stories"] for req in story["requirements"] for a in req["acceptance"]}
        new_ac = {a["id"]: a for story in incoming["stories"] for req in story["requirements"] for a in req["acceptance"]}
        affected = sorted(ac_id for ac_id in set(old_ac) | set(new_ac) if old_ac.get(ac_id) != new_ac.get(ac_id))
        if previous and affected:
            records = _read(kit / "evidence.json", [])
            for record in records:
                if record.get("spec_id") == incoming["spec_id"]:
                    record["stale_ac_ids"] = sorted(set(record.get("stale_ac_ids", [])) |
                                                     (set(record.get("ac_ids", [])) & set(affected)))
            _write(kit / "evidence.json", records)
        incoming["_kit_imported_at"] = datetime.now(timezone.utc).isoformat()
        specs.append(incoming)
        _write(kit / "specs.json", specs)
    else:
        affected = []
    sprint = _read(kit / "sprints" / f"{_read(kit / 'project.json', {})['current_sprint']}.json", {})
    for story in incoming["stories"]:
        story_id = story["story_id"]
        story_states = _read(kit / "stories.json", {})
        story_state = story_states.get(story_id, {"stage": "backlog", "history": []})
        story_ac_ids = {ac["id"] for req in story["requirements"] for ac in req["acceptance"]}
        if story_ac_ids & set(affected):
            story_state["stage"] = "backlog"
            story_state.setdefault("history", []).append({"stage": "backlog", "reason": "acceptance changed; recheck required"})
        story_state.update(spec_id=incoming["spec_id"], version=incoming["version"])
        story_states[story_id] = story_state
        _write(kit / "stories.json", story_states)
        for req in story["requirements"]:
            for task in req["tasks"]:
                task_path = repo / ".harness" / "tasks" / f"{task['task_id']}.json"
                contract = {"id": task["task_id"], "type": task["type"], "goal": task["goal"],
                            "acceptance": [f"{ac_id}: {next(x['description'] for x in req['acceptance'] if x['id'] == ac_id)}" for ac_id in task["acceptance"]],
                            "requires_approval": True}
                task_link_path = kit / "task-links" / f"{task['task_id']}.json"
                previous_link = _read(task_link_path, None)
                current_task_obj = _read(task_path, {}) if task_path.exists() else None
                previously_generated = (isinstance(previous_link, dict) and isinstance(current_task_obj, dict)
                                        and _task_semantic_digest(current_task_obj) == previous_link.get("contract_sha256"))
                if not task_path.exists() or previously_generated:
                    if not task_path.exists() or task_path.read_bytes() != _pretty_json(contract):
                        _write(task_path, contract)
                actual_contract = _read(task_path, {})
                acceptance_map = {}
                ac_signatures = {}
                for ac in req["acceptance"]:
                    criterion = f"{ac['id']}: {ac['description']}"
                    if criterion in actual_contract.get("acceptance", []):
                        acceptance_map[criterion] = ac["id"]
                        ac_signatures[ac["id"]] = _ac_signature(ac)
                sidecar = {"schema_version": "1.0", "task_id": task["task_id"],
                           "spec_id": incoming["spec_id"], "spec_version": incoming["version"],
                           "spec_sha256": _spec_digest(incoming),
                           "contract_sha256": _task_semantic_digest(actual_contract),
                           "raw_task_sha256": hashlib.sha256(task_path.read_bytes()).hexdigest(),
                           "acceptance_map": acceptance_map, "ac_signatures": ac_signatures}
                _write(task_link_path, sidecar)
                if not any(row["task_id"] == task["task_id"] for row in sprint.get("tasks", [])):
                    sprint.setdefault("tasks", []).append({"task_id": task["task_id"], "story_id": story_id, "status": "todo"})
    _write(kit / "sprints" / f"{sprint['id']}.json", sprint)
    rows = _rebuild_trace(repo)
    return {"spec_id": incoming["spec_id"], "version": incoming["version"], "new_version": not same_version,
            "recheck_acceptance": affected, "tasks": sorted({t["task_id"] for s in incoming["stories"] for r in s["requirements"] for t in r["tasks"]}),
            "trace_rows": len(rows)}


def trace(repo: Path, identifier: str | None = None) -> list[dict]:
    rows = _rebuild_trace(Path(repo).resolve())
    if identifier is None:
        return rows
    return [row for row in rows if identifier in {row["spec_id"], row["version"], row["story_id"], row["requirement_id"], row["ac_id"]} or identifier in row["task_ids"]]


def record_evidence(repo: Path, run_id: str) -> dict:
    repo = Path(repo).resolve()
    run_id = _safe_id(run_id)
    run = repo / ".harness" / "runs" / run_id
    task_path, state_path = run / "task.json", run / "state.json"
    if not task_path.is_file() or not state_path.is_file():
        raise KitError("run must contain task.json and state.json")
    task, state = _read(task_path, {}), _read(state_path, {})
    if task.get("id") != state.get("task_id"):
        raise KitError("run task and state identifiers do not match")
    logs = sorted(str(p.relative_to(repo)) for p in run.rglob("*.log") if p.is_file())
    specs = _read(repo / ".harness" / "kit" / "specs.json", [])
    task_link_path = run / "task-link.json"
    if not task_link_path.is_file():
        raise KitError("run is missing the immutable task/spec link captured before execution")
    link = _read(task_link_path, {})
    link_hash = hashlib.sha256(task_link_path.read_bytes()).hexdigest()
    if (link.get("schema_version") != "1.0" or link.get("task_id") != task.get("id")
            or link.get("contract_sha256") != _task_semantic_digest(task)
            or state.get("task_link_digest") != link_hash):
        raise KitError("run task/spec link does not match its task contract")
    linked_spec = next((s for s in specs if s["spec_id"] == link.get("spec_id")
                        and s["version"] == link.get("spec_version")
                        and _spec_digest(s) == link.get("spec_sha256")), None)
    acceptance_map = link.get("acceptance_map", {})
    if (linked_spec is None or not isinstance(acceptance_map, dict)
            or any(text not in acceptance_map for text in task.get("acceptance", []))
            or link.get("ac_signatures", {}) != {ac_id: link.get("ac_signatures", {}).get(ac_id)
                                                   for ac_id in acceptance_map.values()}):
        raise KitError("run task/spec link is ambiguous or stale")
    linked = next(((story, req, task_row) for story in linked_spec["stories"] for req in story["requirements"]
                   for task_row in req["tasks"] if task_row["task_id"] == task["id"]), None)
    if linked is None:
        raise KitError("run task/spec link story is missing")
    story, linked_req, linked_task = linked
    linked_ac_ids = [acceptance_map[text] for text in task["acceptance"]]
    if (task.get("type") != linked_task["type"] or task.get("goal") != linked_task["goal"]
            or linked_ac_ids != linked_task["acceptance"]):
        raise KitError("run task semantic fields differ from the imported specification")
    spec_ref = {"spec_id": link["spec_id"], "version": link["spec_version"],
                "story_id": story["story_id"], "ac_ids": linked_ac_ids}
    ac_signatures = link["ac_signatures"]
    if len(spec_ref["ac_ids"]) != len(task.get("acceptance", [])):
        raise KitError("run acceptance does not exactly match an imported specification")
    evidence = {"run_id": run_id, "task_id": task["id"], "acceptance": task.get("acceptance", []),
                **spec_ref, "ac_signatures": ac_signatures,
                "phase": state.get("phase"), "state_path": str(state_path.relative_to(repo)),
                "task_path": str(task_path.relative_to(repo)), "logs": logs,
                "task_link_sha256": hashlib.sha256(task_link_path.read_bytes()).hexdigest(),
                "log_hashes": {path: hashlib.sha256((repo / path).read_bytes()).hexdigest() for path in logs},
                "recorded_at": datetime.now(timezone.utc).isoformat()}
    evidence["passed"] = _run_passes(repo, evidence)
    kit = repo / ".harness" / "kit"
    records = _read(kit / "evidence.json", [])
    records = [row for row in records if row["run_id"] != run_id]
    records.append(evidence)
    _write(kit / "evidence.json", records)
    _rebuild_trace(repo)
    return evidence


def _story_tasks(repo: Path, story_id: str) -> list[str]:
    return sorted({task_id for row in _read(Path(repo) / ".harness" / "kit" / "trace.json", [])
                   if row["story_id"] == story_id for task_id in row["task_ids"]})


def _run_passes(repo: Path, evidence: dict, criterion: str | None = None) -> bool:
    run = repo / ".harness" / "runs" / evidence.get("run_id", "")
    state_path, task_path = run / "state.json", run / "task.json"
    if not state_path.is_file() or not task_path.is_file():
        return False
    try:
        state, task = _read(state_path, {}), _read(task_path, {})
    except (OSError, ValueError):
        return False
    if task.get("id") != evidence.get("task_id") or state.get("task_id") != task.get("id"):
        return False
    if task.get("acceptance") != evidence.get("acceptance"):
        return False
    link_path = run / "task-link.json"
    if not link_path.is_file() or hashlib.sha256(link_path.read_bytes()).hexdigest() != state.get("task_link_digest"):
        return False
    link = _read(link_path, {})
    if link.get("contract_sha256") != _task_semantic_digest(task):
        return False
    if state.get("phase") != "AWAITING_CI":
        return False
    gates = state.get("gates")
    required = {"lint", "typecheck", "test", "e2e"}
    if not isinstance(gates, list) or not required <= {row.get("gate") for row in gates if isinstance(row, dict)}:
        return False
    if any(type(row.get("exit")) is not int or row["exit"] != 0 for row in gates):
        return False
    replay = state.get("replay")
    if not isinstance(replay, dict) or replay.get("passed") is not True or replay.get("source_unchanged") is not True:
        return False
    if not state.get("base_commit") or replay.get("expected_head") != state.get("base_commit"):
        return False
    if not re.fullmatch(r"[0-9a-f]{40,64}", state["base_commit"]):
        return False
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["git", "cat-file", "-e", f"{state['base_commit']}^{{commit}}"], cwd=repo,
                       capture_output=True, check=True)
        if not _committed_snapshot_matches(repo, state["base_commit"], replay, state):
            return False
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    task_acceptance = task.get("acceptance")
    if not isinstance(task_acceptance, list) or not task_acceptance:
        return False
    if {row.get("criterion") for row in replay.get("results", []) if isinstance(row, dict)} != set(task_acceptance):
        return False
    criteria_to_check = [criterion] if criterion is not None else task_acceptance
    if any(value not in task_acceptance or not _criterion_snapshot_matches(repo, state, replay, value)
           for value in criteria_to_check):
        return False
    if not evidence.get("logs") or any(not (repo / path).is_file() for path in evidence["logs"]):
        return False
    for rel in evidence["logs"]:
        if hashlib.sha256((repo / rel).read_bytes()).hexdigest() != evidence.get("log_hashes", {}).get(rel):
            return False
    for gate in gates:
        log = gate.get("log")
        if not isinstance(log, str) or not (run / log).is_file():
            return False
    results = replay.get("results")
    if not isinstance(results, list) or not results or any(
        not isinstance(row, dict) or row.get("passed") is not True or row.get("exit_code") != 0
        for row in results
    ):
        return False
    for row in results:
        if row.get("snapshot_digest") != replay.get("snapshot_digest"):
            return False
        log = row.get("log")
        if not isinstance(log, str):
            return False
        path = Path(log)
        if not path.is_absolute():
            path = run / path
        try:
            path.resolve().relative_to(run.resolve())
        except ValueError:
            return False
        if not path.is_file():
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != row.get("log_sha256"):
            return False
    return True


STAGES = ["backlog", "planned", "building", "operating", "reviewed"]


def transition(repo: Path, story_id: str, target: str) -> dict:
    repo = Path(repo).resolve()
    _safe_id(story_id)
    if target not in STAGES:
        raise KitError(f"target must be one of: {', '.join(STAGES)}")
    kit = repo / ".harness" / "kit"
    states = _read(kit / "stories.json", {})
    if story_id not in states:
        raise KitError(f"unknown story: {story_id}")
    current = states[story_id].get("stage", "backlog")
    if STAGES.index(target) != STAGES.index(current) + 1:
        raise KitError(f"transition must advance one stage from {current}")
    story_dir = kit / "artifacts" / story_id
    required = {"planned": story_dir / "plan.md", "building": story_dir / "build.md", "reviewed": story_dir / "review.md"}
    if target in required and not required[target].is_file():
        raise KitError(f"required artifact is missing: {required[target].relative_to(repo)}")
    if target == "operating":
        current = states[story_id]
        trace_rows = [row for row in _read(kit / "trace.json", [])
                      if row["story_id"] == story_id and row["spec_id"] == current.get("spec_id")
                      and row["version"] == current.get("version")]
        evidence = _read(kit / "evidence.json", [])
        missing = []
        for trace_row in trace_rows:
            valid = any(ev.get("spec_id") == trace_row["spec_id"]
                        and ev.get("task_id") in trace_row["task_ids"]
                        and trace_row["ac_id"] in ev.get("ac_ids", [])
                        and ev.get("ac_signatures", {}).get(trace_row["ac_id"]) == trace_row["signature"]
                        and trace_row["ac_id"] not in ev.get("stale_ac_ids", [])
                        and _run_passes(repo, ev, trace_row["ac"]) for ev in evidence)
            if not valid:
                missing.append(trace_row["ac_id"])
        if not trace_rows or missing:
            raise KitError(f"passing gates and acceptance replay are required for ACs: {', '.join(missing or [story_id])}")
    states[story_id]["stage"] = target
    states[story_id].setdefault("history", []).append({"stage": target, "at": datetime.now(timezone.utc).isoformat()})
    _write(kit / "stories.json", states)
    return states[story_id]


def set_task_status(repo: Path, task_id: str, status: str) -> dict:
    if status not in {"todo", "doing", "done"}:
        raise KitError("status must be todo, doing, or done")
    repo = Path(repo).resolve()
    kit = repo / ".harness" / "kit"
    project = _read(kit / "project.json", {})
    path = kit / "sprints" / f"{project['current_sprint']}.json"
    sprint = _read(path, {})
    row = next((row for row in sprint.get("tasks", []) if row["task_id"] == task_id), None)
    if row is None:
        raise KitError(f"task is not in current sprint: {task_id}")
    if status == "done":
        if not row.get("story_id") or _read(kit / "stories.json", {}).get(row["story_id"], {}).get("stage") != "reviewed":
            raise KitError("task cannot be done until its story reaches reviewed")
        evidence = _read(kit / "evidence.json", [])
        if not any(ev.get("task_id") == task_id and _run_passes(repo, ev) for ev in evidence):
            raise KitError("task completion requires linked passing run evidence")
    row["status"] = status
    _write(path, sprint)
    return row


def carryover(repo: Path) -> dict:
    repo = Path(repo).resolve()
    kit = repo / ".harness" / "kit"
    project = _read(kit / "project.json", {})
    current_id = project.get("current_sprint")
    if not current_id:
        raise KitError("Kit is not initialized")
    old_path = kit / "sprints" / f"{current_id}.json"
    old = _read(old_path, None)
    if old is None:
        raise KitError("current sprint is missing")
    number = int(current_id.split("-")[-1]) + 1
    next_id = f"SPRINT-{number}"
    new_path = kit / "sprints" / f"{next_id}.json"
    if new_path.exists():
        raise KitError(f"next sprint already exists: {next_id}")
    carried = [dict(row) for row in old.get("tasks", []) if row.get("status") != "done"]
    for row in carried:
        row["status"] = "todo"
        row["carried_from"] = current_id
    old["status"] = "closed"
    _write(old_path, old)
    _write(new_path, {"id": next_id, "tasks": carried, "status": "active", "carried_from": current_id})
    project["current_sprint"] = next_id
    _write(kit / "project.json", project)
    return {"sprint": next_id, "carried_task_ids": [row["task_id"] for row in carried]}


def retrospective(repo: Path, notes: str = "") -> Path:
    repo = Path(repo).resolve()
    kit = repo / ".harness" / "kit"
    project = _read(kit / "project.json", {})
    sprint_id = project.get("current_sprint")
    sprint = _read(kit / "sprints" / f"{sprint_id}.json", {})
    rows = [f"# {sprint_id} retrospective", "", f"Recorded: {datetime.now(timezone.utc).isoformat()}", "",
            "## Completed", ""]
    rows += [f"- {r['task_id']} ({r['story_id']})" for r in sprint.get("tasks", []) if r.get("status") == "done"] or ["- None"]
    rows += ["", "## Carryover", ""]
    rows += [f"- {r['task_id']} ({r['story_id']})" for r in sprint.get("tasks", []) if r.get("status") != "done"] or ["- None"]
    rows += ["", "## Notes", "", notes.strip() or "No notes recorded.", ""]
    path = kit / "retrospectives" / f"{sprint_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("\n".join(rows), encoding="utf-8")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Local DevHarness project Kit")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    imp = sub.add_parser("import"); imp.add_argument("spec", type=Path)
    tr = sub.add_parser("trace"); tr.add_argument("identifier", nargs="?")
    ev = sub.add_parser("evidence"); ev.add_argument("run_id")
    trans = sub.add_parser("transition"); trans.add_argument("story_id"); trans.add_argument("target", choices=STAGES)
    stat = sub.add_parser("task-status"); stat.add_argument("task_id"); stat.add_argument("status", choices=["todo", "doing", "done"])
    sub.add_parser("carryover")
    retro = sub.add_parser("retrospective"); retro.add_argument("--notes", default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "init": result = init_kit(args.repo)
        elif args.command == "import": result = import_spec(args.repo, args.spec)
        elif args.command == "trace": result = trace(args.repo, args.identifier)
        elif args.command == "evidence": result = record_evidence(args.repo, args.run_id)
        elif args.command == "transition": result = transition(args.repo, args.story_id, args.target)
        elif args.command == "task-status": result = set_task_status(args.repo, args.task_id, args.status)
        elif args.command == "carryover": result = carryover(args.repo)
        else: result = str(retrospective(args.repo, args.notes))
        print(json.dumps(result, ensure_ascii=False, indent=2) if not isinstance(result, str) else result)
        return 0
    except (KitError, OSError, ValueError, KeyError) as exc:
        print(f"Kit error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
