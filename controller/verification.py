"""Deterministic impact analysis and acceptance replay helpers.

This module deliberately treats commands as trusted configuration supplied by
the controller. Evidence text and task data are never interpreted as commands.
The temporary repository limits changes to the original checkout; it is not an
OS-level sandbox for a configured process.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence

from log_redaction import run_redacted, redact_text


RUN_ARTIFACT_PREFIX = ".harness/runs/"


class VerificationError(ValueError):
    """Input or snapshot could not be verified safely."""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=repo, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True)
    if check and result.returncode:
        raise VerificationError(result.stderr.strip() or "git command failed")
    return result


def _valid_relative(raw: str) -> bool:
    path = PurePosixPath(raw)
    return bool(raw) and not path.is_absolute() and ".." not in path.parts and "\\" not in raw


def _listed_paths(repo: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    paths = sorted({os.fsdecode(p) for p in result.stdout.split(b"\0") if p})
    return [p for p in paths if not p.startswith(RUN_ARTIFACT_PREFIX)]


def _untracked_paths(repo: Path) -> set[str]:
    result = subprocess.run(["git", "ls-files", "-z", "--others", "--exclude-standard"],
                            cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return {os.fsdecode(p) for p in result.stdout.split(b"\0") if p and not os.fsdecode(p).startswith(RUN_ARTIFACT_PREFIX)}


def _changed(repo: Path, base_revision: str) -> list[str]:
    if not base_revision or any(c.isspace() for c in base_revision):
        raise VerificationError("base revision must be a single revision expression")
    _git(repo, "cat-file", "-e", f"{base_revision}^{{commit}}")
    diff = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--diff-filter=ACDMRTUXB", base_revision, "--"],
        cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    paths = {os.fsdecode(p) for p in diff.stdout.split(b"\0") if p}
    paths.update(_untracked_paths(repo))
    return sorted(p for p in paths if not p.startswith(RUN_ARTIFACT_PREFIX))


def changed_paths(repo: Path, base_revision: str) -> list[str]:
    """Return changed tracked and nonignored untracked paths since base."""
    return _changed(Path(repo), base_revision)


def verification_baseline(repo: Path) -> dict[str, str]:
    """Capture exact tracked/nonignored file content before worker execution."""
    repo = Path(repo).resolve()
    return {path: _snapshot_digest(repo, [path]) for path in _listed_paths(repo)}


def snapshot_digest(repo: Path) -> str:
    """Digest current tracked and nonignored files using the replay format."""
    repo = Path(repo).resolve()
    return _snapshot_digest(repo, _listed_paths(repo))


def snapshot_manifest(repo: Path) -> dict[str, dict]:
    """Return the replay snapshot manifest for later digest verification."""
    repo = Path(repo).resolve()
    return _snapshot_manifest(repo, _listed_paths(repo))


def _module_name(path: str, root: Path) -> str | None:
    rel = Path(path)
    if rel.suffix != ".py":
        return None
    parts = list(rel.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    if not parts or any(not p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def _imports(path: str, source: str) -> tuple[set[str], bool]:
    """Return statically named imports and whether dynamic loading was seen."""
    tree = ast.parse(source, filename=path)
    found: set[str] = set()
    dynamic = False
    module = _module_name(path, Path(".")) or ""
    package = module if Path(path).name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                prefix = package.split(".") if package else []
                trim = max(0, node.level - 1)
                prefix = prefix[:len(prefix) - trim] if trim else prefix
                base = ".".join(prefix + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            if base:
                found.add(base)
            for alias in node.names:
                if alias.name != "*":
                    found.add(f"{base}.{alias.name}" if base else alias.name)
        elif isinstance(node, ast.Call):
            fn = node.func
            if (isinstance(fn, ast.Name) and fn.id == "__import__") or (
                isinstance(fn, ast.Attribute) and fn.attr == "import_module"
            ):
                dynamic = True
    return found, dynamic


def impact_report(repo: Path, base_revision: str, coverage: Mapping[str, object] | None = None,
                  baseline: Mapping[str, str] | None = None) -> dict:
    """Map changed Python modules to reverse import callers and expose gaps.

    Dynamic imports, syntax errors, non-Python files, and callers outside the
    scanned repository are reported as unknown rather than silently omitted.
    """
    repo = Path(repo).resolve()
    if baseline is None:
        changed = _changed(repo, base_revision)
    else:
        if not isinstance(baseline, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in baseline.items()):
            raise VerificationError("invalid pre-worker verification baseline")
        current = verification_baseline(repo)
        changed = sorted(path for path in set(baseline) | set(current) if baseline.get(path) != current.get(path))
    files = [p for p in _listed_paths(repo) if p.endswith(".py") and (repo / p).is_file()]
    modules: dict[str, str] = {}
    for path in files:
        name = _module_name(path, repo)
        if name:
            modules[name] = path
    reverse: dict[str, set[str]] = {name: set() for name in modules}
    unknown: list[dict[str, str]] = []
    for path in files:
        try:
            imports, dynamic = _imports(path, (repo / path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, SyntaxError) as exc:
            unknown.append({"path": path, "reason": f"Python imports could not be parsed: {type(exc).__name__}"})
            continue
        if dynamic:
            unknown.append({"path": path, "reason": "dynamic import prevents complete caller analysis"})
        for imported in imports:
            candidate = imported
            while candidate:
                if candidate in reverse:
                    reverse[candidate].add(path)
                    break
                candidate = candidate.rpartition(".")[0]
    impacted: dict[str, list[str]] = {}
    for path in changed:
        module = _module_name(path, repo)
        if not module:
            unknown.append({"path": path, "reason": "non-Python impact is outside the supported import analysis"})
            impacted[path] = [path]
            continue
        if module not in modules:
            impacted[path] = [path]
            unknown.append({"path": path, "reason": "changed Python module is absent from the current snapshot"})
            continue
        callers: set[str] = set()
        frontier = [module]
        seen = {module}
        while frontier:
            current = frontier.pop()
            for caller_path in reverse.get(current, ()):
                callers.add(caller_path)
                caller_module = _module_name(caller_path, repo)
                if caller_module and caller_module not in seen:
                    seen.add(caller_module)
                    frontier.append(caller_module)
        impacted[path] = sorted({path, *callers})
    coverage = coverage or {}
    all_paths = {p for paths in impacted.values() for p in paths}
    all_paths.update(row["path"] for row in unknown)
    coverage_rows = {}
    source_paths = set(_listed_paths(repo))
    for path in sorted(all_paths):
        declaration = coverage.get(path)
        if isinstance(declaration, dict) and isinstance(declaration.get("excluded_reason"), str) and declaration["excluded_reason"].strip():
            coverage_rows[path] = {"status": "excluded", "reason": declaration["excluded_reason"].strip()}
        elif isinstance(declaration, dict) and isinstance(declaration.get("tests"), list) and declaration["tests"]:
            tests = declaration["tests"]
            if all(isinstance(test, str) and _valid_relative(test) and test in source_paths and (repo / test).is_file() for test in tests):
                coverage_rows[path] = {"status": "covered", "tests": tests}
            else:
                coverage_rows[path] = {"status": "uncovered", "reason": "test path is absent or unsupported"}
        else:
            coverage_rows[path] = {"status": "uncovered", "reason": "requires regression test or explicit exclusion"}
    return {
        "base_revision": base_revision,
        "changed_paths": changed,
        "impacted_paths": impacted,
        "unknown_impacts": unknown,
        "coverage": coverage_rows,
        "complete": all(row["status"] in {"covered", "excluded"} for row in coverage_rows.values()),
    }


def _snapshot_digest(repo: Path, paths: Iterable[str]) -> str:
    manifest = _snapshot_manifest(repo, paths)
    return snapshot_digest_from_manifest(manifest)


def _snapshot_manifest(repo: Path, paths: Iterable[str]) -> dict[str, dict]:
    manifest = {}
    for rel in paths:
        if not _valid_relative(rel):
            raise VerificationError(f"unsafe repository path: {rel!r}")
        path = repo / rel
        current = path.parent
        while current != repo and current != current.parent:
            if current.is_symlink():
                raise VerificationError(f"symbolic link ancestor is not supported: {rel}")
            current = current.parent
        if path.is_symlink():
            raise VerificationError(f"symbolic links are not supported in replay snapshots: {rel}")
        if path.is_file():
            stat = path.stat()
            manifest[rel] = {"kind": "file", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                             "mode": stat.st_mode & 0o777}
        elif path.exists():
            raise VerificationError(f"unsupported repository entry: {rel}")
        else:
            manifest[rel] = {"kind": "missing"}
    return manifest


def snapshot_digest_from_manifest(manifest: Mapping[str, Mapping]) -> str:
    if not isinstance(manifest, Mapping):
        raise VerificationError("snapshot manifest must be an object")
    normalized = {}
    for rel, entry in manifest.items():
        if not _valid_relative(rel) or not isinstance(entry, Mapping):
            raise VerificationError("invalid snapshot manifest entry")
        kind = entry.get("kind")
        if kind == "missing":
            normalized[rel] = {"kind": "missing"}
        elif kind == "file" and isinstance(entry.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) and type(entry.get("mode")) is int:
            normalized[rel] = {"kind": "file", "sha256": entry["sha256"], "mode": entry["mode"]}
        else:
            raise VerificationError("invalid snapshot manifest file entry")
    return hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _materialize(repo: Path, target: Path, expected_head: str, paths: Sequence[str]) -> None:
    tree = subprocess.run(["git", "ls-tree", "-r", "-z", "--full-tree", expected_head],
                          cwd=repo, stdout=subprocess.PIPE, check=True).stdout
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        metadata, _ = entry.split(b"\t", 1)
        mode = metadata.split(b" ", 1)[0]
        if mode == b"120000":
            raise VerificationError("baseline snapshot contains an unsupported symbolic link")
    target.mkdir(parents=True, exist_ok=True)
    _git(target, "init", "-q")
    _git(target, "fetch", "--quiet", "--no-tags", str(repo), expected_head)
    _git(target, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    # Remove tracked files deleted from the source worktree, then overlay the
    # complete current tracked + nonignored untracked snapshot.
    base_paths = subprocess.run(["git", "ls-tree", "-r", "--name-only", "-z", expected_head],
                                cwd=repo, stdout=subprocess.PIPE, check=True).stdout
    current = set(paths)
    for raw in base_paths.split(b"\0"):
        if not raw:
            continue
        rel = os.fsdecode(raw)
        if rel not in current or not (repo / rel).exists():
            dest = target / rel
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink(missing_ok=True)
    for rel in paths:
        src, dest = repo / rel, target / rel
        if not src.exists():
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink(missing_ok=True)
            continue
        if src.is_symlink() or not src.is_file():
            raise VerificationError(f"unsupported snapshot entry: {rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        dest.chmod(src.stat().st_mode & 0o777)


def _run(argv: Sequence[str], cwd: Path, log: Path, timeout: float) -> int:
    if not argv or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in argv):
        raise VerificationError("each acceptance command must be a nonempty argv array")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        return 124
    try:
        return run_redacted(list(argv), cwd, log, float(timeout)).returncode
    except OSError as exc:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(redact_text(f"could not start configured command: {exc}\n"))
        return 127


def replay_acceptance(repo: Path, expected_head: str, criteria: Sequence[str],
                      commands: Mapping[str, Sequence[str]], *,
                      paths_by_criterion: Mapping[str, Sequence[str]] | None = None,
                      log_dir: Path | None = None, timeout: float = 300) -> dict:
    """Replay one operator-configured argv command per exact acceptance ID.

    Returns a structured result with a blocker for every rejected condition.
    Evidence reports cannot supply commands or manufacture successful exits.
    """
    repo = Path(repo).resolve()
    blockers: list[str] = []
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if head != expected_head:
        return {"passed": False, "blockers": ["wrong HEAD revision"], "results": []}
    if not isinstance(criteria, Sequence) or isinstance(criteria, (str, bytes)) or not criteria:
        return {"passed": False, "blockers": ["acceptance criteria are missing"], "results": []}
    ids = list(criteria)
    if any(not isinstance(item, str) or not item.strip() for item in ids) or len(set(ids)) != len(ids):
        return {"passed": False, "blockers": ["acceptance IDs must be unique nonempty strings"], "results": []}
    if not isinstance(commands, Mapping) or set(commands) != set(ids):
        return {"passed": False, "blockers": ["configured commands must cover each acceptance ID exactly once"], "results": []}
    paths = _listed_paths(repo)
    paths_by_criterion = paths_by_criterion or {}
    for criterion in ids:
        refs = paths_by_criterion.get(criterion, ())
        if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
            blockers.append(f"{criterion}: referenced paths must be a list")
        else:
            for rel in refs:
                if not isinstance(rel, str) or not _valid_relative(rel) or not (repo / rel).is_file():
                    blockers.append(f"{criterion}: referenced path absent or unsupported: {rel!r}")
    if blockers:
        return {"passed": False, "blockers": blockers, "results": []}
    try:
        before_manifest = _snapshot_manifest(repo, paths)
        before = snapshot_digest_from_manifest(before_manifest)
        started = time.monotonic()
        log_root = Path(log_dir) if log_dir is not None else Path(tempfile.mkdtemp(prefix="devharness-evidence-"))
        log_root.mkdir(parents=True, exist_ok=True)
        results = []
        for index, criterion in enumerate(ids):
            with tempfile.TemporaryDirectory(prefix="devharness-replay-") as temp:
                snapshot = Path(temp) / "repo"
                _materialize(repo, snapshot, expected_head, paths)
                if _git(snapshot, "rev-parse", "HEAD").stdout.strip() != expected_head:
                    blockers.append(f"{criterion}: replay snapshot has wrong HEAD")
                    break
                replay_before = _snapshot_digest(snapshot, paths)
                if replay_before != before:
                    blockers.append(f"{criterion}: replay snapshot does not match source snapshot")
                    break
                replay_untracked = _untracked_paths(snapshot)
                refs = paths_by_criterion.get(criterion, ())
                if any(not (snapshot / rel).is_file() for rel in refs):
                    blockers.append(f"{criterion}: referenced path is absent from replay snapshot")
                    break
                log = log_root / f"acceptance-{index + 1}.log"
                remaining = timeout - (time.monotonic() - started)
                exit_code = _run(commands[criterion], snapshot, log, remaining)
                after = _snapshot_digest(snapshot, paths)
                unchanged = after == replay_before and _untracked_paths(snapshot) == replay_untracked
                head_after = _git(snapshot, "rev-parse", "HEAD").stdout.strip()
                ok = exit_code == 0 and unchanged and head_after == expected_head
                log_hash = hashlib.sha256(log.read_bytes()).hexdigest() if log.exists() else None
                results.append({"criterion": criterion, "argv": list(commands[criterion]),
                                "exit_code": exit_code, "log": str(log.relative_to(log_root.parent)),
                                "log_sha256": log_hash,
                                "snapshot_digest": replay_before, "unchanged": unchanged,
                                "head": head_after, "passed": ok})
                if exit_code != 0:
                    blockers.append(f"{criterion}: command exited {exit_code}")
                if not unchanged:
                    blockers.append(f"{criterion}: replay snapshot mutated")
                if head_after != expected_head:
                    blockers.append(f"{criterion}: replay HEAD changed")
        source_paths_after = _listed_paths(repo)
        source_after = _snapshot_digest(repo, source_paths_after)
        if source_paths_after != paths or source_after != before:
            blockers.append("source repository changed during replay")
        return {"passed": not blockers and len(results) == len(ids), "blockers": blockers, "results": results,
                "expected_head": expected_head, "snapshot_digest": before,
                "snapshot_manifest": before_manifest,
                "source_unchanged": source_paths_after == paths and source_after == before}
    except (OSError, subprocess.SubprocessError, VerificationError) as exc:
        return {"passed": False, "blockers": [f"replay setup or verification failed: {exc}"], "results": []}
