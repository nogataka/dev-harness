"""Local fail-closed authorization for internal release effects.

This is a local integrity and workflow gate. It is not a production identity
provider, tamper-proof audit service, operating-system sandbox, or remote auth.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
import stat
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


class GovernanceError(ValueError):
    pass


SCOPE_FIELDS = ("org_id", "project_id", "operation", "version", "cost_currency", "target_id", "artifact_sha256", "operation_id")
NUMERIC_FIELDS = ("budget_seconds", "budget_cost")
OPAQUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
SHA256 = re.compile(r"^[a-f0-9]{64}$")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _finite(value):
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _get_key(key=None):
    if key is None:
        key = os.environ.get("DEVHARNESS_GOVERNANCE_KEY")
    if isinstance(key, str):
        key = key.encode("utf-8")
    if not isinstance(key, bytes) or len(key) < 32:
        raise GovernanceError("governance integrity key unavailable")
    return key


def _approval_owner(path):
    info = Path(path).stat()
    return info.st_uid, info.st_mode


def _trust_file_owner(path):
    return Path(path).stat().st_uid


def _approvals_dir_owner(path):
    return Path(path).stat().st_uid


def _read_regular_nofollow(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise GovernanceError("trusted entry is not a regular file")
        return source.read(), info


def _trust_snapshot(root):
    raw_root = Path(root)
    if raw_root.is_symlink():
        raise GovernanceError("trust directory cannot be a symbolic link")
    root = raw_root.resolve()
    h = hashlib.sha256()
    if not root.is_dir() or root.is_symlink():
        raise GovernanceError("trust directory unavailable")
    root_stat = root.stat()
    if root_stat.st_uid != os.geteuid() or root_stat.st_mode & 0o022:
        raise GovernanceError("trust directory must be owned by the current OS user and not group/world writable")
    try:
        policy_bytes, policy_stat = _read_regular_nofollow(root / "policy.json")
        if policy_stat.st_uid != os.geteuid() or policy_stat.st_mode & 0o022:
            raise GovernanceError("policy must be owned by the current OS user and not group/world writable")
        policy = json.loads(policy_bytes)
        approver_uid = policy.get("authorized_approver_uid")
        approvals_dir = root / "approvals"
        if approvals_dir.is_symlink():
            raise GovernanceError("approvals directory cannot be a symbolic link")
        approvals_owner, approvals_mode = _approvals_dir_owner(approvals_dir), approvals_dir.stat().st_mode
    except (OSError, ValueError, TypeError) as exc:
        raise GovernanceError("policy or approver directory unavailable") from exc
    if not isinstance(approver_uid, int) or isinstance(approver_uid, bool) or approver_uid == os.geteuid() or approvals_owner != approver_uid or approvals_mode & 0o022:
        raise GovernanceError("approvals directory must be protected by the distinct authorized approver")
    files, owners, modes = {}, {}, {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise GovernanceError("trust directory contains a symbolic link")
        if path.is_dir():
            continue
        rel = path.relative_to(root).as_posix()
        data, file_stat = _read_regular_nofollow(path)
        owner = file_stat.st_uid
        expected_owner = approver_uid if rel.startswith("approvals/") else os.geteuid()
        if owner != expected_owner or file_stat.st_mode & 0o022:
            raise GovernanceError("trust files must be owned by the trusted policy or approval operator and not group/world writable")
        h.update(rel.encode() + b"\0" + data + b"\0")
        files[rel] = data
        owners[rel] = owner
        modes[rel] = file_stat.st_mode
    if files.get("policy.json") != policy_bytes:
        raise GovernanceError("policy changed while trust snapshot was being read")
    return {"sha256": h.hexdigest(), "files": files, "owners": owners, "modes": modes}


def _trust_digest(root):
    return _trust_snapshot(root)["sha256"]


def _audit_hash(key, seq, previous, event):
    return hmac.new(key, _canonical({"seq": seq, "previous": previous, "event": event}), hashlib.sha256).hexdigest()


def _checkpoint_mac(key, data):
    clean = {k: v for k, v in data.items() if k != "mac"}
    return hmac.new(key, _canonical(clean), hashlib.sha256).hexdigest()


def _atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".governance-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def bootstrap_checkpoint(trust_dir, checkpoint_path, *, key=None, operator_id):
    """Operator bootstrap; checkpoint path must be stored separately from trust data."""
    key = _get_key(key)
    if not isinstance(operator_id, str) or not OPAQUE.fullmatch(operator_id):
        raise GovernanceError("bootstrap operator identity required")
    raw_root, raw_checkpoint = Path(trust_dir), Path(checkpoint_path)
    if raw_root.is_symlink() or raw_checkpoint.is_symlink():
        raise GovernanceError("trust directory or checkpoint cannot be a symbolic link")
    root, checkpoint = raw_root.resolve(), raw_checkpoint.resolve()
    if checkpoint == root or root in checkpoint.parents:
        raise GovernanceError("checkpoint must be outside the trust directory")
    if checkpoint.exists():
        raise GovernanceError("checkpoint already exists")
    parent_stat = checkpoint.parent.stat()
    if parent_stat.st_uid != os.geteuid() or parent_stat.st_mode & 0o022:
        raise GovernanceError("checkpoint directory must be owned by the current OS user and not group/world writable")
    audit = checkpoint.with_suffix(checkpoint.suffix + ".audit.jsonl")
    if audit.exists() or audit.is_symlink():
        raise GovernanceError("audit log already exists")
    event = {"action": "bootstrap", "operator_id": operator_id, "operator_uid": os.geteuid(), "trust_sha256": _trust_digest(root)}
    entry = {"seq": 1, "previous": "0" * 64, "event": event}
    entry["mac"] = _audit_hash(key, 1, entry["previous"], event)
    _atomic_write(audit, _canonical(entry) + b"\n")
    state = {"schema_version": 1, "operator_id": operator_id, "operator_uid": os.geteuid(), "trust_sha256": event["trust_sha256"], "audit_count": 1, "audit_head": entry["mac"]}
    state["mac"] = _checkpoint_mac(key, state)
    _atomic_write(checkpoint, _canonical(state) + b"\n")
    return {"status": "checkpointed", "trust_sha256": event["trust_sha256"], "audit_count": 1}


def _load_and_verify(trust_dir, checkpoint, audit, key, *, check_trust=True):
    try:
        state = json.loads(checkpoint.read_text())
        parent_stat = checkpoint.parent.stat()
        if (parent_stat.st_uid != os.geteuid() or parent_stat.st_mode & 0o022 or
            checkpoint.stat().st_uid != os.geteuid() or checkpoint.stat().st_mode & 0o022 or
            audit.stat().st_uid != os.geteuid() or audit.stat().st_mode & 0o022):
            raise GovernanceError("checkpoint and audit must be owned by the current OS user and not group/world writable")
        if state.get("schema_version") != 1 or not hmac.compare_digest(state.get("mac", ""), _checkpoint_mac(key, state)):
            raise GovernanceError("checkpoint integrity failure")
        if check_trust and state.get("trust_sha256") != _trust_digest(trust_dir):
            raise GovernanceError("trusted policy or approval changed after checkpoint")
        raw = audit.read_bytes().splitlines()
        if len(raw) != state.get("audit_count"):
            raise GovernanceError("audit truncation or extension detected")
        previous = "0" * 64
        for seq, line in enumerate(raw, 1):
            row = json.loads(line)
            if row.get("seq") != seq or row.get("previous") != previous or not hmac.compare_digest(row.get("mac", ""), _audit_hash(key, seq, previous, row.get("event"))):
                raise GovernanceError("audit modification detected")
            previous = row["mac"]
        if previous != state.get("audit_head"):
            raise GovernanceError("audit checkpoint mismatch")
        return state
    except GovernanceError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise GovernanceError("governance state unavailable or malformed") from exc


def refresh_checkpoint(trust_dir, checkpoint_path, *, key=None, operator_id, reason):
    """Explicit local operator refresh after a reviewed trust/revocation change."""
    key = _get_key(key)
    if not isinstance(operator_id, str) or not OPAQUE.fullmatch(operator_id) or not isinstance(reason, str) or not reason.strip():
        raise GovernanceError("operator identity and refresh reason are required")
    raw_root, raw_checkpoint = Path(trust_dir), Path(checkpoint_path)
    if raw_root.is_symlink() or raw_checkpoint.is_symlink():
        raise GovernanceError("trust directory or checkpoint cannot be a symbolic link")
    root, checkpoint = raw_root.resolve(), raw_checkpoint.resolve()
    if checkpoint == root or root in checkpoint.parents:
        raise GovernanceError("checkpoint must remain outside trust data")
    parent_stat = checkpoint.parent.stat()
    if parent_stat.st_uid != os.geteuid() or parent_stat.st_mode & 0o022:
        raise GovernanceError("checkpoint directory must be owned by the current OS user and not group/world writable")
    audit = checkpoint.with_suffix(checkpoint.suffix + ".audit.jsonl")
    lock_path = checkpoint.with_suffix(checkpoint.suffix + ".lock")
    if lock_path.is_symlink() or audit.is_symlink():
        raise GovernanceError("lock or audit file cannot be a symbolic link")
    with lock_path.open("a+b") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = _load_and_verify(root, checkpoint, audit, key, check_trust=False)
        if state.get("operator_id") != operator_id or state.get("operator_uid") != os.geteuid():
            raise GovernanceError("only the checkpoint operator may refresh trust data")
        new_hash = _trust_digest(root)
        state = _append_event(audit, checkpoint, key, state, {"action": "trust_refresh", "operator_id": operator_id, "operator_uid": os.geteuid(), "reason_sha256": hashlib.sha256(reason.encode()).hexdigest(), "trust_sha256": new_hash})
        state["trust_sha256"] = new_hash
        state["mac"] = _checkpoint_mac(key, state)
        _atomic_write(checkpoint, _canonical(state) + b"\n")
    return {"status": "checkpoint_refreshed", "trust_sha256": new_hash, "audit_count": state["audit_count"]}


def _append_event(audit, checkpoint, key, state, event):
    seq = state["audit_count"] + 1
    row = {"seq": seq, "previous": state["audit_head"], "event": event}
    row["mac"] = _audit_hash(key, seq, state["audit_head"], row["event"])
    with Path(audit).open("ab") as out:
        out.write(_canonical(row) + b"\n")
        out.flush()
        os.fsync(out.fileno())
    updated = dict(state, audit_count=seq, audit_head=row["mac"])
    updated["mac"] = _checkpoint_mac(key, updated)
    _atomic_write(checkpoint, _canonical(updated) + b"\n")
    return updated


def _parse_time(value):
    if not isinstance(value, str):
        raise GovernanceError("expiry missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except ValueError as exc:
        raise GovernanceError("expiry malformed") from exc


def _decision(root, request, evidence_path, *, snapshot=None, evidence_bytes=None):
    try:
        policy_bytes = snapshot["files"]["policy.json"] if snapshot is not None else (root / "policy.json").read_bytes()
        policy = json.loads(policy_bytes)
        approval_id = request.get("approval_id")
        rel = PurePosixPath(str(approval_id))
        if not isinstance(approval_id, str) or not OPAQUE.fullmatch(approval_id) or rel.is_absolute() or ".." in rel.parts or "/" in approval_id or "\\" in approval_id:
            return False, "approval_id invalid"
        approval_rel = f"approvals/{approval_id}.json"
        approval_bytes = snapshot["files"][approval_rel] if snapshot is not None else (root / approval_rel).read_bytes()
        approval = json.loads(approval_bytes)
    except (OSError, ValueError, TypeError, AttributeError):
        return False, "policy or approval unavailable"
    now = datetime.now(timezone.utc)
    revoked_ids = policy.get("revoked_approval_ids")
    if (policy.get("schema_version") != 1 or type(policy.get("revoked")) is not bool or
        not isinstance(revoked_ids, list) or any(not isinstance(item, str) for item in revoked_ids) or
        policy.get("revoked") or approval_id in revoked_ids):
        return False, "policy or approval revoked"
    executor_uid = os.geteuid()
    approver = approval.get("approved_by")
    try:
        if snapshot is not None:
            approval_uid, approval_mode = snapshot["owners"][approval_rel], snapshot["modes"][approval_rel]
        else:
            approval_uid, approval_mode = _approval_owner(root / "approvals" / f"{approval_id}.json")
    except OSError:
        return False, "approval owner unavailable"
    if (policy.get("executor_uid") != executor_uid or policy.get("executor_id") != f"uid:{executor_uid}" or
        policy.get("authorized_approver_uid") != approval_uid or
        approver != policy.get("approver_id") or not isinstance(approver, str) or
        approval.get("approver_uid") != approval_uid or approval_uid == executor_uid or approval_mode & 0o022):
        return False, "executor and approver identities are invalid or not distinct"
    if _parse_time(policy.get("expires_at")) <= now or _parse_time(approval.get("expires_at")) <= now:
        return False, "authorization expired"
    if approval.get("approval_id") != approval_id or policy.get("org_id") != approval.get("org_id") or policy.get("project_id") != approval.get("project_id"):
        return False, "approval identity or scope mismatch"
    for key in SCOPE_FIELDS:
        value = request.get(key)
        if not isinstance(value, str) or not OPAQUE.fullmatch(value) or value != approval.get(key) or key not in ("operation", "target_id", "artifact_sha256", "operation_id") and value != policy.get(key):
            return False, f"scope mismatch: {key}"
    if not SHA256.fullmatch(request["artifact_sha256"]) or request["target_id"] not in policy.get("allowed_targets", []) or request["artifact_sha256"] not in policy.get("allowed_artifact_sha256s", []):
        return False, "target or artifact digest is not allowed"
    if request.get("operation") not in policy.get("allowed_operations", []):
        return False, "operation not allowed"
    for key in NUMERIC_FIELDS:
        value = request.get(key)
        policy_cap, approval_cap = policy.get(f"max_{key}"), approval.get(key)
        if (not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0 or
            not isinstance(policy_cap, (int, float)) or isinstance(policy_cap, bool) or not _finite(policy_cap) or
            not isinstance(approval_cap, (int, float)) or isinstance(approval_cap, bool) or not _finite(approval_cap) or
            value > policy_cap or value > approval_cap):
            return False, f"budget exceeds approval: {key}"
    if evidence_path is None:
        return False, "external evidence is required"
    try:
        evidence = Path(evidence_path)
        if evidence.is_symlink() or not evidence.is_file():
            return False, "external evidence unavailable"
        resolved = evidence.resolve()
        if resolved == root or root in resolved.parents:
            return False, "evidence must be stored outside the trust directory"
        if evidence_bytes is None:
            evidence_bytes, info = _read_regular_nofollow(evidence)
            if info.st_mode & 0o022:
                return False, "external evidence is writable by group or world"
        evidence_hash = hashlib.sha256(evidence_bytes).hexdigest()
    except OSError:
        return False, "external evidence unavailable"
    if not hmac.compare_digest(evidence_hash, str(approval.get("evidence_sha256", ""))):
        return False, "external evidence hash mismatch"
    return True, "authorized"


def _operation_seen(audit, operation_id):
    try:
        for line in Path(audit).read_text().splitlines():
            event = json.loads(line).get("event", {})
            if event.get("operation_id") == operation_id:
                return True
        return False
    except (OSError, ValueError):
        raise GovernanceError("audit operation history unavailable")


def authorize_effect(trust_dir, checkpoint_path, request, effect, *, key=None, evidence_path=None):
    """Audit and authorize one local effect; callback runs only after durable audit."""
    try:
        key = _get_key(key)
        raw_root, raw_checkpoint = Path(trust_dir), Path(checkpoint_path)
        if raw_root.is_symlink() or raw_checkpoint.is_symlink():
            raise GovernanceError("trust directory or checkpoint cannot be a symbolic link")
        root, checkpoint = raw_root.resolve(), raw_checkpoint.resolve()
        if checkpoint == root or root in checkpoint.parents:
            raise GovernanceError("checkpoint must remain outside trust data")
        parent_stat = checkpoint.parent.stat()
        if parent_stat.st_uid != os.geteuid() or parent_stat.st_mode & 0o022:
            raise GovernanceError("checkpoint directory must be owned by the current OS user and not group/world writable")
        audit = checkpoint.with_suffix(checkpoint.suffix + ".audit.jsonl")
        lock_path = checkpoint.with_suffix(checkpoint.suffix + ".lock")
        if lock_path.is_symlink() or audit.is_symlink():
            raise GovernanceError("lock or audit file cannot be a symbolic link")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            state = _load_and_verify(root, checkpoint, audit, key)
            if not isinstance(request, dict):
                return {"authorized": False, "status": "invalid_request"}
            snapshot = _trust_snapshot(root)
            if snapshot["sha256"] != state["trust_sha256"]:
                return {"authorized": False, "status": "integrity_failure"}
            evidence_file = Path(evidence_path) if evidence_path is not None else None
            if evidence_file is None or evidence_file.is_symlink() or not evidence_file.is_file():
                evidence_bytes = None
            else:
                resolved_evidence = evidence_file.resolve()
                if resolved_evidence == root or root in resolved_evidence.parents:
                    evidence_bytes = None
                else:
                    evidence_bytes, evidence_stat = _read_regular_nofollow(evidence_file)
                    if evidence_stat.st_mode & 0o022:
                        evidence_bytes = None
            allowed, reason = _decision(root, request, evidence_path, snapshot=snapshot, evidence_bytes=evidence_bytes)
            if allowed and _trust_digest(root) != snapshot["sha256"]:
                return {"authorized": False, "status": "integrity_failure"}
            if allowed and _operation_seen(audit, request["operation_id"]):
                allowed, reason = False, "operation id already used"
            if allowed and _trust_digest(root) != state["trust_sha256"]:
                return {"authorized": False, "status": "integrity_failure"}
            approval_id = request.get("approval_id") if isinstance(request.get("approval_id"), str) and OPAQUE.fullmatch(request["approval_id"]) else None
            operation_id = request.get("operation_id") if isinstance(request.get("operation_id"), str) and OPAQUE.fullmatch(request["operation_id"]) else None
            event = {"action": "pre_effect", "status": "authorized" if allowed else "denied", "reason": reason,
                     "executor_uid": os.geteuid(), "approval_id": approval_id,
                     "operation_id": operation_id, "scope": {key: request.get(key) for key in SCOPE_FIELDS if isinstance(request.get(key), str) and OPAQUE.fullmatch(request[key])},
                     "budget": {key: request.get(key) for key in NUMERIC_FIELDS if isinstance(request.get(key), (int, float)) and not isinstance(request.get(key), bool) and _finite(request[key])},
                     "recorded_at": datetime.now(timezone.utc).isoformat(), "trust_sha256": state["trust_sha256"]}
            if allowed:
                event["policy_sha256"] = hashlib.sha256(snapshot["files"]["policy.json"]).hexdigest()
                approval_rel = f"approvals/{approval_id}.json"
                event["approval_sha256"] = hashlib.sha256(snapshot["files"][approval_rel]).hexdigest()
                event["evidence_sha256"] = hashlib.sha256(evidence_bytes).hexdigest()
            state = _append_event(audit, checkpoint, key, state, event)
            if not allowed:
                return {"authorized": False, "status": "denied"}
            try:
                verified = _load_and_verify(root, checkpoint, audit, key)
                current_evidence, _ = _read_regular_nofollow(evidence_file)
                if verified.get("trust_sha256") != event["trust_sha256"] or hashlib.sha256(current_evidence).hexdigest() != event["evidence_sha256"]:
                    _append_event(audit, checkpoint, key, verified, {"action": "effect_result", "status": "cancelled_integrity", "approval_id": approval_id, "operation_id": operation_id})
                    return {"authorized": False, "status": "integrity_failure"}
                effect()
                state = _load_and_verify(root, checkpoint, audit, key)
                state = _append_event(audit, checkpoint, key, state, {"action": "effect_result", "status": "complete", "approval_id": approval_id, "operation_id": operation_id})
                return {"authorized": True, "status": "complete", "audit_count": state["audit_count"], "audit_head": state["audit_head"]}
            except Exception as exc:
                try:
                    state = _load_and_verify(root, checkpoint, audit, key)
                    state = _append_event(audit, checkpoint, key, state, {"action": "effect_result", "status": "failed", "error_type": type(exc).__name__, "approval_id": approval_id, "operation_id": operation_id})
                except Exception:
                    pass
                return {"authorized": True, "status": "effect_failed", "error_type": type(exc).__name__}
    except GovernanceError:
        return {"authorized": False, "status": "integrity_failure"}
    except OSError:
        return {"authorized": False, "status": "audit_unavailable"}


def record_recovered_effect(trust_dir, checkpoint_path, request, recovery_result, *, key=None):
    """Append one terminal recovery record for a previously authorized, unfinished intent.

    The Hub must independently verify the installed generation, pointer, package,
    target and intent before calling this function. This API verifies and binds
    those reported identifiers to the original signed pre-effect authorization.
    """
    try:
        key = _get_key(key)
        raw_root, raw_checkpoint = Path(trust_dir), Path(checkpoint_path)
        if raw_root.is_symlink() or raw_checkpoint.is_symlink():
            raise GovernanceError("trust directory or checkpoint cannot be a symbolic link")
        root, checkpoint = raw_root.resolve(), raw_checkpoint.resolve()
        if checkpoint == root or root in checkpoint.parents:
            raise GovernanceError("checkpoint must remain outside trust data")
        parent_stat = checkpoint.parent.stat()
        if parent_stat.st_uid != os.geteuid() or parent_stat.st_mode & 0o022:
            raise GovernanceError("checkpoint directory must be owned by the current OS user and not group/world writable")
        audit = checkpoint.with_suffix(checkpoint.suffix + ".audit.jsonl")
        lock_path = checkpoint.with_suffix(checkpoint.suffix + ".lock")
        if lock_path.is_symlink() or audit.is_symlink():
            raise GovernanceError("lock or audit file cannot be a symbolic link")
        with lock_path.open("a+b") as lock:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            state = _load_and_verify(root, checkpoint, audit, key)
            if not isinstance(request, dict) or not isinstance(recovery_result, dict):
                return {"recorded": False, "status": "invalid_request"}
            operation_id, approval_id = request.get("operation_id"), request.get("approval_id")
            if not isinstance(operation_id, str) or not OPAQUE.fullmatch(operation_id) or not isinstance(approval_id, str) or not OPAQUE.fullmatch(approval_id):
                return {"recorded": False, "status": "invalid_request"}
            entries = [json.loads(line) for line in audit.read_text().splitlines()]
            authorized = next((row for row in entries if row.get("event", {}).get("action") == "pre_effect" and row.get("event", {}).get("operation_id") == operation_id), None)
            terminal = [row for row in entries if row.get("event", {}).get("action") == "effect_result" and row.get("event", {}).get("operation_id") == operation_id]
            if authorized is None:
                return {"recorded": False, "status": "authorization_missing"}
            original = authorized["event"]
            if original.get("status") != "authorized" or original.get("approval_id") != approval_id:
                return {"recorded": False, "status": "authorization_mismatch"}
            scope = original.get("scope", {})
            for field in ("operation", "project_id", "version", "target_id", "artifact_sha256"):
                if recovery_result.get(field) != scope.get(field):
                    return {"recorded": False, "status": "recovery_scope_mismatch"}
            for field in ("generation_id", "install_generation", "plugin_name", "plugin_version"):
                value = recovery_result.get(field)
                if not isinstance(value, str) or not OPAQUE.fullmatch(value):
                    return {"recorded": False, "status": "recovery_receipt_incomplete"}
            receipt_hash = recovery_result.get("receipt_sha256")
            if not isinstance(receipt_hash, str) or not SHA256.fullmatch(receipt_hash):
                return {"recorded": False, "status": "recovery_receipt_incomplete"}
            canonical_result = {key: recovery_result[key] for key in ("operation", "project_id", "version", "target_id", "artifact_sha256", "generation_id", "install_generation", "plugin_name", "plugin_version", "receipt_sha256")}
            result_hash = hashlib.sha256(_canonical(canonical_result)).hexdigest()
            if terminal:
                if len(terminal) == 1 and terminal[0]["event"].get("status") == "recovered" and terminal[0]["event"].get("recovery_sha256") == result_hash:
                    return {"recorded": True, "status": "recovered", "audit_count": state["audit_count"], "audit_head": state["audit_head"]}
                return {"recorded": False, "status": "conflicting_terminal_record"}
            state = _append_event(audit, checkpoint, key, state, {"action": "effect_result", "status": "recovered", "approval_id": approval_id, "operation_id": operation_id, "recovery_sha256": result_hash})
            return {"recorded": True, "status": "recovered", "audit_count": state["audit_count"], "audit_head": state["audit_head"]}
    except GovernanceError:
        return {"recorded": False, "status": "integrity_failure"}
    except OSError:
        return {"recorded": False, "status": "audit_unavailable"}
