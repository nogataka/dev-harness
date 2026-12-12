"""Local, digest-pinned policy Hub with governed transactional deploy/rollback."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Mapping


SUPPORTED_POLICY_SCHEMA = {"1.0"}
SUPPORTED_CONTROLLER_SCHEMAS = {"0.1.0"}
SAFE_GATE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MANAGED_POLICY_CAPABILITY = "managed-policy-binding-v1"


class HubError(ValueError):
    pass


class PolicyConflict(HubError):
    pass


@contextmanager
def _hub_lock(hub_root: Path):
    hub_root = Path(hub_root).resolve()
    hub_root.mkdir(parents=True, exist_ok=True)
    lock_path = hub_root / ".hub.lock"
    _assert_no_symlink(lock_path)
    with lock_path.open("a+b") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as exc:
        raise HubError(f"cannot read {path}: {exc}") from exc


def _write_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _canonical_json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _safe_id(value: str, label="identifier") -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value):
        raise HubError(f"invalid {label}: {value!r}")
    return value


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _plugin_identity_from_zip(path: Path) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if not infos or len(infos) > 10000 or sum(info.file_size for info in infos) > 100 * 1024 * 1024:
                raise HubError("plugin archive is empty or exceeds supported bounds")
            names = set()
            for info in infos:
                rel = PurePosixPath(info.filename)
                if rel.is_absolute() or ".." in rel.parts or "\\" in info.filename:
                    raise HubError(f"unsafe plugin archive path: {info.filename}")
                if info.filename in names:
                    raise HubError(f"duplicate plugin archive entry: {info.filename}")
                names.add(info.filename)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise HubError("symbolic links are not supported in plugin archives")
            manifest_name = ".claude-plugin/plugin.json"
            if manifest_name not in names:
                raise HubError("plugin ZIP is missing .claude-plugin/plugin.json")
            meta = json.loads(archive.read(manifest_name))
    except (OSError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        raise HubError(f"invalid plugin archive: {exc}") from exc
    if not isinstance(meta, dict) or not isinstance(meta.get("name"), str) or not isinstance(meta.get("version"), str):
        raise HubError("plugin manifest must include name and version")
    return _safe_id(meta["name"], "plugin name"), _safe_id(meta["version"], "plugin version")


def _plugin_capabilities_from_zip(path: Path) -> list[str]:
    required = {"controller/managed_policy.py", "controller/run.py", "controller/orchestrate.py"}
    try:
        with zipfile.ZipFile(path) as archive:
            names = {info.filename for info in archive.infolist() if not info.is_dir()}
            if not required <= names:
                return []
            managed = archive.read("controller/managed_policy.py").decode("utf-8")
            run = archive.read("controller/run.py").decode("utf-8")
            orchestration = archive.read("controller/orchestrate.py").decode("utf-8")
    except (OSError, zipfile.BadZipFile, UnicodeError, KeyError):
        return []
    if ("load_enforced_policy" in managed and "load_enforced_policy" in run
            and "check_core" in run and "load_enforced_policy" in orchestration
            and "check_orchestration" in orchestration):
        return [MANAGED_POLICY_CAPABILITY]
    return []


def build_plugin_zip(source: Path, output: Path) -> dict:
    """Build a deterministic ZIP from a Plugin tree, excluding local state."""
    source, output = Path(source).resolve(), Path(output).resolve()
    if not (source / ".claude-plugin" / "plugin.json").is_file():
        raise HubError("Plugin source is missing .claude-plugin/plugin.json")
    files = []
    excluded = {".git", ".harness", "__pycache__", "work", ".pytest_cache"}
    for path in sorted(source.rglob("*")):
        if any(part in excluded for part in path.relative_to(source).parts):
            continue
        if path.is_symlink():
            raise HubError(f"symbolic link is not supported in Plugin source: {path}")
        if path.is_file() and path.resolve() != output:
            files.append(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            rel = path.relative_to(source).as_posix()
            info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (path.stat().st_mode & 0o777) << 16
            archive.writestr(info, path.read_bytes())
    name, version = _plugin_identity_from_zip(output)
    return {"name": name, "version": version, "archive": str(output), "sha256": _sha(output.read_bytes()),
            "files": len(files)}


def init_hub(hub_root: Path, org_id: str) -> dict:
    with _hub_lock(hub_root):
        return _init_hub_unlocked(hub_root, org_id)


def _init_hub_unlocked(hub_root: Path, org_id: str) -> dict:
    hub_root = Path(hub_root).resolve()
    org_id = _safe_id(org_id, "organization ID")
    hub_root.mkdir(parents=True, exist_ok=True)
    meta_path = hub_root / "hub.json"
    meta = _read(meta_path, None)
    if meta is None:
        meta = {"schema_version": "1.0", "org_id": org_id,
                "created_at": datetime.now(timezone.utc).isoformat()}
        _write_atomic(meta_path, _json_bytes(meta))
    elif meta.get("org_id") != org_id or meta.get("schema_version") != "1.0":
        raise HubError("Hub already belongs to a different organization or schema")
    if not (hub_root / "ledger.json").exists():
        _write_atomic(hub_root / "ledger.json", _json_bytes({"projects": {}}))
    (hub_root / "packages").mkdir(exist_ok=True)
    return meta


def _validate_policy(policy: object, org_id: str) -> dict:
    if not isinstance(policy, dict) or policy.get("schema_version") not in SUPPORTED_POLICY_SCHEMA:
        raise HubError("unsupported policy schema")
    if policy.get("org_id") != org_id:
        raise HubError("policy organization does not match this Hub")
    if not isinstance(policy.get("organization"), dict) or not isinstance(policy.get("projects", {}), dict):
        raise HubError("policy must contain organization constraints and a projects object")
    schemas = policy.get("controller_schemas", ["0.1.0"])
    if not isinstance(schemas, list) or not schemas or not all(isinstance(value, str) and value for value in schemas):
        raise HubError("controller_schemas must be a nonempty string list")
    for layer_name, layer in [("organization", policy["organization"]), *policy.get("projects", {}).items()]:
        if not isinstance(layer, dict):
            raise HubError(f"{layer_name} policy must be an object")
        gates = layer.get("required_gates", [])
        types = layer.get("allowed_types")
        if not isinstance(gates, list) or not all(isinstance(v, str) and SAFE_GATE.fullmatch(v) for v in gates):
            raise HubError(f"{layer_name}.required_gates must be string values")
        if types is not None and (not isinstance(types, list) or not types or not all(isinstance(v, str) and v in {"feature", "bugfix", "refactor", "investigation"} for v in types)):
            raise HubError(f"{layer_name}.allowed_types must be a nonempty string list")
        for flag in ("allow_run", "require_review"):
            if flag in layer and type(layer[flag]) is not bool:
                raise HubError(f"{layer_name}.{flag} must be a boolean")
        if "cost_currency" in layer and (not isinstance(layer["cost_currency"], str) or not layer["cost_currency"].strip()):
            raise HubError(f"{layer_name}.cost_currency must be a nonempty string")
        for key in ("max_wall_seconds", "budget_cost"):
            lower = 0 if key == "budget_cost" else 0
            if key in layer and (isinstance(layer[key], bool) or not isinstance(layer[key], (int, float))
                                 or not math.isfinite(layer[key]) or layer[key] < lower
                                 or (key == "max_wall_seconds" and layer[key] == 0)):
                raise HubError(f"{layer_name}.{key} must be positive")
    return policy


def publish_release(hub_root: Path, version: str, policy: dict, plugin_zip: Path) -> dict:
    with _hub_lock(hub_root):
        return _publish_release_unlocked(hub_root, version, policy, plugin_zip)


def _publish_release_unlocked(hub_root: Path, version: str, policy: dict, plugin_zip: Path) -> dict:
    hub_root = Path(hub_root).resolve()
    version = _safe_id(version, "package version")
    meta = _read(hub_root / "hub.json", None)
    if meta is None:
        raise HubError("initialize Hub before publishing")
    policy = _validate_policy(policy, meta["org_id"])
    plugin_zip = Path(plugin_zip).resolve()
    if not plugin_zip.is_file() or plugin_zip.is_symlink():
        raise HubError("Plugin ZIP must be a regular file")
    plugin_name, plugin_version = _plugin_identity_from_zip(plugin_zip)
    if plugin_version != version:
        raise HubError("Plugin manifest version must match the immutable Hub release version")
    policy_bytes = _json_bytes(policy)
    plugin_bytes = plugin_zip.read_bytes()
    manifest = {"version": version, "policy_schema": policy["schema_version"],
                "controller_schemas": policy.get("controller_schemas", ["0.1.0"]),
                "plugin": {"name": plugin_name, "version": plugin_version, "archive": "plugin.zip",
                           "capabilities": _plugin_capabilities_from_zip(plugin_zip),
                           "sha256": _sha(plugin_bytes)},
                "files": {"policy.json": _sha(policy_bytes), "plugin.zip": _sha(plugin_bytes)}}
    manifest["package_digest"] = _sha(_json_bytes({"version": version, "files": manifest["files"],
                                                     "policy_schema": manifest["policy_schema"],
                                                     "controller_schemas": manifest["controller_schemas"],
                                                     "plugin": manifest["plugin"]}))
    package = hub_root / "packages" / version
    if package.exists():
        existing = verify_package(hub_root, version)
        if existing["package_digest"] != manifest["package_digest"]:
            raise HubError("a different package already uses this version")
        return existing
    package.mkdir(parents=True)
    try:
        _write_atomic(package / "policy.json", policy_bytes)
        _write_atomic(package / "plugin.zip", plugin_bytes)
        _write_atomic(package / "manifest.json", _json_bytes(manifest))
    except Exception:
        shutil.rmtree(package, ignore_errors=True)
        raise
    return {**manifest, "path": str(package)}


def publish_policy(hub_root: Path, version: str, policy: dict, plugin_zip: Path | None = None) -> dict:
    if plugin_zip is None:
        raise HubError("policy-only releases are unsupported; provide a pinned Plugin ZIP")
    return publish_release(hub_root, version, policy, plugin_zip)


def verify_package(hub_root: Path, version: str) -> dict:
    hub_root = Path(hub_root).resolve()
    version = _safe_id(version, "package version")
    package = hub_root / "packages" / version
    manifest = _read(package / "manifest.json", None)
    if not isinstance(manifest, dict) or manifest.get("version") != version:
        raise HubError("package manifest is missing or mismatched")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise HubError("package file manifest is empty")
    for rel, digest in files.items():
        path = PurePosixPath(rel)
        if path.is_absolute() or ".." in path.parts or not _inside(package / rel, package):
            raise HubError(f"unsafe package path: {rel}")
        file_path = package / rel
        if file_path.is_symlink() or not file_path.is_file() or _sha(file_path.read_bytes()) != digest:
            raise HubError(f"package content digest mismatch: {rel}")
    expected = _sha(_json_bytes({"version": version, "files": files,
                                 "policy_schema": manifest.get("policy_schema"),
                                 "controller_schemas": manifest.get("controller_schemas"),
                                 "plugin": manifest.get("plugin")}))
    if manifest.get("package_digest") != expected:
        raise HubError("package digest mismatch")
    policy = _validate_policy(_read(package / "policy.json", None), _read(hub_root / "hub.json", {})["org_id"])
    plugin_name, plugin_version = _plugin_identity_from_zip(package / "plugin.zip")
    plugin = manifest.get("plugin", {})
    if (plugin_name != plugin.get("name") or plugin_version != plugin.get("version")
            or plugin.get("archive") != "plugin.zip"
            or _plugin_capabilities_from_zip(package / "plugin.zip") != plugin.get("capabilities")):
        raise HubError("Plugin identity does not match the pinned manifest")
    for child in package.iterdir():
        if child.name not in {"policy.json", "plugin.zip", "manifest.json"} or child.is_symlink():
            raise HubError(f"unexpected package content: {child.name}")
    return {**manifest, "policy": policy, "path": str(package)}


def resolve_policy(policy: dict, project_id: str, project_constraints: dict | None = None,
                   task_constraints: dict | None = None, defaults: dict | None = None) -> dict:
    """Resolve mandatory org policy and progressively narrower constraints."""
    project_id = _safe_id(project_id, "project ID")
    org = policy.get("organization", {})
    layers = [("organization", org), ("organization-project", policy.get("projects", {}).get(project_id, {})),
              ("project", project_constraints or {}), ("task", task_constraints or {}), ("defaults", defaults or {})]
    for name, layer in layers:
        if not isinstance(layer, dict):
            raise PolicyConflict(f"{name} policy must be an object")
        for flag in ("allow_run", "require_review"):
            if flag in layer and type(layer[flag]) is not bool:
                raise PolicyConflict(f"{name} {flag} must be a boolean")
        if "cost_currency" in layer and (not isinstance(layer["cost_currency"], str) or not layer["cost_currency"].strip()):
            raise PolicyConflict(f"{name} cost_currency must be a nonempty string")
    result = {"project_id": project_id, "required_gates": [], "sources": {}}
    gates = set()
    allow_types = None
    max_wall = None
    budget_cost = None
    currency = None
    for name, layer in layers:
        layer_gates = layer.get("required_gates", [])
        if not isinstance(layer_gates, list) or not all(isinstance(v, str) and SAFE_GATE.fullmatch(v) for v in layer_gates):
            raise PolicyConflict(f"{name} required_gates is invalid")
        gates.update(layer_gates)
        if layer_gates:
            result["sources"]["required_gates"] = name
        types = layer.get("allowed_types")
        if types is not None:
            if not isinstance(types, list) or not types or not all(isinstance(v, str) and v in {"feature", "bugfix", "refactor", "investigation"} for v in types):
                raise PolicyConflict(f"{name} allowed_types is invalid")
            next_types = set(types)
            if allow_types is not None and not next_types <= allow_types:
                raise PolicyConflict(f"{name} policy relaxes allowed_types")
            allow_types = next_types
            result["sources"]["allowed_types"] = name
        for key, var in (("max_wall_seconds", "max_wall_seconds"), ("budget_cost", "budget_cost")):
            if key in layer:
                value = layer[key]
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or value < 0 or (key == "max_wall_seconds" and value == 0)):
                    raise PolicyConflict(f"{name} {key} is invalid")
                current = max_wall if key == "max_wall_seconds" else budget_cost
                if current is not None and value > current:
                    raise PolicyConflict(f"{name} policy relaxes {key}")
                if key == "max_wall_seconds": max_wall = value
                else: budget_cost = value
                result["sources"][var] = name
        if "cost_currency" in layer:
            value = layer["cost_currency"]
            if currency is not None and value != currency:
                raise PolicyConflict(f"{name} policy conflicts on cost_currency")
            currency = value
            result["sources"]["cost_currency"] = name
        if layer.get("allow_run") is False:
            result["allow_run"] = False
            result["sources"]["allow_run"] = name
        elif "allow_run" in layer and "allow_run" not in result:
            result["allow_run"] = bool(layer["allow_run"])
            result["sources"]["allow_run"] = name
        if layer.get("require_review") is True:
            result["require_review"] = True
            result["sources"]["require_review"] = name
    result["required_gates"] = sorted(gates)
    if allow_types is not None: result["allowed_types"] = sorted(allow_types)
    if max_wall is not None: result["max_wall_seconds"] = max_wall
    if budget_cost is not None: result["budget_cost"] = budget_cost
    if currency is not None: result["cost_currency"] = currency
    result.setdefault("allow_run", True)
    result.setdefault("require_review", False)
    return result


def preflight(hub_root: Path, target: Path, version: str, project_id: str,
              controller_schema: str = "0.1.0") -> dict:
    hub_root, target = Path(hub_root).resolve(), Path(target).resolve()
    if _inside(hub_root, target):
        raise HubError("Hub store must be outside the target repository")
    for component in (target / ".harness", target / ".harness" / "hub",
                      target / ".harness" / "hub" / "generations"):
        if component.is_symlink():
            raise HubError(f"target Hub path cannot be a symbolic link: {component}")
    _safe_id(project_id, "project ID")
    package = verify_package(hub_root, version)
    if controller_schema not in package.get("controller_schemas", []):
        raise HubError(f"unsupported controller schema: {controller_schema}")
    config = _read(target / ".harness" / "config.json", None)
    if not isinstance(config, dict) or config.get("version") != controller_schema:
        raise HubError("target controller configuration schema is missing or unsupported")
    project_constraints = _read(target / ".harness" / "project-policy.json", {})
    if not isinstance(project_constraints, dict):
        raise HubError("project policy constraints must be an object")
    effective = resolve_policy(package["policy"], project_id, project_constraints)
    current = _read(target / ".harness" / "hub" / "active.json", None)
    return {"ready": True, "project_id": project_id, "target": str(target), "version": version,
            "package_digest": package["package_digest"], "effective_policy": effective,
            "current_version": current.get("version") if current else None,
            "controller_schema": controller_schema, "plugin": package["plugin"],
            "managed_launch_supported": MANAGED_POLICY_CAPABILITY in package["plugin"].get("capabilities", [])}


def _authorize(hub_root: Path, target: Path, plan: dict, operation: str,
               governance: dict | None, effect):
    if not isinstance(governance, dict):
        raise HubError("governance authorization is required")
    required = {"trust_dir", "checkpoint_path", "evidence_path", "approval_id", "target_id", "operation_id"}
    if not required <= set(governance):
        raise HubError("governance trust, checkpoint, approval, target, operation, and evidence fields are required")
    key = os.environ.get("DEVHARNESS_GOVERNANCE_KEY")
    if not key:
        raise HubError("DEVHARNESS_GOVERNANCE_KEY is required for release effects")
    actual_target_id = _sha(str(target.resolve()).encode())
    if governance["target_id"] != actual_target_id:
        raise HubError("approved target ID does not match the resolved target path")
    for key_name in ("approval_id", "operation_id"):
        _safe_id(governance[key_name], key_name)
    request = {"approval_id": governance["approval_id"],
               "org_id": _read(hub_root / "hub.json", {})["org_id"],
               "project_id": plan["project_id"], "operation": operation, "version": plan["version"],
               "cost_currency": "USD", "target_id": actual_target_id,
               "artifact_sha256": plan["package_digest"], "operation_id": governance["operation_id"],
               "budget_seconds": 0, "budget_cost": 0.0, "executor_id": f"uid:{os.geteuid()}"}
    try:
        from governance import authorize_effect
    except ImportError as exc:
        raise HubError("governance module is unavailable") from exc
    result = authorize_effect(Path(governance["trust_dir"]), Path(governance["checkpoint_path"]), request,
                             effect, key=key, evidence_path=Path(governance["evidence_path"]))
    if not isinstance(result, dict) or result.get("authorized") is not True or result.get("status") != "complete":
        raise HubError(f"governance denied {operation}: {result.get('status') if isinstance(result, dict) else 'invalid response'}")
    return result


def _record_ledger(hub_root: Path, target: Path, project_id: str, owner: str, active: dict, status: str):
    path = hub_root / "ledger.json"
    ledger = _read(path, {"projects": {}})
    ledger.setdefault("projects", {})[project_id] = {
        "target": str(target.resolve()), "version": active.get("version"),
        "package_digest": active.get("package_digest"), "controller_schema": active.get("controller_schema"),
        "generation_id": active.get("generation_id"), "target_id": target_identifier(target),
        "owner": owner, "updated_at": datetime.now(timezone.utc).isoformat(), "result": status,
    }
    _write_atomic(path, _json_bytes(ledger))


def _write_release_receipt(hub_root: Path, target: Path, active: dict, intent: dict, *,
                           status: str = "committed", recovery: dict | None = None) -> Path:
    receipt_dir = Path(hub_root) / "receipts"
    _assert_no_symlink(receipt_dir)
    receipt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt_dir.chmod(0o700)
    receipt = {"schema_version": "1.0", "operation": intent["operation"],
               "approval_id": intent["approval_id"], "operation_id": intent["operation_id"],
               "target": str(target.resolve()), "target_id": intent["target_id"],
               "project_id": active["project_id"], "version": active["version"],
               "package_digest": active["package_digest"], "generation_id": active["generation_id"],
               "install_generation": active["install_generation"], "plugin_name": active["plugin_name"],
               "plugin_version": active["plugin_version"], "controller_schema": active["controller_schema"],
               "checkpoint_path": intent["checkpoint_path"],
               "authorization_audit_count": intent["audit_count"],
               "authorization_audit_head": intent["audit_head"],
               "audit_count": intent["audit_count"], "audit_head": intent["audit_head"],
               "evidence_path": intent["evidence_path"],
               "committed_at": datetime.now(timezone.utc).isoformat(), "status": status}
    if recovery is not None:
        receipt["receipt_sha256"] = recovery["receipt_sha256"]
        receipt["recovery_sha256"] = recovery["recovery_sha256"]
        receipt["recovery_audit_count"] = recovery["audit_count"]
        receipt["recovery_audit_head"] = recovery["audit_head"]
    path = receipt_dir / f"{intent['operation_id']}.json"
    if path.exists():
        raise HubError("operation receipt already exists")
    _write_atomic(path, _json_bytes(receipt))
    path.chmod(0o600)
    return path


def _recovery_material(intent: dict, active: dict) -> tuple[dict, str]:
    result = {"operation": intent["operation"], "project_id": active["project_id"],
              "version": active["version"], "target_id": intent["target_id"],
              "artifact_sha256": active["package_digest"], "generation_id": active["generation_id"],
              "install_generation": active["install_generation"],
              "plugin_name": active["plugin_name"], "plugin_version": active["plugin_version"]}
    receipt_content = {"schema_version": "1.0", "status": "recovered",
                       "approval_id": intent["approval_id"], "operation_id": intent["operation_id"],
                       "target": intent["target"], "target_id": intent["target_id"],
                       "project_id": active["project_id"], "version": active["version"],
                       "package_digest": active["package_digest"], "generation_id": active["generation_id"],
                       "install_generation": active["install_generation"],
                       "plugin_name": active["plugin_name"], "plugin_version": active["plugin_version"]}
    receipt_sha = _sha(_canonical_json_bytes(receipt_content))
    result["receipt_sha256"] = receipt_sha
    recovery_sha = _sha(_canonical_json_bytes(result))
    return result, recovery_sha


def _record_recovered_effect(hub_root: Path, intent: dict, active: dict) -> dict:
    try:
        from governance import record_recovered_effect
    except ImportError as exc:
        raise HubError("governance recovery API is unavailable") from exc
    recovery_result, recovery_sha = _recovery_material(intent, active)
    request = {"approval_id": intent["approval_id"], "org_id": _read(Path(hub_root) / "hub.json", {})["org_id"],
               "project_id": intent["project_id"], "operation": intent["operation"],
               "version": intent["version"], "cost_currency": "USD", "target_id": intent["target_id"],
               "artifact_sha256": intent["package_digest"], "operation_id": intent["operation_id"],
               "budget_seconds": 0, "budget_cost": 0.0, "executor_id": f"uid:{os.geteuid()}"}
    result = record_recovered_effect(Path(intent["trust_dir"]), Path(intent["checkpoint_path"]),
                                     request, recovery_result,
                                     key=os.environ.get("DEVHARNESS_GOVERNANCE_KEY"))
    if not isinstance(result, dict) or result.get("recorded") is not True or result.get("status") != "recovered":
        raise HubError(f"governance recovery audit failed: {result.get('status') if isinstance(result, dict) else 'invalid result'}")
    return {"receipt_sha256": recovery_result["receipt_sha256"], "recovery_sha256": recovery_sha,
            "audit_count": result["audit_count"], "audit_head": result["audit_head"]}


def _audit_reference(context: dict) -> dict:
    try:
        from governance import _get_key, _load_and_verify
    except ImportError as exc:
        raise HubError("governance audit verifier is unavailable") from exc
    key = _get_key(os.environ.get("DEVHARNESS_GOVERNANCE_KEY"))
    checkpoint = Path(context["checkpoint_path"]).resolve()
    audit = checkpoint.with_suffix(checkpoint.suffix + ".audit.jsonl")
    state = _load_and_verify(Path(context["trust_dir"]), checkpoint, audit, key)
    return {"audit_count": state["audit_count"], "audit_head": state["audit_head"]}


def _assert_no_symlink(path: Path):
    path = Path(path).absolute()
    for current in reversed((path, *path.parents)):
        if current.is_symlink():
            raise HubError(f"symlink path is unsupported: {current}")


def _extract_plugin(archive_path: Path, plugin_dir: Path) -> dict:
    plugin_dir.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        seen = set()
        for info in entries:
            rel = PurePosixPath(info.filename)
            if rel.is_absolute() or ".." in rel.parts or "\\" in info.filename or not rel.parts:
                raise HubError(f"unsafe Plugin path: {info.filename}")
            key = rel.as_posix().rstrip("/")
            if key in seen:
                raise HubError(f"duplicate Plugin path: {key}")
            seen.add(key)
            dest = plugin_dir.joinpath(*rel.parts)
            if not _inside(dest, plugin_dir):
                raise HubError(f"Plugin path escapes managed install: {info.filename}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise HubError("Plugin archive contains a symbolic link")
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, dest.open("xb") as sink:
                shutil.copyfileobj(source, sink)
            dest.chmod(mode & 0o777 if mode & 0o777 else 0o644)
    name, version = _plugin_identity_from_dir(plugin_dir)
    return {"name": name, "version": version, "capabilities": _plugin_capabilities_from_dir(plugin_dir),
            "files": _installed_file_manifest(plugin_dir)}


def _plugin_identity_from_dir(plugin_dir: Path) -> tuple[str, str]:
    meta = _read(plugin_dir / ".claude-plugin" / "plugin.json", None)
    if not isinstance(meta, dict):
        raise HubError("installed Plugin manifest is missing")
    return _safe_id(meta.get("name"), "plugin name"), _safe_id(meta.get("version"), "plugin version")


def _plugin_capabilities_from_dir(plugin_dir: Path) -> list[str]:
    required = [plugin_dir / "controller/managed_policy.py", plugin_dir / "controller/run.py",
                plugin_dir / "controller/orchestrate.py"]
    if not all(path.is_file() and not path.is_symlink() for path in required):
        return []
    try:
        managed, run, orchestration = [path.read_text(encoding="utf-8") for path in required]
    except (OSError, UnicodeError):
        return []
    if ("load_enforced_policy" in managed and "load_enforced_policy" in run
            and "check_core" in run and "load_enforced_policy" in orchestration
            and "check_orchestration" in orchestration):
        return [MANAGED_POLICY_CAPABILITY]
    return []


def _installed_file_manifest(root: Path) -> dict[str, str]:
    manifest = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise HubError("managed Plugin tree must not contain symbolic links")
        if path.is_file():
            manifest[path.relative_to(root).as_posix()] = _sha(path.read_bytes())
    return manifest


def _archive_file_manifest(archive_path: Path) -> dict[str, str]:
    files = {}
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            files[PurePosixPath(info.filename).as_posix()] = _sha(archive.read(info))
    return files


def _verify_installed(hub_root: Path, project_id: str, install_generation: str,
                      package_digest: str, plugin_name: str, plugin_version: str,
                      plugin_archive: Path | None = None) -> Path:
    root = Path(hub_root) / "installs" / _safe_id(project_id, "project ID") / _safe_id(install_generation, "install generation")
    if not _inside(root, Path(hub_root) / "installs") or root.is_symlink():
        raise HubError("unsafe managed Plugin install path")
    manifest = _read(root / "install.json", None)
    plugin_dir = root / "plugin"
    if not isinstance(manifest, dict) or manifest.get("package_digest") != package_digest:
        raise HubError("managed install receipt does not match package digest")
    if manifest.get("files") != _installed_file_manifest(plugin_dir):
        raise HubError("managed Plugin install content digest mismatch")
    if plugin_archive is None:
        package_root = Path(hub_root) / "packages"
        for candidate in package_root.iterdir():
            candidate_manifest = _read(candidate / "manifest.json", {})
            if candidate_manifest.get("package_digest") == package_digest:
                plugin_archive = candidate / "plugin.zip"
                break
    if plugin_archive is None or _archive_file_manifest(plugin_archive) != manifest.get("files"):
        raise HubError("installed Plugin does not match the pinned ZIP contents")
    if _plugin_identity_from_dir(plugin_dir) != (plugin_name, plugin_version):
        raise HubError("managed Plugin identity mismatch")
    return plugin_dir


def _binding_payload(target: Path, active: dict) -> dict:
    hub_target = target / ".harness" / "hub"
    active_path = hub_target / "active.json"
    generation = hub_target / "generations" / active["generation_id"]
    effective_path = generation / "effective-policy.json"
    return {"schema_version": "1.0", "target": str(target.resolve()),
            "project_id": active["project_id"], "generation_id": active["generation_id"],
            "package_digest": active["package_digest"],
            "active_sha256": _sha(active_path.read_bytes()),
            "effective_sha256": _sha(effective_path.read_bytes())}


def _write_binding(hub_root: Path, target: Path, active: dict):
    binding_dir = Path(hub_root) / "bindings"
    _assert_no_symlink(binding_dir)
    binding_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    binding_dir.chmod(0o700)
    path = binding_dir / f"{active['project_id']}.json"
    _assert_no_symlink(path)
    _write_atomic(path, _json_bytes(_binding_payload(target, active)))
    path.chmod(0o600)
    return path


def _compact_active(active: dict | None) -> dict | None:
    if not active:
        return None
    keys = ("project_id", "version", "package_digest", "controller_schema", "generation_id",
            "install_generation", "plugin_name", "plugin_version", "plugin_capabilities",
            "receipt_id", "approval_id", "operation")
    return {k: active[k] for k in keys if k in active}


def _install_generation(hub_root: Path, target: Path, plan: dict, package: dict, owner: str,
                        old_active: dict | None, *, reuse_install: dict | None = None,
                        operation: str, authorization_context: dict,
                        fail_at: str | None = None) -> dict:
    hub_target = target / ".harness" / "hub"
    generation_id = uuid.uuid4().hex
    stage_generation = hub_target / "generations" / f".stage-{generation_id}"
    final_generation = hub_target / "generations" / generation_id
    install_generation = reuse_install["install_generation"] if reuse_install else generation_id
    install_root = Path(hub_root) / "installs" / plan["project_id"] / install_generation
    stage_install_root = Path(hub_root) / "install-staging" / plan["project_id"] / generation_id
    old_active_bytes = (hub_target / "active.json").read_bytes() if (hub_target / "active.json").exists() else None
    binding_path = Path(hub_root) / "bindings" / f"{plan['project_id']}.json"
    old_binding_bytes = binding_path.read_bytes() if binding_path.exists() else None
    ledger_path = Path(hub_root) / "ledger.json"
    old_ledger_bytes = ledger_path.read_bytes() if ledger_path.exists() else None
    intent_dir = Path(hub_root) / "intents"
    intent_path = intent_dir / f"{plan['project_id']}.json"
    if intent_path.exists():
        raise HubError("an unresolved authorized deployment intent exists; reconcile it first")
    receipt_path = Path(hub_root) / "receipts" / f"{authorization_context['operation_id']}.json"
    if receipt_path.exists() or receipt_path.is_symlink():
        raise HubError("operation receipt already exists")
    old_intent_bytes = None
    active = {"project_id": plan["project_id"], "version": plan["version"],
              "package_digest": package["package_digest"], "controller_schema": plan["controller_schema"],
              "generation_id": generation_id, "install_generation": install_generation,
              "plugin_name": package["plugin"]["name"], "plugin_version": package["plugin"]["version"],
              "plugin_capabilities": package["plugin"].get("capabilities", []),
              "receipt_id": authorization_context["operation_id"],
              "approval_id": authorization_context["approval_id"], "operation": operation,
              "previous": _compact_active(old_active), "deployed_at": datetime.now(timezone.utc).isoformat()}
    installed_created = False
    final_created = False
    pointer_switched = False
    try:
        _assert_no_symlink(hub_target)
        _assert_no_symlink(Path(hub_root) / "installs")
        stage_generation.mkdir(parents=True)
        shutil.copyfile(Path(package["path"]) / "policy.json", stage_generation / "policy.json")
        shutil.copyfile(Path(package["path"]) / "manifest.json", stage_generation / "manifest.json")
        _write_atomic(stage_generation / "effective-policy.json", _json_bytes(plan["effective_policy"]))
        if reuse_install is None:
            stage_install_root.mkdir(parents=True)
            plugin_dir = stage_install_root / "plugin"
            plugin_info = _extract_plugin(Path(package["path"]) / "plugin.zip", plugin_dir)
            if (plugin_info["name"], plugin_info["version"]) != (active["plugin_name"], active["plugin_version"]):
                raise HubError("Plugin changed while deploying")
            _write_atomic(stage_install_root / "install.json", _json_bytes({
                "project_id": plan["project_id"], "install_generation": install_generation,
                "package_digest": package["package_digest"], "plugin_name": plugin_info["name"],
                "plugin_version": plugin_info["version"], "files": plugin_info["files"]}))
            if fail_at == "after_stage":
                raise OSError("simulated interruption before pointer switch")
            install_root.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage_install_root, install_root)
            installed_created = True
        else:
            _verify_installed(hub_root, plan["project_id"], install_generation,
                              package["package_digest"], active["plugin_name"], active["plugin_version"],
                              Path(package["path"]) / "plugin.zip")
        intent = {"schema_version": "1.0", "target": str(target.resolve()),
                  "target_id": target_identifier(target), "project_id": plan["project_id"],
                  "generation_id": generation_id, "version": plan["version"],
                  "package_digest": package["package_digest"], "operation": operation,
                  "approval_id": authorization_context["approval_id"],
                  "operation_id": authorization_context["operation_id"],
                  "trust_dir": str(Path(authorization_context["trust_dir"]).resolve()),
                  "checkpoint_path": str(Path(authorization_context["checkpoint_path"]).resolve()),
                  "evidence_path": str(Path(authorization_context["evidence_path"]).resolve()),
                  **_audit_reference(authorization_context),
                  "written_at": datetime.now(timezone.utc).isoformat()}
        _assert_no_symlink(intent_dir)
        intent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        intent_dir.chmod(0o700)
        _write_atomic(intent_path, _json_bytes(intent))
        intent_path.chmod(0o600)
        os.replace(stage_generation, final_generation)
        final_created = True
        _write_atomic(hub_target / "active.json", _json_bytes(active))
        pointer_switched = True
        if fail_at == "crash_after_switch":
            raise SystemExit("simulated process interruption after active pointer switch")
        if fail_at == "after_switch":
            raise OSError("simulated interruption after pointer switch")
        _write_release_receipt(hub_root, target, active, intent)
        _write_binding(hub_root, target, active)
        _record_ledger(hub_root, target, plan["project_id"], owner, active, "deployed")
        intent_path.unlink(missing_ok=True)
    except Exception as exc:
        if pointer_switched:
            if old_active_bytes is None:
                (hub_target / "active.json").unlink(missing_ok=True)
            else:
                _write_atomic(hub_target / "active.json", old_active_bytes)
        if old_binding_bytes is None:
            binding_path.unlink(missing_ok=True)
        else:
            _write_atomic(binding_path, old_binding_bytes)
            binding_path.chmod(0o600)
        if old_ledger_bytes is None:
            ledger_path.unlink(missing_ok=True)
        else:
            _write_atomic(ledger_path, old_ledger_bytes)
        if old_intent_bytes is None:
            intent_path.unlink(missing_ok=True)
        else:
            _write_atomic(intent_path, old_intent_bytes)
            intent_path.chmod(0o600)
        receipt_path.unlink(missing_ok=True)
        shutil.rmtree(stage_generation, ignore_errors=True)
        shutil.rmtree(stage_install_root, ignore_errors=True)
        if final_created:
            shutil.rmtree(final_generation, ignore_errors=True)
        if installed_created:
            shutil.rmtree(install_root, ignore_errors=True)
        raise HubError(f"deployment failed; active version restored: {exc}") from exc
    return active


def _governed_switch(hub_root: Path, target: Path, plan: dict, package: dict, owner: str,
                     operation: str, governance: dict | None, *, reuse_install=None, fail_at=None) -> tuple[dict, dict]:
    hub_target = target / ".harness" / "hub"
    old_active = _read(hub_target / "active.json", None)
    committed = []
    def effect():
        active = _install_generation(hub_root, target, plan, package, owner, old_active,
                                     reuse_install=reuse_install, operation=operation,
                                     authorization_context=governance or {}, fail_at=fail_at)
        committed.append(active)
    authorization = _authorize(hub_root, target, plan, operation, governance, effect)
    if not committed:
        raise HubError("governed effect completed without an active release")
    return committed[0], authorization


def deploy(hub_root: Path, target: Path, version: str, project_id: str, owner: str,
           *, governance: dict | None = None, fail_at: str | None = None) -> dict:
    with _hub_lock(hub_root):
        return _deploy_unlocked(hub_root, target, version, project_id, owner,
                                governance=governance, fail_at=fail_at)


def _deploy_unlocked(hub_root: Path, target: Path, version: str, project_id: str, owner: str,
                     *, governance: dict | None = None, fail_at: str | None = None) -> dict:
    raw_target = Path(target)
    if raw_target.is_symlink():
        raise HubError("target repository cannot be a symbolic link")
    hub_root, target = Path(hub_root).resolve(), raw_target.resolve()
    _assert_no_symlink(target)
    owner = owner.strip() if isinstance(owner, str) else ""
    if not owner:
        raise HubError("responsible owner is required for the application ledger")
    plan = preflight(hub_root, target, version, project_id)
    package = verify_package(hub_root, version)
    active, authorization = _governed_switch(hub_root, target, plan, package, owner,
                                             "hub_deploy", governance, fail_at=fail_at)
    plugin_dir = _verify_installed(hub_root, project_id, active["install_generation"],
                                   active["package_digest"], active["plugin_name"], active["plugin_version"],
                                   Path(package["path"]) / "plugin.zip")
    status = "deployed" if MANAGED_POLICY_CAPABILITY in package["plugin"].get("capabilities", []) else "deployed_inert"
    return {"status": status, "managed_launch_supported": status == "deployed",
            "version": version, "package_digest": package["package_digest"],
            "generation_id": active["generation_id"], "plugin_dir": str(plugin_dir),
            "plugin_name": active["plugin_name"], "plugin_version": active["plugin_version"],
            "receipt": str(Path(hub_root) / "receipts" / f"{active['receipt_id']}.json"),
            "authorization": authorization.get("status")}


def rollback(hub_root: Path, target: Path, project_id: str, owner: str,
             *, governance: dict | None = None, fail_at: str | None = None) -> dict:
    with _hub_lock(hub_root):
        return _rollback_unlocked(hub_root, target, project_id, owner,
                                  governance=governance, fail_at=fail_at)


def _rollback_unlocked(hub_root: Path, target: Path, project_id: str, owner: str,
                       *, governance: dict | None = None, fail_at: str | None = None) -> dict:
    raw_target = Path(target)
    if raw_target.is_symlink():
        raise HubError("target repository cannot be a symbolic link")
    hub_root, target = Path(hub_root).resolve(), raw_target.resolve()
    _assert_no_symlink(target)
    active_path = target / ".harness" / "hub" / "active.json"
    current = _read(active_path, None)
    if not isinstance(current, dict) or not isinstance(current.get("previous"), dict):
        raise HubError("no previous Hub deployment is available")
    previous = current["previous"]
    plan = preflight(hub_root, target, previous["version"], project_id, previous.get("controller_schema", "0.1.0"))
    package = verify_package(hub_root, previous["version"])
    if package["package_digest"] != previous["package_digest"]:
        raise HubError("previous package digest no longer matches the deployment receipt")
    _verify_installed(hub_root, project_id, previous["install_generation"],
                      previous["package_digest"], previous["plugin_name"], previous["plugin_version"],
                      Path(package["path"]) / "plugin.zip")
    active, authorization = _governed_switch(hub_root, target, plan, package, owner, "hub_rollback",
                                             governance, reuse_install=previous, fail_at=fail_at)
    plugin_dir = _verify_installed(hub_root, project_id, active["install_generation"],
                                   active["package_digest"], active["plugin_name"], active["plugin_version"],
                                   Path(package["path"]) / "plugin.zip")
    status = "rolled_back" if MANAGED_POLICY_CAPABILITY in package["plugin"].get("capabilities", []) else "rolled_back_inert"
    return {"status": status, "from_version": current["version"], "to_version": previous["version"],
            "package_digest": package["package_digest"], "plugin_dir": str(plugin_dir),
            "generation_id": active["generation_id"],
            "receipt": str(Path(hub_root) / "receipts" / f"{active['receipt_id']}.json"),
            "authorization": authorization.get("status")}


def load_active_policy(target: Path, project_id: str) -> dict:
    target = Path(target).resolve()
    hub_target = target / ".harness" / "hub"
    active = _read(hub_target / "active.json", None)
    if not isinstance(active, dict):
        raise HubError("no active Hub policy is deployed")
    generation_id = _safe_id(active.get("generation_id"), "generation ID")
    generation = hub_target / "generations" / generation_id
    if not _inside(generation, hub_target / "generations"):
        raise HubError("unsafe active generation path")
    manifest = _read(generation / "manifest.json", None)
    policy = _read(generation / "policy.json", None)
    if not isinstance(manifest, dict) or not isinstance(policy, dict):
        raise HubError("active generation is incomplete")
    policy_bytes = (generation / "policy.json").read_bytes()
    if _sha(policy_bytes) != manifest.get("files", {}).get("policy.json"):
        raise HubError("active policy digest mismatch")
    expected = _sha(_json_bytes({"version": active["version"], "files": manifest["files"],
                                 "policy_schema": manifest["policy_schema"],
                                 "controller_schemas": manifest["controller_schemas"],
                                 "plugin": manifest.get("plugin")}))
    if expected != active.get("package_digest") or expected != manifest.get("package_digest"):
        raise HubError("active package digest mismatch")
    constraints = _read(target / ".harness" / "project-policy.json", {})
    effective = resolve_policy(policy, project_id, constraints)
    stored_effective = _read(generation / "effective-policy.json", None)
    if stored_effective != effective or active.get("project_id") != project_id:
        raise HubError("active effective policy does not match deployed project constraints")
    return effective


def target_identifier(target: Path) -> str:
    return _sha(str(Path(target).resolve()).encode())


def load_active_release(hub_root: Path, target: Path, project_id: str) -> dict:
    target = Path(target).resolve()
    active = _read(target / ".harness" / "hub" / "active.json", None)
    if not isinstance(active, dict) or active.get("project_id") != project_id:
        raise HubError("no active release for this project")
    package = verify_package(hub_root, active["version"])
    if package["package_digest"] != active.get("package_digest"):
        raise HubError("active package no longer matches Hub package")
    if (active.get("plugin_capabilities") != package["plugin"].get("capabilities", [])
            or MANAGED_POLICY_CAPABILITY not in package["plugin"].get("capabilities", [])):
        raise HubError("active Plugin lacks managed-policy support; release is preserved as inert only")
    if not _receipt_matches(hub_root, target, active):
        raise HubError("active release receipt is missing or mismatched")
    policy = load_active_policy(target, project_id)
    plugin_dir = _verify_installed(hub_root, project_id, active["install_generation"],
                                   active["package_digest"], active["plugin_name"], active["plugin_version"])
    binding_path = Path(hub_root) / "bindings" / f"{project_id}.json"
    binding_dir = binding_path.parent
    if (binding_path.is_symlink() or not binding_path.is_file() or binding_dir.is_symlink()
            or binding_dir.stat().st_uid != os.geteuid() or binding_dir.stat().st_mode & 0o077
            or binding_path.stat().st_uid != os.geteuid() or binding_path.stat().st_mode & 0o077
            or _read(binding_path, None) != _binding_payload(target, active)):
        raise HubError("protected managed binding is missing or mismatched")
    return {"active": active, "effective_policy": policy, "plugin_dir": str(plugin_dir),
            "launch_command": ["claude", "--plugin-dir", str(plugin_dir)],
            "launch_env": {"DEVHARNESS_MANAGED_POLICY_BINDING": str(binding_path.resolve()),
                           "PYTHONDONTWRITEBYTECODE": "1"}}


def exec_managed(hub_root: Path, target: Path, project_id: str, args: list[str]):
    release = load_active_release(hub_root, target, project_id)
    command = ["claude", "--plugin-dir", release["plugin_dir"], *args]
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("DEVHARNESS_GOVERNANCE_") or key.startswith("DEVHARNESS_RELEASE_"):
            env.pop(key, None)
    env.update(release["launch_env"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    os.execvpe(command[0], command, env)


def _receipt_matches(hub_root: Path, target: Path, active: dict) -> bool:
    try:
        receipt_id = _safe_id(active.get("receipt_id"), "release receipt ID")
        path = Path(hub_root) / "receipts" / f"{receipt_id}.json"
        if path.is_symlink():
            return False
        receipt = _read(path, None)
        if not isinstance(receipt, dict) or receipt.get("status") not in {"committed", "recovered"}:
            return False
        if receipt.get("status") == "recovered" and (
            not isinstance(receipt.get("receipt_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["receipt_sha256"])
            or not isinstance(receipt.get("recovery_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["recovery_sha256"])
        ):
            return False
        return (receipt.get("operation") == active.get("operation")
                and receipt.get("operation_id") == receipt_id
                and receipt.get("project_id") == active.get("project_id")
                and receipt.get("generation_id") == active.get("generation_id")
                and receipt.get("package_digest") == active.get("package_digest")
                and receipt.get("target_id") == target_identifier(target))
    except (HubError, OSError, KeyError, ValueError):
        return False


def reconcile(hub_root: Path, projects: Mapping[str, tuple[Path, str]]) -> dict:
    with _hub_lock(hub_root):
        return _reconcile_unlocked(hub_root, projects)


def _reconcile_unlocked(hub_root: Path, projects: Mapping[str, tuple[Path, str]]) -> dict:
    """Recover only from a matching protected binding or audited durable intent."""
    hub_root = Path(hub_root).resolve()
    ledger = _read(hub_root / "ledger.json", {"projects": {}})
    results = {}
    for project_id, (target_path, owner) in projects.items():
        raw_target = Path(target_path)
        try:
            if raw_target.is_symlink():
                raise HubError("target repository cannot be a symbolic link")
            target = raw_target.resolve()
            _assert_no_symlink(target)
        except HubError as exc:
            results[project_id] = f"blocked: {exc}"
            continue
        active = _read(target / ".harness" / "hub" / "active.json", None)
        if not isinstance(active, dict):
            results[project_id] = "no active deployment"
            continue
        try:
            if active.get("project_id") != project_id:
                raise HubError("active project ID mismatch")
            package = verify_package(hub_root, active["version"])
            if package["package_digest"] != active.get("package_digest"):
                raise HubError("active package digest mismatch")
            load_active_policy(target, project_id)
            _verify_installed(hub_root, project_id, active["install_generation"],
                              active["package_digest"], active["plugin_name"], active["plugin_version"],
                              Path(package["path"]) / "plugin.zip")
            expected_binding = _binding_payload(target, active)
            binding_path = hub_root / "bindings" / f"{project_id}.json"
            binding_matches = False
            if binding_path.is_file() and not binding_path.is_symlink():
                info = binding_path.stat()
                if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise HubError("binding is not protected by the Hub operator")
                binding_matches = _read(binding_path, None) == expected_binding
            intent_path = hub_root / "intents" / f"{project_id}.json"
            intent = _read(intent_path, None)
            ledger_row = ledger.get("projects", {}).get(project_id, {})
            ledger_matches = (ledger_row.get("generation_id") == active.get("generation_id")
                              and ledger_row.get("package_digest") == active.get("package_digest")
                              and ledger_row.get("target_id") == target_identifier(target)
                              and ledger_row.get("target") == str(target.resolve()))
            intent_matches = isinstance(intent, dict) and _authorized_intent(hub_root, intent, target, active)
            if binding_matches:
                if not _receipt_matches(hub_root, target, active):
                    if not intent_matches:
                        results[project_id] = "blocked: protected binding has no matching release receipt"
                        continue
                    recovery = _record_recovered_effect(hub_root, intent, active)
                    _write_release_receipt(hub_root, target, active, intent,
                                           status="recovered", recovery=recovery)
                elif intent_matches:
                    recovery = _record_recovered_effect(hub_root, intent, active)
                    receipt_path = hub_root / "receipts" / f"{intent['operation_id']}.json"
                    if not receipt_path.exists():
                        _write_release_receipt(hub_root, target, active, intent,
                                               status="recovered", recovery=recovery)
                    intent_path.unlink(missing_ok=True)
                elif intent_path.exists() and ledger_matches:
                    # A complete receipt + protected binding/ledger is the terminal record.
                    intent_path.unlink(missing_ok=True)
                if not ledger_matches:
                    _record_ledger(hub_root, target, project_id, owner, active, "reconciled")
                results[project_id] = active["version"]
                continue
            else:
                if not intent_matches:
                    results[project_id] = "blocked: active pointer lacks matching binding, ledger, or authorized recovery intent"
                    continue
                recovery = _record_recovered_effect(hub_root, intent, active)
                receipt_path = hub_root / "receipts" / f"{intent['operation_id']}.json"
                if not _receipt_matches(hub_root, target, active):
                    _write_release_receipt(hub_root, target, active, intent,
                                           status="recovered", recovery=recovery)
                _write_binding(hub_root, target, active)
                _record_ledger(hub_root, target, project_id, owner, active, "recovered")
                intent_path.unlink(missing_ok=True)
                results[project_id] = {"status": "recovered", "version": active["version"],
                                       "receipt": str(receipt_path)}
                continue
        except (HubError, OSError, KeyError, ValueError) as exc:
            results[project_id] = f"blocked: {exc}"
    return results


def _authorized_intent(hub_root: Path, intent: dict, target: Path, active: dict) -> bool:
    if (intent.get("target") != str(target.resolve()) or intent.get("target_id") != target_identifier(target)
            or intent.get("project_id") != active.get("project_id")
            or intent.get("generation_id") != active.get("generation_id")
            or intent.get("version") != active.get("version")
            or intent.get("package_digest") != active.get("package_digest")
            or intent.get("operation") not in {"hub_deploy", "hub_rollback"}
            or intent.get("approval_id") != active.get("approval_id")
            or intent.get("operation_id") != active.get("receipt_id")):
        return False
    try:
        from governance import _get_key, _load_and_verify
        key = _get_key(os.environ.get("DEVHARNESS_GOVERNANCE_KEY"))
        checkpoint = Path(intent["checkpoint_path"]).resolve()
        trust = Path(intent["trust_dir"]).resolve()
        audit = checkpoint.with_suffix(checkpoint.suffix + ".audit.jsonl")
        _load_and_verify(trust, checkpoint, audit, key)
        rows = [json.loads(line) for line in audit.read_text().splitlines()]
        index = intent["audit_count"] - 1
        if not isinstance(index, int) or index < 0 or index >= len(rows):
            return False
        row = rows[index]
        event = row.get("event", {})
        scope = event.get("scope", {})
        authorized = (row.get("seq") == intent["audit_count"] and row.get("mac") == intent.get("audit_head")
                      and event.get("action") == "pre_effect" and event.get("status") == "authorized"
                      and event.get("approval_id") == intent["approval_id"]
                      and event.get("operation_id") == intent["operation_id"]
                      and scope.get("operation") == intent["operation"]
                      and scope.get("project_id") == intent["project_id"]
                      and scope.get("version") == intent["version"]
                      and scope.get("target_id") == intent["target_id"]
                      and scope.get("artifact_sha256") == intent["package_digest"])
        if not authorized:
            return False
        terminal = [r.get("event", {}) for r in rows
                    if r.get("event", {}).get("action") == "effect_result"
                    and r.get("event", {}).get("operation_id") == intent["operation_id"]]
        if not terminal:
            return True
        _, expected_recovery_sha = _recovery_material(intent, active)
        return (len(terminal) == 1 and terminal[0].get("status") == "recovered"
                and terminal[0].get("approval_id") == intent["approval_id"]
                and terminal[0].get("recovery_sha256") == expected_recovery_sha)
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Local DevHarness release Hub")
    parser.add_argument("--hub", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init"); init.add_argument("org_id")
    build = sub.add_parser("build-plugin"); build.add_argument("source", type=Path); build.add_argument("output", type=Path)
    publish = sub.add_parser("publish"); publish.add_argument("version"); publish.add_argument("policy", type=Path); publish.add_argument("--plugin-zip", type=Path, required=True)
    target_id = sub.add_parser("target-id"); target_id.add_argument("target", type=Path)
    check = sub.add_parser("preflight"); check.add_argument("target", type=Path); check.add_argument("version"); check.add_argument("project_id")
    deploy_args = sub.add_parser("deploy"); deploy_args.add_argument("target", type=Path); deploy_args.add_argument("version"); deploy_args.add_argument("project_id"); deploy_args.add_argument("owner")
    rollback_args = sub.add_parser("rollback"); rollback_args.add_argument("target", type=Path); rollback_args.add_argument("project_id"); rollback_args.add_argument("owner")
    launch = sub.add_parser("launch"); launch.add_argument("target", type=Path); launch.add_argument("project_id")
    managed = sub.add_parser("run-managed"); managed.add_argument("target", type=Path); managed.add_argument("project_id"); managed.add_argument("claude_args", nargs=argparse.REMAINDER)
    recover = sub.add_parser("reconcile"); recover.add_argument("target", type=Path); recover.add_argument("project_id"); recover.add_argument("owner")
    for operation_parser in (deploy_args, rollback_args):
        operation_parser.add_argument("--approval-id", required=True)
        operation_parser.add_argument("--target-id", required=True)
        operation_parser.add_argument("--operation-id", required=True)
        operation_parser.add_argument("--trust-dir", type=Path, required=True)
        operation_parser.add_argument("--checkpoint", type=Path, required=True)
        operation_parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args(argv)
    def governance_context():
        return {"approval_id": args.approval_id, "target_id": args.target_id,
                "operation_id": args.operation_id, "trust_dir": args.trust_dir,
                "checkpoint_path": args.checkpoint, "evidence_path": args.evidence}
    try:
        if args.command == "init": result = init_hub(args.hub, args.org_id)
        elif args.command == "build-plugin": result = build_plugin_zip(args.source, args.output)
        elif args.command == "publish": result = publish_release(args.hub, args.version, _read(args.policy), args.plugin_zip)
        elif args.command == "verify": result = verify_package(args.hub, args.version)
        elif args.command == "target-id": result = {"target": str(args.target.resolve()), "target_id": target_identifier(args.target)}
        elif args.command == "preflight": result = preflight(args.hub, args.target, args.version, args.project_id)
        elif args.command == "deploy": result = deploy(args.hub, args.target, args.version, args.project_id, args.owner, governance=governance_context())
        elif args.command == "rollback": result = rollback(args.hub, args.target, args.project_id, args.owner, governance=governance_context())
        elif args.command == "reconcile": result = reconcile(args.hub, {args.project_id: (args.target, args.owner)})
        elif args.command == "run-managed":
            claude_args = args.claude_args[1:] if args.claude_args[:1] == ["--"] else args.claude_args
            exec_managed(args.hub, args.target, args.project_id, claude_args)
            return 0
        else: result = load_active_release(args.hub, args.target, args.project_id)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except (HubError, OSError, KeyError) as exc:
        print(f"Hub error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
