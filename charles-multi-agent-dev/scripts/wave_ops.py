#!/usr/bin/env python3
"""Deterministic snapshot, review-export, dirty-pack, and wave-ledger CLI for charles-multi-agent-dev.

Cross-platform (macOS / Linux / Windows), pure Python 3 stdlib, zero external dependencies.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


SUPPORTED_SCHEMA_VERSIONS = (1, 2, 3)
DEFAULT_INIT_SCHEMA_VERSION = 3
ALLOWED_MODES = ("fast", "standard", "long-run", "extreme", "parallel")
ALLOWED_STAGE_STATUSES = (
    "pending",
    "scouting",
    "executing",
    "reviewing",
    "repairing",
    "awaiting_user",
    "slice_reached",
    "committed",
    "done",
    "blocked",
    "full-stop",
)
ALLOWED_WAVE_STATUSES = ALLOWED_STAGE_STATUSES + ("superseded",)
ALLOWED_RUN_POLICIES = ("auto", "liveness", "slice")
ALLOWED_RUN_STOP_STATES = ("stopped", "completed", "failed", "timed_out", "slice_reached")
ALLOWED_REVIEWER_STATUSES = (
    "pending",
    "running",
    "reviewing",
    "done",
    "completed",
    "blocked",
    "failed",
)
ALLOWED_APPROVAL_DECISIONS = ("approved", "rejected", "changes_requested")
ALLOWED_APPROVAL_SCOPES = ("full-stop", "wave", "override")
MAX_REPAIR_ROUNDS = 2
MAX_DELTA_REVIEWS = 1
POLICY_VIOLATION_EXIT = 4
RO_SNAPSHOT_SENTINEL = ".wave-cockpit-ro-snapshot"
_KNOWN_LEDGER_TOP_LEVEL_KEYS = frozenset({
    "schemaVersion",
    "ownerWorkspaceId",
    "revision",
    "project",
    "goal",
    "mode",
    "branch",
    "baselineSha",
    "stage",
    "status",
    "createdAt",
    "updatedAt",
    "activeRun",
    "activeRuns",
    "execution",
    "runHistory",
    "health",
    "orchestrator",
    "waves",
    "checkpoints",
    "extreme",
    "uiApproval",
    "approvals",
    "auditLog",
})


class PolicyViolationError(RuntimeError):
    """Raised when a Schema v3 mechanical gate or audit invariant is violated."""


class RunConflictError(RuntimeError):
    """A run cannot be admitted because a slot or physical lane conflicts."""


class MigrationPolicyViolationError(PolicyViolationError):
    """A migration policy violation uses the CLI's structured exit-2 contract."""


def run_git(
    repo: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    kwargs: dict[str, Any] = {
        "env": full_env,
        "capture_output": True,
        "text": text,
        "check": check,
    }
    if text:
        kwargs.update({"encoding": "utf-8", "errors": "replace"})
    return subprocess.run(["git", "-C", str(repo), *args], **kwargs)


def resolve_repo(repo_arg: str | None) -> Path:
    base = Path(repo_arg).resolve() if repo_arg else Path.cwd().resolve()
    res = run_git(base, ["rev-parse", "--show-toplevel"])
    return Path(res.stdout.strip()).resolve()


def git_common_dir(repo: Path) -> Path:
    res = run_git(repo, ["rev-parse", "--git-common-dir"])
    p = Path(res.stdout.strip())
    return p if p.is_absolute() else (repo / p).resolve()


def git_index_path(repo: Path) -> Path:
    res = run_git(repo, ["rev-parse", "--git-path", "index"])
    p = Path(res.stdout.strip())
    return p if p.is_absolute() else (repo / p).resolve()


def parse_porcelain(repo: Path) -> dict[str, list[str]]:
    res = run_git(repo, ["status", "--porcelain=v1", "-z"], text=False)
    entries = res.stdout.split(b"\0")
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    i = 0
    while i < len(entries):
        raw = entries[i]
        i += 1
        if not raw:
            continue
        rec = raw.decode("utf-8", errors="replace")
        if len(rec) < 4:
            continue
        x, y, path = rec[0], rec[1], rec[3:]
        if x in ("R", "C") and i < len(entries):
            i += 1  # skip orig path
        if x == "?" and y == "?":
            untracked.append(path)
        else:
            if x not in (" ", "?"):
                staged.append(path)
            if y not in (" ", "?"):
                unstaged.append(path)
    return {
        "staged": sorted(set(staged)),
        "unstaged": sorted(set(unstaged)),
        "untracked": sorted(set(untracked)),
    }


def compute_snapshot(repo: Path) -> dict[str, Any]:
    import shutil
    import tempfile

    status = parse_porcelain_v2(repo)
    head = status["head"]
    # Match the legacy rev-parse behavior for an unborn named branch, which
    # returns no branch value even though porcelain v2 reports its name.
    branch = status["branch"] if head is not None or status["branch"] == "HEAD" else None
    files = status["files"]
    staged = files["staged"]
    unstaged = files["unstaged"]
    untracked = files["untracked"]

    def write_tree(env: dict[str, str] | None = None) -> str | None:
        result = run_git(repo, ["write-tree"], env=env, check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    if not staged and not unstaged and not untracked:
        if head is not None:
            tree_res = run_git(repo, ["rev-parse", "--verify", "HEAD^{tree}"], check=False)
            tree = tree_res.stdout.strip() if tree_res.returncode == 0 else None
            staged_tree = tree
        else:
            tree = write_tree()
            staged_tree = tree
    elif staged and not unstaged and not untracked:
        staged_tree = write_tree()
        tree = staged_tree
    else:
        if not staged and head is not None:
            staged_res = run_git(repo, ["rev-parse", "--verify", "HEAD^{tree}"], check=False)
            staged_tree = staged_res.stdout.strip() if staged_res.returncode == 0 else None
        else:
            staged_tree = write_tree()

        real_index = git_index_path(repo)
        fd, tmp_name = tempfile.mkstemp(prefix="wave_ops_idx_")
        os.close(fd)
        tmp_index = Path(tmp_name)
        try:
            if real_index.exists():
                shutil.copy2(real_index, tmp_index)
            else:
                tmp_index.unlink(missing_ok=True)
            idx_env = {"GIT_INDEX_FILE": str(tmp_index)}
            run_git(repo, ["add", "-A"], env=idx_env)
            tree = write_tree(idx_env)
        finally:
            tmp_index.unlink(missing_ok=True)

    dirty = bool(staged or unstaged or untracked)
    return {
        "ok": True,
        "repo": str(repo),
        "branch": branch,
        "head": head,
        "tree": tree,
        "stagedTree": staged_tree,
        "dirty": dirty,
        "files": files,
        "capturedAt": utc_now(),
    }


def cmd_snapshot(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    snap = compute_snapshot(repo)
    print(json.dumps(snap, ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    snap = compute_snapshot(repo)
    expected = args.expected_tree.strip()
    worktree_match = snap["tree"] == expected
    staged_match = (snap["stagedTree"] == expected) if args.check_staged else True

    drift_files: list[str] = []
    if not worktree_match:
        diff_res = run_git(repo, ["diff", "--name-status", expected, snap["tree"]], check=False)
        if diff_res.returncode == 0:
            drift_files = [line for line in diff_res.stdout.splitlines() if line.strip()]

    staged_drift: list[str] = []
    if args.check_staged and not staged_match and snap["stagedTree"]:
        diff_res = run_git(repo, ["diff", "--name-status", snap["stagedTree"], expected], check=False)
        if diff_res.returncode == 0:
            staged_drift = [line for line in diff_res.stdout.splitlines() if line.strip()]

    ok = worktree_match and staged_match
    payload = {
        "ok": ok,
        "expectedTree": expected,
        "actualTree": snap["tree"],
        "stagedTree": snap["stagedTree"],
        "worktreeMatch": worktree_match,
        "stagedMatch": staged_match,
        "driftFiles": drift_files,
        "stagedDriftFiles": staged_drift,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 2


def _rmtree_force(target: Path) -> None:
    import shutil

    def _on_exc(func: Any, path: str, _exc: Any) -> None:
        try:
            if not os.path.islink(path):
                os.chmod(path, stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)
        except OSError:
            pass
        func(path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_on_exc)
    else:
        shutil.rmtree(target, onerror=_on_exc)


def _make_readonly(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in filenames:
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            try:
                mode = fpath.stat().st_mode
                fpath.chmod(mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
            except OSError:
                pass


def _safe_extract_tar(tar_bytes: bytes, target_dir: Path) -> None:
    import tarfile

    target_resolved = target_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            dest = (target_resolved / member.name).resolve()
            if target_resolved not in dest.parents and dest != target_resolved:
                raise ValueError(f"Unsafe archive path: {member.name}")
            if member.issym() or member.islnk():
                link_base = dest.parent if member.issym() else target_resolved
                link_target = (
                    Path(member.linkname).resolve()
                    if os.path.isabs(member.linkname)
                    else (link_base / member.linkname).resolve()
                )
                if target_resolved not in link_target.parents and link_target != target_resolved:
                    raise ValueError(f"Unsafe archive link target: {member.name} -> {member.linkname}")
        extract_kwargs: dict[str, Any] = {}
        if sys.version_info >= (3, 12):
            extract_kwargs["filter"] = "data"
        tf.extractall(target_resolved, **extract_kwargs)
    for dirpath, dirnames, filenames in os.walk(target_resolved, followlinks=False):
        for name in (*dirnames, *filenames):
            link_path = Path(dirpath) / name
            if not link_path.is_symlink():
                continue
            link_target = link_path.resolve()
            if link_target != target_resolved and target_resolved not in link_target.parents:
                raise ValueError(f"Unsafe archive chained symlink target: {link_path} -> {link_target}")


def cmd_export_review(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    snap = compute_snapshot(repo)
    to_tree = args.to_tree.strip() if args.to_tree else snap["tree"]
    from_ref = args.from_tree.strip() if args.from_tree else (args.baseline or snap["head"])
    if not from_ref:
        # Empty tree hash for repos with no initial commit
        from_ref = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

    name_status = run_git(repo, ["diff", "--name-status", from_ref, to_tree]).stdout.strip()
    stat_text = run_git(repo, ["diff", "--stat", from_ref, to_tree]).stdout.strip()
    diff_text = run_git(repo, ["diff", "--binary", from_ref, to_tree]).stdout

    max_bytes = args.max_bytes
    if max_bytes < 0:
        raise ValueError("--max-bytes must be non-negative")
    encoded = diff_text.encode("utf-8", errors="replace")
    truncated = False
    files_by_size: list[dict[str, Any]] = []
    if max_bytes and len(encoded) > max_bytes:
        names_raw = run_git(
            repo,
            ["-c", "core.quotePath=false", "diff", "--name-only", "-z", from_ref, to_tree],
            text=False,
        ).stdout
        paths = [item.decode("utf-8", errors="replace") for item in names_raw.split(b"\0") if item]
        chunks = [chunk for chunk in re.split(r"(?m)^(?=diff --git )", diff_text) if chunk]
        for index, chunk in enumerate(chunks):
            rel = paths[index] if index < len(paths) else f"(diff-{index + 1})"
            files_by_size.append({"path": rel, "bytes": len(chunk.encode("utf-8", errors="replace"))})
        files_by_size.sort(key=lambda item: (-item["bytes"], item["path"]))
        if not getattr(args, "allow_truncate", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "diff exceeds --max-bytes; pass --allow-truncate to truncate",
                        "maxBytes": max_bytes,
                        "actualBytes": len(encoded),
                        "filesBySize": files_by_size,
                        "truncated": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 3
        truncated = True
        diff_text = encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n\n... [TRUNCATED BY --max-bytes] ...\n"

    bundle = (
        f"# Review Changeset ({'delta' if args.from_tree else 'full'})\n"
        f"- from: {from_ref}\n"
        f"- toTree: {to_tree}\n"
        f"- truncated: {str(truncated).lower()}\n\n"
        f"## Files (--name-status)\n```text\n{name_status or '(no changes)'}\n```\n\n"
        f"## Summary (--stat)\n```text\n{stat_text or '(no changes)'}\n```\n\n"
        f"## Patch\n```diff\n{diff_text}\n```\n"
    )

    if args.out:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(bundle, encoding="utf-8")

    readonly_dir = None
    if args.readonly_snapshot:
        import tempfile

        requested_target = Path(args.readonly_snapshot)
        if requested_target.is_symlink():
            raise ValueError(f"Refusing readonly snapshot symlink path {requested_target}")
        target = requested_target.resolve()
        repo_resolved = repo.resolve()
        if (
            target == repo_resolved
            or target in repo_resolved.parents
            or repo_resolved in target.parents
            or target == Path(target.anchor)
            or target == Path.home().resolve()
        ):
            raise ValueError(f"Refusing unsafe readonly snapshot path {target}")
        if target.exists():
            sentinel = target / RO_SNAPSHOT_SENTINEL
            if not target.is_dir() or not (
                (sentinel.is_file() and not sentinel.is_symlink()) or not any(target.iterdir())
            ):
                raise ValueError(f"Refusing to overwrite non-snapshot path {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        staging: Path | None = None
        try:
            staging = Path(tempfile.mkdtemp(prefix=".wave-ro-staging-", dir=str(target.parent)))
            tar_res = run_git(repo, ["archive", "--format=tar", to_tree], text=False)
            _safe_extract_tar(tar_res.stdout, staging)
            sentinel_path = staging / RO_SNAPSHOT_SENTINEL
            if sentinel_path.is_symlink() or sentinel_path.exists():
                raise ValueError(f"Refusing to overwrite archive sentinel {sentinel_path}")
            marker_payload = json.dumps(
                {"repo": str(repo_resolved), "tree": to_tree, "createdAt": utc_now()}, ensure_ascii=False
            ) + "\n"
            try:
                marker_fd = os.open(
                    str(sentinel_path),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o644,
                )
                with os.fdopen(marker_fd, "w", encoding="utf-8") as marker_file:
                    marker_file.write(marker_payload)
            except OSError as exc:
                raise ValueError(f"Refusing to overwrite archive sentinel {sentinel_path}") from exc
            _make_readonly(staging)
            if target.exists():
                _rmtree_force(target)
            os.replace(staging, target)
            staging = None
        finally:
            if staging is not None and staging.exists():
                _rmtree_force(staging)
        readonly_dir = str(target)

    meta = {
        "ok": True,
        "from": from_ref,
        "toTree": to_tree,
        "fileCount": len([l for l in name_status.splitlines() if l.strip()]),
        "totalBytes": len(encoded),
        "truncated": truncated,
        "filesBySize": files_by_size,
        "out": str(Path(args.out).resolve()) if args.out else None,
        "readonlySnapshot": readonly_dir,
    }
    if args.out or args.readonly_snapshot:
        print(json.dumps(meta, ensure_ascii=False, indent=2))
    else:
        print(bundle)
    return 0


def cmd_dirty_pack(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    snap = compute_snapshot(repo)
    if not snap["dirty"]:
        print(json.dumps({"ok": True, "dirty": False, "message": "Working tree is clean."}, ensure_ascii=False, indent=2))
        return 0
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    base = snap["head"] or "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    patch_text = run_git(repo, ["diff", "--binary", base, snap["tree"]]).stdout
    patch_file = out_dir / "wip.patch"
    patch_file.write_text(patch_text, encoding="utf-8")
    manifest = {
        "ok": True,
        "dirty": True,
        "repo": str(repo),
        "branch": snap["branch"],
        "head": snap["head"],
        "wipTree": snap["tree"],
        "files": snap["files"],
        "patchFile": str(patch_file),
        "applyHint": f"git -C <worktree> apply --3way '{patch_file}'",
        "capturedAt": snap["capturedAt"],
    }
    manifest_file = out_dir / "manifest.json"
    manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def default_ledger_path(repo: Path) -> Path:
    return git_common_dir(repo) / "wave-cockpit-ledger.json"


@contextlib.contextmanager
def _ledger_lock(ledger_path: Path, timeout_sec: float = 10.0, stale_sec: float = 60.0):
    """Acquire a portable exclusive sidecar lock and always release it."""
    lock_path = ledger_path.with_name(ledger_path.name + ".lock")
    deadline = time.monotonic() + timeout_sec
    delay = 0.02
    my_token = uuid.uuid4().hex
    acquired = False

    def pid_alive(pid: Any) -> bool:
        try:
            parsed = int(pid)
        except (TypeError, ValueError):
            return False
        if parsed <= 0:
            return False
        try:
            os.kill(parsed, 0)
            return True
        except PermissionError:
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return False

    def reclaim_stale() -> bool:
        reclaim_gate = lock_path.with_suffix(".reclaim")
        gate_token = uuid.uuid4().hex
        try:
            gate_fd = os.open(reclaim_gate, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                gate_payload = json.dumps({"token": gate_token, "pid": os.getpid(), "at": utc_now()})
                os.write(gate_fd, gate_payload.encode("utf-8"))
            finally:
                os.close(gate_fd)
        except (FileExistsError, PermissionError):
            try:
                gate_stat = reclaim_gate.stat()
                gate_age = max(0.0, time.time() - gate_stat.st_mtime)
                try:
                    gate_rec = json.loads(reclaim_gate.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    gate_rec = {}
                gate_pid = gate_rec.get("pid") if isinstance(gate_rec, dict) else None
                gate_dead = (gate_pid is not None and not pid_alive(gate_pid) and gate_age > 2.0) or (
                    gate_pid is None and gate_age > 10.0
                )
                if gate_dead:
                    stale_gate = reclaim_gate.with_name(f".{reclaim_gate.name}.stale.{uuid.uuid4().hex}")
                    try:
                        os.replace(reclaim_gate, stale_gate)
                        stale_gate.unlink(missing_ok=True)
                    except (FileNotFoundError, PermissionError, OSError):
                        pass
            except OSError:
                pass
            return False
        try:
            if not lock_path.exists():
                return False
            stat_result = lock_path.stat()
            age = max(0.0, time.time() - stat_result.st_mtime)
            try:
                record = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                record = {}
            pid = record.get("pid") if isinstance(record, dict) else None
            if pid is not None:
                if pid_alive(pid) or age <= 2.0:
                    return False
            elif age <= stale_sec:
                return False
            stale_tmp = lock_path.with_name(f".{lock_path.name}.stale.{uuid.uuid4().hex}")
            try:
                os.replace(lock_path, stale_tmp)
            except (FileNotFoundError, PermissionError):
                return False
            try:
                stale_tmp.unlink(missing_ok=True)
            except (FileNotFoundError, PermissionError):
                pass
            return True
        except FileNotFoundError:
            return False
        finally:
            try:
                gate_rec = json.loads(reclaim_gate.read_text(encoding="utf-8"))
                if isinstance(gate_rec, dict) and gate_rec.get("token") == gate_token:
                    reclaim_gate.unlink(missing_ok=True)
            except (FileNotFoundError, PermissionError, json.JSONDecodeError, OSError):
                pass

    while time.monotonic() < deadline:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                payload = json.dumps({"token": my_token, "pid": os.getpid(), "at": utc_now()})
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            if reclaim_stale():
                continue
            time.sleep(delay)
            delay = min(delay * 1.7, 0.25)
        except PermissionError:
            time.sleep(delay)
            delay = min(delay * 1.7, 0.25)
    if not acquired:
        raise TimeoutError(f"Timed out acquiring ledger lock {lock_path}")
    try:
        yield lock_path
    finally:
        for attempt in range(5):
            try:
                record = json.loads(lock_path.read_text(encoding="utf-8"))
                if isinstance(record, dict) and record.get("token") == my_token:
                    lock_path.unlink(missing_ok=True)
                break
            except PermissionError:
                if attempt == 4:
                    break
                time.sleep(0.02 * (attempt + 1))
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                break


def _default_health() -> dict[str, Any]:
    return {
        "lastSyncAt": None,
        "lastHeartbeatAt": None,
        "staleAfterSec": 1800,
        "gitError": None,
        "ledgerError": None,
        "source": "cli",
    }




def _require_non_empty(value: str | None, field_name: str) -> str:
    trimmed = (value or "").strip()
    if not trimmed:
        raise ValueError(f"{field_name} must be non-empty")
    return trimmed


def _append_audit_entry(
    data: dict[str, Any],
    *,
    action: str,
    actor: str,
    reason: str,
    wave_id: str | None = None,
    scope: str | None = None,
    decision: str | None = None,
    violations: list[str] | None = None,
    target_revision: int | None = None,
    applied_revision: int | None = None,
    entry_id: str | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": entry_id or uuid.uuid4().hex,
        "at": at or utc_now(),
        "action": action,
        "actor": _require_non_empty(actor, "actor"),
        "reason": _require_non_empty(reason, "reason"),
    }
    if wave_id is not None:
        entry["waveId"] = wave_id
    if scope is not None:
        entry["scope"] = scope
    if decision is not None:
        entry["decision"] = decision
    if violations:
        entry["violations"] = list(violations)
    if target_revision is not None:
        entry["targetRevision"] = target_revision
    if applied_revision is not None:
        entry["appliedRevision"] = applied_revision
    data.setdefault("auditLog", []).append(entry)
    return entry


def _collect_wave_policy_violations(
    wave_id: str,
    *,
    status: str,
    snapshot_verified: bool,
    p0: int,
    p1: int,
    repair_count: int = 0,
    delta_review_count: int = 0,
    last_verified_exit_code: Any = None,
    snapshot_tree_b: str | None = None,
    last_verified_tree: str | None = None,
    check_completion_gate: bool = False,
) -> list[str]:
    violations: list[str] = []
    if repair_count > MAX_REPAIR_ROUNDS:
        violations.append(
            f"wave '{wave_id}' repairCount ({repair_count}) exceeds budget ({MAX_REPAIR_ROUNDS})"
        )
    if delta_review_count > MAX_DELTA_REVIEWS:
        violations.append(
            f"wave '{wave_id}' deltaReviewCount ({delta_review_count}) exceeds budget ({MAX_DELTA_REVIEWS})"
        )
    if check_completion_gate and status in {"committed", "done"}:
        if not snapshot_verified:
            violations.append(
                f"cannot mark wave '{wave_id}' as '{status}' before snapshotVerified is true"
            )
        if p0 > 0 or p1 > 0:
            violations.append(
                f"cannot mark wave '{wave_id}' as '{status}' with unresolved P0/P1 findings (p0={p0}, p1={p1})"
            )
        if last_verified_exit_code is not None and last_verified_exit_code != 0:
            violations.append(
                f"cannot mark wave '{wave_id}' as '{status}' with failed verification exit code ({last_verified_exit_code})"
            )
        if snapshot_tree_b and last_verified_tree and snapshot_tree_b != last_verified_tree:
            violations.append(
                f"cannot mark wave '{wave_id}' as '{status}' because snapshotTreeB does not match lastVerifiedTree"
            )
    return violations


def _is_verified_bool(value: Any) -> bool:
    """Strictly require JSON boolean true for snapshotVerified (never treat non-empty strings like 'false' as True)."""
    return value is True


def _collect_ledger_completion_violations(data: dict[str, Any], target_status: str, repo: Path | None = None) -> list[str]:
    if target_status not in {"committed", "done", "full-stop"}:
        return []
    violations: list[str] = []
    for wave in data.get("waves", []):
        if not isinstance(wave, dict):
            continue
        wave_id = str(wave.get("id") or "unknown")
        wave_status = str(wave.get("status") or "pending")
        if wave_status == "superseded":
            if _active_runs_for_wave(data, wave_id):
                violations.append(f"superseded wave '{wave_id}' retains active run")
            if wave.get("worktreeState") in {"attached", "archive_pending", "workspace_archived"}:
                violations.append(f"superseded wave '{wave_id}' retains active worktree")
            continue
        findings = wave.get("findings") if isinstance(wave.get("findings"), dict) else {}
        p0 = int(findings.get("p0", 0) or 0)
        p1 = int(findings.get("p1", 0) or 0)
        verified = _is_verified_bool(wave.get("snapshotVerified"))
        if wave_status not in {"committed", "done"}:
            violations.append(
                f"cannot mark ledger as '{target_status}' while wave '{wave_id}' is '{wave_status}'"
            )
        if not verified:
            violations.append(
                f"cannot mark ledger as '{target_status}' while wave '{wave_id}' snapshotVerified is false"
            )
        if p0 > 0 or p1 > 0:
            violations.append(
                f"cannot mark ledger as '{target_status}' while wave '{wave_id}' has unresolved P0/P1 findings (p0={p0}, p1={p1})"
            )
        last_verified_exit_code = wave.get("lastVerifiedExitCode")
        if last_verified_exit_code is not None and last_verified_exit_code != 0:
            violations.append(
                f"cannot mark ledger as '{target_status}' while wave '{wave_id}' verification exit code is {last_verified_exit_code}"
            )
        snapshot_tree_b = wave.get("snapshotTreeB")
        last_verified_tree = wave.get("lastVerifiedTree")
        if snapshot_tree_b and last_verified_tree and snapshot_tree_b != last_verified_tree:
            violations.append(
                f"cannot mark ledger as '{target_status}' while wave '{wave_id}' snapshotTreeB differs from lastVerifiedTree"
            )
    waves = [wave for wave in data.get("waves", []) if isinstance(wave, dict)]
    if waves and all(str(wave.get("status") or "pending") == "superseded" for wave in waves):
        violations.append(f"cannot mark ledger as '{target_status}' when all waves are superseded")
    if target_status == "full-stop":
        if data.get("activeRuns"):
            violations.append("cannot mark full-stop while activeRuns is non-empty")
        if any(isinstance(wave, dict) and wave.get("status") != "superseded" and wave.get("integrationStatus") in {"pending", "conflict"} for wave in data.get("waves", [])):
            violations.append("cannot mark full-stop while a wave integration is pending or conflicted")
        execution = data.get("execution") if isinstance(data.get("execution"), dict) else {}
        verification = execution.get("integrationVerification")
        requires_verification = bool(execution.get("requiresPostIntegrationVerify")) or any(
            isinstance(wave, dict)
            and wave.get("status") != "superseded"
            and wave.get("integratedCommitSha")
            and wave.get("laneCommitSha")
            and wave.get("integratedCommitSha") != wave.get("laneCommitSha")
            for wave in data.get("waves", [])
        )
        if execution.get("requiresPostIntegrationVerify"):
            violations.append("cannot mark full-stop before post-integration verification")
        if requires_verification or verification is not None:
            if repo is None:
                violations.append("cannot verify integration HEAD/TREE without a Git repository")
            else:
                live = compute_snapshot(repo)
                if live.get("dirty"):
                    violations.append("cannot mark full-stop while integration repository is dirty")
                if not isinstance(verification, dict):
                    violations.append("cannot mark full-stop without integration verification")
                else:
                    verified_head = verification.get("headSha", verification.get("head"))
                    verified_tree = verification.get("treeSha", verification.get("tree"))
                    if verified_head != live.get("head") or verified_tree != live.get("tree"):
                        violations.append("cannot mark full-stop after integration HEAD/TREE moved")
    return violations


def _collect_migration_v3_violations(data: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    for wave in data.get("waves", []):
        if not isinstance(wave, dict):
            continue
        wave_id = str(wave.get("id") or "unknown")
        wave_status = str(wave.get("status") or "pending")
        if wave_status == "superseded":
            if _active_runs_for_wave(data, wave_id):
                violations.append(f"superseded wave '{wave_id}' retains active run")
            if wave.get("worktreeState") in {"attached", "archive_pending", "workspace_archived"}:
                violations.append(f"superseded wave '{wave_id}' retains active worktree")
            continue
        findings = wave.get("findings") if isinstance(wave.get("findings"), dict) else {}
        violations.extend(
            _collect_wave_policy_violations(
                wave_id,
                status=wave_status,
                snapshot_verified=_is_verified_bool(wave.get("snapshotVerified")),
                p0=int(findings.get("p0", 0) or 0),
                p1=int(findings.get("p1", 0) or 0),
                repair_count=int(wave.get("repairCount", 0) or 0),
                delta_review_count=int(wave.get("deltaReviewCount", 0) or 0),
                last_verified_exit_code=wave.get("lastVerifiedExitCode"),
                snapshot_tree_b=wave.get("snapshotTreeB"),
                last_verified_tree=wave.get("lastVerifiedTree"),
                check_completion_gate=(wave_status in {"committed", "done"}),
            )
        )
    ledger_status = str(data.get("status") or "")
    if ledger_status in {"committed", "done", "full-stop"}:
        for item in _collect_ledger_completion_violations(data, ledger_status):
            if item not in violations:
                violations.append(item)
    return violations


def _require_audited_override(violations: list[str], args: argparse.Namespace) -> tuple[str, str]:
    override_actor = (getattr(args, "override_actor", None) or "").strip()
    override_reason = (getattr(args, "override_reason", None) or "").strip()
    if not override_actor or not override_reason:
        raise PolicyViolationError(
            "; ".join(violations)
            + " (provide both --override-actor and --override-reason for audited override)"
        )
    return override_actor, override_reason


def _build_extreme_state(
    existing: Any,
    *,
    round_label: str | None = None,
    max_rounds: int | None = None,
    baseline_note: str | None = None,
    ui_track: bool | None = None,
    enabled: bool = False,
) -> dict[str, Any] | None:
    has_updates = any(v is not None for v in (round_label, max_rounds, baseline_note, ui_track))
    if not enabled and not has_updates:
        return existing if isinstance(existing, dict) else None
    state: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
    state.setdefault("round", "R1")
    state.setdefault("maxRounds", 3)
    state.setdefault("baselineNote", None)
    state.setdefault("uiTrack", None)
    if round_label is not None:
        state["round"] = round_label.strip() or state["round"]
    if max_rounds is not None:
        if max_rounds < 1:
            raise ValueError("--extreme-max-rounds must be >= 1")
        state["maxRounds"] = max_rounds
    if baseline_note is not None:
        state["baselineNote"] = baseline_note.strip() or None
    if ui_track is not None:
        state["uiTrack"] = ui_track
    return state


def load_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Ledger not found at {path}. Run 'ledger init' first.")
    return _normalize_ledger(json.loads(path.read_text(encoding="utf-8")))


def _save_ledger_unlocked(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if "activeRuns" in data:
        # Preserve the pre-v0.7 single-run caller contract while keeping the
        # persisted v0.7 mirror exact. Multi-run ledgers remain strict.
        if int((data.get("execution") or {}).get("maxConcurrency", 1) or 1) == 1 and isinstance(data.get("activeRun"), dict):
            mirror_deadline = _parse_iso(data["activeRun"].get("deadlineAt"))
            for index, run in enumerate(data.get("activeRuns", [])):
                run_deadline = _parse_iso(run.get("deadlineAt"))
                if run.get("runId") == data["activeRun"].get("runId") and mirror_deadline and run.get("graceExtensions", 0) == data["activeRun"].get("graceExtensions", 0) and (run_deadline is None or mirror_deadline < run_deadline):
                    data["activeRuns"][index] = dict(data["activeRun"])
        _sync_active_run_mirror(data)
    _normalize_ledger(data)
    data["revision"] = int(data.get("revision", 0)) + 1
    data["updatedAt"] = utc_now()
    _write_json_atomic(path, data)


def save_ledger(path: Path, data: dict[str, Any]) -> None:
    with _ledger_lock(path):
        _save_ledger_unlocked(path, data)


LOCKFILE_BASENAMES = frozenset({
    "Cargo.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "poetry.lock",
    "uv.lock",
    "Package.resolved",
    "go.sum",
    "Podfile.lock",
    "Gemfile.lock",
})


def _lockfile_digest(repo: Path) -> str:
    rel_paths: set[str] = set()
    ls_res = run_git(
        repo,
        ["-c", "core.quotePath=false", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        check=False,
        text=False,
    )
    if ls_res.returncode == 0:
        for raw in ls_res.stdout.split(b"\0"):
            if not raw:
                continue
            rel = raw.decode("utf-8", errors="replace")
            if Path(rel).name in LOCKFILE_BASENAMES:
                rel_paths.add(rel)
    else:
        for name in LOCKFILE_BASENAMES:
            if (repo / name).is_file():
                rel_paths.add(name)

    digest = hashlib.sha256()
    found = False
    for rel in sorted(rel_paths):
        path = repo / rel
        if path.is_file():
            found = True
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest() if found else hashlib.sha256(b"").hexdigest()


def _verify_cache_path(repo: Path) -> Path:
    return git_common_dir(repo) / "wave-cockpit-verify-cache.json"


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        for attempt in range(10):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass


def _update_verification_cache(repo: Path, cache_key: str, result: dict[str, Any] | None) -> None:
    cache_path = _verify_cache_path(repo)
    with _ledger_lock(cache_path):
        cache: dict[str, Any] = {}
        if cache_path.exists():
            try:
                loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cache = loaded
            except (OSError, json.JSONDecodeError):
                cache = {}
        entries = cache.get("entries")
        if not isinstance(entries, dict):
            entries = {}
            cache["entries"] = entries
        if result is None:
            entries.pop(cache_key, None)
            if not cache_path.exists():
                return
        else:
            entries[cache_key] = result
        _write_json_atomic(cache_path, cache)


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name != "nt":
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    else:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _run_verification(
    repo: Path,
    command: str,
    tree: str,
    no_cache: bool,
    timeout_sec: int = 600,
    defer_cache_write: bool = False,
) -> dict[str, Any]:
    if timeout_sec is None:
        timeout_sec = 600
    if not isinstance(timeout_sec, int) or timeout_sec <= 0:
        raise ValueError("--timeout-sec must be a positive integer")
    cache_path = _verify_cache_path(repo)
    key = hashlib.sha256(f"{tree}|{command}|{_lockfile_digest(repo)}".encode("utf-8")).hexdigest()
    with _ledger_lock(cache_path):
        cache: dict[str, Any] = {}
        if cache_path.exists():
            try:
                cache = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cache = {}
        entries = cache.setdefault("entries", {})
        if not no_cache and isinstance(entries.get(key), dict) and entries[key].get("exitCode") == 0:
            hit = dict(entries[key])
            hit["cached"] = True
            hit["cacheKey"] = key
            return hit
    started = time.monotonic()
    effective_timeout = float(timeout_sec)
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=(os.name != "nt"),
    )
    timed_out = False
    stdout = ""
    stderr = ""
    try:
        stdout, stderr = proc.communicate(timeout=effective_timeout)
        returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        _terminate_process_group(proc)
        try:
            rem_out, rem_err = proc.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            rem_out, rem_err = "", ""
        out_part = exc.output if isinstance(exc.output, str) else (exc.output.decode("utf-8", "replace") if exc.output else "")
        err_part = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", "replace") if exc.stderr else "")
        stdout = (out_part or "") + (rem_out or "")
        stderr = (err_part or "") + (rem_err or "")
        returncode = 124
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc)
    duration_ms = int((time.monotonic() - started) * 1000)
    combined = ((stdout or "") + "\n" + (stderr or "")).strip()
    if timed_out:
        timeout_note = f"verification timed out after {timeout_sec}s"
        combined = f"{combined}\n{timeout_note}".strip() if combined else timeout_note
    result = {
        "cached": False,
        "cacheKey": key,
        "exitCode": returncode,
        "durationMs": duration_ms,
        "summary": combined[-400:],
        "command": command,
        **({"timedOut": True} if timed_out else {}),
    }
    if returncode == 0:
        if not defer_cache_write:
            _update_verification_cache(repo, key, result)
    else:
        _update_verification_cache(repo, key, None)
    return result


def _parse_csv(val: str | None) -> list[str] | None:
    if val is None:
        return None
    return [item.strip() for item in val.split(",") if item.strip()]


def _parse_bool(val: str | None) -> bool | None:
    if val is None:
        return None
    low = val.strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise ValueError(f"Invalid boolean: {val}")




def _find_wave(data: dict[str, Any], wave_id: str) -> dict[str, Any]:
    wave = next((w for w in data.setdefault("waves", []) if w.get("id") == wave_id), None)
    if wave is None:
        raise ValueError(f"Wave '{wave_id}' not found in ledger.")
    return wave


def _set_health(data: dict[str, Any], *, heartbeat: bool = False) -> None:
    now = utc_now()
    health = data.setdefault("health", _default_health())
    health["lastSyncAt"] = now
    if heartbeat:
        health["lastHeartbeatAt"] = now


def _derive_repo_from_ledger_path(ledger_path: Path) -> Path | None:
    file_path = ledger_path.resolve()
    git_dir = next((parent for parent in (file_path.parent, *file_path.parents) if parent.name == ".git"), None)
    if not git_dir:
        return None
    relative_parts = file_path.relative_to(git_dir).parts
    if len(relative_parts) >= 3 and relative_parts[0] == "worktrees":
        worktree_git_dir = git_dir / "worktrees" / relative_parts[1]
        try:
            gitdir_value = (worktree_git_dir / "gitdir").read_text(encoding="utf-8").strip()
            if not gitdir_value:
                raise ValueError("empty gitdir")
            gitdir_path = Path(gitdir_value)
            if not gitdir_path.is_absolute():
                gitdir_path = worktree_git_dir / gitdir_path
            return gitdir_path.resolve().parent
        except (OSError, UnicodeError, ValueError):
            return git_dir.parent.resolve()
    return git_dir.parent.resolve()


def _resolve_target_repo(
    repo_arg: str | None,
    file_arg: str | None,
    ledger_path: Path,
    *,
    allow_fallback_path: bool = False,
) -> Path:
    if repo_arg:
        try:
            return resolve_repo(repo_arg)
        except (OSError, subprocess.CalledProcessError):
            if allow_fallback_path:
                return Path(repo_arg).resolve()
            raise
    if file_arg:
        derived = _derive_repo_from_ledger_path(ledger_path)
        if derived is not None:
            if allow_fallback_path:
                return derived
            return resolve_repo(str(derived))
        try:
            return resolve_repo(str(ledger_path.parent))
        except (OSError, subprocess.CalledProcessError):
            if allow_fallback_path:
                try:
                    return resolve_repo(None)
                except (OSError, subprocess.CalledProcessError):
                    return Path.cwd().resolve()
            return resolve_repo(None)
    return resolve_repo(None)


TERMINAL_RUN_STATES = {"timed_out", "failed", "stopped", "completed", "slice_reached"}


def _archive_run(data: dict[str, Any], run_entry: dict[str, Any]) -> None:
    history = data.setdefault("runHistory", [])
    run_id = run_entry.get("runId")
    if not any(item.get("runId") == run_id for item in history):
        history.append(dict(run_entry))


def _clear_terminal_active_run(data: dict[str, Any], *, wave_id: str | None = None) -> bool:
    active = data.get("activeRun")
    if not isinstance(active, dict):
        return False
    if str(active.get("state", "")).lower() not in TERMINAL_RUN_STATES:
        return False
    if wave_id is not None and active.get("waveId") != wave_id:
        return False
    _archive_run(data, active)
    data["activeRun"] = None
    return True


def _reduce_ledger_status(data: dict[str, Any]) -> None:
    """Reduce wave statuses to one deterministic ledger status in priority order."""
    if data.get("status") == "full-stop":
        return
    all_statuses = {
        str(wave.get("status", "pending")).lower()
        for wave in data.get("waves", [])
        if isinstance(wave, dict)
    }
    statuses = all_statuses - {"superseded"}
    if not statuses:
        if all_statuses and all_statuses <= {"superseded"}:
            data["status"] = "pending"
        return
    if statuses & {"blocked", "failed", "error", "timed_out"}:
        data["status"] = "blocked"
    elif "repairing" in statuses:
        data["status"] = "repairing"
    elif "reviewing" in statuses:
        data["status"] = "reviewing"
    elif statuses & {"executing", "running"}:
        data["status"] = "executing"
    elif "awaiting_user" in statuses:
        data["status"] = "awaiting_user"
    elif "slice_reached" in statuses:
        data["status"] = "slice_reached"
    elif "scouting" in statuses:
        data["status"] = "scouting"
    elif statuses <= {"committed", "done"}:
        target = "done" if statuses == {"done"} else "committed"
        if int(data.get("schemaVersion", 2)) >= 3 and _collect_ledger_completion_violations(data, target):
            data["status"] = "awaiting_user"
        else:
            data["status"] = target
    else:
        data["status"] = "pending"


def _cmd_ledger_baseline(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo) if not args.file else None
    ledger_path = Path(args.file).resolve() if args.file else default_ledger_path(repo)  # type: ignore[arg-type]

    if args.ledger_action == "init":
        old_revision = 0
        schema_version = getattr(args, "schema_version", None)
        if schema_version is None:
            schema_version = DEFAULT_INIT_SCHEMA_VERSION
        if schema_version not in (2, 3):
            raise ValueError(f"Unsupported init schemaVersion: {schema_version} (expected 2 or 3)")
        if args.mode not in ALLOWED_MODES:
            raise ValueError(f"Invalid mode: {args.mode}")
        if args.mode == "extreme" and schema_version < 3:
            raise ValueError("mode 'extreme' requires schemaVersion >= 3")
        extreme_ui_track = _parse_bool(getattr(args, "extreme_ui_track", None))
        extreme_state = _build_extreme_state(
            None,
            round_label=getattr(args, "extreme_round", None),
            max_rounds=getattr(args, "extreme_max_rounds", None),
            baseline_note=getattr(args, "extreme_baseline", None),
            ui_track=extreme_ui_track,
            enabled=(args.mode == "extreme"),
        )
        if ledger_path.exists() and not getattr(args, "force", False):
            raise FileExistsError(f"Ledger already exists at {ledger_path}. Pass --force to reinitialize.")
        if ledger_path.exists():
            try:
                old_revision = int(load_ledger(ledger_path).get("revision", 0))
            except (OSError, ValueError, json.JSONDecodeError):
                old_revision = 0
        snap = compute_snapshot(resolve_repo(args.repo)) if args.repo or not args.file else {}
        data: dict[str, Any] = {
            "schemaVersion": schema_version,
            "ownerWorkspaceId": (getattr(args, "workspace_id", None) or "").strip() or None,
            "revision": old_revision,
            "project": args.project or (Path(snap["repo"]).name if snap.get("repo") else ""),
            "goal": args.goal,
            "mode": args.mode,
            "branch": args.branch or snap.get("branch"),
            "baselineSha": args.baseline_sha or snap.get("head"),
            "stage": args.stage,
            "status": "scouting",
            "orchestrator": {
                "agentId": args.orchestrator_id,
                "contextUsedTokens": 0,
                "contextLimitTokens": args.context_limit,
                "handoffCount": 0,
            },
            "waves": [],
            "checkpoints": [],
            "activeRun": None,
            "runHistory": [],
            "health": _default_health(),
            "createdAt": utc_now(),
            "updatedAt": utc_now(),
        }
        if schema_version >= 3:
            data["extreme"] = extreme_state
            data["uiApproval"] = None
            data["approvals"] = []
            data["auditLog"] = []
        with _ledger_lock(ledger_path):
            if ledger_path.exists() and not getattr(args, "force", False):
                raise FileExistsError(f"Ledger already exists at {ledger_path}. Pass --force to reinitialize.")
            if ledger_path.exists():
                try:
                    data["revision"] = int(load_ledger(ledger_path).get("revision", 0))
                except (OSError, ValueError, json.JSONDecodeError):
                    data["revision"] = 0
            _save_ledger_unlocked(ledger_path, data)
        print(json.dumps({"ok": True, "ledgerPath": str(ledger_path), "ledger": data}, ensure_ascii=False, indent=2))
        return 0

    if args.ledger_action in ("status", "emit-paseo-metadata"):
        data = load_ledger(ledger_path)
        if args.ledger_action == "status":
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        target_repo = (
            _resolve_target_repo(args.repo, args.file, ledger_path, allow_fallback_path=True)
            if (args.repo or args.file)
            else repo
        )
        git_info = compute_git_delivery(target_repo)
        health = dict(data.get("health", _default_health()))
        health["gitError"] = git_info.get("error")
        compact: dict[str, Any] = {
            "schemaVersion": data.get("schemaVersion", 2),
            "ownerWorkspaceId": data.get("ownerWorkspaceId"),
            "ledgerPath": str(ledger_path),
            "repoPath": str(target_repo),
            "revision": data.get("revision", 0),
            "project": data.get("project"),
            "goal": data.get("goal"),
            "mode": data.get("mode"),
            "branch": data.get("branch"),
            "baselineSha": data.get("baselineSha"),
            "stage": data.get("stage"),
            "status": data.get("status"),
            "updatedAt": data.get("updatedAt"),
            "activeRun": data.get("activeRun"),
            "health": health,
            "git": git_info,
            "orchestrator": data.get("orchestrator", {}),
            "waves": data.get("waves", []),
            "checkpoints": data.get("checkpoints", [])[-8:],
        }
        if int(data.get("schemaVersion", 2)) >= 3:
            compact["extreme"] = data.get("extreme")
            compact["uiApproval"] = data.get("uiApproval")
            compact["approvals"] = (data.get("approvals") or [])[-10:]
            compact["auditLog"] = (data.get("auditLog") or [])[-20:]
        for key, value in data.items():
            if key not in _KNOWN_LEDGER_TOP_LEVEL_KEYS and key not in compact:
                compact[key] = value
        print(json.dumps({"waveCockpit": compact}, ensure_ascii=False, indent=2))
        return 0

    if args.ledger_action == "checkpoint":
        run_cmd = getattr(args, "run", None)
        explicit_exit_code = getattr(args, "exit_code", None)
        if run_cmd and explicit_exit_code is not None:
            raise ValueError("Cannot combine --run with --exit-code (use --run to execute or --verified-cmd with --exit-code to record)")
        if explicit_exit_code is not None:
            if not (args.verified_cmd or "").strip():
                raise ValueError("--exit-code requires --verified-cmd")
            if int(explicit_exit_code) < 0 or int(explicit_exit_code) > 255:
                raise ValueError("--exit-code must be an integer between 0 and 255")
        target_repo = (
            _resolve_target_repo(args.repo, args.file, ledger_path, allow_fallback_path=False)
            if (args.repo or args.file)
            else repo
        )
        with _ledger_lock(ledger_path):
            initial = load_ledger(ledger_path)
            _find_wave(initial, args.wave_id)
        snap = compute_snapshot(target_repo)
        expected_tree = (getattr(args, "expected_tree", None) or "").strip() or None
        if expected_tree is not None and snap["tree"] != expected_tree:
            drift_files: list[str] = []
            diff_res = run_git(target_repo, ["diff", "--name-status", expected_tree, snap["tree"]], check=False)
            if diff_res.returncode == 0:
                drift_files = [line for line in diff_res.stdout.splitlines() if line.strip()]
            print(
                json.dumps(
                    {
                        "ok": False,
                        "reason": "tree_drift",
                        "error": f"Worktree tree drift before checkpoint: expected {expected_tree}, got {snap['tree']}",
                        "expectedTree": expected_tree,
                        "actualTree": snap["tree"],
                        "driftFiles": drift_files,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
        verified_cmd = run_cmd or args.verified_cmd
        result: dict[str, Any] | None = None
        post_snap: dict[str, Any] | None = None
        tree_changed_during_run = False
        post_run_drift = False
        post_run_drift_files: list[str] = []
        if run_cmd:
            result = _run_verification(
                target_repo,
                run_cmd,
                snap["tree"],
                getattr(args, "no_cache", False),
                timeout_sec=getattr(args, "timeout_sec", 600),
                defer_cache_write=True,
            )
        effective_exit_code: int | None = (
            int(result["exitCode"])
            if result is not None
            else (int(explicit_exit_code) if explicit_exit_code is not None else None)
        )
        if run_cmd:
            post_snap = compute_snapshot(target_repo)
            tree_changed_during_run = post_snap["tree"] != snap["tree"]
            post_run_drift = (
                expected_tree is not None
                and effective_exit_code == 0
                and post_snap["tree"] != expected_tree
            )
            if post_run_drift:
                diff_res = run_git(target_repo, ["diff", "--name-status", expected_tree, post_snap["tree"]], check=False)
                if diff_res.returncode == 0:
                    post_run_drift_files = [line for line in diff_res.stdout.splitlines() if line.strip()]
                effective_exit_code = 2
            if result is not None:
                if effective_exit_code == 0 and not tree_changed_during_run and not result.get("cached"):
                    _update_verification_cache(target_repo, result["cacheKey"], result)
                elif effective_exit_code != 0 or tree_changed_during_run:
                    _update_verification_cache(target_repo, result["cacheKey"], None)
        cp: dict[str, Any] = {
            "at": utc_now(), "waveId": args.wave_id, "tree": snap["tree"], "head": snap["head"],
            "dirty": snap["dirty"], "verifiedCmd": verified_cmd, "note": args.note,
        }
        if post_snap is not None:
            cp["postTree"] = post_snap["tree"]
            cp["treeChangedDuringRun"] = tree_changed_during_run
        if result is not None:
            cp.update({"exitCode": effective_exit_code, "durationMs": result["durationMs"], "summary": result["summary"], "cached": result["cached"], "cacheKey": result["cacheKey"]})
        elif effective_exit_code is not None:
            cp["exitCode"] = effective_exit_code
        with _ledger_lock(ledger_path):
            data = load_ledger(ledger_path)
            data.setdefault("checkpoints", []).append(cp)
            wave = _find_wave(data, args.wave_id)
            if verified_cmd is not None:
                if post_snap is None:
                    verified_tree = snap["tree"]
                elif tree_changed_during_run and effective_exit_code == 0:
                    verified_tree = snap["tree"]
                else:
                    verified_tree = post_snap["tree"]
                wave["lastVerifiedTree"] = verified_tree
                wave["lastVerifiedCmd"] = verified_cmd
                wave["lastVerifiedExitCode"] = effective_exit_code
            _set_health(data)
            _save_ledger_unlocked(ledger_path, data)
        output: dict[str, Any] = {"ok": effective_exit_code is None or effective_exit_code == 0, "checkpoint": cp}
        if post_run_drift:
            output.update({
                "reason": "post_run_tree_drift",
                "expectedTree": expected_tree,
                "postTree": post_snap["tree"] if post_snap is not None else None,
                "driftFiles": post_run_drift_files,
            })
        print(json.dumps(output, ensure_ascii=False, indent=2))
        if effective_exit_code is not None and effective_exit_code != 0:
            return int(effective_exit_code)
        return 0

    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path)

        if args.ledger_action == "set-state":
            allowed = set(ALLOWED_STAGE_STATUSES)
            if args.status is not None and args.status not in allowed:
                raise ValueError(
                    f"Invalid ledger status: {args.status!r} (allowed: {', '.join(ALLOWED_STAGE_STATUSES)})"
                )
            override_violations: list[str] = []
            override_creds: tuple[str, str] | None = None
            if int(data.get("schemaVersion", 2)) >= 3 and args.status in {"committed", "done", "full-stop"}:
                override_violations = _collect_ledger_completion_violations(data, args.status)
                if override_violations:
                    override_creds = _require_audited_override(override_violations, args)
            new_mode = getattr(args, "mode", None)
            if new_mode is not None:
                if new_mode not in ALLOWED_MODES:
                    raise ValueError(f"Invalid mode: {new_mode}")
                if new_mode == "extreme" and int(data.get("schemaVersion", 2)) < 3:
                    raise PolicyViolationError("mode 'extreme' requires schemaVersion >= 3 (run 'ledger migrate --to-version 3' first)")
                data["mode"] = new_mode
            if args.stage is not None:
                data["stage"] = args.stage
            if args.status is not None:
                data["status"] = args.status
                if args.status in {"reviewing", "awaiting_user", "slice_reached", "committed", "done", "full-stop"}:
                    _clear_terminal_active_run(data)
            workspace_id = (getattr(args, "workspace_id", None) or "").strip() or None
            if workspace_id:
                data["ownerWorkspaceId"] = workspace_id
            extreme_ui_track = _parse_bool(getattr(args, "extreme_ui_track", None))
            has_extreme_args = any(
                v is not None
                for v in (
                    getattr(args, "extreme_round", None),
                    getattr(args, "extreme_max_rounds", None),
                    getattr(args, "extreme_baseline", None),
                    extreme_ui_track,
                )
            )
            if has_extreme_args or new_mode == "extreme":
                if int(data.get("schemaVersion", 2)) < 3:
                    raise PolicyViolationError("extreme metadata requires schemaVersion >= 3")
                data["extreme"] = _build_extreme_state(
                    data.get("extreme"),
                    round_label=getattr(args, "extreme_round", None),
                    max_rounds=getattr(args, "extreme_max_rounds", None),
                    baseline_note=getattr(args, "extreme_baseline", None),
                    ui_track=extreme_ui_track,
                    enabled=(data.get("mode") == "extreme"),
                )
            orch = data.setdefault("orchestrator", {})
            if args.orchestrator_id is not None:
                orch["agentId"] = args.orchestrator_id
            if args.context_used is not None:
                orch["contextUsedTokens"] = args.context_used
            if args.context_limit is not None:
                orch["contextLimitTokens"] = args.context_limit
            if args.handoff_inc:
                orch["handoffCount"] = int(orch.get("handoffCount", 0)) + 1
            audit_entry = None
            if override_violations and override_creds is not None:
                audit_entry = _append_audit_entry(
                    data,
                    action="override",
                    actor=override_creds[0],
                    reason=override_creds[1],
                    scope="override",
                    violations=override_violations,
                )
            _set_health(data)
            _save_ledger_unlocked(ledger_path, data)
            out_state: dict[str, Any] = {
                "ok": True,
                "ledgerPath": str(ledger_path),
                "stage": data["stage"],
                "status": data["status"],
                "mode": data.get("mode"),
            }
            if audit_entry is not None:
                out_state["overrideAudit"] = audit_entry
            print(json.dumps(out_state, ensure_ascii=False, indent=2))
            return 0

        if args.ledger_action == "migrate":
            to_version = int(args.to_version)
            if to_version not in (2, 3):
                raise ValueError(f"Unsupported migration target version: {to_version} (expected 2 or 3)")
            from_version = int(data.get("schemaVersion", 1))
            if from_version == to_version:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "migrated": False,
                            "fromVersion": from_version,
                            "toVersion": to_version,
                            "ledgerPath": str(ledger_path),
                            "revision": data.get("revision", 0),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            force = bool(getattr(args, "force", False))
            was_parallel = data.get("mode") == "parallel"
            was_extreme = data.get("mode") == "extreme"
            if to_version == 2 and from_version >= 3 and (was_parallel or was_extreme) and not force:
                raise PolicyViolationError(
                    f"Cannot migrate mode '{data.get('mode')}' to schemaVersion 2 without --force"
                )
            if from_version > 3 and not force:
                raise PolicyViolationError(
                    f"Refusing to downgrade unknown future schemaVersion {from_version} -> {to_version} without --force"
                )
            override_violations: list[str] = []
            override_creds: tuple[str, str] | None = None
            if to_version >= 3:
                override_violations = _collect_migration_v3_violations(data)
                if override_violations:
                    override_creds = _require_audited_override(override_violations, args)
            downgraded_mode = bool(to_version == 2 and from_version >= 3 and (was_parallel or was_extreme))
            if downgraded_mode and force:
                data["mode"] = "standard"
            data["schemaVersion"] = to_version
            _normalize_ledger(data)
            override_audit = None
            if to_version >= 3:
                actor = (getattr(args, "actor", None) or "").strip() or (override_creds[0] if override_creds else "system")
                reason = (getattr(args, "reason", None) or "").strip() or f"migrate schemaVersion {from_version} -> {to_version}"
                _append_audit_entry(data, action="migrate", actor=actor, reason=reason)
                if override_violations and override_creds is not None:
                    override_audit = _append_audit_entry(
                        data,
                        action="override",
                        actor=override_creds[0],
                        reason=override_creds[1],
                        scope="override",
                        violations=override_violations,
                    )
            elif from_version >= 3 and isinstance(data.get("auditLog"), list):
                actor = (getattr(args, "actor", None) or "").strip() or "system"
                reason = (getattr(args, "reason", None) or "").strip() or f"rollback schemaVersion {from_version} -> {to_version}"
                _append_audit_entry(data, action="migrate", actor=actor, reason=reason)
            _set_health(data)
            _save_ledger_unlocked(ledger_path, data)
            mig_out: dict[str, Any] = {
                "ok": True,
                "migrated": True,
                "fromVersion": from_version,
                "toVersion": to_version,
                "downgradedMode": downgraded_mode,
                "ledgerPath": str(ledger_path),
                "revision": data.get("revision", 0),
            }
            if override_audit is not None:
                mig_out["overrideAudit"] = override_audit
            print(json.dumps(mig_out, ensure_ascii=False, indent=2))
            return 0

        if args.ledger_action == "approve":
            if int(data.get("schemaVersion", 2)) < 3:
                raise PolicyViolationError(
                    "ledger approve requires schemaVersion >= 3 (run 'ledger migrate --to-version 3' first)"
                )
            decision = args.decision
            if decision not in ALLOWED_APPROVAL_DECISIONS:
                raise ValueError(f"Invalid approval decision: {decision}")
            scope = args.scope or "full-stop"
            if scope not in ALLOWED_APPROVAL_SCOPES:
                raise ValueError(f"Invalid approval scope: {scope}")
            actor = _require_non_empty(args.actor, "--actor")
            reason = _require_non_empty(args.reason, "--reason")
            wave_id = (args.wave_id or "").strip() or None
            if scope == "wave":
                if not wave_id:
                    raise ValueError("--wave-id is required when --scope is 'wave'")
                _find_wave(data, wave_id)
            elif wave_id:
                _find_wave(data, wave_id)
            current_rev = int(data.get("revision", 0))
            expected_rev = getattr(args, "expected_revision", None)
            if expected_rev is not None and current_rev != expected_rev:
                raise RuntimeError(f"Revision conflict: expected {expected_rev}, current is {current_rev}")
            entry_id = uuid.uuid4().hex
            now_iso = utc_now()
            approval = {
                "id": entry_id,
                "at": now_iso,
                "decision": decision,
                "actor": actor,
                "reason": reason,
                "scope": scope,
                "waveId": wave_id,
                "targetRevision": current_rev,
                "appliedRevision": current_rev + 1,
            }
            data.setdefault("approvals", []).append(approval)
            data["uiApproval"] = dict(approval)
            _append_audit_entry(
                data,
                action="approve",
                actor=actor,
                reason=reason,
                wave_id=wave_id,
                scope=scope,
                decision=decision,
                target_revision=current_rev,
                applied_revision=current_rev + 1,
                entry_id=entry_id,
                at=now_iso,
            )
            _set_health(data)
            _save_ledger_unlocked(ledger_path, data)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "ledgerPath": str(ledger_path),
                        "revision": data["revision"],
                        "approval": approval,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.ledger_action == "upsert-wave":
            allowed = set(ALLOWED_WAVE_STATUSES)
            if args.status is not None and args.status not in allowed:
                raise ValueError(
                    f"Invalid wave status: {args.status!r} (allowed: {', '.join(ALLOWED_STAGE_STATUSES)})"
                )
            sv = _parse_bool(args.snapshot_verified)
            pushed = _parse_bool(getattr(args, "pushed", None))
            waves: list[dict[str, Any]] = data.setdefault("waves", [])
            existing_wave = next((w for w in waves if w.get("id") == args.wave_id), None)
            prev_status = str((existing_wave or {}).get("status", "pending")).lower()

            # Schema v3 mechanical hard checks (enforced BEFORE mutating the wave; audited override required).
            override_violations: list[str] = []
            override_creds: tuple[str, str] | None = None
            if int(data.get("schemaVersion", 2)) >= 3:
                cur_findings = (existing_wave.get("findings") if isinstance(existing_wave, dict) else None) or {}
                next_status = args.status if args.status is not None else str((existing_wave or {}).get("status", "pending"))
                next_verified = sv if sv is not None else _is_verified_bool((existing_wave or {}).get("snapshotVerified"))
                next_p0 = args.p0 if args.p0 is not None else int(cur_findings.get("p0", 0))
                next_p1 = args.p1 if args.p1 is not None else int(cur_findings.get("p1", 0))
                next_snapshot_tree = (
                    args.snapshot_tree
                    if args.snapshot_tree is not None
                    else (existing_wave or {}).get("snapshotTreeB")
                )
                touches_completion_gate = (
                    args.status in {"committed", "done"}
                    or (
                        next_status in {"committed", "done"}
                        and any(v is not None for v in (sv, args.snapshot_tree, args.p0, args.p1))
                    )
                )
                next_repair = args.repair_count if args.repair_count is not None else int((existing_wave or {}).get("repairCount", 0) or 0)
                next_delta = args.delta_review_count if args.delta_review_count is not None else int((existing_wave or {}).get("deltaReviewCount", 0) or 0)
                override_violations = _collect_wave_policy_violations(
                    args.wave_id,
                    status=next_status,
                    snapshot_verified=next_verified,
                    p0=next_p0,
                    p1=next_p1,
                    repair_count=next_repair if args.repair_count is not None or touches_completion_gate else 0,
                    delta_review_count=next_delta if args.delta_review_count is not None or touches_completion_gate else 0,
                    last_verified_exit_code=(existing_wave or {}).get("lastVerifiedExitCode"),
                    snapshot_tree_b=next_snapshot_tree,
                    last_verified_tree=(existing_wave or {}).get("lastVerifiedTree"),
                    check_completion_gate=touches_completion_gate,
                )
                if override_violations:
                    override_creds = _require_audited_override(override_violations, args)

            wave = existing_wave
            if wave is None:
                wave = {
                    "id": args.wave_id, "title": args.title or args.wave_id, "status": "pending",
                    "dependsOn": [], "requirements": [], "worktree": None, "branch": data.get("branch"),
                    "workspaceId": None, "execAgentId": None, "model": None, "reviewTier": "single",
                    "reviewRationale": None, "snapshotTreeB": None, "snapshotVerified": False,
                    "repairCount": 0, "deltaReviewCount": 0,
                    "findings": {"p0": 0, "p1": 0, "p2": 0, "p3Dropped": 0}, "reviewers": [],
                    "commitSha": None, "metrics": None, "nextAction": None,
                    "lastVerifiedTree": None, "lastVerifiedCmd": None, "lastVerifiedExitCode": None,
                    "pushed": None, "deadlineAt": None,
                }
                waves.append(wave)
            simple_fields = {
                "title": args.title, "status": args.status, "worktree": args.worktree, "branch": args.branch,
                "workspaceId": args.workspace_id, "execAgentId": args.exec_agent_id, "model": args.model,
                "reviewTier": args.review_tier, "reviewRationale": args.review_rationale, "snapshotTreeB": args.snapshot_tree,
                "repairCount": args.repair_count, "deltaReviewCount": args.delta_review_count, "commitSha": args.commit_sha,
                "metrics": args.metrics, "nextAction": args.next_action, "deadlineAt": getattr(args, "deadline_at", None),
            }
            for key, val in simple_fields.items():
                if val is not None:
                    wave[key] = val
            if pushed is not None:
                wave["pushed"] = pushed
            deps = _parse_csv(args.depends_on)
            if deps is not None:
                wave["dependsOn"] = deps
            reqs = _parse_csv(args.requirements)
            if reqs is not None:
                wave["requirements"] = reqs
            if sv is not None:
                wave["snapshotVerified"] = sv
            findings = wave.setdefault("findings", {"p0": 0, "p1": 0, "p2": 0, "p3Dropped": 0})
            for key, val in (("p0", args.p0), ("p1", args.p1), ("p2", args.p2), ("p3Dropped", args.p3_dropped)):
                if val is not None:
                    findings[key] = val
            now_ts = utc_now()
            wave["updatedAt"] = now_ts
            if args.status in {"committed", "done"}:
                if args.next_action is None and prev_status not in {"committed", "done"}:
                    wave["nextAction"] = None
                for rev in wave.get("reviewers", []):
                    if isinstance(rev, dict) and str(rev.get("status", "")).lower() in {"running", "reviewing"}:
                        rev["status"] = "done"
                        rev["updatedAt"] = now_ts
            if args.status in {
                "executing",
                "running",
                "reviewing",
                "repairing",
                "awaiting_user",
                "slice_reached",
                "committed",
                "done",
                "full-stop",
            }:
                _clear_terminal_active_run(data, wave_id=args.wave_id)
            audit_entry = None
            if override_violations and override_creds is not None:
                audit_entry = _append_audit_entry(
                    data,
                    action="override",
                    actor=override_creds[0],
                    reason=override_creds[1],
                    wave_id=args.wave_id,
                    scope="override",
                    violations=override_violations,
                )
            if args.status is not None:
                _reduce_ledger_status(data)
            _set_health(data)
            _save_ledger_unlocked(ledger_path, data)
            out_payload: dict[str, Any] = {"ok": True, "wave": wave}
            if audit_entry is not None:
                out_payload["overrideAudit"] = audit_entry
            print(json.dumps(out_payload, ensure_ascii=False, indent=2))
            return 0

        if args.ledger_action == "add-reviewer":
            wave = _find_wave(data, args.wave_id)
            raw_status = getattr(args, "status", None)
            if raw_status is not None and raw_status not in ALLOWED_REVIEWER_STATUSES:
                raise ValueError(
                    f"Invalid reviewer status: {raw_status!r} (allowed: {', '.join(ALLOWED_REVIEWER_STATUSES)})"
                )
            p0 = getattr(args, "p0", None)
            p1 = getattr(args, "p1", None)
            p2 = getattr(args, "p2", None)
            for fname, fval in (("--p0", p0), ("--p1", p1), ("--p2", p2)):
                if fval is not None and fval < 0:
                    raise ValueError(f"{fname} must be a non-negative integer")
            has_findings_update = any(v is not None for v in (p0, p1, p2))

            reviewers: list[dict[str, Any]] = wave.setdefault("reviewers", [])
            entry = next((r for r in reviewers if r.get("agentId") == args.agent_id), None)
            if getattr(args, "only_if_open", False):
                if entry is None:
                    print(json.dumps({
                        "ok": True,
                        "waveId": args.wave_id,
                        "skipped": True,
                        "reason": "reviewer_not_found",
                    }, ensure_ascii=False, indent=2))
                    return 0
                cur_status = str(entry.get("status", "")).strip().lower()
                cur_verdict = entry.get("verdict")
                cur_has_terminal_verdict = (
                    isinstance(cur_verdict, str)
                    and bool(cur_verdict.strip())
                    and cur_verdict.strip().lower() not in {"pending", "in_progress", "running", "reviewing"}
                )
                if cur_status not in {"running", "reviewing"} or cur_has_terminal_verdict:
                    print(json.dumps({
                        "ok": True,
                        "waveId": args.wave_id,
                        "skipped": True,
                        "reason": "reviewer_already_settled",
                        "reviewer": entry,
                    }, ensure_ascii=False, indent=2))
                    return 0
            is_new = entry is None
            if entry is None:
                entry = {"agentId": args.agent_id, "model": args.model, "status": "running", "verdict": None}
                reviewers.append(entry)
            elif args.model:
                entry["model"] = args.model
            reviewer_round = getattr(args, "round", None)
            if reviewer_round is not None:
                entry["round"] = reviewer_round

            findings_obj: dict[str, int] | None = None
            if has_findings_update:
                prev_f = entry.get("findings") if isinstance(entry.get("findings"), dict) else {}
                findings_obj = {
                    "p0": p0 if p0 is not None else int(prev_f.get("p0", 0) or 0),
                    "p1": p1 if p1 is not None else int(prev_f.get("p1", 0) or 0),
                    "p2": p2 if p2 is not None else int(prev_f.get("p2", 0) or 0),
                }
                entry["findings"] = findings_obj

            raw_verdict = args.verdict
            if raw_verdict is not None or has_findings_update:
                normalized_verdict = _normalize_reviewer_verdict(
                    raw_verdict if raw_verdict is not None else entry.get("verdict"),
                    findings_obj,
                )
                entry["verdict"] = normalized_verdict

            final_verdict = entry.get("verdict")
            has_terminal_verdict = (
                isinstance(final_verdict, str)
                and bool(final_verdict.strip())
                and final_verdict.strip().lower() not in {"pending", "in_progress", "running", "reviewing"}
            ) or has_findings_update

            if raw_status is not None:
                entry["status"] = raw_status
            elif has_terminal_verdict:
                entry["status"] = "done"
            elif is_new:
                entry["status"] = "running"

            entry["updatedAt"] = utc_now()
            completed_reviewers = [
                reviewer
                for reviewer in reviewers
                if str(reviewer.get("status", "")).lower() in {"done", "completed"}
            ]
            delta_reviewers = [
                reviewer
                for reviewer in reviewers
                if reviewer.get("round") == "delta"
            ]
            review_base = 2 if str(wave.get("reviewTier", "single")).lower() == "dual" else 1
            delta_review_count = int(wave.get("deltaReviewCount", 0) or 0)
            warning = None
            if len(delta_reviewers) > delta_review_count or len(completed_reviewers) > review_base + delta_review_count:
                warning = (
                    f"Completed reviewers ({len(completed_reviewers)}) exceed the configured review budget. "
                    "Update deltaReviewCount explicitly before relying on Schema v3 completion gates."
                )
            _set_health(data)
            _save_ledger_unlocked(ledger_path, data)
            out_reviewer: dict[str, Any] = {"ok": True, "waveId": args.wave_id, "reviewer": entry}
            if warning is not None:
                out_reviewer["warning"] = warning
            print(json.dumps(out_reviewer, ensure_ascii=False, indent=2))
            return 0

        raise ValueError(f"Unknown ledger action: {args.ledger_action}")


def _normalize_reviewer_verdict(verdict: str | None, findings: dict[str, int] | None) -> str | None:
    cleaned = verdict.strip() if isinstance(verdict, str) else ""
    low = cleaned.lower()
    if low == "lgtm":
        cleaned = "LGTM"
        low = "lgtm"
    elif low == "changes-requested":
        cleaned = "changes_requested"
        low = "changes_requested"

    if findings is not None:
        parts: list[str] = []
        if findings["p0"] > 0:
            parts.append(f"{findings['p0']} P0")
        if findings["p1"] > 0:
            parts.append(f"{findings['p1']} P1")
        if findings["p2"] > 0:
            parts.append(f"{findings['p2']} P2")
        if not cleaned or low in {"changes_requested", "approved", "lgtm", "pending"}:
            return ", ".join(parts) if parts else "LGTM"
    return cleaned or None


def _parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)



def _cmd_selftest_baseline(_args: argparse.Namespace) -> int:
    """Fault-injection verification in an isolated temporary Git repository."""
    import tempfile

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="wave_ops_selftest_") as td:
        root = Path(td)
        repo = root / "repo"
        repo.mkdir()
        run_git(repo, ["init", "-b", "main"])
        run_git(repo, ["config", "user.email", "selftest@example.invalid"])
        run_git(repo, ["config", "user.name", "Selftest"])
        (repo / "base.txt").write_text("v1\n", encoding="utf-8")
        run_git(repo, ["add", "base.txt"])
        run_git(repo, ["commit", "-m", "init"])

        # 1. Untracked new file included in TREE_B
        (repo / "base.txt").write_text("v2\n", encoding="utf-8")
        (repo / "new_untracked.txt").write_text("hello untracked\n", encoding="utf-8")
        snap_b = compute_snapshot(repo)
        assert "new_untracked.txt" in snap_b["files"]["untracked"]
        tree_b = snap_b["tree"]
        results.append({"test": "untracked_in_snapshot", "passed": True, "tree": tree_b})

        # 2. Secondary edit to already-M file caught by verify (exit code 2)
        (repo / "base.txt").write_text("tampered by reviewer\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            rc_tamper = cmd_verify(argparse.Namespace(repo=str(repo), expected_tree=tree_b, check_staged=False))
        assert rc_tamper == 2
        results.append({"test": "secondary_edit_detected", "passed": True})
        (repo / "base.txt").write_text("v2\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_verify(argparse.Namespace(repo=str(repo), expected_tree=tree_b, check_staged=False)) == 0

        # 3. Unstaged/untracked file missing from staging caught by --check-staged (exit code 2)
        run_git(repo, ["add", "base.txt"])  # intentionally omit new_untracked.txt
        with contextlib.redirect_stdout(io.StringIO()):
            rc_partial = cmd_verify(argparse.Namespace(repo=str(repo), expected_tree=tree_b, check_staged=True))
        assert rc_partial == 2
        results.append({"test": "partial_staging_detected", "passed": True})

        # 4. export-review captures untracked content & readonly snapshot matches TREE_B (and re-run overwrites RO dir)
        ro_dir = root / "ro_snap"
        patch_out = root / "review.md"
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                rc = cmd_export_review(
                    argparse.Namespace(
                        repo=str(repo),
                        baseline="HEAD",
                        from_tree=None,
                        to_tree=None,
                        out=str(patch_out),
                        readonly_snapshot=str(ro_dir),
                        max_bytes=0,
                    )
                )
                assert rc == 0
        assert "hello untracked" in patch_out.read_text(encoding="utf-8")
        assert (ro_dir / "new_untracked.txt").read_text(encoding="utf-8") == "hello untracked\n"
        results.append({"test": "export_review_and_readonly_snapshot", "passed": True})

        # 5. B->C delta export excludes unchanged files
        (repo / "base.txt").write_text("v3-fixed\n", encoding="utf-8")
        snap_c = compute_snapshot(repo)
        delta_out = root / "delta.md"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cmd_export_review(
                argparse.Namespace(
                    repo=str(repo),
                    baseline=None,
                    from_tree=tree_b,
                    to_tree=snap_c["tree"],
                    out=str(delta_out),
                    readonly_snapshot=None,
                    max_bytes=0,
                )
            )
        assert rc == 0
        delta_txt = delta_out.read_text(encoding="utf-8")
        assert "v3-fixed" in delta_txt and "new_untracked.txt" not in delta_txt
        results.append({"test": "delta_export_B_to_C", "passed": True})

        # 6. dirty-pack preserves WIP without mutating working tree
        pack_dir = root / "dirty_pack"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cmd_dirty_pack(argparse.Namespace(repo=str(repo), out=str(pack_dir)))
        assert rc == 0
        assert (pack_dir / "wip.patch").exists() and (pack_dir / "manifest.json").exists()
        assert compute_snapshot(repo)["tree"] == snap_c["tree"]
        results.append({"test": "dirty_pack_non_destructive", "passed": True})

        # 7. Persistent ledger + emit-paseo-metadata round-trip
        ledger_file = default_ledger_path(repo)
        assert not (repo / "wave-cockpit-ledger.json").exists()
        buf = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()):
            cmd_ledger(
                argparse.Namespace(
                    repo=str(repo),
                    file=None,
                    ledger_action="init",
                    project="SelftestProj",
                    goal="Verify ledger",
                    mode="long-run",
                    schema_version=2,
                    branch="main",
                    baseline_sha=snap_c["head"],
                    stage="Stage 1",
                    orchestrator_id="orch-1",
                    context_limit=300000,
                )
            )
            cmd_ledger(
                argparse.Namespace(
                    repo=str(repo),
                    file=None,
                    ledger_action="upsert-wave",
                    wave_id="W1",
                    title="Core Wave",
                    status="reviewing",
                    depends_on="",
                    requirements="R1,R2",
                    worktree=str(repo),
                    branch="main",
                    workspace_id="wks_1",
                    exec_agent_id="ag_1",
                    model="codex/gpt-6.3-astra (high)",
                    review_tier="single",
                    review_rationale="local adapter",
                    snapshot_tree=snap_c["tree"],
                    snapshot_verified="true",
                    repair_count=0,
                    delta_review_count=0,
                    p0=0,
                    p1=1,
                    p2=0,
                    p3_dropped=2,
                    commit_sha=None,
                    metrics="0 warnings",
                    next_action="fix 1 P1",
                )
            )
            cmd_ledger(
                argparse.Namespace(
                    repo=str(repo),
                    file=None,
                    ledger_action="checkpoint",
                    wave_id="W1",
                    verified_cmd="pytest -q",
                    note="clean pass",
                )
            )
        with contextlib.redirect_stdout(buf):
            cmd_ledger(argparse.Namespace(repo=str(repo), file=None, ledger_action="emit-paseo-metadata"))
        emitted = json.loads(buf.getvalue())
        assert "waveCockpit" in emitted and emitted["waveCockpit"]["waves"][0]["id"] == "W1"
        assert emitted["waveCockpit"]["git"]["dirty"] is True
        saved = load_ledger(ledger_file)
        assert saved["waves"][0]["snapshotVerified"] is True and len(saved["checkpoints"]) == 1
        assert compute_snapshot(repo)["tree"] == snap_c["tree"]
        results.append({"test": "ledger_persistence_and_paseo_metadata", "passed": True})

        # 7b. Init refuses overwrite and --force keeps revision monotonic.
        isolated_ledger = root / "isolated-ledger.json"
        init_base = argparse.Namespace(repo=None, file=str(isolated_ledger), ledger_action="init", project="Isolated", goal="init", mode="fast", branch=None, baseline_sha=None, stage="Stage 0", orchestrator_id=None, context_limit=300000, force=False)
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(init_base) == 0
        first_revision = load_ledger(isolated_ledger)["revision"]
        try:
            cmd_ledger(init_base)
            raise AssertionError("ledger init must reject overwrite")
        except FileExistsError:
            pass
        with contextlib.redirect_stdout(io.StringIO()):
            force_init_args = vars(init_base).copy()
            force_init_args["force"] = True
            assert cmd_ledger(argparse.Namespace(**force_init_args)) == 0
        assert load_ledger(isolated_ledger)["revision"] == first_revision + 1
        results.append({"test": "ledger_init_overwrite_guard", "passed": True})

        # 8. Four concurrent CLI writers retain every revision and wave.
        before_revision = load_ledger(ledger_file)["revision"]
        script_path = str(Path(__file__).resolve())
        commands = []
        for idx in range(4):
            if idx % 2 == 0:
                commands.append([sys.executable, script_path, "ledger", "--repo", str(repo), "upsert-wave", "--wave-id", f"W{idx + 2}", "--status", "executing"])
            else:
                commands.append([sys.executable, script_path, "ledger", "--repo", str(repo), "set-state", "--stage", f"Stage {idx}"])
        procs = [subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for cmd in commands]
        outputs = [proc.communicate(timeout=20) for proc in procs]
        assert all(proc.returncode == 0 for proc in procs), outputs
        concurrent_saved = load_ledger(ledger_file)
        assert concurrent_saved["revision"] == before_revision + 4
        assert {wave["id"] for wave in concurrent_saved["waves"]} >= {"W1", "W2", "W4"}
        results.append({"test": "concurrent_ledger_writers", "passed": True, "writes": 4})

        # 9. Checkpoint execution and cache behavior are proven by an external counter.
        counter_file = root / "verify-count.txt"
        marker_file = root / "verify-fail.marker"
        counter_file.write_text("0", encoding="utf-8")
        python_cmd = '"' + str(sys.executable).replace('"', '\\"') + '"'
        counter_literal = repr(str(counter_file))
        marker_literal = repr(str(marker_file))
        verify_code = (
            f"from pathlib import Path; p=Path({counter_literal}); n=int(p.read_text()) if p.exists() else 0; p.write_text(str(n+1)); "
            f"__import__('sys').exit(3) if Path({marker_literal}).exists() else None"
        )
        success_cmd = f'{python_cmd} -c "{verify_code}"'
        success_ns = argparse.Namespace(repo=str(repo), file=None, ledger_action="checkpoint", wave_id="W1", verified_cmd=None, run=success_cmd, no_cache=False, note="success")
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(success_ns) == 0
        assert counter_file.read_text(encoding="utf-8") == "1"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(success_ns) == 0
        assert counter_file.read_text(encoding="utf-8") == "1"
        force_args = vars(success_ns).copy()
        force_args["no_cache"] = True
        force_ns = argparse.Namespace(**force_args)
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(force_ns) == 0
        assert counter_file.read_text(encoding="utf-8") == "2"
        marker_file.write_text("fail\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(force_ns) == 3
        marker_file.unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(success_ns) == 0
        assert counter_file.read_text(encoding="utf-8") == "4"
        saved = load_ledger(ledger_file)
        last_wave = saved["waves"][0]
        assert last_wave["lastVerifiedTree"] == saved["checkpoints"][-1]["tree"]
        assert last_wave["lastVerifiedCmd"] == success_cmd and last_wave["lastVerifiedExitCode"] == 0
        assert saved["checkpoints"][-1]["cached"] is False
        results.append({"test": "checkpoint_run_and_content_cache", "passed": True})

        # 10. Run lease guards detect drift/expiry, enforce required agent-id, and reject terminal operations.
        try:
            cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="start", wave_id="W1", agent_id="", workspace_id="wks", timeout_sec=1800, next_action="verify", force=False))
            raise AssertionError("empty agent-id must be rejected")
        except ValueError:
            pass
        start_ns = argparse.Namespace(repo=str(repo), file=None, run_action="start", wave_id="W1", agent_id="agent", workspace_id="wks", timeout_sec=1800, next_action="verify", force=False)
        start_buf = io.StringIO()
        with contextlib.redirect_stdout(start_buf):
            assert cmd_run(start_ns) == 0
        run_id = json.loads(start_buf.getvalue())["activeRun"]["runId"]
        try:
            cmd_run(start_ns)
            raise AssertionError("running lease must reject a second start")
        except RuntimeError:
            pass
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="heartbeat", run_id=run_id, note="alive")) == 0
        (repo / "lease-drift.txt").write_text("drift\n", encoding="utf-8")
        rec_buf = io.StringIO()
        with contextlib.redirect_stdout(rec_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="reconcile", run_id=run_id, expected_tree=None)) == 2
        assert json.loads(rec_buf.getvalue())["drift"] is True
        with _ledger_lock(ledger_file):
            lease_data = load_ledger(ledger_file)
            lease_data["activeRun"]["deadlineAt"] = "2000-01-01T00:00:00Z"
            lease_data["waves"][0]["status"] = "executing"
            _save_ledger_unlocked(ledger_file, lease_data)
        heartbeat_buf = io.StringIO()
        with contextlib.redirect_stdout(heartbeat_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="heartbeat", run_id=run_id, note="late")) == 2
        hb_payload = json.loads(heartbeat_buf.getvalue())
        assert hb_payload["expired"] is True and hb_payload["activeRun"].get("endedAt")
        post_hb = load_ledger(ledger_file)
        assert post_hb["waves"][0]["status"] == "blocked"
        history_before = len(post_hb["runHistory"])
        assert any(item.get("runId") == run_id for item in post_hb["runHistory"])
        try:
            cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=run_id, state="failed", error="selftest"))
            raise AssertionError("terminal lease must reject stop")
        except RuntimeError:
            pass
        assert len(load_ledger(ledger_file)["runHistory"]) == history_before
        # Timed-out leases remain deduplicated in runHistory when a replacement starts.
        replacement_buf = io.StringIO()
        with contextlib.redirect_stdout(replacement_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="start", wave_id="W1", agent_id="agent2", workspace_id="wks", timeout_sec=1800, next_action="finish", force=False)) == 0
        assert sum(1 for item in load_ledger(ledger_file)["runHistory"] if item.get("runId") == run_id) == 1
        replacement_id = json.loads(replacement_buf.getvalue())["activeRun"]["runId"]
        # Reconcile timeout also sets endedAt, blocks the wave, and archives cleanly.
        with _ledger_lock(ledger_file):
            lease_data = load_ledger(ledger_file)
            lease_data["activeRun"]["deadlineAt"] = "2000-01-01T00:00:00Z"
            _save_ledger_unlocked(ledger_file, lease_data)
        rec_exp_buf = io.StringIO()
        with contextlib.redirect_stdout(rec_exp_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="reconcile", run_id=replacement_id, expected_tree=None)) == 2
        rec_exp = json.loads(rec_exp_buf.getvalue())
        assert rec_exp["expired"] is True and rec_exp["activeRun"].get("endedAt") and rec_exp["waveStatus"] == "blocked"
        assert sum(1 for item in load_ledger(ledger_file)["runHistory"] if item.get("runId") == replacement_id) == 1
        # Start a final clean run and stop as completed.
        final_buf = io.StringIO()
        with contextlib.redirect_stdout(final_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="start", wave_id="W1", agent_id="agent3", workspace_id="wks", timeout_sec=1800, next_action="finish", force=False)) == 0
        final_id = json.loads(final_buf.getvalue())["activeRun"]["runId"]
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=final_id, state="completed", error=None)) == 0
        assert load_ledger(ledger_file)["activeRun"]["state"] == "completed"
        results.append({"test": "run_lease_lifecycle", "passed": True})

        # 11. Review export refuses implicit truncation and allows explicit truncation.
        (repo / "非 ASCII 文件.txt").write_text("utf8 path\n", encoding="utf-8")
        try:
            cmd_export_review(argparse.Namespace(repo=str(repo), baseline="HEAD", from_tree=None, to_tree=None, out=None, readonly_snapshot=None, max_bytes=-1, allow_truncate=False))
            raise AssertionError("negative max-bytes must be rejected")
        except ValueError:
            pass
        trunc_buf = io.StringIO()
        with contextlib.redirect_stdout(trunc_buf):
            rc = cmd_export_review(argparse.Namespace(repo=str(repo), baseline="HEAD", from_tree=None, to_tree=None, out=None, readonly_snapshot=None, max_bytes=1, allow_truncate=False))
        assert rc == 3
        trunc_meta = json.loads(trunc_buf.getvalue())
        assert trunc_meta["filesBySize"] and trunc_meta["truncated"] is False
        assert any("非 ASCII 文件.txt" in item["path"] for item in trunc_meta["filesBySize"])
        trunc_out = root / "truncated.md"
        with contextlib.redirect_stdout(trunc_buf := io.StringIO()):
            rc = cmd_export_review(argparse.Namespace(repo=str(repo), baseline="HEAD", from_tree=None, to_tree=None, out=str(trunc_out), readonly_snapshot=None, max_bytes=1, allow_truncate=True))
        assert rc == 0 and json.loads(trunc_buf.getvalue())["truncated"] is True
        results.append({"test": "export_review_truncation_guard", "passed": True})

        # 13. Workspace ownership and repository metadata stay bound to the ledger.
        workspace_ledger = git_common_dir(repo) / "workspace-ownership-ledger.json"
        empty_workspace_ledger = git_common_dir(repo) / "workspace-empty-ledger.json"
        workspace_init = argparse.Namespace(
            repo=None,
            file=str(workspace_ledger),
            ledger_action="init",
            project="Workspace",
            goal="ownership",
            mode="fast",
            branch=None,
            baseline_sha=None,
            stage="Stage 0",
            orchestrator_id=None,
            context_limit=300000,
            workspace_id="wks_alpha",
            force=False,
        )
        empty_init_args = vars(workspace_init).copy()
        empty_init_args["file"] = str(empty_workspace_ledger)
        empty_init_args["workspace_id"] = ""
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(**empty_init_args)) == 0
            assert cmd_ledger(workspace_init) == 0
        assert load_ledger(empty_workspace_ledger)["ownerWorkspaceId"] is None
        assert load_ledger(workspace_ledger)["ownerWorkspaceId"] == "wks_alpha"
        metadata_buf = io.StringIO()
        with contextlib.redirect_stdout(metadata_buf):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(workspace_ledger), ledger_action="emit-paseo-metadata")) == 0
        metadata = json.loads(metadata_buf.getvalue())["waveCockpit"]
        assert metadata["ownerWorkspaceId"] == "wks_alpha"
        assert Path(metadata["ledgerPath"]).is_absolute() and Path(metadata["ledgerPath"]).is_file()
        assert metadata["repoPath"] == str(repo.resolve())
        subdir = repo / "nested"
        subdir.mkdir()
        previous_cwd = Path.cwd()
        try:
            os.chdir(subdir)
            subdir_metadata_buf = io.StringIO()
            with contextlib.redirect_stdout(subdir_metadata_buf):
                assert cmd_ledger(argparse.Namespace(repo=None, file=None, ledger_action="emit-paseo-metadata")) == 0
        finally:
            os.chdir(previous_cwd)
        subdir_metadata = json.loads(subdir_metadata_buf.getvalue())["waveCockpit"]
        assert subdir_metadata["repoPath"] == str(repo.resolve())
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(
                argparse.Namespace(
                    repo=None,
                    file=str(workspace_ledger),
                    ledger_action="set-state",
                    stage=None,
                    status=None,
                    orchestrator_id=None,
                    context_used=None,
                    context_limit=None,
                    handoff_inc=False,
                    workspace_id="wks_beta",
                )
            ) == 0
        assert load_ledger(workspace_ledger)["ownerWorkspaceId"] == "wks_beta"
        worktree_git_dir = git_common_dir(repo) / "worktrees" / "selftest-wt"
        worktree_git_dir.mkdir(parents=True)
        worktree_root = root / "linked-worktree"
        (worktree_root / ".git").mkdir(parents=True)
        relative_gitdir = os.path.relpath(worktree_root / ".git", worktree_git_dir)
        (worktree_git_dir / "gitdir").write_text(relative_gitdir + "\n", encoding="utf-8")
        worktree_ledger = worktree_git_dir / "worktree-ledger.json"
        worktree_ledger.write_text(json.dumps(load_ledger(workspace_ledger), ensure_ascii=False), encoding="utf-8")
        worktree_metadata_buf = io.StringIO()
        with contextlib.redirect_stdout(worktree_metadata_buf):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(worktree_ledger), ledger_action="emit-paseo-metadata")) == 0
        worktree_metadata = json.loads(worktree_metadata_buf.getvalue())["waveCockpit"]
        assert worktree_metadata["repoPath"] == str(worktree_root.resolve())
        results.append({"test": "ledger_workspace_ownership_metadata", "passed": True})
        _rmtree_force(ro_dir)

        # 14. Read-only snapshot keeps internal symlinks safe and rejects escaping symlinks.
        sym_repo = root / "sym_repo"
        sym_repo.mkdir()
        run_git(sym_repo, ["init", "-b", "main"])
        run_git(sym_repo, ["config", "user.email", "selftest@example.invalid"])
        run_git(sym_repo, ["config", "user.name", "Selftest"])
        (sym_repo / "real.txt").write_text("inside\n", encoding="utf-8")
        os.symlink("real.txt", sym_repo / "internal_link.txt")
        run_git(sym_repo, ["add", "."])
        run_git(sym_repo, ["commit", "-m", "init symlink"])
        ro_sym = root / "ro_sym"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_export_review(
                argparse.Namespace(
                    repo=str(sym_repo),
                    baseline=None,
                    from_tree=None,
                    to_tree=None,
                    out=None,
                    readonly_snapshot=str(ro_sym),
                    max_bytes=0,
                    allow_truncate=False,
                )
            ) == 0
        assert (ro_sym / "internal_link.txt").is_symlink()
        assert (ro_sym / "internal_link.txt").read_text(encoding="utf-8") == "inside\n"
        _rmtree_force(ro_sym)
        outside_file = root / "outside_secret.txt"
        outside_file.write_text("keep writable\n", encoding="utf-8")
        outside_file.chmod(0o644)
        os.symlink(str(outside_file), sym_repo / "escape_link.txt")
        try:
            cmd_export_review(
                argparse.Namespace(
                    repo=str(sym_repo),
                    baseline=None,
                    from_tree=None,
                    to_tree=None,
                    out=None,
                    readonly_snapshot=str(ro_sym),
                    max_bytes=0,
                    allow_truncate=False,
                )
            )
            raise AssertionError("escaping symlink must be rejected")
        except ValueError:
            pass
        assert bool(outside_file.stat().st_mode & stat.S_IWUSR)
        if ro_sym.exists():
            _rmtree_force(ro_sym)
        results.append({"test": "readonly_snapshot_symlink_safety", "passed": True})

        # 15. Cross-repo --file resolution & trailing --repo/--file CLI positions work outside git cwd.
        outside_cwd = root / "outside_cwd"
        outside_cwd.mkdir()
        status_proc = subprocess.run(
            [sys.executable, script_path, "ledger", "status", "--file", str(ledger_file)],
            cwd=str(outside_cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        assert status_proc.returncode == 0, status_proc.stderr
        cp_proc = subprocess.run(
            [
                sys.executable,
                script_path,
                "ledger",
                "checkpoint",
                "--file",
                str(ledger_file),
                "--wave-id",
                "W1",
                "--run",
                f'{python_cmd} -c "import os; print(os.getcwd())"',
                "--no-cache",
                "--note",
                "cross-repo",
            ],
            cwd=str(outside_cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        assert cp_proc.returncode == 0, cp_proc.stderr
        cp_out = json.loads(cp_proc.stdout)["checkpoint"]
        assert cp_out["tree"] == compute_snapshot(repo)["tree"]
        assert str(repo.resolve()) in cp_out["summary"]
        run_proc = subprocess.run(
            [
                sys.executable,
                script_path,
                "run",
                "start",
                "--file",
                str(ledger_file),
                "--wave-id",
                "W1",
                "--agent-id",
                "agent_xrepo",
                "--timeout-sec",
                "1800",
            ],
            cwd=str(outside_cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        assert run_proc.returncode == 0, run_proc.stderr
        xrepo_run = json.loads(run_proc.stdout)["activeRun"]
        assert xrepo_run["startTree"] == compute_snapshot(repo)["tree"]
        stop_proc = subprocess.run(
            [
                sys.executable,
                script_path,
                "run",
                "stop",
                "--file",
                str(ledger_file),
                "--run-id",
                xrepo_run["runId"],
                "--state",
                "completed",
            ],
            cwd=str(outside_cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        assert stop_proc.returncode == 0, stop_proc.stderr
        missing_agent_proc = subprocess.run(
            [sys.executable, script_path, "run", "start", "--file", str(ledger_file), "--wave-id", "W1"],
            cwd=str(outside_cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing_agent_proc.returncode != 0
        results.append({"test": "cross_repo_file_arg_and_cli_positions", "passed": True})

        # 16. Stale .reclaim gate and orphan .lock are automatically recovered.
        stale_ledger = root / "stale-lock-ledger.json"
        stale_lock = stale_ledger.with_name(stale_ledger.name + ".lock")
        stale_gate = stale_lock.with_suffix(".reclaim")
        stale_lock.write_text(json.dumps({"token": "dead", "pid": 999999, "at": "2000-01-01T00:00:00Z"}), encoding="utf-8")
        stale_gate.write_text(json.dumps({"token": "dead", "pid": 999999, "at": "2000-01-01T00:00:00Z"}), encoding="utf-8")
        old_ts = time.time() - 30.0
        os.utime(stale_lock, (old_ts, old_ts))
        os.utime(stale_gate, (old_ts, old_ts))
        with _ledger_lock(stale_ledger, timeout_sec=5.0):
            assert stale_lock.exists()
        assert not stale_lock.exists() and not stale_gate.exists()
        results.append({"test": "stale_reclaim_gate_recovery", "passed": True})

        # 17. Idempotent run stop handles repeated same-state stops (active and archived) while rejecting conflicts.
        idem_buf = io.StringIO()
        with contextlib.redirect_stdout(idem_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="start", wave_id="W1", agent_id="agent_idem", workspace_id="wks", timeout_sec=1800, next_action="idem", force=True)) == 0
        idem_run_id = json.loads(idem_buf.getvalue())["activeRun"]["runId"]
        first_stop_buf = io.StringIO()
        with contextlib.redirect_stdout(first_stop_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="timed_out", error="watchdog deadline")) == 0
        assert json.loads(first_stop_buf.getvalue())["idempotent"] is False
        rev_after_stop = load_ledger(ledger_file)["revision"]
        hist_after_stop = len(load_ledger(ledger_file)["runHistory"])
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="timed_out", error="watchdog deadline")) == 0
        assert load_ledger(ledger_file)["revision"] == rev_after_stop
        assert len(load_ledger(ledger_file)["runHistory"]) == hist_after_stop
        try:
            cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="completed", error=None))
            raise AssertionError("conflicting terminal state must be rejected")
        except (RuntimeError, RunConflictError):
            pass
        # Advancing the timed-out wave forward clears stale terminal activeRun while keeping runHistory idempotent.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=None, ledger_action="upsert-wave", wave_id="W1", title=None,
                status="reviewing", worktree=None, branch=None, workspace_id=None, exec_agent_id=None,
                model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=None,
                repair_count=None, delta_review_count=None, commit_sha=None, metrics=None, next_action=None,
                deadline_at=None, pushed=None, depends_on=None, requirements=None, p0=None, p1=None, p2=None,
                p3_dropped=None, allow_override=False, override_reason=None, actor=None,
            )) == 0
        assert load_ledger(ledger_file)["activeRun"] is None
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="timed_out", error="watchdog deadline")) == 0
        # Supersede with a newer run, then confirm stopping the older archived timed_out run is still idempotent.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="start", wave_id="W1", agent_id="agent_idem2", workspace_id="wks", timeout_sec=1800, next_action="next", force=False)) == 0
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="timed_out", error="watchdog deadline")) == 0
        try:
            cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id="nonexistent-run-id", state="timed_out", error=None))
            raise AssertionError("unknown runId must be rejected")
        except RuntimeError:
            pass
        results.append({"test": "idempotent_run_stop", "passed": True})

        # 18. Verification command timeout kills the entire child process group (no orphan grandchild).
        if os.name != "nt":
            orphan_marker = root / "orphan-alive.txt"
            orphan_pid_file = root / "orphan.pid"
            spawn_helper = root / "spawn_orphan.py"
            spawn_helper.write_text(
                "import pathlib, subprocess, sys, time\n"
                f"marker = {repr(str(orphan_marker))}\n"
                f"pid_file = {repr(str(orphan_pid_file))}\n"
                "gc = subprocess.Popen([sys.executable, '-c', f'import pathlib, time; time.sleep(2.5); pathlib.Path({marker!r}).write_text(\"alive\")'])\n"
                "pathlib.Path(pid_file).write_text(str(gc.pid), encoding='utf-8')\n"
                "time.sleep(10)\n",
                encoding="utf-8",
            )
            child_script = f'{python_cmd} "{spawn_helper}"'
            timeout_ns = argparse.Namespace(
                repo=str(repo),
                file=None,
                ledger_action="checkpoint",
                wave_id="W1",
                verified_cmd=None,
                run=child_script,
                no_cache=True,
                timeout_sec=1,
                note="timeout-pgroup",
            )
            timeout_buf = io.StringIO()
            with contextlib.redirect_stdout(timeout_buf):
                rc_timeout = cmd_ledger(timeout_ns)
            assert rc_timeout == 124, timeout_buf.getvalue()
            assert "timed out" in json.loads(timeout_buf.getvalue())["checkpoint"]["summary"]
            assert orphan_pid_file.exists(), "grandchild pid file was not created before timeout"
            grandchild_pid = int(orphan_pid_file.read_text(encoding="utf-8").strip())
            time.sleep(0.2)
            try:
                os.kill(grandchild_pid, 0)
                raise AssertionError(f"grandchild pid {grandchild_pid} survived process-group timeout")
            except ProcessLookupError:
                pass
            assert not orphan_marker.exists()
            for bad_timeout in (0, -5):
                try:
                    _run_verification(repo, f'{python_cmd} -c "print(1)"', snap_c["tree"], True, timeout_sec=bad_timeout)
                    raise AssertionError(f"non-positive timeout_sec={bad_timeout} must be rejected")
                except ValueError:
                    pass
            results.append({"test": "verification_timeout_process_group_cleanup", "passed": True})

        # 19. Extended lockfile digest invalidates verification cache on yarn.lock mutation.
        yarn_lock = repo / "yarn.lock"
        yarn_lock.write_text("# yarn lockfile v1\na@1.0.0:\n", encoding="utf-8")
        yarn_counter = root / "yarn-verify-count.txt"
        yarn_counter.write_text("0", encoding="utf-8")
        yarn_cmd = f'{python_cmd} -c "from pathlib import Path; p=Path({repr(str(yarn_counter))}); p.write_text(str(int(p.read_text())+1))"'
        snap_before_yarn = compute_snapshot(repo)["tree"]
        res1 = _run_verification(repo, yarn_cmd, snap_before_yarn, False)
        res2 = _run_verification(repo, yarn_cmd, snap_before_yarn, False)
        assert res1["cached"] is False and res2["cached"] is True and yarn_counter.read_text(encoding="utf-8") == "1"
        yarn_lock.write_text("# yarn lockfile v1\na@2.0.0:\n", encoding="utf-8")
        res3 = _run_verification(repo, yarn_cmd, snap_before_yarn, False)
        assert res3["cached"] is False and yarn_counter.read_text(encoding="utf-8") == "2"
        results.append({"test": "extended_lockfile_cache_invalidation", "passed": True})

        # 20. Schema v1/v2/v3/v4 version preservation & unknown-field passthrough.
        for ver in (1, 2, 3, 4):
            fx = root / f"fixture-v{ver}.json"
            fx_payload: dict[str, Any] = {
                "schemaVersion": ver,
                "ownerWorkspaceId": "wks_fx",
                "revision": 1,
                "goal": f"v{ver}",
                "mode": "extreme" if ver >= 3 else "standard",
                "stage": "Stage 0",
                "status": "scouting",
                "orchestrator": {"contextUsedTokens": 0, "contextLimitTokens": 300000, "handoffCount": 0, "x_customOrch": "keep"},
                "waves": [{"id": "W1", "title": "Wave 1", "status": "executing", "x_waveExt": {"tag": ver}}],
                "x_topLevelFuture": {"keep": True, "ver": ver},
            }
            fx.write_text(json.dumps(fx_payload, ensure_ascii=False), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                assert cmd_ledger(
                    argparse.Namespace(
                        repo=None,
                        file=str(fx),
                        ledger_action="set-state",
                        stage="Stage 1",
                        status=None,
                        mode=None,
                        orchestrator_id=None,
                        context_used=None,
                        context_limit=None,
                        handoff_inc=False,
                        workspace_id=None,
                    )
                ) == 0
            reloaded = json.loads(fx.read_text(encoding="utf-8"))
            assert reloaded["schemaVersion"] == ver, f"v{ver} mutated to {reloaded['schemaVersion']}"
            assert reloaded["x_topLevelFuture"] == {"keep": True, "ver": ver}
            assert reloaded["orchestrator"]["x_customOrch"] == "keep"
            assert reloaded["waves"][0]["x_waveExt"] == {"tag": ver}
            meta_fx_buf = io.StringIO()
            with contextlib.redirect_stdout(meta_fx_buf):
                assert cmd_ledger(argparse.Namespace(repo=str(repo), file=str(fx), ledger_action="emit-paseo-metadata")) == 0
            meta_fx = json.loads(meta_fx_buf.getvalue())["waveCockpit"]
            assert meta_fx["schemaVersion"] == ver
            assert meta_fx["x_topLevelFuture"] == {"keep": True, "ver": ver}
            assert "runHistory" not in meta_fx
        results.append({"test": "schema_version_preservation_and_unknown_passthrough", "passed": True})

        # 21. Explicit migration v1 -> v2 -> v3 -> v2 rollback (with extreme guard & lossless round-trip).
        mig_ledger = root / "migrate-ledger.json"
        mig_ledger.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "goal": "migrate-me",
                    "mode": "standard",
                    "stage": "Stage 0",
                    "status": "scouting",
                    "waves": [],
                    "x_preserved": "alpha",
                }
            ),
            encoding="utf-8",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=2, force=False, actor=None, reason=None)) == 0
        assert load_ledger(mig_ledger)["schemaVersion"] == 2
        rev_v2 = load_ledger(mig_ledger)["revision"]
        # Idempotent migrate to same version does not bump revision.
        mig_idem_buf = io.StringIO()
        with contextlib.redirect_stdout(mig_idem_buf):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=2, force=False, actor=None, reason=None)) == 0
        assert json.loads(mig_idem_buf.getvalue())["migrated"] is False
        assert load_ledger(mig_ledger)["revision"] == rev_v2
        # Upgrade v2 -> v3, switch to extreme, verify v3 -> v2 rollback blocked without --force.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=3, force=False, actor="tester", reason="enable v3")) == 0
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="set-state", stage=None, status=None, mode="extreme", orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, extreme_round="R2", extreme_max_rounds=3, extreme_baseline="p95=120ms", extreme_ui_track="true")) == 0
        v3_data = load_ledger(mig_ledger)
        assert v3_data["schemaVersion"] == 3 and v3_data["mode"] == "extreme"
        assert v3_data["extreme"]["round"] == "R2" and v3_data["extreme"]["uiTrack"] is True
        try:
            cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=2, force=False, actor=None, reason=None))
            raise AssertionError("v3 extreme -> v2 rollback must require --force")
        except PolicyViolationError:
            pass
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=2, force=True, actor=None, reason=None)) == 0
        rolled_back = json.loads(mig_ledger.read_text(encoding="utf-8"))
        assert rolled_back["schemaVersion"] == 2 and rolled_back["mode"] == "standard"
        assert rolled_back["x_preserved"] == "alpha" and rolled_back["extreme"]["round"] == "R2"
        # Re-upgrade v2 -> v3 preserves prior auditLog and extreme metadata losslessly.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=3, force=False, actor="tester", reason="re-upgrade")) == 0
        reupgraded = load_ledger(mig_ledger)
        assert reupgraded["schemaVersion"] == 3 and len(reupgraded["auditLog"]) >= 2 and reupgraded["extreme"]["baselineNote"] == "p95=120ms"
        # Downgrade 3->2, tamper with unverified committed wave in v2, confirm re-upgrade 2->3 is blocked without audited override.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=2, force=True, actor="tester", reason="tmp rollback")) == 0
            assert cmd_ledger(argparse.Namespace(
                repo=None, file=str(mig_ledger), ledger_action="upsert-wave", wave_id="W-BYPASS", title="Bypass attempt",
                status="committed", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None,
                exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None,
                snapshot_verified="false", repair_count=3, delta_review_count=0, p0=1, p1=0, p2=0, p3_dropped=0,
                commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None,
                override_actor=None, override_reason=None,
            )) == 0
        try:
            cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=3, force=False, actor="tester", reason="sneak back", override_actor=None, override_reason=None))
            raise AssertionError("migrate 2->3 must reject unverified/over-budget waves without audited override")
        except PolicyViolationError:
            pass
        mig_ovr_buf = io.StringIO()
        with contextlib.redirect_stdout(mig_ovr_buf):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(mig_ledger), ledger_action="migrate", to_version=3, force=False, actor="tester", reason="recover with audit", override_actor="huajin", override_reason="audited v2->v3 import")) == 0
        mig_ovr_out = json.loads(mig_ovr_buf.getvalue())
        assert mig_ovr_out["overrideAudit"]["action"] == "override" and len(mig_ovr_out["overrideAudit"]["violations"]) >= 3
        # String "false" for snapshotVerified must NEVER be coerced to True during migrate or set-state.
        str_bool_ledger = root / "str-bool-ledger.json"
        str_bool_ledger.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "goal": "str-bool",
                    "mode": "standard",
                    "stage": "Stage 3",
                    "status": "reviewing",
                    "waves": [{"id": "W1", "title": "StrBool", "status": "committed", "snapshotVerified": "false", "findings": {"p0": 0, "p1": 0}}],
                }
            ),
            encoding="utf-8",
        )
        try:
            cmd_ledger(argparse.Namespace(repo=None, file=str(str_bool_ledger), ledger_action="migrate", to_version=3, force=False, actor="tester", reason="str-bool", override_actor=None, override_reason=None))
            raise AssertionError('string "false" snapshotVerified must fail v2->v3 migration')
        except PolicyViolationError:
            pass
        str_bool_v3 = root / "str-bool-v3.json"
        str_bool_v3.write_text(
            json.dumps(
                {
                    "schemaVersion": 3,
                    "goal": "str-bool-v3",
                    "mode": "standard",
                    "stage": "Stage 3",
                    "status": "reviewing",
                    "waves": [{"id": "W1", "title": "StrBool", "status": "committed", "snapshotVerified": "false", "findings": {"p0": 0, "p1": 0}}],
                }
            ),
            encoding="utf-8",
        )
        try:
            cmd_ledger(argparse.Namespace(repo=None, file=str(str_bool_v3), ledger_action="set-state", stage="Stage 5", status="full-stop", mode=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, override_actor=None, override_reason=None))
            raise AssertionError('string "false" snapshotVerified must fail set-state full-stop')
        except PolicyViolationError:
            pass
        results.append({"test": "schema_migrate_upgrade_and_rollback", "passed": True})

        # 22. Native extreme mode init & emit-paseo-metadata schemaVersion preservation.
        ext_ledger = root / "extreme-ledger.json"
        try:
            cmd_ledger(argparse.Namespace(repo=str(repo), file=str(ext_ledger), ledger_action="init", project="Ext", goal="extreme-v2-fail", mode="extreme", schema_version=2, branch=None, baseline_sha=None, stage="Extreme · R1", orchestrator_id=None, context_limit=300000, workspace_id="wks_ext", force=False))
            raise AssertionError("extreme mode must reject schemaVersion=2")
        except ValueError:
            pass
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(repo=str(repo), file=str(ext_ledger), ledger_action="init", project="Ext", goal="extreme-v3", mode="extreme", schema_version=3, branch=None, baseline_sha=None, stage="Extreme · R1", orchestrator_id="orch_ext", context_limit=300000, workspace_id="wks_ext", force=False, extreme_round="R1", extreme_max_rounds=3, extreme_baseline="mem=400MB", extreme_ui_track="false")) == 0
        ext_meta_buf = io.StringIO()
        with contextlib.redirect_stdout(ext_meta_buf):
            assert cmd_ledger(argparse.Namespace(repo=str(repo), file=str(ext_ledger), ledger_action="emit-paseo-metadata")) == 0
        ext_meta = json.loads(ext_meta_buf.getvalue())["waveCockpit"]
        assert ext_meta["schemaVersion"] == 3 and ext_meta["mode"] == "extreme" and ext_meta["extreme"]["baselineNote"] == "mem=400MB"
        results.append({"test": "native_extreme_mode_and_metadata_projection", "passed": True})

        # 23. Schema v3 mechanical hard checks & audited override enforcement.
        base_wave_ns = dict(
            repo=None, file=str(ext_ledger), ledger_action="upsert-wave", wave_id="W1", title="Extreme Core",
            status="executing", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None,
            exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None,
            snapshot_verified="false", repair_count=0, delta_review_count=0, p0=0, p1=1, p2=0, p3_dropped=0,
            commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None,
            override_actor=None, override_reason=None,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(**base_wave_ns)) == 0
        # Exceeding repair budget without override fails with PolicyViolationError.
        try:
            cmd_ledger(argparse.Namespace(**{**base_wave_ns, "repair_count": 3}))
            raise AssertionError("repairCount > 2 must require audited override")
        except PolicyViolationError:
            pass
        # Marking committed with unverified snapshot & p1=1 without full actor+reason fails.
        try:
            cmd_ledger(argparse.Namespace(**{**base_wave_ns, "status": "committed", "override_actor": "huajin", "override_reason": "  "}))
            raise AssertionError("blank override_reason must be rejected")
        except PolicyViolationError:
            pass
        # Providing BOTH override_actor and override_reason succeeds and writes auditLog.
        ovr_buf = io.StringIO()
        with contextlib.redirect_stdout(ovr_buf):
            assert cmd_ledger(argparse.Namespace(**{**base_wave_ns, "status": "committed", "repair_count": 3, "override_actor": "huajin", "override_reason": "emergency hotfix sign-off"})) == 0
        ovr_out = json.loads(ovr_buf.getvalue())
        assert ovr_out["overrideAudit"]["actor"] == "huajin" and ovr_out["overrideAudit"]["reason"] == "emergency hotfix sign-off"
        assert len(ovr_out["overrideAudit"]["violations"]) >= 2
        assert load_ledger(ext_ledger)["auditLog"][-1]["action"] == "override"
        # Clean completion gate passes without override when verified and P0/P1 == 0.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(**{**base_wave_ns, "wave_id": "W2", "status": "committed", "snapshot_verified": "true", "p0": 0, "p1": 0, "repair_count": 1})) == 0
        # set-state --status committed|done|full-stop must also enforce wave completion gates on v3.
        try:
            cmd_ledger(argparse.Namespace(
                repo=None, file=str(ext_ledger), ledger_action="set-state", stage="Stage 5", status="full-stop", mode=None,
                orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None,
                override_actor=None, override_reason=None,
            ))
            raise AssertionError("set-state --status full-stop must reject unverified/P1 waves without audited override")
        except PolicyViolationError:
            pass
        st_ovr_buf = io.StringIO()
        with contextlib.redirect_stdout(st_ovr_buf):
            assert cmd_ledger(argparse.Namespace(
                repo=None, file=str(ext_ledger), ledger_action="set-state", stage="Stage 5", status="full-stop", mode=None,
                orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None,
                override_actor="huajin", override_reason="audited full-stop override",
            )) == 0
        assert json.loads(st_ovr_buf.getvalue())["overrideAudit"]["action"] == "override"
        results.append({"test": "v3_mechanical_budget_and_gate_override_audit", "passed": True})

        # 24. Audited ledger approve with optimistic revision lock & v2 rejection.
        v2_only = root / "v2-only.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(v2_only), ledger_action="init", project="V2", goal="v2", mode="standard", schema_version=2, branch=None, baseline_sha=None, stage="Stage 0", orchestrator_id=None, context_limit=300000, workspace_id="wks_v2", force=False)) == 0
        try:
            cmd_ledger(argparse.Namespace(repo=None, file=str(v2_only), ledger_action="approve", decision="approved", actor="huajin", reason="ok", scope="full-stop", wave_id=None, expected_revision=None))
            raise AssertionError("approve on v2 must be rejected")
        except PolicyViolationError:
            pass
        cur_ext_rev = load_ledger(ext_ledger)["revision"]
        try:
            cmd_ledger(argparse.Namespace(repo=None, file=str(ext_ledger), ledger_action="approve", decision="approved", actor="huajin", reason="stale", scope="full-stop", wave_id=None, expected_revision=cur_ext_rev + 99))
            raise AssertionError("mismatched expected_revision must fail")
        except RuntimeError:
            pass
        app_buf = io.StringIO()
        with contextlib.redirect_stdout(app_buf):
            assert cmd_ledger(argparse.Namespace(repo=None, file=str(ext_ledger), ledger_action="approve", decision="approved", actor="huajin", reason="verified on real Paseo", scope="full-stop", wave_id=None, expected_revision=cur_ext_rev)) == 0
        app_out = json.loads(app_buf.getvalue())
        assert app_out["approval"]["appliedRevision"] == app_out["revision"]
        ext_final = load_ledger(ext_ledger)
        assert ext_final["uiApproval"]["decision"] == "approved" and ext_final["uiApproval"]["actor"] == "huajin"
        assert len(ext_final["approvals"]) == 1 and ext_final["auditLog"][-1]["action"] == "approve"
        assert ext_final["auditLog"][-1]["targetRevision"] == app_out["approval"]["targetRevision"]
        assert ext_final["auditLog"][-1]["appliedRevision"] == app_out["approval"]["appliedRevision"]
        # Verify CLI exit code 4 on policy violation.
        pv_proc = subprocess.run(
            [sys.executable, script_path, "ledger", "approve", "--file", str(v2_only), "--decision", "approved", "--actor", "huajin", "--reason", "try"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert pv_proc.returncode == POLICY_VIOLATION_EXIT, (pv_proc.returncode, pv_proc.stderr)
        results.append({"test": "v3_audited_approval_and_optimistic_revision_lock", "passed": True})

        # 25. run start preserves repairing wave status, and completing a wave auto-closes running/reviewing reviewers.
        rep_ledger = root / "repairing-and-reviewers.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="init", project="Rep", goal="repair-and-close",
                mode="standard", schema_version=3, branch=None, baseline_sha=None, stage="Stage 2",
                orchestrator_id="orch_rep", context_limit=300000, workspace_id="wks_rep", force=False,
            )) == 0
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="upsert-wave", wave_id="W1", title="Repair wave",
                status="pending", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id="wks_wt_1",
                exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None,
                snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None,
                p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None,
                override_actor=None, override_reason=None,
            )) == 0
            # Pending wave transitions to executing on run start.
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), run_action="start", wave_id="W1", agent_id="exec_1",
                workspace_id="wks_wt_1", timeout_sec=1800, next_action="exec", force=False,
            )) == 0
            assert _find_wave(load_ledger(rep_ledger), "W1")["status"] == "executing"
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), run_action="stop", run_id=None, state="completed", error=None,
            )) == 0
            # Repairing wave preserves repairing across run start.
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="upsert-wave", wave_id="W1", title=None,
                status="repairing", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None,
                exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None,
                snapshot_verified=None, repair_count=1, delta_review_count=None, p0=None, p1=None, p2=None,
                p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None,
                override_actor=None, override_reason=None,
            )) == 0
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), run_action="start", wave_id="W1", agent_id="repair_exec_1",
                workspace_id="wks_wt_1", timeout_sec=1800, next_action="fix P1", force=False,
            )) == 0
            assert _find_wave(load_ledger(rep_ledger), "W1")["status"] == "repairing"
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), run_action="stop", run_id=None, state="completed", error=None,
            )) == 0
            # Add running, reviewing, and failed reviewers, then mark wave done -> active reviewers auto-close to done.
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="add-reviewer", wave_id="W1",
                agent_id="rev_running", model="codex", status="running", verdict="LGTM",
            )) == 0
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="add-reviewer", wave_id="W1",
                agent_id="rev_reviewing", model="neon", status="reviewing", verdict=None,
            )) == 0
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="add-reviewer", wave_id="W1",
                agent_id="rev_failed", model="codex", status="failed", verdict="crashed",
            )) == 0
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="upsert-wave", wave_id="W1", title=None,
                status="done", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None,
                exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None,
                snapshot_verified="true", repair_count=None, delta_review_count=None, p0=0, p1=0, p2=None,
                p3_dropped=None, commit_sha="abc1234", metrics=None, next_action=None, pushed=None, deadline_at=None,
                override_actor=None, override_reason=None,
            )) == 0
        final_revs = {r["agentId"]: r for r in _find_wave(load_ledger(rep_ledger), "W1")["reviewers"]}
        assert final_revs["rev_running"]["status"] == "done" and final_revs["rev_running"]["verdict"] == "LGTM"
        assert final_revs["rev_reviewing"]["status"] == "done" and final_revs["rev_reviewing"]["verdict"] is None
        assert final_revs["rev_failed"]["status"] == "failed" and final_revs["rev_failed"]["verdict"] == "crashed"
        results.append({"test": "repairing_lease_preservation_and_reviewer_autoclose", "passed": True})

        # 26. checkpoint --verified-cmd --exit-code records post-stream verification and rejects invalid flag combos.
        for bad_args in (
            argparse.Namespace(repo=str(repo), file=str(rep_ledger), ledger_action="checkpoint", wave_id="W1", verified_cmd=None, run=None, exit_code=0, no_cache=False, note="missing cmd"),
            argparse.Namespace(repo=str(repo), file=str(rep_ledger), ledger_action="checkpoint", wave_id="W1", verified_cmd="echo ok", run="echo ok", exit_code=0, no_cache=False, note="both run and exit_code"),
            argparse.Namespace(repo=str(repo), file=str(rep_ledger), ledger_action="checkpoint", wave_id="W1", verified_cmd="echo ok", run=None, exit_code=-1, no_cache=False, note="negative exit"),
            argparse.Namespace(repo=str(repo), file=str(rep_ledger), ledger_action="checkpoint", wave_id="W1", verified_cmd="echo ok", run=None, exit_code=256, no_cache=False, note="overflow posix exit"),
        ):
            try:
                cmd_ledger(bad_args)
                raise AssertionError(f"invalid checkpoint args must fail: {bad_args}")
            except ValueError:
                pass
        rec_ok_buf = io.StringIO()
        with contextlib.redirect_stdout(rec_ok_buf):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="checkpoint", wave_id="W1",
                verified_cmd="cargo xtask check --full", run=None, exit_code=0, no_cache=False, note="streamed full gate pass",
            )) == 0
        rec_ok_out = json.loads(rec_ok_buf.getvalue())
        assert rec_ok_out["ok"] is True and rec_ok_out["checkpoint"]["exitCode"] == 0
        saved_ok_wave = _find_wave(load_ledger(rep_ledger), "W1")
        assert saved_ok_wave["lastVerifiedExitCode"] == 0
        assert saved_ok_wave["lastVerifiedCmd"] == "cargo xtask check --full"
        assert saved_ok_wave["lastVerifiedTree"] == rec_ok_out["checkpoint"]["tree"]
        rec_fail_buf = io.StringIO()
        with contextlib.redirect_stdout(rec_fail_buf):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rep_ledger), ledger_action="checkpoint", wave_id="W1",
                verified_cmd="cargo xtask check --full", run=None, exit_code=2, no_cache=False, note="streamed full gate fail",
            )) == 2
        rec_fail_out = json.loads(rec_fail_buf.getvalue())
        assert rec_fail_out["ok"] is False and rec_fail_out["checkpoint"]["exitCode"] == 2
        assert _find_wave(load_ledger(rep_ledger), "W1")["lastVerifiedExitCode"] == 2
        results.append({"test": "checkpoint_verified_cmd_exit_code", "passed": True})

        # 27. Skill evals.json manifest structure & referenced file integrity (when run inside skill directory).
        skill_root = Path(__file__).resolve().parent.parent
        evals_path = skill_root / "evals" / "evals.json"
        if evals_path.is_file():
            eval_doc = json.loads(evals_path.read_text(encoding="utf-8"))
            assert eval_doc.get("skill_name") == "charles-multi-agent-dev"
            eval_items = eval_doc.get("evals")
            assert isinstance(eval_items, list) and len(eval_items) >= 21, f"expected >=21 evals, got {len(eval_items) if isinstance(eval_items, list) else type(eval_items)}"
            seen_ids: set[str] = set()
            pos_count = 0
            neg_count = 0
            for item in eval_items:
                eid = item.get("id")
                assert isinstance(eid, str) and eid.strip() and eid not in seen_ids, f"duplicate/invalid eval id: {eid!r}"
                seen_ids.add(eid)
                assert isinstance(item.get("prompt"), str) and item["prompt"].strip()
                assert isinstance(item.get("trigger_expected"), bool)
                if item["trigger_expected"]:
                    pos_count += 1
                else:
                    neg_count += 1
                for rel_file in item.get("files", []):
                    assert isinstance(rel_file, str) and (skill_root / rel_file).is_file(), f"missing eval file ref: {rel_file}"
                for assertion in item.get("assertions", []):
                    assert assertion.get("type") in {"contains", "not_contains"}
                    assert isinstance(assertion.get("value"), str) and assertion["value"].strip()
            assert pos_count >= 18 and neg_count >= 2
            results.append({"test": "evals_manifest_integrity", "passed": True, "count": len(eval_items)})
        else:
            results.append({"test": "evals_manifest_integrity", "passed": True, "skipped": "standalone"})

        # 28. add-reviewer auto-sets done on terminal verdict, keeps pending running, persists p0/p1/p2, and errors list allowed statuses.
        rev_auto_ledger = root / "reviewer-auto-ledger.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), ledger_action="init", project="RevAuto", goal="reviewer semantics",
                mode="standard", schema_version=3, branch=None, baseline_sha=None, stage="Stage 3",
                orchestrator_id="orch_ra", context_limit=300000, workspace_id="wks_ra", force=False,
            )) == 0
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), ledger_action="upsert-wave", wave_id="W1", title="Rev Auto",
                status="reviewing", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None,
                exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None,
                snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None,
                p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None,
                override_actor=None, override_reason=None,
            )) == 0
            # Pending verdict without explicit status stays running.
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), ledger_action="add-reviewer", wave_id="W1",
                agent_id="rev_pending", model="codex/gpt-5.4", status=None, verdict="pending",
                p0=None, p1=None, p2=None,
            )) == 0
            # Lowercase lgtm without explicit status normalizes to LGTM and auto-transitions to done.
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), ledger_action="add-reviewer", wave_id="W1",
                agent_id="rev_lgtm", model="codex/gpt-5.4", status=None, verdict="lgtm",
                p0=0, p1=0, p2=0,
            )) == 0
            # Generic changes-requested with p0/p1/p2 stores findings, formats verdict, and auto-transitions to done.
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), ledger_action="add-reviewer", wave_id="W1",
                agent_id="rev_findings", model="antigravity/gemini-4", status=None, verdict="changes-requested",
                p0=1, p1=2, p2=3,
            )) == 0
        ra_revs = {r["agentId"]: r for r in _find_wave(load_ledger(rev_auto_ledger), "W1")["reviewers"]}
        assert ra_revs["rev_pending"]["status"] == "running" and ra_revs["rev_pending"]["verdict"] == "pending"
        assert ra_revs["rev_lgtm"]["status"] == "done" and ra_revs["rev_lgtm"]["verdict"] == "LGTM"
        assert ra_revs["rev_lgtm"]["findings"] == {"p0": 0, "p1": 0, "p2": 0}
        assert ra_revs["rev_findings"]["status"] == "done" and ra_revs["rev_findings"]["verdict"] == "1 P0, 2 P1, 3 P2"
        assert ra_revs["rev_findings"]["findings"] == {"p0": 1, "p1": 2, "p2": 3}
        # Invalid status error explicitly lists allowed values.
        try:
            cmd_ledger(argparse.Namespace(
                repo=None, file=str(rev_auto_ledger), ledger_action="set-state", stage=None, status="verifying",
                mode=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False,
                workspace_id=None, override_actor=None, override_reason=None,
            ))
            raise AssertionError("invalid status must raise ValueError")
        except ValueError as exc:
            assert "allowed:" in str(exc) and "reviewing" in str(exc)
        results.append({"test": "reviewer_autodone_findings_and_allowed_status_errors", "passed": True})

        # 29. checkpoint --expected-tree blocks on drift (exit 2) before running verification, and heartbeat --extend-sec grants grace.
        cur_tree = compute_snapshot(repo)["tree"]
        cp_drift_marker = root / "should-not-run.txt"
        drift_cp_buf = io.StringIO()
        with contextlib.redirect_stdout(drift_cp_buf):
            rc_drift = cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), ledger_action="checkpoint", wave_id="W1",
                verified_cmd=None, exit_code=None,
                run=f'{python_cmd} -c "from pathlib import Path; Path({repr(str(cp_drift_marker))}).write_text(\'ran\')"',
                no_cache=True, timeout_sec=30, note="drift test", expected_tree="0" * 40,
            ))
        assert rc_drift == 2
        assert json.loads(drift_cp_buf.getvalue())["reason"] == "tree_drift"
        assert not cp_drift_marker.exists()
        assert len(load_ledger(rev_auto_ledger)["checkpoints"]) == 0
        # Matching expected_tree records cleanly.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), ledger_action="checkpoint", wave_id="W1",
                verified_cmd="cargo test", exit_code=0, run=None,
                no_cache=False, timeout_sec=30, note="match test", expected_tree=cur_tree,
            )) == 0
        assert len(load_ledger(rev_auto_ledger)["checkpoints"]) == 1
        # run heartbeat --extend-sec extends even an expired running lease and increments graceExtensions.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), run_action="start", wave_id="W1",
                agent_id="exec_grace", workspace_id="wks_ra", timeout_sec=60, next_action="compile", force=False,
            )) == 0
        started_active = load_ledger(rev_auto_ledger)["activeRun"]
        assert "lastHeartbeatNote" in started_active and started_active["lastHeartbeatNote"] is None
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), run_action="heartbeat",
                run_id=None, note="still compiling", extend_sec=None,
            )) == 0
        non_extend_hb = load_ledger(rev_auto_ledger)
        assert non_extend_hb["activeRun"]["lastHeartbeatNote"] == "still compiling"
        assert _find_wave(non_extend_hb, "W1")["nextAction"] == "compile"
        with _ledger_lock(rev_auto_ledger):
            gd = load_ledger(rev_auto_ledger)
            gd["activeRun"]["deadlineAt"] = "2000-01-01T00:00:00Z"
            _save_ledger_unlocked(rev_auto_ledger, gd)
        ext_hb_buf = io.StringIO()
        with contextlib.redirect_stdout(ext_hb_buf):
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(rev_auto_ledger), run_action="heartbeat",
                run_id=None, note="grace granted", extend_sec=300,
            )) == 0
        ext_hb = json.loads(ext_hb_buf.getvalue())
        assert ext_hb["extended"] is True and ext_hb["expired"] is False
        assert ext_hb["activeRun"]["graceExtensions"] == 1
        assert ext_hb["activeRun"]["lastHeartbeatNote"] == "grace granted"
        assert _find_wave(load_ledger(rev_auto_ledger), "W1")["nextAction"] == "compile"
        assert _parse_iso(ext_hb["activeRun"]["deadlineAt"]) > dt.datetime.now(dt.timezone.utc)
        legacy_hb_ledger = root / "legacy-heartbeat-ledger.json"
        legacy_hb_data = json.loads(json.dumps(load_ledger(rev_auto_ledger)))
        legacy_hb_data["activeRun"].pop("lastHeartbeatNote", None)
        for legacy_run in legacy_hb_data.get("activeRuns", []):
            if isinstance(legacy_run, dict):
                legacy_run.pop("lastHeartbeatNote", None)
        legacy_hb_ledger.write_text(json.dumps(legacy_hb_data), encoding="utf-8")
        assert load_ledger(legacy_hb_ledger)["activeRun"]["state"] == "running"
        results.append({"test": "checkpoint_expected_tree_and_heartbeat_grace_extension", "passed": True})

        # 30. Monorepo subdirectory lockfiles (Cargo.lock / Package.resolved) invalidate verification cache.
        nested_pkg = repo / "crates" / "core"
        nested_pkg.mkdir(parents=True, exist_ok=True)
        nested_cargo_lock = nested_pkg / "Cargo.lock"
        nested_cargo_lock.write_text("# lock v1\n", encoding="utf-8")
        macos_pkg = repo / "macos"
        macos_pkg.mkdir(parents=True, exist_ok=True)
        nested_swift_lock = macos_pkg / "Package.resolved"
        nested_swift_lock.write_text('{"version": 2, "pins": []}\n', encoding="utf-8")
        mono_counter = root / "mono-verify-count.txt"
        mono_counter.write_text("0", encoding="utf-8")
        mono_cmd = f'{python_cmd} -c "from pathlib import Path; p=Path({repr(str(mono_counter))}); p.write_text(str(int(p.read_text())+1))"'
        snap_mono = compute_snapshot(repo)["tree"]
        m1 = _run_verification(repo, mono_cmd, snap_mono, False)
        m2 = _run_verification(repo, mono_cmd, snap_mono, False)
        assert m1["cached"] is False and m2["cached"] is True and mono_counter.read_text(encoding="utf-8") == "1"
        nested_cargo_lock.write_text("# lock v2\n", encoding="utf-8")
        m3 = _run_verification(repo, mono_cmd, snap_mono, False)
        assert m3["cached"] is False and mono_counter.read_text(encoding="utf-8") == "2"
        nested_swift_lock.write_text('{"version": 2, "pins": [{"identity": "x"}]}\n', encoding="utf-8")
        m4 = _run_verification(repo, mono_cmd, snap_mono, False)
        assert m4["cached"] is False and mono_counter.read_text(encoding="utf-8") == "3"
        results.append({"test": "monorepo_nested_lockfile_cache_invalidation", "passed": True})

        # 31. Dual-policy leases (liveness vs slice), repeated sliding extensions, slice_reached, and awaiting_user.
        policy_ledger = root / "policy-ledger.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(policy_ledger), ledger_action="init",
                goal="dual-policy", project="policy-demo", mode="standard",
                branch=None, baseline_sha=None, stage="Stage 2", orchestrator_id="orch_p",
                context_limit=300000, workspace_id="wks_p", force=True, schema_version=3,
            )) == 0
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(policy_ledger), ledger_action="upsert-wave",
                wave_id="W1", title="Standard wave", status="executing",
                depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None,
                exec_agent_id=None, model=None, review_tier=None, review_rationale=None,
                snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None,
                p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None,
                next_action=None, pushed=None, deadline_at=None, override_actor=None, override_reason=None,
            )) == 0
        std_start_buf = io.StringIO()
        with contextlib.redirect_stdout(std_start_buf):
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(policy_ledger), run_action="start", wave_id="W1",
                agent_id="exec_live", workspace_id="wks_p", timeout_sec=900, policy="auto", next_action=None, force=False,
            )) == 0
        std_run = json.loads(std_start_buf.getvalue())["activeRun"]
        assert std_run["policy"] == "liveness"
        # Sliding heartbeat can extend multiple times cleanly without hard cap.
        for expected_ext in (1, 2):
            hb_buf = io.StringIO()
            with contextlib.redirect_stdout(hb_buf):
                assert cmd_run(argparse.Namespace(
                    repo=str(repo), file=str(policy_ledger), run_action="heartbeat",
                    run_id=std_run["runId"], note=f"sliding {expected_ext}", extend_sec=600,
                )) == 0
            assert json.loads(hb_buf.getvalue())["activeRun"]["graceExtensions"] == expected_ext
        # Explicit slice policy stops cleanly into slice_reached (NOT blocked!).
        slice_start_buf = io.StringIO()
        with contextlib.redirect_stdout(slice_start_buf):
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(policy_ledger), run_action="start", wave_id="W1",
                agent_id="exec_slice", workspace_id="wks_p", timeout_sec=1800, policy="slice", next_action=None, force=True,
            )) == 0
        slice_run = json.loads(slice_start_buf.getvalue())["activeRun"]
        assert slice_run["policy"] == "slice"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(
                repo=str(repo), file=str(policy_ledger), run_action="stop",
                run_id=slice_run["runId"], state="slice_reached", error="时间片到点，等待检查点与续跑",
            )) == 0
        after_slice = load_ledger(policy_ledger)
        assert after_slice["activeRun"]["state"] == "slice_reached"
        assert after_slice["waves"][0]["status"] == "slice_reached"
        # Moving to awaiting_user clears terminal slice_reached activeRun cleanly without entering blocked.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(policy_ledger), ledger_action="upsert-wave",
                wave_id="W1", title=None, status="awaiting_user",
                depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None,
                exec_agent_id=None, model=None, review_tier=None, review_rationale=None,
                snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None,
                p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None,
                next_action="待确认 UI 样板页截图", pushed=None, deadline_at=None, override_actor=None, override_reason=None,
            )) == 0
        after_await = load_ledger(policy_ledger)
        assert after_await["waves"][0]["status"] == "awaiting_user"
        assert after_await["activeRun"] is None
        results.append({"test": "dual_policy_and_non_blocking_states", "passed": True})

        # 32. Porcelain v2 snapshots remain byte-for-byte equivalent to the v1/temp-index reference.
        def reference_snapshot(test_repo: Path) -> dict[str, Any]:
            ref_head = run_git(test_repo, ["rev-parse", "--verify", "HEAD"], check=False)
            ref_branch = run_git(test_repo, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
            ref_head_value = ref_head.stdout.strip() if ref_head.returncode == 0 else None
            ref_branch_value = ref_branch.stdout.strip() if ref_branch.returncode == 0 else None
            ref_staged_res = run_git(test_repo, ["write-tree"], check=False)
            ref_staged_tree = ref_staged_res.stdout.strip() if ref_staged_res.returncode == 0 else None
            ref_real_index = git_index_path(test_repo)
            ref_fd, ref_tmp_name = tempfile.mkstemp(prefix="wave_ops_ref_idx_")
            os.close(ref_fd)
            ref_tmp_index = Path(ref_tmp_name)
            try:
                if ref_real_index.exists():
                    import shutil as _ref_shutil
                    _ref_shutil.copy2(ref_real_index, ref_tmp_index)
                else:
                    ref_tmp_index.unlink(missing_ok=True)
                ref_env = {"GIT_INDEX_FILE": str(ref_tmp_index)}
                run_git(test_repo, ["add", "-A"], env=ref_env)
                ref_tree_res = run_git(test_repo, ["write-tree"], env=ref_env, check=False)
                ref_tree = ref_tree_res.stdout.strip() if ref_tree_res.returncode == 0 else None
            finally:
                ref_tmp_index.unlink(missing_ok=True)
            ref_files = parse_porcelain(test_repo)
            return {
                "tree": ref_tree,
                "stagedTree": ref_staged_tree,
                "dirty": bool(ref_files["staged"] or ref_files["unstaged"] or ref_files["untracked"]),
                "branch": ref_branch_value,
                "head": ref_head_value,
                "files": ref_files,
            }

        diff_repo = root / "porcelain-v2-diff"
        diff_repo.mkdir()
        run_git(diff_repo, ["init", "-b", "main"])
        run_git(diff_repo, ["config", "user.email", "selftest@example.invalid"])
        run_git(diff_repo, ["config", "user.name", "Selftest"])
        (diff_repo / "base.txt").write_text("base\n", encoding="utf-8")
        run_git(diff_repo, ["add", "base.txt"])
        run_git(diff_repo, ["commit", "-m", "base"])
        def assert_snapshot_equivalent() -> None:
            actual = compute_snapshot(diff_repo)
            expected = reference_snapshot(diff_repo)
            assert {key: actual[key] for key in expected} == expected, (actual, expected)

        assert_snapshot_equivalent()  # clean
        (diff_repo / "staged.txt").write_text("staged\n", encoding="utf-8")
        run_git(diff_repo, ["add", "staged.txt"])
        assert_snapshot_equivalent()  # staged only
        run_git(diff_repo, ["reset", "HEAD"])
        run_git(diff_repo, ["clean", "-fd"])
        run_git(diff_repo, ["checkout", "HEAD", "--", "."])
        (diff_repo / "base.txt").write_text("worktree\n", encoding="utf-8")
        assert_snapshot_equivalent()  # worktree only
        (diff_repo / "未跟踪 文件.txt").write_text("untracked\n", encoding="utf-8")
        assert_snapshot_equivalent()  # untracked and UTF-8/space path
        run_git(diff_repo, ["clean", "-fd"])
        run_git(diff_repo, ["mv", "base.txt", "renamed file.txt"])
        assert_snapshot_equivalent()  # rename
        run_git(diff_repo, ["reset", "HEAD"])
        run_git(diff_repo, ["clean", "-fd"])
        run_git(diff_repo, ["checkout", "HEAD", "--", "."])
        run_git(diff_repo, ["rm", "base.txt"])
        assert_snapshot_equivalent()  # deletion
        run_git(diff_repo, ["reset", "HEAD"])
        run_git(diff_repo, ["clean", "-fd"])
        run_git(diff_repo, ["checkout", "HEAD", "--", "."])
        (diff_repo / "base.txt").unlink()
        assert_snapshot_equivalent()  # unstaged deletion
        run_git(diff_repo, ["reset", "HEAD"])
        run_git(diff_repo, ["clean", "-fd"])
        run_git(diff_repo, ["checkout", "HEAD", "--", "."])
        run_git(diff_repo, ["checkout", "-b", "conflict"])
        (diff_repo / "base.txt").write_text("conflict branch\n", encoding="utf-8")
        run_git(diff_repo, ["commit", "-am", "conflict branch"])
        run_git(diff_repo, ["checkout", "main"])
        (diff_repo / "base.txt").write_text("main branch\n", encoding="utf-8")
        run_git(diff_repo, ["commit", "-am", "main branch"])
        run_git(diff_repo, ["merge", "conflict"], check=False)
        assert_snapshot_equivalent()  # unmerged entry
        unborn_repo = root / "porcelain-v2-unborn"
        unborn_repo.mkdir()
        run_git(unborn_repo, ["init", "-b", "main"])
        assert {key: compute_snapshot(unborn_repo)[key] for key in ("tree", "stagedTree", "dirty", "branch", "head", "files")} == {
            key: reference_snapshot(unborn_repo)[key] for key in ("tree", "stagedTree", "dirty", "branch", "head", "files")
        }
        results.append({"test": "snapshot_porcelain_v2_differential_equivalence", "passed": True})

        # 33. Read-only snapshots reject unsafe destinations and only overwrite marked snapshots.
        ro_external = root / "ro-external"
        ro_external.mkdir()
        (ro_external / "keep.txt").write_text("keep\n", encoding="utf-8")
        ro_base_args = dict(repo=str(repo), baseline="HEAD", from_tree=None, to_tree=None, out=None, max_bytes=0, allow_truncate=False)
        for unsafe_path in (ro_external, repo, root):
            try:
                cmd_export_review(argparse.Namespace(**ro_base_args, readonly_snapshot=str(unsafe_path)))
                raise AssertionError(f"readonly export must reject {unsafe_path}")
            except ValueError as exc:
                assert "Refusing" in str(exc)
        ro_symlink_target = root / "ro-link-target"
        ro_symlink_target.mkdir()
        ro_symlink = root / "ro-link"
        ro_symlink.symlink_to(ro_symlink_target, target_is_directory=True)
        try:
            cmd_export_review(argparse.Namespace(**ro_base_args, readonly_snapshot=str(ro_symlink)))
            raise AssertionError("readonly export must reject symlink")
        except ValueError as exc:
            assert "symlink" in str(exc)
        ro_sentinel_link_target = root / "ro-sentinel-link-target.txt"
        ro_sentinel_link_target.write_text("outside\n", encoding="utf-8")
        ro_sentinel_link_dir = root / "ro-sentinel-link-dir"
        ro_sentinel_link_dir.mkdir()
        (ro_sentinel_link_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
        (ro_sentinel_link_dir / RO_SNAPSHOT_SENTINEL).symlink_to(ro_sentinel_link_target)
        try:
            cmd_export_review(argparse.Namespace(**ro_base_args, readonly_snapshot=str(ro_sentinel_link_dir)))
            raise AssertionError("sentinel symlink must be rejected")
        except ValueError as exc:
            assert "non-snapshot" in str(exc)
        assert (ro_sentinel_link_dir / "keep.txt").read_text(encoding="utf-8") == "keep\n"
        assert (ro_sentinel_link_dir / RO_SNAPSHOT_SENTINEL).is_symlink()
        ro_marked = root / "ro-marked"
        ro_marked.mkdir()
        (ro_marked / RO_SNAPSHOT_SENTINEL).write_text("old\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_export_review(argparse.Namespace(**ro_base_args, readonly_snapshot=str(ro_marked))) == 0
        assert (ro_marked / RO_SNAPSHOT_SENTINEL).is_file()
        chain_repo = root / "readonly-chain-repo"
        chain_repo.mkdir()
        run_git(chain_repo, ["init", "-b", "main"])
        run_git(chain_repo, ["config", "user.email", "selftest@example.invalid"])
        run_git(chain_repo, ["config", "user.name", "Selftest"])
        chain_dir = chain_repo / "a"
        chain_dir.mkdir()
        (chain_dir / "zlink").symlink_to("..")
        (chain_dir / "escape").symlink_to("zlink/../../outside")
        run_git(chain_repo, ["add", "a/zlink", "a/escape"])
        run_git(chain_repo, ["commit", "-m", "symlink chain"])
        chain_target = root / "chain-target"
        chain_target.mkdir()
        (chain_target / RO_SNAPSHOT_SENTINEL).write_text("old\n", encoding="utf-8")
        (chain_target / "keep.txt").write_text("keep\n", encoding="utf-8")
        chain_export_args = dict(ro_base_args)
        chain_export_args["repo"] = str(chain_repo)
        chain_export_args["readonly_snapshot"] = str(chain_target)
        try:
            cmd_export_review(argparse.Namespace(**chain_export_args))
            raise AssertionError("chained symlink must be rejected")
        except ValueError as exc:
            assert "Unsafe archive chained symlink target" in str(exc)
        assert (chain_target / "keep.txt").read_text(encoding="utf-8") == "keep\n"
        assert (chain_target / RO_SNAPSHOT_SENTINEL).read_text(encoding="utf-8") == "old\n"
        results.append({"test": "readonly_snapshot_safety_guard", "passed": True})

        # 34. Existing v3 counters and verification alignment cannot be bypassed by omitted flags.
        gate_ledger = root / "v3-gate-existing-counts.json"
        def gate_upsert(**updates: Any) -> argparse.Namespace:
            base_args = {
                "repo": str(repo), "file": str(gate_ledger), "ledger_action": "upsert-wave", "wave_id": "W1",
                "title": None, "status": None, "depends_on": None, "requirements": None, "worktree": None,
                "branch": None, "workspace_id": None, "exec_agent_id": None, "model": None, "review_tier": None,
                "review_rationale": None, "snapshot_tree": None, "snapshot_verified": None, "repair_count": None,
                "delta_review_count": None, "p0": None, "p1": None, "p2": None, "p3_dropped": None,
                "commit_sha": None, "metrics": None, "next_action": None, "pushed": None, "deadline_at": None,
                "override_actor": None, "override_reason": None,
            }
            base_args.update(updates)
            return argparse.Namespace(**base_args)

        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(gate_ledger), ledger_action="init", project="Gate", goal="gate",
                mode="standard", schema_version=3, branch=None, baseline_sha=None, stage="Stage 3",
                orchestrator_id="orch_gate", context_limit=300000, workspace_id=None, force=False,
            )) == 0
            assert cmd_ledger(gate_upsert(status="reviewing", snapshot_verified="true", repair_count=0)) == 0
        with _ledger_lock(gate_ledger):
            gate_data = load_ledger(gate_ledger)
            _find_wave(gate_data, "W1")["repairCount"] = 3
            _save_ledger_unlocked(gate_ledger, gate_data)
        try:
            cmd_ledger(gate_upsert(status="done", snapshot_verified="true"))
            raise AssertionError("existing repairCount must be enforced when omitted")
        except PolicyViolationError as exc:
            assert "repairCount" in str(exc)
        with _ledger_lock(gate_ledger):
            gate_data = load_ledger(gate_ledger)
            gate_wave = _find_wave(gate_data, "W1")
            gate_wave["repairCount"] = 0
            gate_wave["lastVerifiedTree"] = "matching-tree"
            gate_wave["lastVerifiedExitCode"] = None
            _save_ledger_unlocked(gate_ledger, gate_data)
        try:
            cmd_ledger(gate_upsert(status="done", snapshot_verified="true", snapshot_tree="wrong-tree"))
            raise AssertionError("snapshotTreeB in the same completion call must be enforced")
        except PolicyViolationError as exc:
            assert "snapshotTreeB" in str(exc)
        with _ledger_lock(gate_ledger):
            gate_data = load_ledger(gate_ledger)
            gate_wave = _find_wave(gate_data, "W1")
            gate_wave["status"] = "done"
            gate_wave["snapshotTreeB"] = "stale-tree"
            gate_wave["snapshotVerified"] = True
            gate_wave["lastVerifiedTree"] = "matching-tree"
            gate_wave["lastVerifiedExitCode"] = None
            _save_ledger_unlocked(gate_ledger, gate_data)
        try:
            cmd_ledger(gate_upsert(snapshot_tree="wrong-tree"))
            raise AssertionError("snapshotTreeB update on a done wave must be enforced")
        except PolicyViolationError as exc:
            assert "snapshotTreeB" in str(exc)
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(gate_upsert(
                status="done", snapshot_verified="true", snapshot_tree="matching-tree",
            )) == 0
        with _ledger_lock(gate_ledger):
            gate_data = load_ledger(gate_ledger)
            gate_wave = _find_wave(gate_data, "W1")
            gate_wave["lastVerifiedExitCode"] = 1
            gate_wave["snapshotTreeB"] = "tree-b"
            gate_wave["lastVerifiedTree"] = "tree-a"
            _save_ledger_unlocked(gate_ledger, gate_data)
        try:
            cmd_ledger(gate_upsert(status="done", snapshot_verified="true"))
            raise AssertionError("verification alignment must be enforced")
        except PolicyViolationError as exc:
            assert "verification exit code" in str(exc) and "snapshotTreeB" in str(exc)
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(gate_upsert(
                status="done", snapshot_verified="true", override_actor="auditor", override_reason="gate review",
            )) == 0
        results.append({"test": "v3_gate_existing_counts_and_verified_tree_alignment", "passed": True})

        # 35. checkpoint --run samples the post-run tree and rejects expected-tree pollution.
        drift_repo = root / "checkpoint-drift-repo"
        drift_repo.mkdir()
        run_git(drift_repo, ["init", "-b", "main"])
        run_git(drift_repo, ["config", "user.email", "selftest@example.invalid"])
        run_git(drift_repo, ["config", "user.name", "Selftest"])
        (drift_repo / "base.txt").write_text("base\n", encoding="utf-8")
        run_git(drift_repo, ["add", "base.txt"])
        run_git(drift_repo, ["commit", "-m", "base"])
        drift_ledger = root / "checkpoint-drift-ledger.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(drift_repo), file=str(drift_ledger), ledger_action="init", project="Drift", goal="drift",
                mode="standard", schema_version=3, branch=None, baseline_sha=None, stage="Stage 3",
                orchestrator_id="orch_drift", context_limit=300000, workspace_id=None, force=False,
            )) == 0
            drift_wave_args = vars(gate_upsert()).copy()
            drift_wave_args.update({"repo": str(drift_repo), "file": str(drift_ledger), "status": "pending"})
            assert cmd_ledger(argparse.Namespace(**drift_wave_args)) == 0
        expected_drift_tree = compute_snapshot(drift_repo)["tree"]
        drift_file = drift_repo / "post-run-drift.txt"
        drift_counter = root / "drift-verify-count.txt"
        drift_counter.write_text("0", encoding="utf-8")
        drift_code = (
            f"from pathlib import Path; c=Path({repr(str(drift_counter))}); "
            f"c.write_text(str(int(c.read_text())+1)); Path({repr(str(drift_file))}).write_text('polluted\\n')"
        )
        drift_cmd = f'{python_cmd} -c "{drift_code}"'
        drift_buf = io.StringIO()
        with contextlib.redirect_stdout(drift_buf):
            drift_rc = cmd_ledger(argparse.Namespace(
                repo=str(drift_repo), file=str(drift_ledger), ledger_action="checkpoint", wave_id="W1",
                verified_cmd=None, exit_code=None, run=drift_cmd, no_cache=False, timeout_sec=30,
                note="post-run drift", expected_tree=expected_drift_tree,
            ))
        drift_out = json.loads(drift_buf.getvalue())
        assert drift_rc == 2 and drift_out["reason"] == "post_run_tree_drift"
        assert drift_out["checkpoint"]["treeChangedDuringRun"] is True
        drift_cache = _verify_cache_path(drift_repo)
        if drift_cache.exists():
            drift_cache_entries = json.loads(drift_cache.read_text(encoding="utf-8")).get("entries", {})
            assert drift_out["checkpoint"]["cacheKey"] not in drift_cache_entries
        assert _find_wave(load_ledger(drift_ledger), "W1")["lastVerifiedExitCode"] == 2
        run_git(drift_repo, ["clean", "-fd"])
        assert compute_snapshot(drift_repo)["tree"] == expected_drift_tree
        drift_buf = io.StringIO()
        with contextlib.redirect_stdout(drift_buf):
            drift_rc_second = cmd_ledger(argparse.Namespace(
                repo=str(drift_repo), file=str(drift_ledger), ledger_action="checkpoint", wave_id="W1",
                verified_cmd=None, exit_code=None, run=drift_cmd, no_cache=False, timeout_sec=30,
                note="post-run drift repeated", expected_tree=expected_drift_tree,
            ))
        drift_out_second = json.loads(drift_buf.getvalue())
        assert drift_rc_second == 2 and drift_out_second["reason"] == "post_run_tree_drift"
        assert drift_counter.read_text(encoding="utf-8") == "2"
        run_git(drift_repo, ["clean", "-fd"])
        no_expected_pre_tree = compute_snapshot(drift_repo)["tree"]
        no_expected_file = drift_repo / "post-run-no-expected.txt"
        no_expected_code = f"from pathlib import Path; Path({repr(str(no_expected_file))}).write_text('polluted\\n')"
        no_expected_buf = io.StringIO()
        with contextlib.redirect_stdout(no_expected_buf):
            assert cmd_ledger(argparse.Namespace(
                repo=str(drift_repo), file=str(drift_ledger), ledger_action="checkpoint", wave_id="W1",
                verified_cmd=None, exit_code=None, run=f'{python_cmd} -c "{no_expected_code}"',
                no_cache=False, timeout_sec=30, note="post-run drift without expected tree", expected_tree=None,
            )) == 0
        no_expected_out = json.loads(no_expected_buf.getvalue())
        no_expected_cp = no_expected_out["checkpoint"]
        no_expected_wave = _find_wave(load_ledger(drift_ledger), "W1")
        assert no_expected_cp["treeChangedDuringRun"] is True
        assert no_expected_wave["lastVerifiedTree"] == no_expected_pre_tree
        assert no_expected_wave["lastVerifiedTree"] != no_expected_cp["postTree"]
        no_expected_cache = _verify_cache_path(drift_repo)
        if no_expected_cache.exists():
            no_expected_entries = json.loads(no_expected_cache.read_text(encoding="utf-8")).get("entries", {})
            assert no_expected_cp["cacheKey"] not in no_expected_entries
        results.append({"test": "checkpoint_post_run_tree_drift_guard", "passed": True})

        # 36. Ledger status reduction is deterministic and completion clears only stale nextAction.
        reducer_ledger = root / "reducer-ledger.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(reducer_ledger), ledger_action="init", project="Reducer", goal="reduce",
                mode="standard", schema_version=3, branch=None, baseline_sha=None, stage="Stage 3",
                orchestrator_id="orch_reduce", context_limit=300000, workspace_id=None, force=False,
            )) == 0
            assert cmd_ledger(argparse.Namespace(**{**vars(gate_upsert()), "file": str(reducer_ledger), "wave_id": "W1", "status": "reviewing", "next_action": "review"})) == 0
            assert cmd_ledger(argparse.Namespace(**{**vars(gate_upsert()), "file": str(reducer_ledger), "wave_id": "W2", "status": "executing", "next_action": "execute"})) == 0
        assert load_ledger(reducer_ledger)["status"] == "reviewing"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(**{**vars(gate_upsert()), "file": str(reducer_ledger), "wave_id": "W1", "status": "blocked"})) == 0
        assert load_ledger(reducer_ledger)["status"] == "blocked"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(**{**vars(gate_upsert()), "file": str(reducer_ledger), "wave_id": "W1", "status": "executing", "next_action": "temporary"})) == 0
            assert cmd_ledger(argparse.Namespace(**{**vars(gate_upsert()), "file": str(reducer_ledger), "wave_id": "W1", "status": "committed", "snapshot_verified": "true"})) == 0
        assert _find_wave(load_ledger(reducer_ledger), "W1")["nextAction"] is None
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(**{**vars(gate_upsert()), "file": str(reducer_ledger), "wave_id": "W1", "status": "done", "snapshot_verified": "true", "next_action": "delivery"})) == 0
        assert _find_wave(load_ledger(reducer_ledger), "W1")["nextAction"] == "delivery"
        complete_committed = {"schemaVersion": 2, "status": "blocked", "waves": [{"status": "committed"}]}
        _reduce_ledger_status(complete_committed)
        assert complete_committed["status"] == "committed"
        complete_done = {"schemaVersion": 2, "status": "blocked", "waves": [{"status": "done"}]}
        _reduce_ledger_status(complete_done)
        assert complete_done["status"] == "done"
        schema3_incomplete = {
            "schemaVersion": 3,
            "status": "blocked",
            "waves": [{
                "id": "W1", "status": "done", "snapshotVerified": False,
                "findings": {"p0": 0, "p1": 0}, "lastVerifiedExitCode": 0,
                "snapshotTreeB": None, "lastVerifiedTree": None,
            }],
        }
        _reduce_ledger_status(schema3_incomplete)
        assert schema3_incomplete["status"] == "awaiting_user"
        committed_pending = {"schemaVersion": 2, "status": "committed", "waves": [{"status": "committed"}, {"status": "pending"}]}
        _reduce_ledger_status(committed_pending)
        assert committed_pending["status"] == "pending"
        pending_fallback = {"schemaVersion": 2, "status": "blocked", "waves": [{"status": "pending"}]}
        _reduce_ledger_status(pending_fallback)
        assert pending_fallback["status"] == "pending"
        full_stop = {"schemaVersion": 2, "status": "full-stop", "waves": [{"status": "done"}]}
        _reduce_ledger_status(full_stop)
        assert full_stop["status"] == "full-stop"
        results.append({"test": "deterministic_ledger_status_reducer_and_scoped_next_action", "passed": True})

        # 37. Reviewer rounds persist and stale delta budgets produce a non-destructive warning.
        reviewer_round_ledger = root / "reviewer-round-ledger.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(reviewer_round_ledger), ledger_action="init", project="Review", goal="round",
                mode="standard", schema_version=3, branch=None, baseline_sha=None, stage="Stage 3",
                orchestrator_id="orch_review", context_limit=300000, workspace_id=None, force=False,
            )) == 0
            assert cmd_ledger(argparse.Namespace(**{**vars(gate_upsert()), "file": str(reviewer_round_ledger), "status": "reviewing"})) == 0
        reviewer_buf = io.StringIO()
        with contextlib.redirect_stdout(reviewer_buf):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(reviewer_round_ledger), ledger_action="add-reviewer", wave_id="W1",
                agent_id="delta-reviewer", model="codex", status=None, verdict="LGTM", round="delta",
                p0=None, p1=None, p2=None,
            )) == 0
        reviewer_out = json.loads(reviewer_buf.getvalue())
        assert reviewer_out["reviewer"]["round"] == "delta" and "warning" in reviewer_out
        results.append({"test": "reviewer_round_and_stale_delta_warning", "passed": True})

        # 38. Corrupt ledger roots and field types fail with clear ValueErrors and CLI JSON errors.
        corrupt_values = [
            [],
            "bad",
            None,
            {"waves": "bad"},
            {"waves": ["bad"]},
            {"activeRun": "bad"},
            {"activeRun": {"lastHeartbeatNote": 123}},
            {"activeRun": {"lastHeartbeatNote": True}},
            {"extreme": []},
            {"ownerWorkspaceId": 123},
        ]
        for index, corrupt_value in enumerate(corrupt_values):
            corrupt_path = root / f"corrupt-{index}.json"
            corrupt_path.write_text(json.dumps(corrupt_value), encoding="utf-8")
            try:
                load_ledger(corrupt_path)
                raise AssertionError(f"corrupt ledger must fail: {corrupt_value!r}")
            except ValueError as exc:
                assert "Corrupt ledger" in str(exc)
            corrupt_proc = subprocess.run(
                [sys.executable, script_path, "ledger", "--file", str(corrupt_path), "status"],
                capture_output=True, text=True, check=False,
            )
            assert corrupt_proc.returncode == 1
            assert "error" in json.loads(corrupt_proc.stderr)
        results.append({"test": "corrupt_ledger_structural_validation", "passed": True})

        # 39. Sixteen concurrent writers retain every revision and leave valid JSON.
        stress_ledger = root / "stress-16-ledger.json"
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_ledger(argparse.Namespace(
                repo=str(repo), file=str(stress_ledger), ledger_action="init", project="Stress", goal="writers",
                mode="standard", schema_version=3, branch=None, baseline_sha=None, stage="Stage 3",
                orchestrator_id="orch_stress", context_limit=300000, workspace_id=None, force=False,
            )) == 0
        stress_before = load_ledger(stress_ledger)["revision"]
        stress_commands = [
            [sys.executable, script_path, "ledger", "--file", str(stress_ledger), "upsert-wave", "--wave-id", f"SW{idx}", "--status", "executing"]
            for idx in range(16)
        ]
        stress_procs = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for command in stress_commands]
        stress_outputs = [proc.communicate(timeout=40) for proc in stress_procs]
        assert all(proc.returncode == 0 for proc in stress_procs), stress_outputs
        stress_raw = json.loads(stress_ledger.read_text(encoding="utf-8"))
        assert stress_raw["revision"] == stress_before + 16
        assert len(stress_raw["waves"]) == 16
        assert build_parser().parse_args(["ledger", "init", "--goal", "g"]).context_limit == 350000
        results.append({"test": "stress_16_concurrent_ledger_writers", "passed": True, "writes": 16})

    print(json.dumps({"ok": True, "passed": len(results), "results": results}, ensure_ascii=False, indent=2))
    return 0



# ---------------------------------------------------------------------------
# v0.7 parallel engine
# ---------------------------------------------------------------------------


def _same_path(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    """Compare physical paths when possible and fall back to normalized realpaths."""
    pa, pb = Path(a), Path(b)
    try:
        if pa.exists() and pb.exists():
            return os.path.samefile(pa, pb)
    except (OSError, ValueError):
        pass
    try:
        a_parts = tuple(part.casefold() for part in Path(os.path.realpath(str(pa))).parts)
        b_parts = tuple(part.casefold() for part in Path(os.path.realpath(str(pb))).parts)
        return a_parts == b_parts
    except OSError:
        return False


def _normalize_owned_paths(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.split(",")
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise ValueError("ownedPaths must be a list or comma-separated string")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("ownedPaths entries must be strings")
        path = item.replace("\\", "/").strip()
        while path.startswith("./"):
            path = path[2:]
        path = path.rstrip("/")
        if not path:
            raise ValueError("ownedPaths cannot contain an empty path")
        if Path(path).is_absolute() or re.match(r"^[A-Za-z]:/", path):
            raise ValueError(f"owned path must be relative: {item!r}")
        parts = [part for part in path.split("/") if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            raise ValueError(f"owned path cannot contain '..': {item!r}")
        if any(part.lower() == ".git" for part in parts):
            raise ValueError("owned path cannot include .git")
        if any(ch in path for ch in "*?["):
            raise ValueError(f"owned path cannot contain a wildcard: {item!r}")
        normalized = "/".join(parts)
        if normalized not in result:
            if any(_paths_overlap(normalized, existing) for existing in result):
                raise ValueError(f"ownedPaths entries overlap: {item!r}")
            result.append(normalized)
    return result


def _path_segments(value: str) -> tuple[str, ...]:
    return tuple(part.casefold() for part in value.replace("\\", "/").strip("/").split("/") if part)


def _paths_overlap(a: str, b: str) -> bool:
    aa, bb = _path_segments(a), _path_segments(b)
    return bool(aa and bb and (aa == bb or aa[: len(bb)] == bb or bb[: len(aa)] == aa))


def _owned_path_contains(owned_paths: list[str], rel_path: str) -> bool:
    if not owned_paths:
        return True
    rel_segments = _path_segments(rel_path)
    return any(rel_segments[:len(_path_segments(owner))] == _path_segments(owner) for owner in owned_paths)


def _active_run_sort_key(run: dict[str, Any]) -> tuple[int, str, str]:
    return (
        0 if run.get("state") == "running" else 1,
        str(run.get("deadlineAt") or run.get("expiresAt") or "9999"),
        str(run.get("runId") or ""),
    )


def _sync_active_run_mirror(data: dict[str, Any], last_terminal_run: dict[str, Any] | None = None) -> None:
    runs = data.setdefault("activeRuns", [])
    running = [run for run in runs if isinstance(run, dict) and run.get("state") == "running"]
    if running:
        data["activeRun"] = dict(running[0])
        return
    if isinstance(last_terminal_run, dict):
        data["activeRun"] = dict(last_terminal_run)
        return
    current = data.get("activeRun")
    if isinstance(current, dict) and current.get("state") == "running":
        data["activeRun"] = None


def _effective_max_concurrency(data: dict[str, Any]) -> int:
    execution = data.get("execution") if isinstance(data.get("execution"), dict) else {}
    mode = data.get("mode")
    default = 3 if mode == "parallel" else 1
    value = execution.get("maxConcurrency", default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 4:
        raise ValueError("execution.maxConcurrency must be an integer between 1 and 4")
    if mode == "fast" and value != 1:
        raise ValueError("fast mode requires execution.maxConcurrency == 1")
    return value


def _validate_execution(data: dict[str, Any]) -> None:
    execution = data.get("execution")
    if not isinstance(execution, dict):
        raise ValueError("Corrupt ledger: execution must be an object")
    max_concurrency = execution.get("maxConcurrency")
    if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or not 1 <= max_concurrency <= 4:
        raise ValueError("Corrupt ledger: execution.maxConcurrency must be an integer between 1 and 4")
    if data.get("mode") == "fast" and max_concurrency != 1:
        raise ValueError("Corrupt ledger: fast mode cannot have maxConcurrency > 1")
    branch = execution.get("integrationBranch")
    if branch is not None and (not isinstance(branch, str) or not branch.strip()):
        raise ValueError("Corrupt ledger: execution.integrationBranch must be a string or null")
    if not isinstance(execution.get("requiresPostIntegrationVerify"), bool):
        raise ValueError("Corrupt ledger: execution.requiresPostIntegrationVerify must be boolean")
    verification = execution.get("integrationVerification")
    if verification is not None:
        if not isinstance(verification, dict):
            raise ValueError("Corrupt ledger: execution.integrationVerification must be an object or null")
        for field in ("head", "tree", "verifiedAt"):
            if not isinstance(verification.get(field), str) or not verification[field]:
                raise ValueError(f"Corrupt ledger: integrationVerification.{field} must be non-empty")
        if isinstance(verification.get("ledgerRevision"), bool) or not isinstance(verification.get("ledgerRevision"), int):
            raise ValueError("Corrupt ledger: integrationVerification.ledgerRevision must be an integer")


def _validate_active_runs(data: dict[str, Any]) -> None:
    runs = data.get("activeRuns", [])
    if not isinstance(runs, list):
        raise ValueError("Corrupt ledger: activeRuns must be a list")
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            raise ValueError(f"Corrupt ledger: activeRuns[{index}] must be an object")
    if len(runs) > _effective_max_concurrency(data):
        raise ValueError("Corrupt ledger: activeRuns exceeds execution.maxConcurrency")
    expected = sorted(runs, key=_active_run_sort_key)
    if runs != expected:
        raise ValueError("Corrupt ledger: activeRuns is not in canonical order")
    seen_run: set[str] = set()
    seen_wave: set[str] = set()
    seen_agent: set[str] = set()
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            raise ValueError(f"Corrupt ledger: activeRuns[{index}] must be an object")
        run_id = str(run.get("runId") or "").strip()
        wave_id = str(run.get("waveId") or "").strip()
        state = run.get("state")
        if not run_id or run_id in seen_run:
            raise ValueError("Corrupt ledger: activeRuns.runId must be non-empty and unique")
        if not wave_id or wave_id in seen_wave:
            raise ValueError("Corrupt ledger: activeRuns.waveId must be non-empty and unique")
        if state not in {"running", "reserving"}:
            raise ValueError("Corrupt ledger: activeRuns.state must be running or reserving")
        seen_run.add(run_id)
        seen_wave.add(wave_id)
        agent = run.get("agentId")
        if agent is not None:
            if not isinstance(agent, str) or not agent.strip() or agent in seen_agent:
                raise ValueError("Corrupt ledger: activeRuns.agentId must be non-empty and unique")
            seen_agent.add(agent)
        if state == "reserving":
            if agent is not None:
                raise ValueError("Corrupt ledger: reserving activeRun.agentId must be null")
            if not isinstance(run.get("reservationId"), str) or not run["reservationId"]:
                raise ValueError("Corrupt ledger: reserving reservationId must be non-empty")
            if not isinstance(run.get("expiresAt"), str) or not run["expiresAt"]:
                raise ValueError("Corrupt ledger: reserving expiresAt must be non-empty")
        else:
            if not isinstance(agent, str) or not agent.strip():
                raise ValueError("Corrupt ledger: running activeRun.agentId must be non-empty")
            if run.get("reservationId") is not None or run.get("expiresAt") is not None:
                raise ValueError("Corrupt ledger: running activeRun cannot retain reservation fields")
    running = [run for run in runs if run.get("state") == "running"]
    mirror = data.get("activeRun")
    if isinstance(mirror, dict) and mirror.get("state") == "reserving":
        raise ValueError("Corrupt ledger: activeRun cannot mirror reserving")
    if running:
        if not isinstance(mirror, dict) or mirror != running[0]:
            raise ValueError("Corrupt ledger: activeRun is not an exact running mirror")
    elif isinstance(mirror, dict) and mirror.get("state") == "running":
        raise ValueError("Corrupt ledger: activeRun cannot mirror running when activeRuns is empty")


def _validate_wave_shape(data: dict[str, Any], wave: dict[str, Any]) -> None:
    if not isinstance(wave.get("id"), str) or not wave["id"].strip():
        raise ValueError("Corrupt ledger: wave.id must be non-empty")
    if wave.get("status") not in ALLOWED_WAVE_STATUSES:
        raise ValueError("Corrupt ledger: invalid wave.status")
    owned = _normalize_owned_paths(wave.get("ownedPaths", []))
    wave["ownedPaths"] = owned
    deps = wave.get("dependsOn", [])
    if deps is None:
        deps = []
        wave["dependsOn"] = deps
    if not isinstance(deps, list) or any(not isinstance(dep, str) or not dep.strip() for dep in deps):
        raise ValueError("Corrupt ledger: wave.dependsOn must be a list of non-empty strings")
    if len(set(deps)) != len(deps):
        raise ValueError("Corrupt ledger: wave.dependsOn must be unique")
    if wave.get("integrationStatus") not in (None, "pending", "integrated", "conflict", "abandoned"):
        raise ValueError("Corrupt ledger: invalid wave.integrationStatus")
    if wave.get("worktreeOrigin") not in (None, "paseo", "cli"):
        raise ValueError("Corrupt ledger: invalid wave.worktreeOrigin")
    if wave.get("worktreeState") not in (None, "attached", "archive_pending", "workspace_archived", "removed"):
        raise ValueError("Corrupt ledger: invalid wave.worktreeState")
    if wave.get("archiveConfirmation") is not None:
        confirmation = wave["archiveConfirmation"]
        if not isinstance(confirmation, dict):
            raise ValueError("Corrupt ledger: archiveConfirmation must be an object or null")
        for field in ("confirmationId", "workspaceId", "archivedAt"):
            if not isinstance(confirmation.get(field), str) or not confirmation[field]:
                raise ValueError(f"Corrupt ledger: archiveConfirmation.{field} must be non-empty")
        if confirmation.get("confirmedBy") != "paseo-wave-cockpit":
            raise ValueError("Corrupt ledger: archiveConfirmation.confirmedBy is invalid")
        if wave.get("workspaceId") is not None and confirmation.get("workspaceId") != wave.get("workspaceId"):
            raise ValueError("Corrupt ledger: archiveConfirmation.workspaceId does not match wave.workspaceId")
    state = wave.get("worktreeState")
    if state in {"attached", "archive_pending", "workspace_archived"} and (not isinstance(wave.get("worktree"), str) or not wave.get("worktree", "").strip()):
        raise ValueError("Corrupt ledger: active worktree state requires a worktree path")
    if state == "workspace_archived":
        confirmation = wave.get("archiveConfirmation")
        if not isinstance(confirmation, dict):
            raise ValueError("Corrupt ledger: workspace_archived requires archiveConfirmation")
        for field in ("confirmationId", "workspaceId", "archivedAt"):
            if not isinstance(confirmation.get(field), str) or not confirmation[field].strip():
                raise ValueError(f"Corrupt ledger: archiveConfirmation.{field} must be non-empty")
        if confirmation.get("confirmedBy") != "paseo-wave-cockpit":
            raise ValueError("Corrupt ledger: archiveConfirmation.confirmedBy is invalid")
        if wave.get("worktreeOrigin") == "paseo" and confirmation.get("workspaceId") != wave.get("workspaceId"):
            raise ValueError("Corrupt ledger: archiveConfirmation.workspaceId does not match wave.workspaceId")
    for field in ("lastRunId", "lastRunState", "lastRunError"):
        if field in wave and wave[field] is not None and not isinstance(wave[field], str):
            raise ValueError(f"Corrupt ledger: {field} must be string or null")


def _normalize_ledger(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize and strictly validate the v0.7 ledger contract."""
    if not isinstance(data, dict):
        raise ValueError("Corrupt ledger: root JSON value must be an object")
    raw_version = data.get("schemaVersion")
    if raw_version is None:
        version = 2 if any(key in data for key in ("ownerWorkspaceId", "activeRun", "runHistory", "health")) else 1
        data["schemaVersion"] = version
    elif isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
        raise ValueError(f"Invalid schemaVersion: {raw_version!r}")
    else:
        version = int(raw_version)
    list_fields = ("waves", "checkpoints", "runHistory")
    if version >= 3:
        list_fields += ("approvals", "auditLog")
    for field in list_fields:
        if field in data and data[field] is not None and not isinstance(data[field], list):
            raise ValueError(f"Corrupt ledger: {field} must be a list")
        if data.get(field) is None:
            data[field] = []
    for field in ("orchestrator", "health", "activeRun", "execution", "extreme", "uiApproval"):
        if field in data and data[field] is not None and not isinstance(data[field], dict):
            raise ValueError(f"Corrupt ledger: {field} must be an object")
    if isinstance(data.get("activeRun"), dict) and data["activeRun"].get("lastHeartbeatNote") is not None and not isinstance(data["activeRun"]["lastHeartbeatNote"], str):
        raise ValueError("Corrupt ledger: activeRun.lastHeartbeatNote must be a string or null")
    if version >= 3:
        data.setdefault("extreme", None)
        data.setdefault("uiApproval", None)
        data.setdefault("approvals", [])
        data.setdefault("auditLog", [])
    if data.get("ownerWorkspaceId") is not None and not isinstance(data.get("ownerWorkspaceId"), str):
        raise ValueError("Corrupt ledger: ownerWorkspaceId must be a string")
    data["ownerWorkspaceId"] = (data.get("ownerWorkspaceId") or "").strip() or None
    data.setdefault("revision", 0)
    data.setdefault("activeRun", None)
    data.setdefault("runHistory", [])
    data.setdefault("waves", [])
    data.setdefault("checkpoints", [])
    data.setdefault("orchestrator", {})
    if data.get("orchestrator") is None:
        data["orchestrator"] = {}
    data.setdefault("health", _default_health())
    if data.get("health") is None:
        data["health"] = _default_health()
    for key, value in _default_health().items():
        data["health"].setdefault(key, value)
    if data.get("status") is not None and data.get("status") not in ALLOWED_STAGE_STATUSES:
        raise ValueError("Corrupt ledger: invalid ledger.status")
    mode = data.get("mode")
    if mode in {"extreme", "parallel"} and version < 3:
        raise ValueError(f"mode '{mode}' requires schemaVersion >= 3")
    explicit_active_runs = "activeRuns" in data
    if not explicit_active_runs:
        old_active = data.get("activeRun")
        data["activeRuns"] = [dict(old_active)] if isinstance(old_active, dict) and old_active.get("state") == "running" else []
    elif data.get("activeRuns") is None:
        raise ValueError("Corrupt ledger: activeRuns must be a list")
    execution = data.get("execution")
    if execution is None:
        execution = {}
        data["execution"] = execution
    execution.setdefault("maxConcurrency", 3 if mode == "parallel" else 1)
    execution.setdefault("integrationBranch", data.get("branch"))
    execution.setdefault("requiresPostIntegrationVerify", False)
    execution.setdefault("integrationVerification", None)
    _validate_execution(data)
    for wave in data["waves"]:
        if not isinstance(wave, dict):
            raise ValueError("Corrupt ledger: waves entries must be objects")
        wave.setdefault("status", "pending")
        wave.setdefault("dependsOn", [])
        wave.setdefault("lastVerifiedTree", None)
        wave.setdefault("lastVerifiedCmd", None)
        wave.setdefault("lastVerifiedExitCode", None)
        wave.setdefault("pushed", None)
        wave.setdefault("deadlineAt", None)
        wave.setdefault("ownedPaths", [])
        wave.setdefault("baseSha", None)
        wave.setdefault("laneCommitSha", None)
        wave.setdefault("integrationStatus", None)
        wave.setdefault("integratedCommitSha", None)
        wave.setdefault("worktreeOrigin", None)
        wave.setdefault("worktreeState", None)
        wave.setdefault("removalToken", None)
        wave.setdefault("archiveConfirmation", None)
        wave.setdefault("lastRunId", None)
        wave.setdefault("lastRunState", None)
        wave.setdefault("lastRunError", None)
        _validate_wave_shape(data, wave)
    _validate_active_runs(data)
    # A Paseo worktree must have a distinct, unique workspace id while attached or fenced.
    seen_workspaces: set[str] = set()
    for wave in data["waves"]:
        if wave.get("worktreeOrigin") == "paseo" and wave.get("worktreeState") in {"attached", "archive_pending", "workspace_archived"}:
            workspace = wave.get("workspaceId")
            if not isinstance(workspace, str) or not workspace or workspace == data.get("ownerWorkspaceId") or workspace in seen_workspaces:
                raise ValueError("Corrupt ledger: active Paseo worktree workspaceId must be non-empty, distinct and unique")
            seen_workspaces.add(workspace)
    if not explicit_active_runs:
        _sync_active_run_mirror(data)
    return data


def _detect_dependency_cycle(waves: list[dict[str, Any]]) -> list[str] | None:
    by_id = {str(w.get("id")): w for w in waves if isinstance(w, dict) and w.get("id")}
    colors: dict[str, int] = {}
    stack: list[str] = []
    def visit(node: str) -> list[str] | None:
        color = colors.get(node, 0)
        if color == 1:
            try:
                return stack[stack.index(node):] + [node]
            except ValueError:
                return [node, node]
        if color == 2:
            return None
        colors[node] = 1
        stack.append(node)
        for dep in by_id.get(node, {}).get("dependsOn", []) or []:
            if dep not in by_id:
                continue
            found = visit(dep)
            if found:
                return found
        stack.pop()
        colors[node] = 2
        return None
    for node in by_id:
        found = visit(node)
        if found:
            return found
    return None


def _validate_dependencies(data: dict[str, Any], wave: dict[str, Any], *, allow_override: bool = False) -> None:
    cycle = _detect_dependency_cycle(data.get("waves", []))
    if cycle:
        raise PolicyViolationError("dependency_cycle: " + " -> ".join(cycle))
    for dep_id in wave.get("dependsOn", []) or []:
        dep = next((item for item in data.get("waves", []) if item.get("id") == dep_id), None)
        if dep is None:
            raise PolicyViolationError(f"dependency_missing: {dep_id}")
        if dep.get("status") not in {"committed", "done"}:
            raise PolicyViolationError(f"dependency_not_complete: {dep_id}")
        if dep.get("worktree") and dep.get("integrationStatus") != "integrated":
            raise PolicyViolationError(f"dependency_not_integrated: {dep_id}")


def _validate_dependencies_with_override(data: dict[str, Any], wave: dict[str, Any], args: argparse.Namespace) -> dict[str, Any] | None:
    try:
        _validate_dependencies(data, wave)
    except PolicyViolationError as exc:
        if "dependency_cycle" in str(exc):
            raise
        actor, reason = _require_audited_override(str(exc).splitlines(), args)
        return _append_audit_entry(data, action="override", actor=actor, reason=reason, wave_id=wave.get("id"), scope="override", violations=[str(exc)])
    return None


def parse_porcelain_v2(repo: Path) -> dict[str, Any]:
    res = run_git(repo, ["--no-optional-locks", "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z", "-uall"], text=False)
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    touched: list[str] = []
    head: str | None = None
    branch: str | None = None
    entries = res.stdout.split(b"\0")
    i = 0
    while i < len(entries):
        raw = entries[i]
        i += 1
        if not raw:
            continue
        if raw.startswith(b"# branch.oid "):
            value = raw[13:].decode("utf-8", "replace")
            head = None if value == "(initial)" else value
            continue
        if raw.startswith(b"# branch.head "):
            value = raw[14:].decode("utf-8", "replace")
            branch = "HEAD" if value == "(detached)" else value
            continue
        if raw.startswith(b"? "):
            path = raw[2:].decode("utf-8", "replace")
            untracked.append(path)
            touched.append(path)
            continue
        if raw.startswith(b"! "):
            continue
        if raw.startswith(b"1 "):
            parts = raw.split(b" ", 8)
            if len(parts) < 9:
                continue
            xy = parts[1]
            paths = [parts[8].decode("utf-8", "replace")]
        elif raw.startswith(b"2 "):
            parts = raw.split(b" ", 9)
            if len(parts) < 10:
                continue
            xy = parts[1]
            paths = [parts[9].decode("utf-8", "replace")]
            if i < len(entries) and entries[i]:
                paths.append(entries[i].decode("utf-8", "replace"))
                i += 1
        elif raw.startswith(b"u "):
            parts = raw.split(b" ", 10)
            if len(parts) < 11:
                continue
            xy = parts[1]
            paths = [parts[10].decode("utf-8", "replace")]
        else:
            continue
        touched.extend(paths)
        path = paths[0]
        if xy[:1] != b".":
            staged.append(path)
        if xy[1:2] != b".":
            unstaged.append(path)
    return {"head": head, "branch": branch, "files": {"staged": sorted(set(staged)), "unstaged": sorted(set(unstaged)), "untracked": sorted(set(untracked))}, "all_touched_paths": sorted(set(touched))}

def _path_inside(path: Path, root: Path) -> bool:
    try:
        path_parts = tuple(part.casefold() for part in path.resolve(strict=False).parts)
        root_parts = tuple(part.casefold() for part in root.resolve(strict=False).parts)
        return path_parts[:len(root_parts)] == root_parts
    except OSError:
        return False


def _rel_parts_inside(path: Path, root: Path) -> str | None:
    try:
        path_parts = tuple(part.casefold() for part in path.resolve(strict=False).parts)
        root_parts = tuple(part.casefold() for part in root.resolve(strict=False).parts)
    except OSError:
        return None
    if path_parts[:len(root_parts)] != root_parts:
        return None
    return "/".join(path_parts[len(root_parts):])


def _scan_worktree_symlinks(worktree_root: Path, owned_paths: list[str] | None = None) -> list[str]:
    try:
        root = Path(worktree_root).resolve()
    except OSError as exc:
        raise PolicyViolationError(f"symlink scan failed: {exc}") from exc
    owned = _normalize_owned_paths(owned_paths or [])
    violations: list[str] = []
    def check_resolved(rel_link: str, resolved: Path) -> None:
        rel_resolved = _rel_parts_inside(resolved, root)
        if rel_resolved is None:
            violations.append(f"symlink_escape_repo:{rel_link}")
            return
        if owned:
            rel_link_parts = _path_segments(rel_link)
            is_owned_path = _owned_path_contains(owned, rel_link)
            is_strict_owned_ancestor = any(
                _path_segments(owner)[:len(rel_link_parts)] == rel_link_parts
                and len(rel_link_parts) < len(_path_segments(owner))
                for owner in owned
            )
            if (is_owned_path and not _owned_path_contains(owned, rel_resolved)) or (
                is_strict_owned_ancestor and not _owned_path_contains([rel_link], rel_resolved)
            ):
                violations.append(f"symlink_escape_owned:{rel_link}")
    def inspect(link: Path) -> None:
        try:
            resolved = Path(os.path.realpath(link))
        except OSError as exc:
            violations.append(f"symlink_scan_error:{link}:{exc}")
            return
        check_resolved(link.relative_to(root).as_posix(), resolved)
    # Check every path component of every owned path, including links used as parents.
    for owner in owned:
        current = root
        for part in owner.split("/"):
            current = current / part
            try:
                if current.is_symlink():
                    inspect(current)
            except OSError as exc:
                violations.append(f"symlink_scan_error:{current}:{exc}")
    def walk_error(exc: OSError) -> None:
        violations.append(f"symlink_scan_error:{exc}")
    for current_root, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        current = Path(current_root)
        for name in dirs:
            entry = current / name
            try:
                if name.casefold() == ".git" and entry.is_symlink():
                    inspect(entry)
            except OSError as exc:
                violations.append(f"symlink_scan_error:{entry}:{exc}")
        dirs[:] = [name for name in dirs if name.casefold() != ".git"]
        for name in list(dirs) + list(files):
            entry = current / name
            try:
                if entry.is_symlink():
                    inspect(entry)
            except OSError as exc:
                violations.append(f"symlink_scan_error:{entry}:{exc}")
                continue
    ls = run_git(root, ["ls-files", "--stage", "-z"], check=False, text=False)
    if ls.returncode != 0:
        raise PolicyViolationError("git ls-files failed during symlink scan")
    if ls.returncode == 0:
        for raw in ls.stdout.split(b"\0"):
            if not raw:
                continue
            try:
                meta, path_raw = raw.split(b"\t", 1)
                mode = meta.split(b" ", 1)[0].decode()
                rel = path_raw.decode("utf-8", "replace")
            except ValueError:
                continue
            if mode == "120000":
                link = root / rel
                try:
                    if link.is_symlink():
                        inspect(link)
                    else:
                        target_result = run_git(root, ["show", f":{rel}"], check=False)
                        if target_result.returncode != 0:
                            violations.append(f"symlink_scan_error:git show failed:{rel}")
                            continue
                        target = target_result.stdout.strip()
                        if target:
                            resolved = Path(os.path.realpath(str(link.parent / target)))
                            check_resolved(rel, resolved)
                except OSError as exc:
                    violations.append(f"symlink_scan_error:{link}:{exc}")
    return sorted(set(violations))


def _collect_out_of_bounds_files(worktree_root: Path, base_sha: str | None, owned_paths: list[str] | None) -> list[str]:
    root = Path(worktree_root).resolve()
    owned = _normalize_owned_paths(owned_paths or [])
    touched: set[str] = set()
    submodules: set[str] = set()
    if base_sha:
        diff = run_git(root, ["diff", "--name-status", "-z", "-M", f"{base_sha}..HEAD"], check=False, text=False)
        if diff.returncode != 0:
            raise PolicyViolationError("git diff failed while checking out-of-bounds changes")
        raw = diff.stdout.split(b"\0")
        i = 0
        while i < len(raw):
            if not raw[i]:
                i += 1
                continue
            status = raw[i].decode("utf-8", "replace")
            i += 1
            if not status:
                continue
            if status[:1] in {"R", "C"}:
                if i < len(raw):
                    touched.add(raw[i].decode("utf-8", "replace")); i += 1
                if i < len(raw):
                    touched.add(raw[i].decode("utf-8", "replace")); i += 1
            elif i < len(raw):
                touched.add(raw[i].decode("utf-8", "replace")); i += 1
        raw_result = run_git(root, ["diff", "--raw", "-z", f"{base_sha}..HEAD"], check=False, text=False)
        if raw_result.returncode != 0:
            raise PolicyViolationError("git raw diff failed while checking submodules")
        raw_diff = raw_result.stdout.split(b"\0")
        raw_index = 0
        while raw_index < len(raw_diff):
            rec = raw_diff[raw_index]
            raw_index += 1
            if not rec or not rec.startswith(b":"):
                continue
            metadata, tab, inline_path = rec.partition(b"\t")
            fields = metadata.split()
            if len(fields) < 5:
                continue
            status = fields[4].split(b"\t", 1)[0]
            path_count = 2 if status[:1] in {b"R", b"C"} else 1
            paths = ([inline_path] if tab and inline_path else [])
            needed = path_count - len(paths)
            if needed > 0:
                paths.extend(raw_diff[raw_index:raw_index + needed])
                raw_index += needed
            if fields[0].lstrip(b":") == b"160000" or fields[1] == b"160000":
                submodules.update(path.decode("utf-8", "replace") for path in paths if path)
    status = parse_porcelain_v2(root)
    touched.update(status.get("all_touched_paths", []))
    ls = run_git(root, ["ls-files", "--stage", "-z"], check=False, text=False)
    if ls.returncode == 0:
        for rec in ls.stdout.split(b"\0"):
            if not rec:
                continue
            try:
                meta, path_raw = rec.split(b"\t", 1)
                fields = meta.split()
                path = path_raw.decode("utf-8", "replace")
                if fields and fields[0] == b"160000":
                    submodules.add(path)
            except ValueError:
                continue
    violations: list[str] = []
    for path in sorted(touched):
        if owned and not _owned_path_contains(owned, path):
            violations.append(f"ownership_violation:{path}")
    violations.extend(f"submodule_parallel_forbidden:{path}" for path in sorted(submodules))
    violations.extend(_scan_worktree_symlinks(root, owned))
    return sorted(set(violations))


def _raise_violations(violations: list[str]) -> None:
    if violations:
        raise PolicyViolationError("; ".join(violations))


def compute_git_delivery(repo: Path) -> dict[str, Any]:
    try:
        snap = compute_snapshot(repo)
        files = snap["files"]
        uncommitted_count = len(set(files["staged"]) | set(files["unstaged"]) | set(files["untracked"]))
        head_res = run_git(repo, ["rev-parse", "--verify", "HEAD"], check=False)
        tree_res = run_git(repo, ["rev-parse", "--verify", "HEAD^{tree}"], check=False)
        upstream_res = run_git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], check=False)
        upstream = upstream_res.stdout.strip() if upstream_res.returncode == 0 else None
        unpushed: int | None = None
        pushed: bool | None = None
        if upstream:
            cnt_res = run_git(repo, ["rev-list", "--count", f"{upstream}..HEAD"], check=False)
            if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit():
                unpushed = int(cnt_res.stdout.strip()); pushed = unpushed == 0
        clean = snap["dirty"] is False
        return {"dirty": snap["dirty"], "uncommittedCount": uncommitted_count, "unpushedCommits": unpushed, "pushed": pushed, "upstream": upstream, "headSha": head_res.stdout.strip() if clean and head_res.returncode == 0 else None, "treeSha": tree_res.stdout.strip() if clean and tree_res.returncode == 0 else None, "error": None}
    except Exception as exc:
        return {"dirty": None, "uncommittedCount": None, "unpushedCommits": None, "pushed": None, "upstream": None, "headSha": None, "treeSha": None, "error": str(exc)}



def _ledger_path_for_args(args: argparse.Namespace) -> tuple[Path, Path | None]:
    repo = resolve_repo(getattr(args, "repo", None)) if not getattr(args, "file", None) else None
    path = Path(args.file).resolve() if getattr(args, "file", None) else default_ledger_path(repo)  # type: ignore[arg-type]
    if repo is None and getattr(args, "repo", None):
        repo = resolve_repo(args.repo)
    return path, repo


def _default_wave(wave_id: str, data: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    return {
        "id": wave_id, "title": getattr(args, "title", None) or wave_id, "status": "pending",
        "dependsOn": [], "requirements": [], "worktree": None, "branch": data.get("branch"),
        "workspaceId": None, "execAgentId": None, "model": None, "reviewTier": "single", "reviewRationale": None,
        "snapshotTreeB": None, "snapshotVerified": False, "repairCount": 0, "deltaReviewCount": 0,
        "findings": {"p0": 0, "p1": 0, "p2": 0, "p3Dropped": 0}, "reviewers": [], "commitSha": None,
        "metrics": None, "nextAction": None, "lastVerifiedTree": None, "lastVerifiedCmd": None,
        "lastVerifiedExitCode": None, "pushed": None, "deadlineAt": None, "ownedPaths": [], "baseSha": None,
        "laneCommitSha": None, "integrationStatus": None, "integratedCommitSha": None, "worktreeOrigin": None,
        "worktreeState": None, "removalToken": None, "archiveConfirmation": None, "lastRunId": None,
        "lastRunState": None, "lastRunError": None,
    }


def _wave_override(args: argparse.Namespace, violations: list[str], data: dict[str, Any], wave_id: str | None = None) -> dict[str, Any] | None:
    if not violations:
        return None
    actor, reason = _require_audited_override(violations, args)
    return _append_audit_entry(data, action="override", actor=actor, reason=reason, wave_id=wave_id, scope="override", violations=violations)


def _ledger_init(args: argparse.Namespace, ledger_path: Path, repo: Path | None) -> int:
    schema = int(getattr(args, "schema_version", DEFAULT_INIT_SCHEMA_VERSION) or DEFAULT_INIT_SCHEMA_VERSION)
    mode = getattr(args, "mode", "standard")
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Invalid mode: {mode}")
    if mode in {"extreme", "parallel"} and schema < 3:
        raise ValueError(f"mode '{mode}' requires schemaVersion >= 3")
    requested_concurrency = getattr(args, "max_concurrency", None)
    max_concurrency = int((3 if mode == "parallel" else 1) if requested_concurrency is None else requested_concurrency)
    if not 1 <= max_concurrency <= 4 or (mode == "fast" and max_concurrency > 1):
        raise ValueError("--max-concurrency must be between 1 and 4, and fast mode is locked to 1")
    snap = compute_snapshot(repo) if repo is not None else {}
    old_revision = 0
    if ledger_path.exists() and not getattr(args, "force", False):
        raise FileExistsError(f"Ledger already exists at {ledger_path}. Pass --force to reinitialize.")
    if ledger_path.exists():
        try:
            old_revision = int(load_ledger(ledger_path).get("revision", 0))
        except Exception:
            old_revision = 0
    branch = getattr(args, "branch", None) or snap.get("branch")
    data: dict[str, Any] = {
        "schemaVersion": schema, "ownerWorkspaceId": (getattr(args, "workspace_id", None) or "").strip() or None,
        "revision": old_revision, "project": getattr(args, "project", None) or snap.get("repo", ""),
        "goal": args.goal, "mode": mode, "branch": branch, "baselineSha": getattr(args, "baseline_sha", None) or snap.get("head"),
        "stage": getattr(args, "stage", "Stage 0"), "status": "scouting",
        "orchestrator": {"agentId": getattr(args, "orchestrator_id", None), "contextUsedTokens": 0, "contextLimitTokens": getattr(args, "context_limit", 350000), "handoffCount": 0},
        "waves": [], "checkpoints": [], "activeRun": None, "activeRuns": [], "runHistory": [], "health": _default_health(),
        "execution": {"maxConcurrency": max_concurrency, "integrationBranch": getattr(args, "integration_branch", None) or branch, "requiresPostIntegrationVerify": False, "integrationVerification": None},
        "createdAt": utc_now(), "updatedAt": utc_now(),
    }
    if schema >= 3:
        data.update({"extreme": None, "uiApproval": None, "approvals": [], "auditLog": []})
        if mode == "extreme":
            data["extreme"] = _build_extreme_state(None, round_label=getattr(args, "extreme_round", None), max_rounds=getattr(args, "extreme_max_rounds", None), baseline_note=getattr(args, "extreme_baseline", None), ui_track=_parse_bool(getattr(args, "extreme_ui_track", None)), enabled=True)
    with _ledger_lock(ledger_path):
        if ledger_path.exists() and not getattr(args, "force", False):
            raise FileExistsError(f"Ledger already exists at {ledger_path}. Pass --force to reinitialize.")
        _save_ledger_unlocked(ledger_path, data)
    print(json.dumps({"ok": True, "ledgerPath": str(ledger_path), "ledger": data}, ensure_ascii=False, indent=2))
    return 0


def _ledger_emit(args: argparse.Namespace, ledger_path: Path) -> int:
    data = load_ledger(ledger_path)
    target_repo = _resolve_target_repo(getattr(args, "repo", None), getattr(args, "file", None), ledger_path, allow_fallback_path=True)
    git_info = compute_git_delivery(target_repo)
    health = dict(data.get("health", _default_health())); health["gitError"] = git_info.get("error")
    compact: dict[str, Any] = {"schemaVersion": data.get("schemaVersion", 2), "ownerWorkspaceId": data.get("ownerWorkspaceId"), "ledgerPath": str(ledger_path), "repoPath": str(target_repo), "revision": data.get("revision", 0), "project": data.get("project"), "goal": data.get("goal"), "mode": data.get("mode"), "branch": data.get("branch"), "baselineSha": data.get("baselineSha"), "stage": data.get("stage"), "status": data.get("status"), "updatedAt": data.get("updatedAt"), "activeRun": data.get("activeRun"), "activeRuns": data.get("activeRuns", []), "execution": data.get("execution"), "health": health, "git": git_info, "orchestrator": data.get("orchestrator", {}), "waves": data.get("waves", []), "checkpoints": data.get("checkpoints", [])[-8:]}
    if int(data.get("schemaVersion", 2)) >= 3:
        compact.update({"extreme": data.get("extreme"), "uiApproval": data.get("uiApproval"), "approvals": (data.get("approvals") or [])[-10:], "auditLog": (data.get("auditLog") or [])[-20:]})
    for key, value in data.items():
        if key not in _KNOWN_LEDGER_TOP_LEVEL_KEYS and key not in compact:
            compact[key] = value
    print(json.dumps({"waveCockpit": compact}, ensure_ascii=False, indent=2))
    return 0


def _ledger_set_state(args: argparse.Namespace, ledger_path: Path) -> int:
    repo_arg = getattr(args, "repo", None)
    file_arg = getattr(args, "file", None)
    derived_repo = _derive_repo_from_ledger_path(ledger_path) if not repo_arg else None
    repo = _resolve_target_repo(repo_arg, file_arg, ledger_path, allow_fallback_path=False) if repo_arg or derived_repo is not None else None
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path)
        if _prune_expired_reservations(data):
            _save_ledger_unlocked(ledger_path, data)
            data = load_ledger(ledger_path)
        was_full_stop = data.get("status") == "full-stop"
        status = getattr(args, "status", None)
        if status is not None and status not in ALLOWED_STAGE_STATUSES:
            raise ValueError(f"Invalid ledger status: {status!r} (allowed: {', '.join(ALLOWED_STAGE_STATUSES)})")
        mode = getattr(args, "mode", None)
        if mode is not None:
            if mode not in ALLOWED_MODES:
                raise ValueError(f"Invalid mode: {mode}")
            if mode in {"extreme", "parallel"} and int(data.get("schemaVersion", 2)) < 3:
                raise PolicyViolationError(f"mode '{mode}' requires schemaVersion >= 3")
            data["mode"] = mode
            if getattr(args, "max_concurrency", None) is None:
                if mode == "parallel" and int((data.get("execution") or {}).get("maxConcurrency", 1)) == 1:
                    data.setdefault("execution", {})["maxConcurrency"] = 3
                elif mode == "fast":
                    data.setdefault("execution", {})["maxConcurrency"] = 1
        if getattr(args, "max_concurrency", None) is not None:
            value = int(args.max_concurrency)
            if not 1 <= value <= 4 or (data.get("mode") == "fast" and value > 1):
                raise ValueError("--max-concurrency must be between 1 and 4, and fast mode is locked to 1")
            data.setdefault("execution", {})["maxConcurrency"] = value
        if getattr(args, "integration_branch", None) is not None:
            data.setdefault("execution", {})["integrationBranch"] = args.integration_branch or None
        if getattr(args, "stage", None) is not None:
            data["stage"] = args.stage
        violations = _ledger_completion_violations(data, status, repo=repo) if status in {"committed", "done", "full-stop"} and int(data.get("schemaVersion", 2)) >= 3 else []
        audit = _wave_override(args, violations, data) if violations else None
        if status is not None:
            data["status"] = status
            if was_full_stop and status != "full-stop":
                data.pop("fullStopReason", None)
            if status in {"reviewing", "awaiting_user", "slice_reached", "committed", "done", "full-stop"}:
                _clear_terminal_active_run(data)
        workspace_id = (getattr(args, "workspace_id", None) or "").strip() or None
        if workspace_id:
            data["ownerWorkspaceId"] = workspace_id
        extreme_ui_track = _parse_bool(getattr(args, "extreme_ui_track", None))
        if any(value is not None for value in (getattr(args, "extreme_round", None), getattr(args, "extreme_max_rounds", None), getattr(args, "extreme_baseline", None), extreme_ui_track)) or mode == "extreme":
            if int(data.get("schemaVersion", 2)) < 3:
                raise PolicyViolationError("extreme metadata requires schemaVersion >= 3")
            data["extreme"] = _build_extreme_state(data.get("extreme"), round_label=getattr(args, "extreme_round", None), max_rounds=getattr(args, "extreme_max_rounds", None), baseline_note=getattr(args, "extreme_baseline", None), ui_track=extreme_ui_track, enabled=(data.get("mode") == "extreme"))
        if getattr(args, "orchestrator_id", None) is not None:
            data.setdefault("orchestrator", {})["agentId"] = args.orchestrator_id
        if getattr(args, "context_used", None) is not None:
            data.setdefault("orchestrator", {})["contextUsedTokens"] = args.context_used
        if getattr(args, "context_limit", None) is not None:
            data.setdefault("orchestrator", {})["contextLimitTokens"] = args.context_limit
        if getattr(args, "handoff_inc", False):
            data.setdefault("orchestrator", {})["handoffCount"] = int(data["orchestrator"].get("handoffCount", 0)) + 1
        _set_health(data); _sync_active_run_mirror(data); _save_ledger_unlocked(ledger_path, data)
    out = {"ok": True, "ledgerPath": str(ledger_path), "stage": data.get("stage"), "status": data.get("status"), "mode": data.get("mode")}
    if audit: out["overrideAudit"] = audit
    print(json.dumps(out, ensure_ascii=False, indent=2)); return 0


def _ledger_upsert(args: argparse.Namespace, ledger_path: Path) -> int:
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path)
        if _prune_expired_reservations(data):
            _save_ledger_unlocked(ledger_path, data)
            data = load_ledger(ledger_path)
        wave_id = _require_non_empty(args.wave_id, "--wave-id")
        wave = next((item for item in data.setdefault("waves", []) if item.get("id") == wave_id), None)
        journal_repo = _resolve_target_repo(getattr(args, "repo", None), getattr(args, "file", None), ledger_path, allow_fallback_path=True)
        if journal_repo is not None and _unfinished_integration_journal(journal_repo, wave_id):
            raise PolicyViolationError("cannot mutate a wave while integration journal is unfinished")
        prev_status = str((wave or {}).get("status", "pending")).lower()
        status = getattr(args, "status", None)
        if wave is None:
            wave = _default_wave(wave_id, data, args); data["waves"].append(wave)
        elif wave.get("worktreeState") in {"archive_pending", "workspace_archived"} and status != "superseded":
            raise PolicyViolationError("worktree_archive_pending")
        old = dict(wave)
        if status is not None and status not in ALLOWED_WAVE_STATUSES:
            raise ValueError(f"Invalid wave status: {status!r}")
        stage = getattr(args, "stage", None)
        if stage is not None:
            stage = stage.strip()
            if not stage:
                raise ValueError("stage cannot be blank")
            data["stage"] = stage
        # Manual worktree mutation is intentionally unavailable to parser-created Schema v3 calls.
        if getattr(args, "worktree", None) is not None and int(data.get("schemaVersion", 2)) >= 3:
            raise PolicyViolationError("Schema v3 worktree paths must be established by 'worktree bind' or 'worktree create'")
        next_action_arg = getattr(args, "next_action", None)
        normalized_next_action = None if next_action_arg is None else next_action_arg.strip() or None
        fields = {"title": getattr(args, "title", None), "status": status, "worktree": getattr(args, "worktree", None), "branch": getattr(args, "branch", None), "workspaceId": getattr(args, "workspace_id", None), "execAgentId": getattr(args, "exec_agent_id", None), "model": getattr(args, "model", None), "reviewTier": getattr(args, "review_tier", None), "reviewRationale": getattr(args, "review_rationale", None), "snapshotTreeB": getattr(args, "snapshot_tree", None), "repairCount": getattr(args, "repair_count", None), "deltaReviewCount": getattr(args, "delta_review_count", None), "commitSha": getattr(args, "commit_sha", None), "metrics": getattr(args, "metrics", None), "nextAction": normalized_next_action if next_action_arg is not None else None, "deadlineAt": getattr(args, "deadline_at", None)}
        for key, value in fields.items():
            if value is not None: wave[key] = value
        if next_action_arg is not None and normalized_next_action is None:
            wave["nextAction"] = None
        deps = _parse_csv(getattr(args, "depends_on", None))
        if deps is not None: wave["dependsOn"] = deps
        reqs = _parse_csv(getattr(args, "requirements", None))
        if reqs is not None: wave["requirements"] = reqs
        owned_arg = getattr(args, "owned_paths", None)
        if owned_arg is not None: wave["ownedPaths"] = _normalize_owned_paths(owned_arg)
        if wave.get("status") == "superseded":
            if _active_runs_for_wave(data, wave_id):
                raise PolicyViolationError("cannot supersede wave with active run")
            if wave.get("worktreeState") in {"attached", "archive_pending", "workspace_archived"}:
                raise PolicyViolationError("cannot supersede wave with active worktree")
            if not isinstance(wave.get("nextAction"), str) or not wave.get("nextAction", "").strip():
                raise PolicyViolationError("superseding a wave requires non-empty --next-action reason")
            if prev_status != "superseded" and not isinstance(normalized_next_action, str):
                raise PolicyViolationError("superseding a wave requires non-empty --next-action reason")
        _assert_static_owned_paths_unique(data, wave)
        verified = _parse_bool(getattr(args, "snapshot_verified", None))
        if verified is not None: wave["snapshotVerified"] = verified
        pushed = _parse_bool(getattr(args, "pushed", None))
        if pushed is not None: wave["pushed"] = pushed
        findings = wave.setdefault("findings", {"p0": 0, "p1": 0, "p2": 0, "p3Dropped": 0})
        for field in ("p0", "p1", "p2", "p3_dropped"):
            value = getattr(args, field, None)
            if value is not None: findings["p3Dropped" if field == "p3_dropped" else field] = value
        if status in {"executing", "scouting", "reviewing", "repairing"} and data.get("status") == "full-stop":
            data["status"] = "pending"
        if status in {"executing", "scouting", "reviewing", "repairing"} or (wave.get("status") in {"executing", "scouting", "reviewing", "repairing"} and deps is not None):
            try:
                _validate_dependencies(data, wave)
            except PolicyViolationError as exc:
                # Cycles are never overridable. Other dependency gates may carry an audit override.
                if "dependency_cycle" in str(exc): raise
                audit = _wave_override(args, [str(exc)], data, wave_id)
            else:
                audit = None
        else:
            cycle = _detect_dependency_cycle(data.get("waves", []))
            if cycle: raise PolicyViolationError("dependency_cycle: " + " -> ".join(cycle))
            audit = None
        completion_status = status in {"committed", "done"} or (str(wave.get("status", "")).lower() in {"committed", "done"} and any(getattr(args, field, None) is not None for field in ("snapshot_verified", "snapshot_tree", "p0", "p1")))
        violations = _collect_wave_policy_violations(wave_id, status=str(wave.get("status", "pending")), snapshot_verified=_is_verified_bool(wave.get("snapshotVerified")), p0=int(findings.get("p0", 0) or 0), p1=int(findings.get("p1", 0) or 0), repair_count=int(wave.get("repairCount", 0) or 0), delta_review_count=int(wave.get("deltaReviewCount", 0) or 0), last_verified_exit_code=wave.get("lastVerifiedExitCode"), snapshot_tree_b=wave.get("snapshotTreeB"), last_verified_tree=wave.get("lastVerifiedTree"), check_completion_gate=completion_status) if int(data.get("schemaVersion", 2)) >= 3 else []
        if violations:
            audit = _wave_override(args, violations, data, wave_id)
        wave["updatedAt"] = utc_now()
        if status in {"executing", "reviewing", "committed", "done"}:
            wave["lastRunError"] = None
        if status in {"committed", "done"} and wave.get("worktree") and wave.get("worktreeState") == "attached":
            _raise_violations(_collect_out_of_bounds_files(Path(wave["worktree"]), wave.get("baseSha"), wave.get("ownedPaths", [])))
        if status in {"committed", "done", "superseded"}:
            for reviewer in wave.get("reviewers", []):
                if isinstance(reviewer, dict) and str(reviewer.get("status", "")).lower() in {"running", "reviewing"}:
                    reviewer["status"] = "done"
                    reviewer["updatedAt"] = wave["updatedAt"]
        if status in {"executing", "running", "reviewing", "repairing", "awaiting_user", "slice_reached", "committed", "done", "superseded", "full-stop"}:
            _clear_terminal_active_run(data, wave_id=wave_id)
        if status in {"committed", "done"} and getattr(args, "next_action", None) is None and prev_status not in {"committed", "done"}:
            wave["nextAction"] = None
        if status is not None:
            _reduce_ledger_status(data)
        _sync_active_run_mirror(data); _set_health(data); _save_ledger_unlocked(ledger_path, data)
    output: dict[str, Any] = {"ok": True, "wave": wave}
    if audit: output["overrideAudit"] = audit
    print(json.dumps(output, ensure_ascii=False, indent=2)); return 0


def _ledger_checkpoint_integration(args: argparse.Namespace, ledger_path: Path) -> int:
    target_repo = _resolve_target_repo(getattr(args, "repo", None), getattr(args, "file", None), ledger_path, allow_fallback_path=False)
    run_cmd = getattr(args, "run", None)
    verified_cmd = getattr(args, "verified_cmd", None)
    explicit_exit = getattr(args, "exit_code", None)
    if run_cmd and (verified_cmd is not None or explicit_exit is not None):
        raise ValueError("Cannot combine --run with --verified-cmd or --exit-code")
    if not run_cmd and (not verified_cmd or explicit_exit is None or isinstance(explicit_exit, bool) or not 0 <= int(explicit_exit) <= 255):
        raise ValueError("checkpoint --integration requires --run or --verified-cmd with --exit-code 0..255")
    before = compute_snapshot(target_repo)
    if before.get("dirty"):
        raise PolicyViolationError("integration checkpoint requires a clean working tree before verification")
    ledger_preview = load_ledger(ledger_path)
    integration_branch = (ledger_preview.get("execution") or {}).get("integrationBranch") or ledger_preview.get("branch")
    if integration_branch and before.get("branch") != integration_branch:
        raise PolicyViolationError("integration checkpoint must target integrationBranch")
    expected = getattr(args, "expected_tree", None)
    if expected and before["tree"] != expected:
        print(json.dumps({"ok": False, "reason": "tree_drift", "expectedTree": expected, "actualTree": before["tree"]}, indent=2)); return 2
    result = _run_verification(target_repo, run_cmd, before["tree"], getattr(args, "no_cache", False), timeout_sec=getattr(args, "timeout_sec", 600), defer_cache_write=True) if run_cmd else None
    effective = int(result["exitCode"]) if result is not None else int(explicit_exit)
    after = compute_snapshot(target_repo)
    same_identity = all(after.get(key) == before.get(key) for key in ("head", "branch", "tree"))
    drift = not same_identity or bool(after.get("dirty"))
    if drift and effective == 0:
        effective = 2
    cp = {"at": utc_now(), "waveId": getattr(args, "wave_id", None), "tree": before["tree"], "head": before["head"], "dirty": before["dirty"], "verifiedCmd": run_cmd or verified_cmd, "note": getattr(args, "note", None), "exitCode": effective, "integration": True, "postTree": after["tree"], "treeChangedDuringRun": drift}
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path)
        _prune_expired_reservations(data)
        if any(wave.get("worktreeState") in {"archive_pending", "workspace_archived"} for wave in data.get("waves", [])):
            raise PolicyViolationError("worktree_archive_pending")
        live = compute_snapshot(target_repo)
        if live.get("dirty") or any(live.get(key) != before.get(key) for key in ("head", "branch", "tree")):
            raise PolicyViolationError("integration checkpoint fence changed while committing")
        data.setdefault("checkpoints", []).append(cp)
        if run_cmd and result is not None and effective == 0 and not drift and not result.get("cached"):
            _update_verification_cache(target_repo, result["cacheKey"], result)
        if effective == 0 and not drift:
            execution = data.setdefault("execution", {})
            next_rev = int(data.get("revision", 0)) + 1
            execution["integrationVerification"] = {"head": live["head"], "tree": live["tree"], "headSha": live["head"], "treeSha": live["tree"], "verifiedAt": utc_now(), "ledgerRevision": next_rev}
            execution["requiresPostIntegrationVerify"] = False
        _set_health(data); _save_ledger_unlocked(ledger_path, data)
        output = {"ok": effective == 0, "checkpoint": cp, "execution": data.get("execution"), "revision": data.get("revision")}
    print(json.dumps(output, ensure_ascii=False, indent=2)); return effective if effective else 0


def _ledger_completion_violations(data: dict[str, Any], target_status: str, repo: Path | None = None) -> list[str]:
    return _collect_ledger_completion_violations(data, target_status, repo=repo)


def cmd_ledger(args: argparse.Namespace) -> int:
    ledger_path, repo = _ledger_path_for_args(args)
    action = args.ledger_action
    if action == "init": return _ledger_init(args, ledger_path, repo)
    if action == "emit-paseo-metadata": return _ledger_emit(args, ledger_path)
    if action == "set-state": return _ledger_set_state(args, ledger_path)
    if action == "upsert-wave": return _ledger_upsert(args, ledger_path)
    if action == "checkpoint" and getattr(args, "integration", False):
        fenced = [wave.get("id") for wave in load_ledger(ledger_path).get("waves", []) if wave.get("worktreeState") in {"archive_pending", "workspace_archived"}]
        if fenced:
            raise PolicyViolationError("worktree_archive_pending")
        return _ledger_checkpoint_integration(args, ledger_path)
    if action == "checkpoint" and getattr(args, "wave_id", None) is None:
        raise ValueError("--wave-id is required unless --integration is supplied")
    if action == "checkpoint":
        checkpoint_data = load_ledger(ledger_path)
        checkpoint_wave = _find_wave(checkpoint_data, args.wave_id)
        if checkpoint_wave.get("worktreeState") in {"archive_pending", "workspace_archived"}:
            raise PolicyViolationError("worktree_archive_pending")
        if not getattr(args, "repo", None) and checkpoint_wave.get("worktreeState") == "attached" and checkpoint_wave.get("worktree"):
            args.repo = checkpoint_wave["worktree"]
    # Existing migration, approval, reviewer and non-integration checkpoint paths retain their tested behavior.
    return _cmd_ledger_baseline(args)




def _lease_repo_and_path(args: argparse.Namespace) -> tuple[Path, Path]:
    ledger_path = Path(args.file).resolve() if getattr(args, "file", None) else default_ledger_path(resolve_repo(getattr(args, "repo", None)))
    repo = _resolve_target_repo(getattr(args, "repo", None), getattr(args, "file", None), ledger_path, allow_fallback_path=False)
    return ledger_path, repo


def _prune_expired_reservations(data: dict[str, Any], now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(dt.timezone.utc)
    runs = data.setdefault("activeRuns", [])
    kept: list[dict[str, Any]] = []
    changed = False
    for run in runs:
        if run.get("state") == "reserving":
            expires = _parse_iso(run.get("expiresAt"))
            if expires is not None and now > expires:
                wave = next((item for item in data.get("waves", []) if item.get("id") == run.get("waveId")), None)
                if wave is not None:
                    wave["lastRunId"] = run.get("runId")
                    wave["lastRunState"] = "reservation_expired"
                    wave["lastRunError"] = "reservation TTL expired"
                _archive_run(data, {**run, "state": "reservation_expired", "endedAt": utc_now(), "lastError": "reservation TTL expired"})
                changed = True
                continue
        kept.append(run)
    if changed:
        data["activeRuns"] = sorted(kept, key=_active_run_sort_key)
        _sync_active_run_mirror(data)
    return changed


def _active_runs_for_wave(data: dict[str, Any], wave_id: str) -> list[dict[str, Any]]:
    return [run for run in data.get("activeRuns", []) if run.get("waveId") == wave_id]


def _select_run(data: dict[str, Any], run_id: str | None, wave_id: str | None) -> dict[str, Any]:
    runs = [run for run in data.get("activeRuns", []) if isinstance(run, dict)]
    if run_id:
        found = next((run for run in runs if run.get("runId") == run_id), None)
        if found is None:
            found = next((run for run in data.get("runHistory", []) if isinstance(run, dict) and run.get("runId") == run_id), None)
        if found is None: raise RuntimeError(f"Run '{run_id}' is not active.")
        if wave_id and found.get("waveId") != wave_id: raise RuntimeError("--run-id and --wave-id identify different runs")
        return found
    if wave_id:
        found = [run for run in runs if run.get("waveId") == wave_id]
        if len(found) != 1: raise RuntimeError(f"Expected exactly one active run for wave '{wave_id}'.")
        return found[0]
    if len(runs) != 1:
        raise RuntimeError("Multiple active runs exist. Supply --run-id or --wave-id.")
    return runs[0]


def _run_payload(data: dict[str, Any], run: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": True, "revision": data.get("revision", 0), "run": run, "activeRun": data.get("activeRun"), "activeRuns": data.get("activeRuns", [])}
    payload.update(extra)
    return payload


def _run_worktree_path(repo: Path, wave: dict[str, Any]) -> Path:
    path = wave.get("worktree")
    return Path(path).resolve() if isinstance(path, str) and path.strip() else repo.resolve()


def _check_parallel_runtime(data: dict[str, Any], repo: Path, candidate_wave: dict[str, Any], args: argparse.Namespace | None = None) -> None:
    active = [run for run in data.get("activeRuns", []) if run.get("state") in {"running", "reserving"}]
    waves = {wave.get("id"): wave for wave in data.get("waves", []) if isinstance(wave, dict)}
    if len(active) + 1 >= 2 and not candidate_wave.get("ownedPaths"):
        raise PolicyViolationError("parallel lanes require non-empty ownedPaths")
    if len(active) >= 1:
        for run in active:
            other = waves.get(run.get("waveId"), {})
            if not other.get("ownedPaths"):
                raise PolicyViolationError("parallel lanes require non-empty ownedPaths")
    candidate_path = _run_worktree_path(repo, candidate_wave)
    candidate_violations = _scan_worktree_symlinks(candidate_path, candidate_wave.get("ownedPaths", []))
    if candidate_violations:
        if args is None or not getattr(args, "override_actor", None) or not getattr(args, "override_reason", None):
            _raise_violations(candidate_violations)
        _append_audit_entry(data, action="override", actor=args.override_actor, reason=args.override_reason, wave_id=candidate_wave.get("id"), scope="override", violations=candidate_violations)
    if len(active) < 1:
        return
    candidate_paths: list[tuple[str, Path]] = [(str(run.get("waveId")), _run_worktree_path(repo, waves.get(run.get("waveId"), {}))) for run in active]
    if any(_same_path(candidate_path, path) for _, path in candidate_paths):
        raise RunConflictError("parallel_worktree_collision: physical worktree paths must be distinct")
    all_owned = [(str(run.get("waveId")), waves.get(run.get("waveId"), {}).get("ownedPaths", [])) for run in active]
    for wave_id, owned in all_owned:
        for a in candidate_wave.get("ownedPaths", []):
            for b in owned:
                if _paths_overlap(a, b):
                    raise RunConflictError(f"owned_paths_overlap: {candidate_wave.get('id')} overlaps {wave_id}")
        active_wave = waves.get(wave_id, {})
        active_violations = _scan_worktree_symlinks(_run_worktree_path(repo, active_wave), active_wave.get("ownedPaths", []))
        if active_violations:
            if args is None or not getattr(args, "override_actor", None) or not getattr(args, "override_reason", None):
                _raise_violations(active_violations)
            _append_audit_entry(data, action="override", actor=args.override_actor, reason=args.override_reason, wave_id=active_wave.get("id"), scope="override", violations=active_violations)


def _assert_static_owned_paths_unique(data: dict[str, Any], wave: dict[str, Any]) -> None:
    for other in data.get("waves", []):
        if other is wave or other.get("worktreeState") == "removed" or other.get("status") == "superseded":
            continue
        if wave.get("status") == "superseded":
            continue
        for left in wave.get("ownedPaths", []):
            for right in other.get("ownedPaths", []):
                if _paths_overlap(left, right):
                    raise PolicyViolationError(f"owned_paths_overlap: {wave.get('id')} overlaps {other.get('id')}")


def _set_run_terminal(data: dict[str, Any], run: dict[str, Any], state: str, error: str | None) -> None:
    run["state"] = state; run["endedAt"] = utc_now(); run["lastError"] = error
    data["activeRuns"] = [item for item in data.get("activeRuns", []) if item.get("runId") != run.get("runId")]
    _archive_run(data, run)
    wave = _find_wave(data, str(run.get("waveId")))
    wave["lastRunId"] = run.get("runId"); wave["lastRunState"] = state; wave["lastRunError"] = error
    if state in {"failed", "timed_out"} and wave.get("status") not in {"committed", "done"}:
        wave["status"] = "blocked"
    elif state == "slice_reached" and wave.get("status") not in {"committed", "done"}:
        wave["status"] = "slice_reached"
    _sync_active_run_mirror(data, run)


def cmd_run(args: argparse.Namespace) -> int:
    ledger_path, repo = _lease_repo_and_path(args)
    action = args.run_action
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path)
        now = dt.datetime.now(dt.timezone.utc)
        pruned = _prune_expired_reservations(data, now)
        if pruned:
            _save_ledger_unlocked(ledger_path, data)
            data = load_ledger(ledger_path)
        if _unfinished_integration_journal(repo, None) and action in {"reserve", "start", "commit-reservation"}:
            raise PolicyViolationError("cannot mutate a wave while integration journal is unfinished")
        if action == "reserve":
            wave = _find_wave(data, args.wave_id)
            if wave.get("status") == "superseded":
                raise PolicyViolationError(f"wave '{args.wave_id}' is superseded")
            if wave.get("worktreeState") in {"archive_pending", "workspace_archived", "removed"}:
                raise PolicyViolationError("worktree_archive_pending")
            if wave.get("worktree") is not None and int(data.get("schemaVersion", 2)) >= 3:
                if wave.get("worktreeState") != "attached":
                    raise PolicyViolationError("worktreeState must be attached for an active run")
                _verify_trusted_worktree(repo, wave, ledger_path)
            _assert_static_owned_paths_unique(data, wave)
            _validate_dependencies_with_override(data, wave, args)
            if _active_runs_for_wave(data, args.wave_id):
                raise RunConflictError("wave already has an active run or reservation")
            limit = _effective_max_concurrency(data)
            if len(data.get("activeRuns", [])) >= limit:
                raise RunConflictError("concurrency_limit_reached")
            _check_parallel_runtime(data, repo, wave, args)
            ttl = int(getattr(args, "ttl_sec", 120) or 120)
            if ttl <= 0: raise ValueError("--ttl-sec must be positive")
            timeout = int(args.timeout_sec)
            if timeout <= 0: raise ValueError("--timeout-sec must be positive")
            policy_arg = getattr(args, "policy", "auto") or "auto"
            policy = ("slice" if data.get("mode") == "long-run" else "liveness") if policy_arg == "auto" else policy_arg
            if policy not in ALLOWED_RUN_POLICIES: raise ValueError("invalid run policy")
            run = {"runId": uuid.uuid4().hex, "waveId": args.wave_id, "attempt": 1, "agentId": None, "workspaceId": wave.get("workspaceId"), "worktreePath": str(_run_worktree_path(repo, wave)), "policy": policy, "state": "reserving", "reservationId": uuid.uuid4().hex, "expiresAt": (now + dt.timedelta(seconds=ttl)).replace(microsecond=0).isoformat().replace("+00:00", "Z"), "timeoutSec": timeout, "deadlineAt": None, "startTree": None, "lastHeartbeatAt": None, "lastHeartbeatNote": None, "lastError": None}
            previous = [int(item.get("attempt", 0)) for item in data.get("runHistory", []) if item.get("waveId") == args.wave_id]
            run["attempt"] = max(previous, default=0) + 1
            data.setdefault("activeRuns", []).append(run); data["activeRuns"].sort(key=_active_run_sort_key); _sync_active_run_mirror(data)
            if data.get("status") == "full-stop":
                data["status"] = "pending"
            _reduce_ledger_status(data)
            _set_health(data); _save_ledger_unlocked(ledger_path, data)
            print(json.dumps(_run_payload(data, run), ensure_ascii=False, indent=2)); return 0
        if action == "commit-reservation":
            reservation_id = _require_non_empty(getattr(args, "reservation_id", None), "--reservation-id")
            run = next((item for item in data.get("activeRuns", []) if item.get("state") == "reserving" and item.get("reservationId") == reservation_id), None)
            if run is None: raise RunConflictError("reservation not found")
            wave = _find_wave(data, run["waveId"])
            if wave.get("status") == "superseded":
                raise PolicyViolationError(f"wave '{run['waveId']}' is superseded")
            expires = _parse_iso(run.get("expiresAt"))
            if expires and now > expires:
                _prune_expired_reservations(data, now); _save_ledger_unlocked(ledger_path, data); raise RunConflictError("reservation expired")
            if _unfinished_integration_journal(repo, run["waveId"]):
                raise PolicyViolationError("cannot mutate a wave while integration journal is unfinished")
            if wave.get("worktreeState") in {"archive_pending", "workspace_archived", "removed"}: raise PolicyViolationError("worktree_archive_pending")
            agent_id = _require_non_empty(getattr(args, "agent_id", None), "--agent-id")
            if any(item.get("state") == "running" and item.get("agentId") == agent_id for item in data.get("activeRuns", [])): raise RunConflictError("agentId is already running a lease")
            if wave.get("worktree") is not None:
                if wave.get("worktreeState") != "attached" or not _same_path(wave.get("worktree"), run.get("worktreePath")):
                    raise PolicyViolationError("reservation worktree no longer matches attached wave worktree")
                _verify_trusted_worktree(repo, wave, ledger_path)
            worktree = Path(run.get("worktreePath") or repo).resolve(); snap = compute_snapshot(worktree)
            _raise_violations(_scan_worktree_symlinks(worktree, wave.get("ownedPaths", [])))
            run.update({"state": "running", "agentId": agent_id, "workspaceId": getattr(args, "workspace_id", None) or run.get("workspaceId") or wave.get("workspaceId"), "reservationId": None, "expiresAt": None, "startTree": snap["tree"], "lastHeartbeatAt": utc_now(), "deadlineAt": (now + dt.timedelta(seconds=int(run.get("timeoutSec") or getattr(args, "timeout_sec", 1800) or 1800))).replace(microsecond=0).isoformat().replace("+00:00", "Z")})
            if getattr(args, "next_action", None) is not None: wave["nextAction"] = args.next_action
            if wave.get("status") != "repairing": wave["status"] = "executing"
            wave["lastRunError"] = None
            if data.get("status") == "full-stop": data["status"] = "pending"
            data["activeRuns"].sort(key=_active_run_sort_key); _sync_active_run_mirror(data); _reduce_ledger_status(data); _set_health(data, heartbeat=True); _save_ledger_unlocked(ledger_path, data)
            print(json.dumps(_run_payload(data, run), ensure_ascii=False, indent=2)); return 0
        if action == "release-reservation":
            reservation_id = _require_non_empty(getattr(args, "reservation_id", None), "--reservation-id")
            run = next((item for item in data.get("activeRuns", []) if item.get("reservationId") == reservation_id), None)
            if run is None:
                print(json.dumps(_run_payload(data, None, idempotent=True), ensure_ascii=False, indent=2)); return 0
            data["activeRuns"] = [item for item in data["activeRuns"] if item is not run]
            release_error = getattr(args, "reason", None)
            released = {**run, "state": "reservation_released", "endedAt": utc_now(), "lastError": release_error}
            _archive_run(data, released)
            wave = _find_wave(data, str(run.get("waveId")))
            wave["lastRunId"] = run.get("runId")
            wave["lastRunState"] = "reservation_released"
            wave["lastRunError"] = release_error
            _sync_active_run_mirror(data); _reduce_ledger_status(data); _save_ledger_unlocked(ledger_path, data)
            print(json.dumps(_run_payload(data, None, idempotent=False), ensure_ascii=False, indent=2)); return 0
        if action == "start":
            agent_id = _require_non_empty(getattr(args, "agent_id", None), "--agent-id")
            wave = _find_wave(data, args.wave_id)
            if wave.get("status") == "superseded":
                raise PolicyViolationError(f"wave '{args.wave_id}' is superseded")
            if wave.get("worktreeState") in {"archive_pending", "workspace_archived", "removed"}: raise PolicyViolationError("worktree_archive_pending")
            if wave.get("worktree") is not None and int(data.get("schemaVersion", 2)) >= 3:
                if wave.get("worktreeState") != "attached":
                    raise PolicyViolationError("worktreeState must be attached for an active run")
                _verify_trusted_worktree(repo, wave, ledger_path)
            _assert_static_owned_paths_unique(data, wave)
            _validate_dependencies_with_override(data, wave, args)
            same = _active_runs_for_wave(data, args.wave_id)
            if same:
                if not getattr(args, "force", False): raise RunConflictError("wave already has an active run")
                for old in list(same):
                    if old.get("state") == "running": _set_run_terminal(data, old, "superseded", "superseded by a forced run start")
                    else: data["activeRuns"].remove(old)
            elif getattr(args, "force", False) and any(item.get("state") == "running" for item in data.get("activeRuns", [])):
                raise RunConflictError("--force can only replace a run with the same waveId")
            if len(data.get("activeRuns", [])) >= _effective_max_concurrency(data): raise RunConflictError("concurrency_limit_reached")
            _check_parallel_runtime(data, repo, wave, args)
            if any(item.get("state") == "running" and item.get("agentId") == agent_id for item in data.get("activeRuns", [])):
                raise RunConflictError("agentId is already running a lease")
            snap = compute_snapshot(_run_worktree_path(repo, wave)); policy_arg = getattr(args, "policy", "auto") or "auto"; policy = ("slice" if data.get("mode") == "long-run" else "liveness") if policy_arg == "auto" else policy_arg
            run = {"runId": uuid.uuid4().hex, "waveId": args.wave_id, "attempt": max([int(item.get("attempt", 0)) for item in data.get("runHistory", []) if item.get("waveId") == args.wave_id] + [0]) + 1, "agentId": agent_id, "workspaceId": getattr(args, "workspace_id", None) or wave.get("workspaceId"), "worktreePath": str(_run_worktree_path(repo, wave)), "startTree": snap["tree"], "policy": policy, "deadlineAt": (now + dt.timedelta(seconds=int(getattr(args, "timeout_sec", 1800) or 1800))).replace(microsecond=0).isoformat().replace("+00:00", "Z"), "lastHeartbeatAt": utc_now(), "lastHeartbeatNote": None, "state": "running", "lastError": None, "reservationId": None, "expiresAt": None}
            data.setdefault("activeRuns", []).append(run); wave["status"] = "repairing" if wave.get("status") == "repairing" else "executing"; wave["lastRunError"] = None
            if getattr(args, "next_action", None) is not None: wave["nextAction"] = args.next_action
            if data.get("status") == "full-stop": data["status"] = "pending"
            data["activeRuns"].sort(key=_active_run_sort_key); _sync_active_run_mirror(data); _reduce_ledger_status(data); _set_health(data, heartbeat=True); _save_ledger_unlocked(ledger_path, data)
            print(json.dumps(_run_payload(data, run), ensure_ascii=False, indent=2)); return 0
        if action == "stop":
            run_id = getattr(args, "run_id", None)
            wave_id = getattr(args, "wave_id", None)
            if run_id:
                run = next((item for item in data.get("activeRuns", []) if item.get("runId") == run_id), None)
                if run is None:
                    run = next((item for item in data.get("runHistory", []) if item.get("runId") == run_id), None)
                if run is None:
                    raise RunConflictError(f"Run '{run_id}' is not active.")
                if wave_id and run.get("waveId") != wave_id:
                    raise RuntimeError("--run-id and --wave-id identify different runs")
            elif wave_id:
                active_matches = [item for item in data.get("activeRuns", []) if item.get("waveId") == wave_id]
                if active_matches:
                    if len(active_matches) != 1:
                        raise RuntimeError(f"Expected exactly one active run for wave '{wave_id}'.")
                    run = active_matches[0]
                else:
                    history_matches = [item for item in data.get("runHistory", []) if item.get("waveId") == wave_id]
                    if not history_matches:
                        raise RunConflictError(f"Expected an active or archived run for wave '{wave_id}'.")
                    run = history_matches[-1]
            else:
                active_runs = data.get("activeRuns", [])
                if len(active_runs) != 1:
                    raise RuntimeError("Multiple active runs exist. Supply --run-id or --wave-id.")
                run = active_runs[0]
            if run not in data.get("activeRuns", []):
                if run.get("state") == getattr(args, "state", "stopped"):
                    print(json.dumps(_run_payload(data, run, idempotent=True, archived=True), ensure_ascii=False, indent=2)); return 0
                raise RunConflictError(f"Run '{run.get('runId')}' already archived with state '{run.get('state')}'.")
            if run.get("state") != "running":
                raise RunConflictError("run must be running")
            _set_run_terminal(data, run, getattr(args, "state", "stopped"), getattr(args, "error", None)); _reduce_ledger_status(data); _set_health(data, heartbeat=True); _save_ledger_unlocked(ledger_path, data)
            print(json.dumps(_run_payload(data, run, idempotent=False), ensure_ascii=False, indent=2)); return 0
        # heartbeat and reconcile select a precise active run.
        run = _select_run(data, getattr(args, "run_id", None), getattr(args, "wave_id", None))
        if action == "reconcile" and run.get("state") != "running":
            raise RunConflictError("run must be running")
        if action == "heartbeat":
            if run.get("state") != "running": raise RuntimeError("Cannot heartbeat a non-running lease.")
            extend = getattr(args, "extend_sec", None)
            if extend is not None:
                if extend <= 0: raise ValueError("--extend-sec must be positive")
                base = max(now, _parse_iso(run.get("deadlineAt")) or now); run["deadlineAt"] = (base + dt.timedelta(seconds=extend)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                run["lastHeartbeatAt"] = utc_now()
                if getattr(args, "note", None) is not None: run["lastHeartbeatNote"] = args.note
                run["graceExtensions"] = int(run.get("graceExtensions", 0) or 0) + 1
                data["activeRuns"].sort(key=_active_run_sort_key); _sync_active_run_mirror(data)
                _set_health(data, heartbeat=True); _save_ledger_unlocked(ledger_path, data); print(json.dumps(_run_payload(data, run, expired=False, extended=True), ensure_ascii=False, indent=2)); return 0
            expired = bool(_parse_iso(run.get("deadlineAt")) and now > _parse_iso(run.get("deadlineAt")))
            if expired:
                _set_run_terminal(data, run, "timed_out", "run deadline exceeded"); _reduce_ledger_status(data); _set_health(data); _save_ledger_unlocked(ledger_path, data); print(json.dumps(_run_payload(data, run, expired=True), ensure_ascii=False, indent=2)); return 2
            run["lastHeartbeatAt"] = utc_now()
            if getattr(args, "note", None) is not None: run["lastHeartbeatNote"] = args.note
            _set_health(data, heartbeat=True); _save_ledger_unlocked(ledger_path, data); print(json.dumps(_run_payload(data, run, expired=False, extended=False), ensure_ascii=False, indent=2)); return 0
        if action == "reconcile":
            worktree = Path(run.get("worktreePath") or repo).resolve(); snap = compute_snapshot(worktree); expected = getattr(args, "expected_tree", None) or run.get("startTree"); drift = bool(expected and snap["tree"] != expected); expired = bool(_parse_iso(run.get("deadlineAt")) and now > _parse_iso(run.get("deadlineAt")))
            if expired: _set_run_terminal(data, run, "timed_out", "run deadline exceeded")
            if drift and run in data.get("activeRuns", []):
                run["lastError"] = f"unexpected tree drift: expected {expected}, got {snap['tree']}"
                wave = _find_wave(data, run["waveId"])
                wave["lastRunId"] = run.get("runId")
                wave["lastRunState"] = "running"
                wave["lastRunError"] = run["lastError"]
                wave["status"] = "blocked"
            if expired or drift: _reduce_ledger_status(data); _set_health(data); _save_ledger_unlocked(ledger_path, data)
            payload = _run_payload(data, run, expired=expired, drift=drift, expectedTree=expected, actualTree=snap["tree"], waveStatus=_find_wave(data, run["waveId"]).get("status")); payload["ok"] = not (expired or drift); print(json.dumps(payload, ensure_ascii=False, indent=2)); return 2 if expired or drift else 0
        raise ValueError(f"Unknown run action: {action}")




def _worktree_git_dir(worktree: Path) -> Path:
    result = run_git(worktree, ["rev-parse", "--git-dir"], check=False)
    if result.returncode != 0: raise RuntimeError(f"not a Git worktree: {worktree}")
    path = Path(result.stdout.strip())
    return (worktree / path).resolve() if not path.is_absolute() else path.resolve()


def _worktree_records(main_repo: Path) -> list[dict[str, str | None]]:
    result = run_git(main_repo, ["worktree", "list", "--porcelain"], check=False)
    if result.returncode != 0: return []
    records: list[dict[str, str | None]] = []
    current: dict[str, str | None] = {}
    for line in result.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            if current: records.append(current)
            current = {"path": str(Path(line[9:]).resolve())}
        elif line.startswith("HEAD "):
            current["head"] = line[5:].strip()
        elif line.startswith("branch "):
            current["branch"] = line[7:].strip().removeprefix("refs/heads/")
        elif line == "detached":
            current["branch"] = None
        elif not line and current:
            records.append(current); current = {}
    return records


def _sentinel_path(worktree: Path) -> Path:
    return _worktree_git_dir(worktree) / "wave-cockpit-worktree.json"


def _write_worktree_sentinel(worktree: Path, record: dict[str, Any]) -> None:
    _write_json_atomic(_sentinel_path(worktree), record)


def _verify_trusted_worktree(main_repo: Path, wave: dict[str, Any], ledger_path: Path) -> Path:
    worktree_value = wave.get("worktree")
    if not isinstance(worktree_value, str) or not worktree_value:
        raise PolicyViolationError("trusted_worktree_missing")
    worktree = Path(worktree_value).resolve()
    if _same_path(worktree, main_repo): raise PolicyViolationError("trusted_worktree_is_main_repo")
    records = _worktree_records(main_repo)
    record = next((item for item in records if item.get("path") and _same_path(item["path"], worktree)), None)
    if record is None: raise PolicyViolationError("trusted_worktree_not_registered")
    if not _same_path(git_common_dir(worktree), git_common_dir(main_repo)): raise PolicyViolationError("trusted_worktree_wrong_git_common_dir")
    sentinel_file = _sentinel_path(worktree)
    try: sentinel = json.loads(sentinel_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError): raise PolicyViolationError("trusted_worktree_missing_sentinel")
    expected = {"managedBy": "wave-cockpit", "origin": wave.get("worktreeOrigin"), "waveId": wave.get("id"), "ledgerPath": str(ledger_path), "worktreePath": str(worktree)}
    for key, value in expected.items():
        if sentinel.get(key) != value: raise PolicyViolationError(f"trusted_worktree_sentinel_mismatch:{key}")
    for key, value in (("branch", wave.get("branch")), ("baseSha", wave.get("baseSha")), ("workspaceId", wave.get("workspaceId"))):
        if sentinel.get(key) != value:
            raise PolicyViolationError(f"trusted_worktree_sentinel_mismatch:{key}")
    if not isinstance(sentinel.get("createdAt"), str) or not sentinel.get("createdAt"):
        raise PolicyViolationError("trusted_worktree_sentinel_mismatch:createdAt")
    branch = record.get("branch")
    if branch != wave.get("branch"): raise PolicyViolationError("trusted_worktree_branch_mismatch")
    trusted_data = load_ledger(ledger_path)
    integration = (trusted_data.get("execution") or {}).get("integrationBranch") or trusted_data.get("branch")
    if branch and branch == integration: raise PolicyViolationError("trusted_worktree_uses_integration_branch")
    if wave.get("worktreeState") != "attached": raise PolicyViolationError("trusted_worktree_not_attached")
    return worktree


def _worktree_ledger(args: argparse.Namespace) -> tuple[Path, Path]:
    ledger_path, repo = _ledger_path_for_args(args)
    if repo is None: repo = _resolve_target_repo(getattr(args, "repo", None), getattr(args, "file", None), ledger_path, allow_fallback_path=False)
    return ledger_path, repo


def _update_wave_and_save(ledger_path: Path, wave: dict[str, Any], data: dict[str, Any]) -> None:
    _sync_active_run_mirror(data); _set_health(data); _save_ledger_unlocked(ledger_path, data)


def _cmd_worktree_bind(args: argparse.Namespace, ledger_path: Path, main_repo: Path) -> int:
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path); pruned = _prune_expired_reservations(data)
        if pruned:
            _save_ledger_unlocked(ledger_path, data)
            data = load_ledger(ledger_path)
        wave = _find_wave(data, args.wave_id)
        if wave.get("status") == "superseded":
            raise PolicyViolationError(f"wave '{args.wave_id}' is superseded")
        if _unfinished_integration_journal(main_repo, args.wave_id):
            raise PolicyViolationError("cannot mutate a wave while integration journal is unfinished")
        if wave.get("worktree") is not None or wave.get("worktreeState") in {"attached", "archive_pending", "workspace_archived"}:
            raise PolicyViolationError("wave already has a worktree or is fenced")
        if _active_runs_for_wave(data, args.wave_id):
            raise PolicyViolationError("cannot bind a wave with activeRuns")
        _validate_dependencies_with_override(data, wave, args)
        raw_path = Path(args.worktree).expanduser()
        symlink_components: list[Path] = []
        probe = raw_path
        while True:
            try:
                if probe.is_symlink():
                    symlink_components.append(probe)
            except OSError as exc:
                raise PolicyViolationError(f"cannot inspect worktree path: {exc}") from exc
            if probe == probe.parent:
                break
            probe = probe.parent
        path = raw_path.resolve()
        for component in symlink_components:
            try:
                resolved_component = component.resolve()
            except OSError as exc:
                raise PolicyViolationError(f"cannot resolve worktree path component: {exc}") from exc
            if component == raw_path or not _path_inside(path, resolved_component):
                raise PolicyViolationError("--worktree symlink path component escapes target")
        if not path.exists() or not path.is_dir(): raise ValueError("--worktree must be an existing directory")
        if _same_path(path, main_repo): raise ValueError("worktree cannot be the main repository")
        if any(item.get("id") != wave.get("id") and item.get("worktree") and item.get("worktreeState") in {"attached", "archive_pending", "workspace_archived"} and _same_path(item["worktree"], path) for item in data.get("waves", [])):
            raise RunConflictError("parallel_worktree_collision: physical worktree paths must be distinct")
        records = _worktree_records(main_repo)
        if not any(item.get("path") and _same_path(item["path"], path) for item in records): raise ValueError("path is not a registered Git worktree")
        origin = getattr(args, "origin", "cli") or "cli"
        if origin not in {"cli", "paseo"}: raise ValueError("--origin must be paseo or cli")
        workspace = (getattr(args, "workspace_id", None) or "").strip() or None
        if origin == "paseo":
            if not workspace or workspace == data.get("ownerWorkspaceId"): raise PolicyViolationError("paseo workspaceId must be non-empty and distinct from ownerWorkspaceId")
            if any(item.get("workspaceId") == workspace and item.get("id") != wave.get("id") and item.get("worktreeState") != "removed" for item in data.get("waves", [])): raise PolicyViolationError("paseo workspaceId is already used by another active worktree")
        current_branch = next((item.get("branch") for item in records if item.get("path") and _same_path(item["path"], path)), None)
        if not current_branch: raise ValueError("worktree must have a named branch")
        integration_branch = (data.get("execution") or {}).get("integrationBranch") or data.get("branch")
        if current_branch == integration_branch: raise PolicyViolationError("worktree branch cannot equal integrationBranch")
        current_head = run_git(path, ["rev-parse", "HEAD"], check=True).stdout.strip()
        if getattr(args, "base_sha", None) and current_head != args.base_sha:
            raise PolicyViolationError("worktree HEAD does not match --base-sha")
        wave["worktree"] = str(path); wave["branch"] = current_branch; wave["worktreeOrigin"] = origin; wave["worktreeState"] = "attached"; wave["workspaceId"] = workspace; wave["baseSha"] = getattr(args, "base_sha", None) or current_head; wave["integrationStatus"] = wave.get("integrationStatus") or "pending"; wave["ownedPaths"] = _normalize_owned_paths(getattr(args, "owned_paths", None) or wave.get("ownedPaths", []))
        _assert_static_owned_paths_unique(data, wave)
        sentinel = {"managedBy": "wave-cockpit", "origin": origin, "waveId": wave["id"], "ledgerPath": str(ledger_path), "worktreePath": str(path), "branch": current_branch, "baseSha": wave["baseSha"], "workspaceId": workspace, "createdAt": utc_now()}
        try:
            _write_worktree_sentinel(path, sentinel); _raise_violations(_scan_worktree_symlinks(path, wave["ownedPaths"])); _update_wave_and_save(ledger_path, wave, data)
        except Exception:
            try:
                _sentinel_path(path).unlink(missing_ok=True)
            except OSError:
                pass
            raise
    print(json.dumps({"ok": True, "wave": wave}, ensure_ascii=False, indent=2)); return 0


def _cmd_worktree_create(args: argparse.Namespace, ledger_path: Path, main_repo: Path) -> int:
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path); wave = _find_wave(data, args.wave_id)
        if _prune_expired_reservations(data):
            _save_ledger_unlocked(ledger_path, data)
            data = load_ledger(ledger_path)
            wave = _find_wave(data, args.wave_id)
        if wave.get("status") == "superseded":
            raise PolicyViolationError(f"wave '{args.wave_id}' is superseded")
        if _active_runs_for_wave(data, args.wave_id):
            raise RunConflictError("cannot create a worktree while the wave has an active run or reservation")
        if _unfinished_integration_journal(main_repo, args.wave_id):
            raise PolicyViolationError("cannot mutate a wave while integration journal is unfinished")
        if wave.get("worktree") or wave.get("worktreeState") in {"archive_pending", "workspace_archived"}: raise PolicyViolationError("wave already has a worktree or is fenced")
        _validate_dependencies_with_override(data, wave, args)
        owned = _normalize_owned_paths(getattr(args, "owned_paths", None) or wave.get("ownedPaths", [])); branch = getattr(args, "branch", None) or f"wave/{wave['id']}"; base = getattr(args, "base", None) or (data.get("execution") or {}).get("integrationBranch") or data.get("branch") or "HEAD"; base_sha = run_git(main_repo, ["rev-parse", "--verify", f"{base}^{{commit}}"], check=True).stdout.strip()
        integration_branch = (data.get("execution") or {}).get("integrationBranch") or data.get("branch")
        if branch == integration_branch:
            raise PolicyViolationError("worktree branch cannot equal integrationBranch")
        repo_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", main_repo.name).strip("-") or "repo"
        default_root = os.environ.get("WAVE_WORKTREE_ROOT") or str(Path.home() / ".wave-cockpit" / "worktrees" / f"{repo_slug}-{hashlib.sha256(str(main_repo).encode()).hexdigest()[:8]}")
        raw_path = Path(getattr(args, "path", None) or (Path(default_root) / f"wave-{wave['id']}" )).expanduser()
        if raw_path.exists() or raw_path.is_symlink(): raise ValueError("worktree path already exists")
        path = raw_path.resolve()
        if _same_path(path, main_repo) or _path_inside(path, main_repo): raise ValueError("worktree path must be outside the main repository")
        path.parent.mkdir(parents=True, exist_ok=True)
        branch_existed = run_git(main_repo, ["show-ref", "--verify", f"refs/heads/{branch}"], check=False).returncode == 0
        try:
            run_git(main_repo, ["worktree", "add", "-b", branch, str(path), base_sha], check=True)
            wave["worktree"] = str(path); wave["branch"] = branch; wave["worktreeOrigin"] = "cli"; wave["worktreeState"] = "attached"; wave["workspaceId"] = None; wave["baseSha"] = base_sha; wave["ownedPaths"] = owned; wave["integrationStatus"] = "pending"
            _assert_static_owned_paths_unique(data, wave)
            _write_worktree_sentinel(path, {"managedBy": "wave-cockpit", "origin": "cli", "waveId": wave["id"], "ledgerPath": str(ledger_path), "worktreePath": str(path), "branch": branch, "baseSha": base_sha, "workspaceId": None, "createdAt": utc_now()})
            _raise_violations(_scan_worktree_symlinks(path, owned)); _update_wave_and_save(ledger_path, wave, data)
        except Exception:
            try: run_git(main_repo, ["worktree", "remove", "--force", str(path)], check=False)
            except Exception: pass
            try:
                if not branch_existed:
                    run_git(main_repo, ["branch", "-D", branch], check=False)
            except Exception: pass
            raise
    print(json.dumps({"ok": True, "wave": wave}, ensure_ascii=False, indent=2)); return 0


def _cmd_worktree_check_overlap(args: argparse.Namespace, ledger_path: Path, main_repo: Path) -> int:
    data = load_ledger(ledger_path)
    all_selected = [wave for wave in data.get("waves", []) if wave.get("worktreeState") != "removed" and wave.get("status") != "superseded"]
    target_id = getattr(args, "wave_id", None)
    if target_id:
        target = _find_wave(data, target_id)
        if target.get("status") == "superseded" or target.get("worktreeState") == "removed":
            selected = []
            compare = []
        else:
            selected = [target]
            compare = [wave for wave in all_selected if wave is not target]
    else:
        selected = all_selected
        compare = all_selected
    if (data.get("mode") == "parallel" or _effective_max_concurrency(data) >= 2) and len(all_selected) >= 2 and any(not wave.get("ownedPaths") for wave in all_selected):
        raise PolicyViolationError("parallel lanes require non-empty ownedPaths")
    violations: list[str] = []
    for left in selected:
        for right in compare:
            if left is right:
                continue
            for a in left.get("ownedPaths", []):
                for b in right.get("ownedPaths", []):
                    if _paths_overlap(a, b):
                        violations.append(f"owned_paths_overlap:{left.get('id')}:{right.get('id')}")
        lane = Path(left["worktree"]) if left.get("worktree") else main_repo
        if left.get("worktreeState") in {None, "attached", "archive_pending", "workspace_archived"}:
            violations.extend(_collect_out_of_bounds_files(lane, left.get("baseSha") or data.get("baselineSha"), left.get("ownedPaths", [])))
    _raise_violations(sorted(set(violations)))
    print(json.dumps({"ok": True, "violations": []}, ensure_ascii=False, indent=2))
    return 0


def _cmd_worktree_prepare_remove(args: argparse.Namespace, ledger_path: Path, main_repo: Path) -> int:
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path); pruned = _prune_expired_reservations(data)
        if pruned:
            _save_ledger_unlocked(ledger_path, data)
            data = load_ledger(ledger_path)
        wave = _find_wave(data, args.wave_id)
        if _active_runs_for_wave(data, args.wave_id): raise PolicyViolationError("cannot remove a wave with activeRuns")
        if wave.get("worktreeState") in {"archive_pending", "workspace_archived"}: raise PolicyViolationError("worktree_archive_pending")
        if wave.get("worktree"):
            _verify_trusted_worktree(main_repo, wave, ledger_path)
        force_audit = None
        if not getattr(args, "force", False):
            if wave.get("integrationStatus") not in {"integrated", "abandoned"}: raise PolicyViolationError("worktree must be integrated or abandoned before removal")
            if wave.get("worktree") and compute_snapshot(Path(wave["worktree"])).get("dirty"): raise PolicyViolationError("worktree must be clean before removal")
        else:
            force_violations: list[str] = []
            if wave.get("integrationStatus") not in {"integrated", "abandoned"}:
                force_violations.append("worktree is not integrated or abandoned")
            if wave.get("worktree") and compute_snapshot(Path(wave["worktree"])).get("dirty"):
                force_violations.append("worktree is dirty")
            if force_violations:
                force_audit = _wave_override(args, force_violations, data, args.wave_id)
        wave["worktreeState"] = "archive_pending"; wave["removalToken"] = uuid.uuid4().hex; wave["archiveConfirmation"] = None; _update_wave_and_save(ledger_path, wave, data)
    output = {"ok": True, "wave": wave, "removalToken": wave["removalToken"]}
    if force_audit: output["overrideAudit"] = force_audit
    print(json.dumps(output, ensure_ascii=False, indent=2)); return 0


def _cmd_worktree_finalize_remove(args: argparse.Namespace, ledger_path: Path, main_repo: Path) -> int:
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path); wave = _find_wave(data, args.wave_id); token = _require_non_empty(getattr(args, "removal_token", None), "--removal-token")
        if wave.get("removalToken") != token: raise PolicyViolationError("invalid removalToken")
        origin = wave.get("worktreeOrigin") or "cli"
        if origin == "paseo":
            if wave.get("worktreeState") != "workspace_archived": raise PolicyViolationError("Paseo archive confirmation is required")
            confirmation = wave.get("archiveConfirmation")
            if not isinstance(confirmation, dict) or confirmation.get("workspaceId") != wave.get("workspaceId") or not confirmation.get("confirmationId") or not confirmation.get("archivedAt") or confirmation.get("confirmedBy") != "paseo-wave-cockpit": raise PolicyViolationError("invalid Paseo archiveConfirmation")
        elif wave.get("worktreeState") != "archive_pending": raise PolicyViolationError("CLI finalize requires archive_pending")
        path = Path(wave["worktree"]).resolve() if wave.get("worktree") else None
        if path and path.exists():
            verify_wave = dict(wave)
            verify_wave["worktreeState"] = "attached"
            _verify_trusted_worktree(main_repo, verify_wave, ledger_path)
            removed = run_git(main_repo, ["worktree", "remove", *( ["--force"] if getattr(args, "force", False) else []), str(path)], check=False)
            if removed.returncode != 0:
                raise PolicyViolationError(removed.stderr.strip() or "git worktree remove failed")
            pruned = run_git(main_repo, ["worktree", "prune"], check=False)
            if pruned.returncode != 0:
                raise PolicyViolationError(pruned.stderr.strip() or "git worktree prune failed")
        if getattr(args, "delete_branch", False) and wave.get("branch"):
            deleted = run_git(main_repo, ["branch", "-D" if getattr(args, "force", False) else "-d", str(wave["branch"])], check=False)
            if deleted.returncode != 0:
                raise PolicyViolationError(deleted.stderr.strip() or "git branch delete failed")
        wave["worktreeState"] = "removed"; wave["worktree"] = None; wave["workspaceId"] = None; wave["removalToken"] = None; _update_wave_and_save(ledger_path, wave, data)
    print(json.dumps({"ok": True, "wave": wave}, ensure_ascii=False, indent=2)); return 0


def _journal_path(main_repo: Path) -> Path:
    return git_common_dir(main_repo) / "wave-cockpit-integrate-journal.json"


def _git_lock(main_repo: Path):
    return _ledger_lock(git_common_dir(main_repo) / "wave-cockpit-git")


def _unfinished_integration_journal(main_repo: Path, wave_id: str | None = None) -> bool:
    try:
        journal_file = _journal_path(main_repo)
    except (OSError, subprocess.CalledProcessError, RuntimeError):
        return False
    if not journal_file.exists():
        return False
    try:
        journal = json.loads(journal_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    return journal.get("phase") in {"started", "rebased", "landed"} and (wave_id is None or journal.get("waveId") == wave_id)


def _ledger_record_integration(ledger_path: Path, wave_id: str, lane_before: str, lane_after: str, *, conflict: bool = False) -> dict[str, Any]:
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path); wave = _find_wave(data, wave_id)
        if conflict:
            wave["snapshotVerified"] = False
            wave["lastVerifiedTree"] = None
            wave["laneCommitSha"] = None
            wave["integrationStatus"] = "conflict"; wave["status"] = "blocked"; wave["lastRunError"] = "rebase conflict"
            _reduce_ledger_status(data)
        else:
            wave["laneCommitSha"] = wave.get("laneCommitSha") or lane_before; wave["integratedCommitSha"] = lane_after; wave["commitSha"] = lane_after; wave["integrationStatus"] = "integrated"; wave["lastRunError"] = None
            data.setdefault("execution", {})["requiresPostIntegrationVerify"] = lane_before != lane_after or bool(data.get("execution", {}).get("requiresPostIntegrationVerify"))
            if lane_before != lane_after: data["execution"]["integrationVerification"] = None
        _set_health(data); _save_ledger_unlocked(ledger_path, data); return data


def _recover_integration_journal(main_repo: Path, ledger_path: Path) -> None:
    journal_file = _journal_path(main_repo)
    if not journal_file.exists(): return
    try: journal = json.loads(journal_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc: raise RuntimeError(f"invalid integration journal: {exc}")
    phase = journal.get("phase"); wave_id = journal.get("waveId"); lane = Path(journal.get("worktreePath", ""))
    main_snap = compute_snapshot(main_repo)
    if phase == "ledger_recorded": journal_file.unlink(missing_ok=True); return
    required = ("version", "waveId", "mode", "integrationBranch", "expectedBaseSha", "expectedIntegrationHead", "laneBranch", "worktreePath", "expectedLaneHead", "laneHeadAfter", "targetIntegrationHead", "updatedAt")
    if journal.get("version") != 1 or journal.get("mode") not in {"ff", "rebase"} or phase not in {"started", "rebased", "landed"} or any(key not in journal for key in required):
        raise RuntimeError("invalid integration journal schema")
    if main_snap.get("branch") != journal.get("integrationBranch"):
        raise RuntimeError("integration journal branch mismatch")
    if phase == "started":
        if main_snap["dirty"]: raise RuntimeError("integration recovery requires a clean main worktree")
        current_main = main_snap["head"]; lane_head = run_git(lane, ["rev-parse", "HEAD"], check=False).stdout.strip() if lane.exists() else None
        if journal.get("mode") == "ff" and current_main == journal.get("expectedLaneHead"):
            journal.update({"phase": "landed", "targetIntegrationHead": current_main, "updatedAt": utc_now()}); _write_json_atomic(journal_file, journal); _ledger_record_integration(ledger_path, wave_id, journal.get("expectedLaneHead"), current_main); journal.update({"phase": "ledger_recorded", "updatedAt": utc_now()}); _write_json_atomic(journal_file, journal); journal_file.unlink(missing_ok=True); return
        rebase_residue = lane.exists() and ((_worktree_git_dir(lane) / "rebase-merge").exists() or (_worktree_git_dir(lane) / "rebase-apply").exists())
        if rebase_residue:
            if journal.get("mode") != "rebase" or current_main != journal.get("expectedIntegrationHead"):
                raise RuntimeError("interrupted rebase journal preconditions do not match")
            aborted = run_git(lane, ["rebase", "--abort"], check=False)
            if aborted.returncode != 0 or compute_snapshot(lane).get("dirty"):
                raise RuntimeError("rebase abort did not leave a clean lane worktree")
            if (_worktree_git_dir(lane) / "rebase-merge").exists() or (_worktree_git_dir(lane) / "rebase-apply").exists():
                raise RuntimeError("rebase abort left residue")
            restored_head = run_git(lane, ["rev-parse", "HEAD"], check=False).stdout.strip()
            if restored_head != journal.get("expectedLaneHead"):
                raise RuntimeError("rebase abort did not restore expected lane HEAD")
            journal_file.unlink(missing_ok=True); return
        if current_main == journal.get("expectedIntegrationHead") and lane_head == journal.get("expectedLaneHead"):
            journal_file.unlink(missing_ok=True); return
        if journal.get("mode") == "rebase" and current_main == journal.get("expectedIntegrationHead") and lane_head and lane_head != journal.get("expectedLaneHead") and run_git(lane, ["merge-base", "--is-ancestor", journal.get("expectedIntegrationHead"), lane_head], check=False).returncode == 0:
            if compute_snapshot(lane)["dirty"]:
                raise RuntimeError("integration recovery requires a clean lane worktree")
            journal.update({"phase": "rebased", "laneHeadAfter": lane_head, "updatedAt": utc_now()}); _write_json_atomic(journal_file, journal); phase = "rebased"
        else: raise RuntimeError("integration journal cannot be safely recovered")
    if phase == "rebased":
        if main_snap["dirty"]: raise RuntimeError("integration recovery requires a clean main worktree")
        if lane.exists() and compute_snapshot(lane)["dirty"]: raise RuntimeError("integration recovery requires a clean lane worktree")
        lane_after = journal.get("laneHeadAfter"); current = main_snap["head"]
        if not lane.exists() or run_git(lane, ["rev-parse", "HEAD"], check=False).stdout.strip() != lane_after:
            raise RuntimeError("rebased journal lane HEAD mismatch")
        if current == journal.get("expectedIntegrationHead"):
            run_git(main_repo, ["merge", "--ff-only", lane_after], check=True); current = lane_after
        elif current != lane_after: raise RuntimeError("integration journal head mismatch")
        journal.update({"phase": "landed", "targetIntegrationHead": current, "updatedAt": utc_now()}); _write_json_atomic(journal_file, journal); _ledger_record_integration(ledger_path, wave_id, journal.get("expectedLaneHead"), lane_after); journal.update({"phase": "ledger_recorded", "updatedAt": utc_now()}); _write_json_atomic(journal_file, journal); journal_file.unlink(missing_ok=True); return
    if phase == "landed":
        if main_snap["dirty"] or main_snap["head"] != journal.get("targetIntegrationHead"): raise RuntimeError("landed journal does not match clean main HEAD")
        _ledger_record_integration(ledger_path, wave_id, journal.get("expectedLaneHead"), journal.get("targetIntegrationHead")); journal.update({"phase": "ledger_recorded", "updatedAt": utc_now()}); _write_json_atomic(journal_file, journal); journal_file.unlink(missing_ok=True); return
    raise RuntimeError(f"unknown integration journal phase: {phase}")


def _cmd_worktree_integrate(args: argparse.Namespace, ledger_path: Path, main_repo: Path) -> int:
    with _git_lock(main_repo):
        with _ledger_lock(ledger_path):
            data = load_ledger(ledger_path)
            if _prune_expired_reservations(data):
                _save_ledger_unlocked(ledger_path, data)
        _recover_integration_journal(main_repo, ledger_path)
        with _ledger_lock(ledger_path):
            data = load_ledger(ledger_path)
            wave = _find_wave(data, args.wave_id)
            if wave.get("status") == "superseded":
                raise PolicyViolationError(f"wave '{args.wave_id}' is superseded")
            if wave.get("integrationStatus") == "integrated":
                print(json.dumps({"ok": True, "waveId": args.wave_id, "integrationStatus": "integrated", "alreadyIntegrated": True}, ensure_ascii=False, indent=2))
                return 0
            if wave.get("integrationStatus") == "abandoned":
                raise PolicyViolationError("cannot integrate an abandoned wave")
            if data.get("activeRuns"): raise PolicyViolationError("cannot integrate while activeRuns is non-empty")
            if wave.get("worktreeState") != "attached": raise PolicyViolationError("worktree must be attached")
            dependency_audit = _validate_dependencies_with_override(data, wave, args)
            if dependency_audit is not None:
                _set_health(data)
                _save_ledger_unlocked(ledger_path, data)
            lane = _verify_trusted_worktree(main_repo, wave, ledger_path); _raise_violations(_collect_out_of_bounds_files(lane, wave.get("baseSha"), wave.get("ownedPaths", [])))
            main_snap = compute_snapshot(main_repo); lane_snap = compute_snapshot(lane); base = wave.get("baseSha") or data.get("baselineSha"); lane_before = lane_snap["head"]; integration_head = main_snap["head"]
            if int(data.get("schemaVersion", 2)) >= 3:
                findings = wave.get("findings") if isinstance(wave.get("findings"), dict) else {}
                violations = _collect_wave_policy_violations(wave["id"], status=str(wave.get("status") or "pending"), snapshot_verified=_is_verified_bool(wave.get("snapshotVerified")), p0=int(findings.get("p0", 0) or 0), p1=int(findings.get("p1", 0) or 0), last_verified_exit_code=wave.get("lastVerifiedExitCode"), snapshot_tree_b=wave.get("snapshotTreeB"), last_verified_tree=wave.get("lastVerifiedTree"), check_completion_gate=True)
                if wave.get("status") not in {"committed", "done"}:
                    violations.append("integration requires wave status committed or done")
                if wave.get("snapshotTreeB") != lane_snap.get("tree"):
                    violations.append("snapshotTreeB must match lane tree before integration")
                if wave.get("lastVerifiedExitCode") != 0:
                    violations.append("integration requires lastVerifiedExitCode == 0")
                if not base or not lane_before or run_git(lane, ["merge-base", "--is-ancestor", base, lane_before], check=False).returncode != 0:
                    violations.append("wave.baseSha must be an ancestor of lane HEAD")
                _raise_violations(sorted(set(violations)))
            if not lane_before or not integration_head or not base: raise RuntimeError("integration requires valid base and heads")
            integration_branch = (data.get("execution") or {}).get("integrationBranch") or data.get("branch")
            if integration_branch and main_snap.get("branch") != integration_branch:
                raise RuntimeError("main repository is not on integrationBranch")
            if main_snap.get("dirty") or lane_snap.get("dirty"):
                raise RuntimeError("integration requires clean main and lane worktrees")
            if lane_before == base:
                raise RuntimeError("lane has no commit beyond baseSha")
            if getattr(args, "dry_run", False):
                merge_tree = run_git(main_repo, ["merge-tree", "--write-tree", integration_head, lane_before], check=False)
                supported = merge_tree.returncode != 129 and merge_tree.returncode != 127
                print(json.dumps({"ok": True, "supported": supported, "conflict": supported and merge_tree.returncode != 0}, ensure_ascii=False, indent=2)); return 0
            mode = getattr(args, "mode", None) or ("ff" if integration_head == base else "rebase")
            if mode not in {"ff", "rebase"}: raise ValueError("--mode must be ff or rebase")
            journal = {"version": 1, "waveId": wave["id"], "mode": mode, "integrationBranch": (data.get("execution") or {}).get("integrationBranch") or data.get("branch"), "expectedBaseSha": base, "expectedIntegrationHead": integration_head, "laneBranch": wave.get("branch"), "worktreePath": str(lane), "expectedLaneHead": lane_before, "laneHeadAfter": None, "targetIntegrationHead": None, "phase": "started", "updatedAt": utc_now()}
            _write_json_atomic(_journal_path(main_repo), journal)
        if mode == "ff":
            if compute_snapshot(main_repo)["head"] != integration_head: raise RuntimeError("integration branch moved")
            if run_git(lane, ["rev-parse", "HEAD"], check=True).stdout.strip() != lane_before: raise RuntimeError("lane branch moved")
            result = run_git(main_repo, ["merge", "--ff-only", lane_before], check=False)
            if result.returncode != 0: raise RuntimeError(result.stderr.strip() or "fast-forward merge failed")
            journal.update({"phase": "landed", "targetIntegrationHead": lane_before, "updatedAt": utc_now()}); _write_json_atomic(_journal_path(main_repo), journal); _ledger_record_integration(ledger_path, wave["id"], lane_before, lane_before); journal.update({"phase": "ledger_recorded", "updatedAt": utc_now()}); _write_json_atomic(_journal_path(main_repo), journal); _journal_path(main_repo).unlink(missing_ok=True)
        else:
            if run_git(lane, ["rev-parse", "HEAD"], check=True).stdout.strip() != lane_before: raise RuntimeError("lane branch moved")
            result = run_git(lane, ["rebase", integration_head], check=False)
            if result.returncode != 0:
                conflicts = run_git(lane, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout.splitlines()
                aborted = run_git(lane, ["rebase", "--abort"], check=False)
                try:
                    lane_git_dir = _worktree_git_dir(lane)
                    residue = (lane_git_dir / "rebase-merge").exists() or (lane_git_dir / "rebase-apply").exists()
                    lane_clean = compute_snapshot(lane).get("dirty") is False
                except (OSError, RuntimeError, subprocess.CalledProcessError):
                    residue = True
                    lane_clean = False
                if aborted.returncode != 0 or residue or not lane_clean:
                    raise RuntimeError("rebase abort did not leave a clean lane worktree")
                _journal_path(main_repo).unlink(missing_ok=True)
                _ledger_record_integration(ledger_path, wave["id"], lane_before, lane_before, conflict=True)
                print(json.dumps({"ok": False, "reason": "conflict", "files": conflicts}, ensure_ascii=False, indent=2)); return 2
            lane_after = run_git(lane, ["rev-parse", "HEAD"], check=True).stdout.strip(); journal.update({"phase": "rebased", "laneHeadAfter": lane_after, "updatedAt": utc_now()}); _write_json_atomic(_journal_path(main_repo), journal)
            if compute_snapshot(main_repo)["head"] != integration_head: raise RuntimeError("integration branch moved during rebase")
            run_git(main_repo, ["merge", "--ff-only", lane_after], check=True); journal.update({"phase": "landed", "targetIntegrationHead": lane_after, "updatedAt": utc_now()}); _write_json_atomic(_journal_path(main_repo), journal); _ledger_record_integration(ledger_path, wave["id"], lane_before, lane_after); journal.update({"phase": "ledger_recorded", "updatedAt": utc_now()}); _write_json_atomic(_journal_path(main_repo), journal); _journal_path(main_repo).unlink(missing_ok=True)
    print(json.dumps({"ok": True, "waveId": args.wave_id, "integrationStatus": "integrated"}, ensure_ascii=False, indent=2)); return 0


def cmd_worktree(args: argparse.Namespace) -> int:
    ledger_path, main_repo = _worktree_ledger(args); action = args.worktree_action
    if action == "bind": return _cmd_worktree_bind(args, ledger_path, main_repo)
    if action == "create": return _cmd_worktree_create(args, ledger_path, main_repo)
    if action == "check-overlap": return _cmd_worktree_check_overlap(args, ledger_path, main_repo)
    if action == "prepare-remove": return _cmd_worktree_prepare_remove(args, ledger_path, main_repo)
    if action == "finalize-remove": return _cmd_worktree_finalize_remove(args, ledger_path, main_repo)
    if action == "remove":
        with _ledger_lock(ledger_path):
            data = load_ledger(ledger_path); wave = _find_wave(data, args.wave_id)
            if wave.get("worktreeOrigin") == "paseo": raise PolicyViolationError("Paseo worktrees require prepare-remove and archive confirmation before finalize-remove")
        _cmd_worktree_prepare_remove(argparse.Namespace(**{**vars(args), "force": getattr(args, "force", False)}), ledger_path, main_repo)
        data = load_ledger(ledger_path); wave = _find_wave(data, args.wave_id); args.removal_token = wave.get("removalToken"); return _cmd_worktree_finalize_remove(args, ledger_path, main_repo)
    if action == "integrate": return _cmd_worktree_integrate(args, ledger_path, main_repo)
    raise ValueError(f"Unknown worktree action: {action}")




def cmd_selftest(_args: argparse.Namespace) -> int:
    import tempfile
    script_path = Path(__file__).resolve()
    previous_cwd = Path.cwd()
    legacy_buffer = io.StringIO()
    try:
        os.chdir(script_path.parents[2])
        with contextlib.redirect_stdout(legacy_buffer):
            legacy_rc = _cmd_selftest_baseline(_args)
    finally:
        os.chdir(previous_cwd)
    if legacy_rc != 0:
        print(legacy_buffer.getvalue())
        return legacy_rc
    legacy = json.loads(legacy_buffer.getvalue())
    results = list(legacy.get("results", []))
    with tempfile.TemporaryDirectory(prefix="wave_ops_parallel_selftest_") as td:
        root = Path(td); repo = root / "repo"; repo.mkdir()
        run_git(repo, ["init", "-b", "main"]); run_git(repo, ["config", "user.email", "selftest@example.invalid"]); run_git(repo, ["config", "user.name", "Selftest"])
        (repo / "base.txt").write_text("base\n", encoding="utf-8"); run_git(repo, ["add", "base.txt"]); run_git(repo, ["commit", "-m", "base"])
        ledger = root / "ledger.json"
        def call(function: Any, namespace: argparse.Namespace) -> tuple[int, str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = function(namespace)
            return code, out.getvalue()
        def init_temp_ledger(temp_repo: Path, temp_ledger: Path, owner: str = "owner") -> None:
            code, _ = call(cmd_ledger, argparse.Namespace(repo=str(temp_repo), file=str(temp_ledger), ledger_action="init", goal="parallel", project="self", mode="parallel", schema_version=3, branch="main", baseline_sha=None, stage="Stage 0", orchestrator_id=None, context_limit=350000, workspace_id=owner, max_concurrency=3, integration_branch="main", force=False, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None))
            assert code == 0
        def upsert_temp_wave(temp_repo: Path, temp_ledger: Path, wave_id: str, branch: str) -> None:
            code, _ = call(cmd_ledger, argparse.Namespace(repo=str(temp_repo), file=str(temp_ledger), ledger_action="upsert-wave", wave_id=wave_id, title=wave_id, status="pending", depends_on=None, requirements=None, worktree=None, branch=branch, workspace_id=None, owned_paths=None, exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None, override_actor=None, override_reason=None))
            assert code == 0
        def worktree_call(temp_repo: Path, temp_ledger: Path, action: str, **values: Any) -> tuple[int, str]:
            defaults = {"repo": str(temp_repo), "file": str(temp_ledger), "worktree_action": action, "wave_id": values.get("wave_id"), "worktree": values.get("worktree"), "workspace_id": values.get("workspace_id"), "origin": values.get("origin", "cli"), "base_sha": values.get("base_sha"), "owned_paths": values.get("owned_paths"), "base": values.get("base"), "branch": values.get("branch"), "path": values.get("path"), "force": values.get("force", False), "override_actor": values.get("override_actor"), "override_reason": values.get("override_reason"), "removal_token": values.get("removal_token"), "delete_branch": values.get("delete_branch", False), "mode": values.get("mode"), "dry_run": values.get("dry_run", False)}
            return call(cmd_worktree, argparse.Namespace(**defaults))
        init = argparse.Namespace(repo=str(repo), file=str(ledger), ledger_action="init", goal="parallel", project="self", mode="parallel", schema_version=3, branch="main", baseline_sha=None, stage="Stage 0", orchestrator_id=None, context_limit=350000, workspace_id="owner", max_concurrency=3, integration_branch="main", force=False, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None)
        call(cmd_ledger, init)
        d = load_ledger(ledger)
        assert d["execution"]["maxConcurrency"] == 3 and d["activeRuns"] == []
        results.append({"test": "parallel_init_execution_defaults", "passed": True})
        try:
            bad = argparse.Namespace(**{**vars(init), "mode": "fast", "max_concurrency": 2, "force": True})
            call(cmd_ledger, bad); raise AssertionError("fast concurrency lock")
        except ValueError: pass
        results.append({"test": "fast_max_concurrency_lock", "passed": True})
        call(cmd_ledger, argparse.Namespace(repo=None, file=str(ledger), ledger_action="upsert-wave", wave_id="W1", title="one", status="pending", depends_on=None, requirements=None, worktree=None, branch="lane-1", workspace_id=None, owned_paths="src,docs", exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None, override_actor=None, override_reason=None))
        call(cmd_ledger, argparse.Namespace(repo=None, file=str(ledger), ledger_action="upsert-wave", wave_id="W2", title="two", status="pending", depends_on=None, requirements=None, worktree=None, branch="lane-2", workspace_id=None, owned_paths="tests", exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None, override_actor=None, override_reason=None))
        with _ledger_lock(ledger):
            data = load_ledger(ledger); data["activeRuns"] = [{"runId": "r2", "waveId": "W2", "state": "running", "agentId": "a2", "deadlineAt": "2099-01-01T00:00:00Z"}, {"runId": "r1", "waveId": "W1", "state": "running", "agentId": "a1", "deadlineAt": "2099-01-02T00:00:00Z"}]; data["activeRuns"].sort(key=_active_run_sort_key); _sync_active_run_mirror(data); _save_ledger_unlocked(ledger, data)
        assert load_ledger(ledger)["activeRun"]["runId"] == "r2"
        results.append({"test": "active_runs_canonical_order_and_mirror", "passed": True})
        bad_data = load_ledger(ledger); bad_data["activeRuns"][0]["agentId"] = "bad"; bad_data["activeRun"] = dict(bad_data["activeRuns"][1]);
        try: _normalize_ledger(bad_data); raise AssertionError("invalid mirror accepted")
        except ValueError: pass
        results.append({"test": "invalid_active_run_mirror_rejected", "passed": True})
        bad_reserving = load_ledger(ledger); bad_reserving["activeRuns"] = [{"runId": "r", "waveId": "W1", "state": "reserving", "agentId": "a", "reservationId": "x", "expiresAt": "2099-01-01T00:00:00Z"}]; bad_reserving["activeRun"] = None
        try: _normalize_ledger(bad_reserving); raise AssertionError("reserving agent accepted")
        except ValueError: pass
        results.append({"test": "reserving_agent_must_be_null", "passed": True})
        old = {"schemaVersion": 3, "mode": "parallel", "activeRun": {"runId": "old", "waveId": "W1", "state": "terminal"}, "waves": []}; assert _normalize_ledger(old)["activeRuns"] == []
        results.append({"test": "legacy_active_run_migration", "passed": True})
        cyc = [{"id": "A", "dependsOn": ["B"]}, {"id": "B", "dependsOn": ["A"]}]; assert _detect_dependency_cycle(cyc)
        results.append({"test": "dependency_cycle_dfs", "passed": True})
        gate_data = {"waves": [{"id": "A", "status": "pending", "dependsOn": []}, {"id": "B", "status": "executing", "dependsOn": ["A"]}]}
        try:
            _validate_dependencies(gate_data, gate_data["waves"][1])
            raise AssertionError("incomplete dependency accepted")
        except PolicyViolationError as exc:
            assert "dependency_not_complete" in str(exc)
        results.append({"test": "dependency_prerequisite_gate", "passed": True})
        try: _normalize_owned_paths(["../bad"]); raise AssertionError("bad owned path accepted")
        except ValueError: pass
        assert _normalize_owned_paths(["./Src/"]) == ["Src"] and _paths_overlap("src/lib", "SRC")
        results.append({"test": "owned_path_normalization_and_overlap", "passed": True})
        (repo / "old.txt").write_text("old\n", encoding="utf-8"); run_git(repo, ["add", "old.txt"]); run_git(repo, ["commit", "-m", "old"]); base = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(); run_git(repo, ["mv", "old.txt", "new.txt"]); run_git(repo, ["commit", "-am", "rename"])
        assert "ownership_violation:new.txt" in _collect_out_of_bounds_files(repo, base, ["old.txt"])
        assert "ownership_violation:old.txt" in _collect_out_of_bounds_files(repo, base, ["new.txt"])
        results.append({"test": "rename_double_end_parser", "passed": True})
        (repo / "src" / "b").mkdir(parents=True, exist_ok=True); (repo / "src" / "b" / "x").write_text("untracked\n", encoding="utf-8")
        assert "ownership_violation:src/b/x" in _collect_out_of_bounds_files(repo, run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(), ["src/a/f.py"])
        results.append({"test": "owned_ancestor_untracked_dir_bypass", "passed": True})
        try:
            _check_parallel_runtime({"mode": "parallel", "execution": {"maxConcurrency": 3}, "activeRuns": [{"waveId": "A", "state": "running"}], "waves": [{"id": "A", "ownedPaths": ["src"]}]}, repo, {"id": "B", "ownedPaths": []})
            raise AssertionError("empty ownedPaths accepted for parallel lanes")
        except PolicyViolationError:
            pass
        results.append({"test": "parallel_empty_owned_paths_rejected", "passed": True})
        try:
            _check_parallel_runtime({"mode": "standard", "execution": {"maxConcurrency": 2}, "activeRuns": [{"waveId": "A", "state": "running"}], "waves": [{"id": "A", "ownedPaths": ["src"]}]}, repo, {"id": "B", "ownedPaths": []})
            raise AssertionError("empty ownedPaths accepted for orthogonal concurrent lanes")
        except PolicyViolationError:
            pass
        results.append({"test": "orthogonal_empty_owned_paths_rejected", "passed": True})
        outside = root / "outside"; outside.mkdir(); (repo / "unowned").mkdir(); (repo / "unowned" / "escape").symlink_to(outside, target_is_directory=True); assert any(item.startswith("symlink_escape_repo") for item in _scan_worktree_symlinks(repo, ["src"]))
        results.append({"test": "unowned_symlink_escape_rejected", "passed": True})
        (repo / "owned-target").mkdir(); (repo / "owned-link").mkdir(); (repo / "owned-link" / "a").symlink_to("../owned-target", target_is_directory=True)
        assert "symlink_escape_owned:owned-link/a" in _scan_worktree_symlinks(repo, ["owned-link/a"])
        (repo / "owned-link" / "a").unlink(); (repo / "owned-link").rmdir(); (repo / "owned-link").symlink_to("owned-target", target_is_directory=True)
        assert "symlink_escape_owned:owned-link" in _scan_worktree_symlinks(repo, ["owned-link/a"])
        (repo / "owned-link").unlink()
        results.append({"test": "symlink_escape_owned", "passed": True})
        (repo / "unowned" / "escape").unlink(); (repo / "inside").mkdir(); (repo / "inside" / "target").write_text("ok", encoding="utf-8"); (repo / "inside" / "link").symlink_to("target"); assert not _scan_worktree_symlinks(repo, ["inside"])
        results.append({"test": "internal_relative_symlink_allowed", "passed": True})
        gitlink = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(); run_git(repo, ["update-index", "--add", "--cacheinfo", f"160000,{gitlink},vendor-submodule"]); run_git(repo, ["commit", "-m", "gitlink"]); assert any(item.startswith("submodule_parallel_forbidden") for item in _collect_out_of_bounds_files(repo, base, []))
        gitlink_base = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(repo, ["rm", "--cached", "vendor-submodule"]); run_git(repo, ["commit", "-m", "delete gitlink"])
        assert any(item.startswith("submodule_parallel_forbidden") for item in _collect_out_of_bounds_files(repo, gitlink_base, []))
        (repo / "vendor-submodule").write_text("regular replacement\n", encoding="utf-8"); run_git(repo, ["add", "vendor-submodule"]); run_git(repo, ["commit", "-m", "replace gitlink"])
        assert any(item.startswith("submodule_parallel_forbidden") for item in _collect_out_of_bounds_files(repo, gitlink_base, []))
        results.append({"test": "gitlink_rejected", "passed": True})
        # Restore a clean ledger and exercise the two-phase lease commands.
        with _ledger_lock(ledger):
            data = load_ledger(ledger); data["activeRuns"] = []; data["activeRun"] = None; data["waves"][0]["status"] = "pending"; _save_ledger_unlocked(ledger, data)
        code, reserve_output = call(cmd_run, argparse.Namespace(repo=str(repo), file=str(ledger), run_action="reserve", wave_id="W1", timeout_sec=60, ttl_sec=120, policy="auto")); assert code == 0; reservation = json.loads(reserve_output)["run"]; assert reservation["state"] == "reserving"
        for action in ("stop", "reconcile"):
            try:
                cmd_run(argparse.Namespace(repo=str(repo), file=str(ledger), run_action=action, run_id=reservation["runId"], wave_id=None, state="stopped", error=None, expected_tree=None))
                raise AssertionError(f"{action} accepted a reserving run")
            except RunConflictError:
                pass
        results.append({"test": "reserving_run_stop_reconcile_rejected", "passed": True})
        code, commit_output = call(cmd_run, argparse.Namespace(repo=str(repo), file=str(ledger), run_action="commit-reservation", reservation_id=reservation["reservationId"], agent_id="agent-1", workspace_id=None, timeout_sec=60, next_action=None)); assert code == 0; committed = json.loads(commit_output)["run"]; assert committed["state"] == "running"
        code, release_output = call(cmd_run, argparse.Namespace(repo=str(repo), file=str(ledger), run_action="stop", run_id=committed["runId"], wave_id=None, state="completed", error=None)); assert code == 0
        results.append({"test": "reserve_commit_release_two_phase", "passed": True})
        first_escape = repo / "first-run-escape"
        first_escape.symlink_to(outside, target_is_directory=True)
        try:
            try:
                call(cmd_run, argparse.Namespace(repo=str(repo), file=str(ledger), run_action="reserve", wave_id="W2", timeout_sec=30, ttl_sec=120, policy="auto", override_actor=None, override_reason=None))
                raise AssertionError("first-run symlink escape accepted")
            except PolicyViolationError as exc:
                assert "symlink_escape_repo" in str(exc)
        finally:
            first_escape.unlink(missing_ok=True)
        results.append({"test": "first_run_symlink_scan", "passed": True})
        reserve_proc = subprocess.run([sys.executable, str(script_path), "run", "--repo", str(repo), "--file", str(ledger), "reserve", "--wave-id", "W2", "--timeout-sec", "30"], cwd=str(repo), capture_output=True, text=True, check=False)
        assert reserve_proc.returncode == 0, reserve_proc.stderr
        cross_reservation = json.loads(reserve_proc.stdout)["run"]["reservationId"]
        release_proc = subprocess.run([sys.executable, str(script_path), "run", "--repo", str(repo), "--file", str(ledger), "release-reservation", "--reservation-id", cross_reservation, "--reason", "cross-process-test"], cwd=str(repo), capture_output=True, text=True, check=False)
        assert release_proc.returncode == 0, release_proc.stderr
        assert load_ledger(ledger)["waves"][1]["lastRunState"] == "reservation_released"
        reserve_proc = subprocess.run([sys.executable, str(script_path), "run", "--repo", str(repo), "--file", str(ledger), "reserve", "--wave-id", "W2", "--timeout-sec", "30"], cwd=str(repo), capture_output=True, text=True, check=False)
        assert reserve_proc.returncode == 0, reserve_proc.stderr
        cross_reservation = json.loads(reserve_proc.stdout)["run"]["reservationId"]
        commit_proc = subprocess.run([sys.executable, str(script_path), "run", "--repo", str(repo), "--file", str(ledger), "commit-reservation", "--reservation-id", cross_reservation, "--agent-id", "cross-agent"], cwd=str(repo), capture_output=True, text=True, check=False)
        assert commit_proc.returncode == 0, commit_proc.stderr
        stop_proc = subprocess.run([sys.executable, str(script_path), "run", "--repo", str(repo), "--file", str(ledger), "stop", "--wave-id", "W2", "--state", "completed"], cwd=str(repo), capture_output=True, text=True, check=False)
        assert stop_proc.returncode == 0, stop_proc.stderr
        results.append({"test": "cross_process_reserve_commit_release", "passed": True})
        with _ledger_lock(ledger):
            data = load_ledger(ledger); data["activeRuns"] = [{"runId": "expired", "waveId": "W1", "state": "reserving", "agentId": None, "reservationId": "expired-r", "expiresAt": "2000-01-01T00:00:00Z"}]; _sync_active_run_mirror(data); _save_ledger_unlocked(ledger, data)
        with _ledger_lock(ledger): data = load_ledger(ledger); assert _prune_expired_reservations(data, dt.datetime.now(dt.timezone.utc)); _save_ledger_unlocked(ledger, data)
        results.append({"test": "reservation_ttl_expiry", "passed": True})
        with _ledger_lock(ledger): data = load_ledger(ledger); data["status"] = "full-stop"; data["activeRuns"] = []; data["activeRun"] = None; _save_ledger_unlocked(ledger, data)
        call(cmd_ledger, argparse.Namespace(repo=None, file=str(ledger), ledger_action="upsert-wave", wave_id="W1", title=None, status="pending", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None, owned_paths=None, exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None, override_actor=None, override_reason=None)); assert load_ledger(ledger)["status"] == "full-stop"
        call(cmd_ledger, argparse.Namespace(repo=None, file=str(ledger), ledger_action="upsert-wave", wave_id="W1", title=None, status="executing", depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None, owned_paths=None, exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None, override_actor=None, override_reason=None)); assert load_ledger(ledger)["status"] == "executing"
        results.append({"test": "full_stop_pending_vs_executing", "passed": True})
        active_dep_args = argparse.Namespace(repo=None, file=str(ledger), ledger_action="upsert-wave", wave_id="W1", title=None, status=None, depends_on="W2", requirements=None, worktree=None, branch=None, workspace_id=None, owned_paths=None, exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=None, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None, next_action=None, pushed=None, deadline_at=None, override_actor=None, override_reason=None)
        try:
            call(cmd_ledger, active_dep_args)
            raise AssertionError("active wave dependency gate accepted")
        except PolicyViolationError:
            pass
        results.append({"test": "active_wave_dependency_gate", "passed": True})
        run_git(repo, ["reset", "--hard", "HEAD"]); run_git(repo, ["clean", "-fd"])
        code, _ = call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(ledger), ledger_action="checkpoint", wave_id=None, integration=True, verified_cmd="true", exit_code=0, run=None, no_cache=False, timeout_sec=30, note=None, expected_tree=None)); assert code == 0; assert load_ledger(ledger)["execution"]["integrationVerification"]
        results.append({"test": "integration_checkpoint_head_tree_anchor", "passed": True})
        (repo / "dirty-checkpoint.txt").write_text("dirty\n", encoding="utf-8")
        try:
            call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(ledger), ledger_action="checkpoint", wave_id=None, integration=True, verified_cmd="true", exit_code=0, run=None, no_cache=False, timeout_sec=30, note=None, expected_tree=None))
            raise AssertionError("dirty integration checkpoint accepted")
        except PolicyViolationError:
            pass
        (repo / "dirty-checkpoint.txt").unlink()
        try:
            call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(ledger), ledger_action="checkpoint", wave_id=None, integration=True, verified_cmd="", exit_code=0, run=None, no_cache=False, timeout_sec=30, note=None, expected_tree=None))
            raise AssertionError("empty integration checkpoint command accepted")
        except ValueError:
            pass
        results.append({"test": "integration_checkpoint_negative_guards", "passed": True})
        journal = _journal_path(repo); _write_json_atomic(journal, {"version": 1, "phase": "started", "waveId": "W1"})
        try:
            call(cmd_run, argparse.Namespace(repo=str(repo), file=str(ledger), run_action="reserve", wave_id="W2", timeout_sec=30, ttl_sec=120, policy="auto"))
            raise AssertionError("cross-wave reserve bypassed integration journal")
        except PolicyViolationError:
            pass
        journal.unlink(missing_ok=True)
        with _ledger_lock(ledger):
            data = load_ledger(ledger); data["activeRuns"] = [{"runId": "active-create", "waveId": "W2", "state": "running", "agentId": "active-agent", "workspaceId": None, "worktreePath": str(repo), "policy": "liveness", "startTree": compute_snapshot(repo)["tree"], "deadlineAt": "2099-01-01T00:00:00Z", "lastHeartbeatAt": utc_now(), "lastHeartbeatNote": None, "lastError": None, "reservationId": None, "expiresAt": None}]; _sync_active_run_mirror(data); _save_ledger_unlocked(ledger, data)
        try:
            worktree_call(repo, ledger, "create", wave_id="W2", branch="wave/W2", path=str(root / "blocked-create"))
            raise AssertionError("worktree create bypassed active run guard")
        except RunConflictError:
            pass
        with _ledger_lock(ledger):
            data = load_ledger(ledger); data["activeRuns"] = []; data["activeRun"] = None; _save_ledger_unlocked(ledger, data)
        results.append({"test": "cross_wave_journal_and_active_worktree_guards", "passed": True})
        paseo_repo = root / "paseo-repo"; paseo_repo.mkdir(); run_git(paseo_repo, ["init", "-b", "main"]); run_git(paseo_repo, ["config", "user.email", "selftest@example.invalid"]); run_git(paseo_repo, ["config", "user.name", "Selftest"]); (paseo_repo / "base.txt").write_text("base\n", encoding="utf-8"); run_git(paseo_repo, ["add", "base.txt"]); run_git(paseo_repo, ["commit", "-m", "base"])
        paseo_ledger = root / "paseo-ledger.json"; init_temp_ledger(paseo_repo, paseo_ledger); upsert_temp_wave(paseo_repo, paseo_ledger, "P1", "lane/P1"); paseo_base = run_git(paseo_repo, ["rev-parse", "HEAD"]).stdout.strip(); paseo_lane = root / "paseo-lane"; run_git(paseo_repo, ["worktree", "add", "-b", "lane/P1", str(paseo_lane), paseo_base])
        for bad_workspace in (None, "owner"):
            try:
                worktree_call(paseo_repo, paseo_ledger, "bind", wave_id="P1", worktree=str(paseo_lane), origin="paseo", workspace_id=bad_workspace, base_sha=paseo_base)
                raise AssertionError("invalid Paseo workspace accepted")
            except (PolicyViolationError, ValueError):
                pass
        code, _ = worktree_call(paseo_repo, paseo_ledger, "bind", wave_id="P1", worktree=str(paseo_lane), origin="paseo", workspace_id="ws-1", base_sha=paseo_base); assert code == 0
        upsert_temp_wave(paseo_repo, paseo_ledger, "P2", "lane/P2"); paseo_lane_2 = root / "paseo-lane-2"; run_git(paseo_repo, ["worktree", "add", "-b", "lane/P2", str(paseo_lane_2), paseo_base])
        try:
            worktree_call(paseo_repo, paseo_ledger, "bind", wave_id="P2", worktree=str(paseo_lane_2), origin="paseo", workspace_id="ws-1", base_sha=paseo_base)
            raise AssertionError("duplicate Paseo workspace accepted")
        except PolicyViolationError:
            pass
        results.append({"test": "paseo_bind_workspace_guards", "passed": True})
        code, prepared = worktree_call(paseo_repo, paseo_ledger, "prepare-remove", wave_id="P1", force=True, override_actor="selftest", override_reason="archive fence")
        assert code == 0; removal_token = json.loads(prepared)["removalToken"]
        try:
            upsert_temp_wave(paseo_repo, paseo_ledger, "P1", "lane/P1")
            raise AssertionError("archive_pending upsert accepted")
        except PolicyViolationError:
            pass
        try:
            worktree_call(paseo_repo, paseo_ledger, "finalize-remove", wave_id="P1", removal_token=removal_token)
            raise AssertionError("Paseo finalize without archive confirmation accepted")
        except PolicyViolationError:
            pass
        with _ledger_lock(paseo_ledger):
            paseo_data = load_ledger(paseo_ledger); paseo_wave = _find_wave(paseo_data, "P1"); paseo_wave["worktreeState"] = "workspace_archived"; paseo_wave["archiveConfirmation"] = {"confirmationId": "confirm-1", "workspaceId": "ws-1", "archivedAt": utc_now(), "confirmedBy": "paseo-wave-cockpit"}; _save_ledger_unlocked(paseo_ledger, paseo_data)
        code, _ = worktree_call(paseo_repo, paseo_ledger, "finalize-remove", wave_id="P1", removal_token=removal_token); assert code == 0
        results.append({"test": "archive_pending_and_paseo_confirmation_fence", "passed": True})
        conflict_repo = root / "conflict-repo"; conflict_repo.mkdir(); run_git(conflict_repo, ["init", "-b", "main"]); run_git(conflict_repo, ["config", "user.email", "selftest@example.invalid"]); run_git(conflict_repo, ["config", "user.name", "Selftest"]); (conflict_repo / "shared.txt").write_text("base\n", encoding="utf-8"); run_git(conflict_repo, ["add", "shared.txt"]); run_git(conflict_repo, ["commit", "-m", "base"])
        conflict_ledger = root / "conflict-ledger.json"; init_temp_ledger(conflict_repo, conflict_ledger); upsert_temp_wave(conflict_repo, conflict_ledger, "C1", "wave/C1"); conflict_lane = root / "conflict-lane"; code, _ = worktree_call(conflict_repo, conflict_ledger, "create", wave_id="C1", branch="wave/C1", path=str(conflict_lane)); assert code == 0
        (conflict_lane / "shared.txt").write_text("lane\n", encoding="utf-8"); run_git(conflict_lane, ["add", "shared.txt"]); run_git(conflict_lane, ["commit", "-m", "lane"]); (conflict_repo / "shared.txt").write_text("main\n", encoding="utf-8"); run_git(conflict_repo, ["add", "shared.txt"]); run_git(conflict_repo, ["commit", "-m", "main"])
        with _ledger_lock(conflict_ledger):
            _data = load_ledger(conflict_ledger); _wave = _find_wave(_data, "C1"); _tree = compute_snapshot(conflict_lane)["tree"]; _wave.update({"status": "committed", "snapshotVerified": True, "snapshotTreeB": _tree, "lastVerifiedTree": _tree, "lastVerifiedExitCode": 0}); _save_ledger_unlocked(conflict_ledger, _data)
        code, conflict_output = worktree_call(conflict_repo, conflict_ledger, "integrate", wave_id="C1", mode="rebase"); assert code == 2 and json.loads(conflict_output)["reason"] == "conflict"; conflict_state = load_ledger(conflict_ledger); conflict_wave = _find_wave(conflict_state, "C1"); assert conflict_wave["integrationStatus"] == "conflict" and conflict_wave["status"] == "blocked"; assert not _journal_path(conflict_repo).exists()
        results.append({"test": "rebase_conflict_abort_and_block", "passed": True})
        success_repo = root / "success-repo"; success_repo.mkdir(); run_git(success_repo, ["init", "-b", "main"]); run_git(success_repo, ["config", "user.email", "selftest@example.invalid"]); run_git(success_repo, ["config", "user.name", "Selftest"]); (success_repo / "base.txt").write_text("base\n", encoding="utf-8"); run_git(success_repo, ["add", "base.txt"]); run_git(success_repo, ["commit", "-m", "base"])
        success_ledger = root / "success-ledger.json"; init_temp_ledger(success_repo, success_ledger); upsert_temp_wave(success_repo, success_ledger, "S1", "wave/S1"); success_base = run_git(success_repo, ["rev-parse", "HEAD"]).stdout.strip(); success_lane = root / "success-lane"; code, _ = worktree_call(success_repo, success_ledger, "create", wave_id="S1", branch="wave/S1", path=str(success_lane)); assert code == 0
        (success_lane / "lane.txt").write_text("lane\n", encoding="utf-8"); run_git(success_lane, ["add", "lane.txt"]); run_git(success_lane, ["commit", "-m", "lane"]); (success_repo / "main.txt").write_text("main\n", encoding="utf-8"); run_git(success_repo, ["add", "main.txt"]); run_git(success_repo, ["commit", "-m", "main"])
        with _ledger_lock(success_ledger):
            _data = load_ledger(success_ledger); _wave = _find_wave(_data, "S1"); _tree = compute_snapshot(success_lane)["tree"]; _wave.update({"status": "committed", "snapshotVerified": True, "snapshotTreeB": _tree, "lastVerifiedTree": _tree, "lastVerifiedExitCode": 0}); _save_ledger_unlocked(success_ledger, _data)
        success_pre_main = run_git(success_repo, ["rev-parse", "HEAD"]).stdout.strip(); success_lane_head = run_git(success_lane, ["rev-parse", "HEAD"]).stdout.strip(); code, _ = worktree_call(success_repo, success_ledger, "integrate", wave_id="S1", mode="rebase"); assert code == 0; success_state = load_ledger(success_ledger); assert success_state["execution"]["requiresPostIntegrationVerify"] is True
        checkpoint_args = argparse.Namespace(repo=str(success_repo), file=str(success_ledger), ledger_action="checkpoint", wave_id=None, integration=True, verified_cmd="true", exit_code=0, run=None, no_cache=False, timeout_sec=30, note=None, expected_tree=None); code, _ = call(cmd_ledger, checkpoint_args); assert code == 0; success_state = load_ledger(success_ledger); assert success_state["execution"]["requiresPostIntegrationVerify"] is False and success_state["execution"]["integrationVerification"]["head"] == run_git(success_repo, ["rev-parse", "HEAD"]).stdout.strip(); assert success_state["execution"]["integrationVerification"]["tree"] == run_git(success_repo, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        (success_repo / "dirty-after-verification.txt").write_text("dirty\n", encoding="utf-8")
        try:
            call(cmd_ledger, argparse.Namespace(repo=str(success_repo), file=str(success_ledger), ledger_action="set-state", status="full-stop", stage=None, mode=None, max_concurrency=None, integration_branch=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None, override_actor=None, override_reason=None))
            raise AssertionError("dirty main repository bypassed full-stop verification fence")
        except PolicyViolationError as exc:
            assert "dirty" in str(exc), str(exc)
        (success_repo / "dirty-after-verification.txt").unlink()
        code, _ = call(cmd_ledger, argparse.Namespace(repo=str(success_repo), file=str(success_ledger), ledger_action="set-state", status="full-stop", stage=None, mode=None, max_concurrency=None, integration_branch=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None, override_actor=None, override_reason=None))
        assert code == 0 and load_ledger(success_ledger)["status"] == "full-stop"
        # Real crash-recovery tests for all 5 journal states + branch mismatch
        def _make_crash_scene(name: str, conflict_file: bool = False):
            c_repo = root / f"crash-{name}-repo"; c_repo.mkdir()
            run_git(c_repo, ["init", "-b", "main"])
            run_git(c_repo, ["config", "user.email", "selftest@example.invalid"])
            run_git(c_repo, ["config", "user.name", "Selftest"])
            (c_repo / "shared.txt").write_text("base\n", encoding="utf-8")
            run_git(c_repo, ["add", "shared.txt"]); run_git(c_repo, ["commit", "-m", "base"])
            c_base = run_git(c_repo, ["rev-parse", "HEAD"]).stdout.strip()
            c_ledger = root / f"crash-{name}-ledger.json"; init_temp_ledger(c_repo, c_ledger)
            upsert_temp_wave(c_repo, c_ledger, "J1", "wave/J1")
            c_lane = root / f"crash-{name}-lane"
            rc_c, _ = worktree_call(c_repo, c_ledger, "create", wave_id="J1", branch="wave/J1", path=str(c_lane)); assert rc_c == 0
            if conflict_file:
                (c_lane / "shared.txt").write_text("lane\n", encoding="utf-8")
                run_git(c_lane, ["add", "shared.txt"]); run_git(c_lane, ["commit", "-m", "lane"])
                (c_repo / "shared.txt").write_text("main\n", encoding="utf-8")
                run_git(c_repo, ["add", "shared.txt"]); run_git(c_repo, ["commit", "-m", "main"])
            else:
                (c_lane / "lane.txt").write_text("lane\n", encoding="utf-8")
                run_git(c_lane, ["add", "lane.txt"]); run_git(c_lane, ["commit", "-m", "lane"])
            return c_repo, c_ledger, c_lane, c_base
        # 1) started + ff already landed before journal transition
        r1, l1, w1, b1 = _make_crash_scene("started-ff")
        pre_main_1 = run_git(r1, ["rev-parse", "HEAD"]).stdout.strip()
        lane_head_1 = run_git(w1, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(r1, ["merge", "--ff-only", lane_head_1])
        _write_json_atomic(_journal_path(r1), {"version": 1, "waveId": "J1", "mode": "ff", "integrationBranch": "main", "expectedBaseSha": b1, "expectedIntegrationHead": pre_main_1, "laneBranch": "wave/J1", "worktreePath": str(w1), "expectedLaneHead": lane_head_1, "laneHeadAfter": None, "targetIntegrationHead": None, "phase": "started", "updatedAt": utc_now()})
        _recover_integration_journal(r1, l1)
        assert not _journal_path(r1).exists() and load_ledger(l1)["waves"][0]["integrationStatus"] == "integrated" and run_git(r1, ["rev-parse", "HEAD"]).stdout.strip() == lane_head_1
        # 2) started + interrupted rebase with rebase-merge residue
        r2, l2, w2, b2 = _make_crash_scene("started-rebase-abort", conflict_file=True)
        pre_main_2 = run_git(r2, ["rev-parse", "HEAD"]).stdout.strip()
        lane_head_2 = run_git(w2, ["rev-parse", "HEAD"]).stdout.strip()
        rb_res = run_git(w2, ["rebase", pre_main_2], check=False); assert rb_res.returncode != 0
        _write_json_atomic(_journal_path(r2), {"version": 1, "waveId": "J1", "mode": "rebase", "integrationBranch": "main", "expectedBaseSha": b2, "expectedIntegrationHead": pre_main_2, "laneBranch": "wave/J1", "worktreePath": str(w2), "expectedLaneHead": lane_head_2, "laneHeadAfter": None, "targetIntegrationHead": None, "phase": "started", "updatedAt": utc_now()})
        _recover_integration_journal(r2, l2)
        assert not _journal_path(r2).exists() and run_git(w2, ["rev-parse", "HEAD"]).stdout.strip() == lane_head_2 and not compute_snapshot(w2)["dirty"]
        # 3) started + rebase already finished before phase="rebased" write
        r3, l3, w3, b3 = _make_crash_scene("started-rebase-done")
        (r3 / "main.txt").write_text("main\n", encoding="utf-8"); run_git(r3, ["add", "main.txt"]); run_git(r3, ["commit", "-m", "main"])
        pre_main_3 = run_git(r3, ["rev-parse", "HEAD"]).stdout.strip()
        lane_head_3 = run_git(w3, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(w3, ["rebase", pre_main_3])
        rebased_head_3 = run_git(w3, ["rev-parse", "HEAD"]).stdout.strip(); assert rebased_head_3 != lane_head_3
        _write_json_atomic(_journal_path(r3), {"version": 1, "waveId": "J1", "mode": "rebase", "integrationBranch": "main", "expectedBaseSha": b3, "expectedIntegrationHead": pre_main_3, "laneBranch": "wave/J1", "worktreePath": str(w3), "expectedLaneHead": lane_head_3, "laneHeadAfter": None, "targetIntegrationHead": None, "phase": "started", "updatedAt": utc_now()})
        _recover_integration_journal(r3, l3)
        assert not _journal_path(r3).exists() and run_git(r3, ["rev-parse", "HEAD"]).stdout.strip() == rebased_head_3 and load_ledger(l3)["waves"][0]["integrationStatus"] == "integrated" and load_ledger(l3)["execution"]["requiresPostIntegrationVerify"] is True
        # 4) rebased before-merge
        r4, l4, w4, b4 = _make_crash_scene("rebased-pre-merge")
        (r4 / "main.txt").write_text("main\n", encoding="utf-8"); run_git(r4, ["add", "main.txt"]); run_git(r4, ["commit", "-m", "main"])
        pre_main_4 = run_git(r4, ["rev-parse", "HEAD"]).stdout.strip()
        lane_head_4 = run_git(w4, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(w4, ["rebase", pre_main_4])
        rebased_head_4 = run_git(w4, ["rev-parse", "HEAD"]).stdout.strip()
        _write_json_atomic(_journal_path(r4), {"version": 1, "waveId": "J1", "mode": "rebase", "integrationBranch": "main", "expectedBaseSha": b4, "expectedIntegrationHead": pre_main_4, "laneBranch": "wave/J1", "worktreePath": str(w4), "expectedLaneHead": lane_head_4, "laneHeadAfter": rebased_head_4, "targetIntegrationHead": None, "phase": "rebased", "updatedAt": utc_now()})
        _recover_integration_journal(r4, l4)
        assert not _journal_path(r4).exists() and run_git(r4, ["rev-parse", "HEAD"]).stdout.strip() == rebased_head_4 and load_ledger(l4)["waves"][0]["integrationStatus"] == "integrated"
        # 5) rebased after-merge + 6) landed pending -> integrated + branch mismatch
        r5, l5, w5, b5 = _make_crash_scene("rebased-post-merge")
        (r5 / "main.txt").write_text("main\n", encoding="utf-8"); run_git(r5, ["add", "main.txt"]); run_git(r5, ["commit", "-m", "main"])
        pre_main_5 = run_git(r5, ["rev-parse", "HEAD"]).stdout.strip()
        lane_head_5 = run_git(w5, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(w5, ["rebase", pre_main_5])
        rebased_head_5 = run_git(w5, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(r5, ["merge", "--ff-only", rebased_head_5])
        _write_json_atomic(_journal_path(r5), {"version": 1, "waveId": "J1", "mode": "rebase", "integrationBranch": "main", "expectedBaseSha": b5, "expectedIntegrationHead": pre_main_5, "laneBranch": "wave/J1", "worktreePath": str(w5), "expectedLaneHead": lane_head_5, "laneHeadAfter": rebased_head_5, "targetIntegrationHead": None, "phase": "rebased", "updatedAt": utc_now()})
        _recover_integration_journal(r5, l5)
        assert not _journal_path(r5).exists() and load_ledger(l5)["waves"][0]["integrationStatus"] == "integrated"
        r6, l6, w6, b6 = _make_crash_scene("landed-pending")
        pre_main_6 = run_git(r6, ["rev-parse", "HEAD"]).stdout.strip()
        lane_head_6 = run_git(w6, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(r6, ["merge", "--ff-only", lane_head_6])
        _write_json_atomic(_journal_path(r6), {"version": 1, "waveId": "J1", "mode": "ff", "integrationBranch": "main", "expectedBaseSha": b6, "expectedIntegrationHead": pre_main_6, "laneBranch": "wave/J1", "worktreePath": str(w6), "expectedLaneHead": lane_head_6, "laneHeadAfter": lane_head_6, "targetIntegrationHead": lane_head_6, "phase": "landed", "updatedAt": utc_now()})
        _recover_integration_journal(r6, l6)
        assert not _journal_path(r6).exists() and load_ledger(l6)["waves"][0]["integrationStatus"] == "integrated"
        _write_json_atomic(_journal_path(r6), {"version": 1, "waveId": "J1", "mode": "ff", "integrationBranch": "wrong-branch", "expectedBaseSha": b6, "expectedIntegrationHead": pre_main_6, "laneBranch": "wave/J1", "worktreePath": str(w6), "expectedLaneHead": lane_head_6, "laneHeadAfter": lane_head_6, "targetIntegrationHead": lane_head_6, "phase": "started", "updatedAt": utc_now()})
        try: _recover_integration_journal(r6, l6); raise AssertionError("integration journal branch mismatch accepted")
        except RuntimeError as exc: assert "branch mismatch" in str(exc)
        _journal_path(r6).unlink(missing_ok=True)
        # Index-only 120000 ancestor symlink escape (core.symlinks=false / deleted on disk)
        idx_repo = root / "idx-symlink-repo"; idx_repo.mkdir()
        run_git(idx_repo, ["init", "-b", "main"]); run_git(idx_repo, ["config", "user.email", "selftest@example.invalid"]); run_git(idx_repo, ["config", "user.name", "Selftest"])
        (idx_repo / "other").mkdir(); (idx_repo / "other" / "secret.txt").write_text("x\n", encoding="utf-8")
        run_git(idx_repo, ["add", "other/secret.txt"]); run_git(idx_repo, ["commit", "-m", "base"])
        blob_src = root / "idx-symlink-target.txt"; blob_src.write_text("other", encoding="utf-8")
        blob_sha = run_git(idx_repo, ["hash-object", "-w", str(blob_src)]).stdout.strip()
        run_git(idx_repo, ["update-index", "--add", "--cacheinfo", f"120000,{blob_sha},src"])
        idx_violations = _scan_worktree_symlinks(idx_repo, ["src/a"])
        assert "symlink_escape_owned:src" in idx_violations, idx_violations
        # Orthogonal parallel check-overlap rejects empty ownedPaths when maxConcurrency >= 2
        ortho_ledger = root / "ortho-overlap-ledger.json"
        call(cmd_ledger, argparse.Namespace(**{**vars(init), "repo": str(idx_repo), "file": str(ortho_ledger), "mode": "standard", "max_concurrency": 2, "force": True}))
        upsert_temp_wave(idx_repo, ortho_ledger, "O1", "wave/O1")
        upsert_temp_wave(idx_repo, ortho_ledger, "O2", "wave/O2")
        try:
            worktree_call(idx_repo, ortho_ledger, "check-overlap")
            raise AssertionError("orthogonal check-overlap accepted empty ownedPaths")
        except PolicyViolationError as exc:
            assert "ownedPaths" in str(exc), str(exc)
        (success_repo / "moved.txt").write_text("moved\n", encoding="utf-8"); run_git(success_repo, ["add", "moved.txt"]); run_git(success_repo, ["commit", "-m", "moved"]); assert any("HEAD/TREE moved" in item for item in _collect_ledger_completion_violations(load_ledger(success_ledger), "full-stop", repo=success_repo))
        results.append({"test": "rebase_checkpoint_and_journal_recovery_matrix", "passed": True})
        ff_repo = root / "ff-repo"; ff_repo.mkdir(); run_git(ff_repo, ["init", "-b", "main"]); run_git(ff_repo, ["config", "user.email", "selftest@example.invalid"]); run_git(ff_repo, ["config", "user.name", "Selftest"]); (ff_repo / "base.txt").write_text("base\n", encoding="utf-8"); run_git(ff_repo, ["add", "base.txt"]); run_git(ff_repo, ["commit", "-m", "base"]); ff_ledger = root / "ff-ledger.json"; init_temp_ledger(ff_repo, ff_ledger); upsert_temp_wave(ff_repo, ff_ledger, "F1", "wave/F1"); ff_lane = root / "ff-lane"; code, _ = worktree_call(ff_repo, ff_ledger, "create", wave_id="F1", branch="wave/F1", path=str(ff_lane)); assert code == 0; (ff_lane / "lane.txt").write_text("lane\n", encoding="utf-8"); run_git(ff_lane, ["add", "lane.txt"]); run_git(ff_lane, ["commit", "-m", "lane"])
        with _ledger_lock(ff_ledger):
            _data = load_ledger(ff_ledger); _wave = _find_wave(_data, "F1"); _tree = compute_snapshot(ff_lane)["tree"]; _wave.update({"status": "committed", "snapshotVerified": True, "snapshotTreeB": _tree, "lastVerifiedTree": _tree, "lastVerifiedExitCode": 0}); _save_ledger_unlocked(ff_ledger, _data)
        code, _ = worktree_call(ff_repo, ff_ledger, "integrate", wave_id="F1", mode="ff"); assert code == 0 and load_ledger(ff_ledger)["waves"][0]["integrationStatus"] == "integrated"
        results.append({"test": "fast_forward_integration_journal_path", "passed": True})
        paseo_invariant = {"schemaVersion": 3, "ownerWorkspaceId": "owner", "mode": "parallel", "execution": {"maxConcurrency": 3, "integrationBranch": "main", "requiresPostIntegrationVerify": False, "integrationVerification": None}, "waves": [{"id": "P", "worktree": str(paseo_lane), "worktreeOrigin": "paseo", "worktreeState": "attached", "workspaceId": "owner"}], "activeRuns": [], "activeRun": None}
        try: _normalize_ledger(paseo_invariant); raise AssertionError("Paseo owner workspace accepted")
        except ValueError as exc: assert str(exc) == "Corrupt ledger: active Paseo worktree workspaceId must be non-empty, distinct and unique"
        results.append({"test": "paseo_workspace_invariant", "passed": True})
        standalone_ledger = root / "standalone-standard.json"
        standalone_ledger.write_text(json.dumps({"schemaVersion": 3, "mode": "standard", "stage": "Stage 0", "status": "done", "waves": [{"id": "S", "status": "done", "snapshotVerified": True, "findings": {"p0": 0, "p1": 0}, "lastVerifiedExitCode": 0}], "execution": {"maxConcurrency": 1, "requiresPostIntegrationVerify": False, "integrationVerification": None}, "activeRuns": [], "activeRun": None}), encoding="utf-8")
        code, _ = call(cmd_ledger, argparse.Namespace(repo=None, file=str(standalone_ledger), ledger_action="set-state", status="full-stop", stage=None, mode=None, max_concurrency=None, integration_branch=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None, override_actor=None, override_reason=None)); assert code == 0 and load_ledger(standalone_ledger)["status"] == "full-stop"
        results.append({"test": "clean_standard_full_stop_and_standalone_file", "passed": True})
        journal = _journal_path(repo); _write_json_atomic(journal, {"version": 1, "phase": "ledger_recorded"}); _recover_integration_journal(repo, ledger); assert not journal.exists()
        results.append({"test": "ledger_recorded_journal_recovery", "passed": True})
        superseded_ledger = root / "superseded-ledger.json"
        sup_init = argparse.Namespace(**{**vars(init), "file": str(superseded_ledger), "mode": "standard", "max_concurrency": 1})
        code, _ = call(cmd_ledger, sup_init); assert code == 0
        def sup_upsert(wave_id: str, status: str | None = None, *, next_action: str | None = None, stage: str | None = None, owned_paths: str | None = None, snapshot_verified: str | None = None) -> tuple[int, str]:
            return call(cmd_ledger, argparse.Namespace(repo=None, file=str(superseded_ledger), ledger_action="upsert-wave", wave_id=wave_id, title=wave_id, stage=stage, status=status, depends_on=None, requirements=None, worktree=None, branch=None, workspace_id=None, owned_paths=owned_paths, exec_agent_id=None, model=None, review_tier=None, review_rationale=None, snapshot_tree=None, snapshot_verified=snapshot_verified, repair_count=None, delta_review_count=None, p0=None, p1=None, p2=None, p3_dropped=None, commit_sha=None, metrics=None, next_action=next_action, pushed=None, deadline_at=None, override_actor=None, override_reason=None))
        sup_upsert("S1", "pending", next_action="keep")
        with _ledger_lock(superseded_ledger):
            sup_data = load_ledger(superseded_ledger); _find_wave(sup_data, "S1")["reviewers"] = [{"agentId": "reviewer", "status": "reviewing"}]; _save_ledger_unlocked(superseded_ledger, sup_data)
        code, _ = sup_upsert("S1", "superseded", next_action="split into S1A/S1B"); assert code == 0
        sup_wave = load_ledger(superseded_ledger)["waves"][0]; assert sup_wave["status"] == "superseded" and sup_wave["reviewers"][0]["status"] == "done"
        results.append({"test": "superseded_wave_reason_and_reviewer_close", "passed": True})
        sup_upsert("S2", "pending")
        try: sup_upsert("S2", "superseded"); raise AssertionError("superseded wave without reason accepted")
        except PolicyViolationError as exc: assert "requires non-empty" in str(exc)
        results.append({"test": "superseded_reason_required", "passed": True})
        sup_upsert("S6", "pending", next_action="legacy reason")
        try: sup_upsert("S6", "superseded"); raise AssertionError("legacy nextAction was inherited")
        except PolicyViolationError as exc: assert "requires non-empty" in str(exc)
        try: sup_upsert("S1", next_action=""); raise AssertionError("empty nextAction on superseded wave accepted")
        except PolicyViolationError as exc: assert "requires non-empty" in str(exc)
        sup_upsert("S6", "superseded", next_action="split legacy wave")
        results.append({"test": "superseded_next_action_recheck", "passed": True})
        with _ledger_lock(superseded_ledger):
            sup_data = load_ledger(superseded_ledger); sup_data["activeRuns"] = [{"runId": "run-s2", "waveId": "S2", "state": "running", "agentId": "agent-s2", "deadlineAt": "2099-01-01T00:00:00Z"}]; _sync_active_run_mirror(sup_data); _save_ledger_unlocked(superseded_ledger, sup_data)
        try: sup_upsert("S2", "superseded", next_action="split"); raise AssertionError("active run supersede accepted")
        except PolicyViolationError as exc: assert str(exc) == "cannot supersede wave with active run"
        with _ledger_lock(superseded_ledger):
            sup_data = load_ledger(superseded_ledger); sup_data["activeRuns"] = []; sup_data["activeRun"] = None; _find_wave(sup_data, "S2")["worktreeState"] = "attached"; _find_wave(sup_data, "S2")["worktree"] = str(root / "attached-s2"); _save_ledger_unlocked(superseded_ledger, sup_data)
        try: sup_upsert("S2", "superseded", next_action="split"); raise AssertionError("attached worktree supersede accepted")
        except PolicyViolationError as exc: assert str(exc) == "cannot supersede wave with active worktree"
        results.append({"test": "superseded_active_run_and_worktree_guards", "passed": True})
        try: call(cmd_ledger, argparse.Namespace(repo=None, file=str(superseded_ledger), ledger_action="set-state", status="superseded", stage=None, mode=None, max_concurrency=None, integration_branch=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None, override_actor=None, override_reason=None)); raise AssertionError("top-level superseded accepted")
        except ValueError as exc: assert "Invalid ledger status" in str(exc)
        results.append({"test": "top_level_superseded_rejected", "passed": True})
        with _ledger_lock(superseded_ledger):
            sup_data = load_ledger(superseded_ledger); sup_data["activeRuns"] = []; sup_data["activeRun"] = None; s2 = _find_wave(sup_data, "S2"); s2.update({"status": "superseded", "worktreeState": None, "worktree": None, "nextAction": "split"}); s2["findings"] = {"p0": 99, "p1": 99}; s2["snapshotVerified"] = False; s3 = {"id": "S3", "status": "done", "dependsOn": [], "snapshotVerified": True, "findings": {"p0": 0, "p1": 0}, "lastVerifiedExitCode": 0, "worktreeState": None, "integrationStatus": None}; sup_data["waves"].append(s3); sup_data["status"] = "pending"; _save_ledger_unlocked(superseded_ledger, sup_data)
        mixed = load_ledger(superseded_ledger); _reduce_ledger_status(mixed); assert mixed["status"] == "done"; assert not _collect_ledger_completion_violations(mixed, "full-stop")
        with _ledger_lock(superseded_ledger): _save_ledger_unlocked(superseded_ledger, mixed)
        code, _ = call(cmd_ledger, argparse.Namespace(repo=None, file=str(superseded_ledger), ledger_action="set-state", status="full-stop", stage=None, mode=None, max_concurrency=None, integration_branch=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None, override_actor=None, override_reason=None)); assert code == 0 and load_ledger(superseded_ledger)["status"] == "full-stop"
        mixed["waves"] = [s2]; mixed["status"] = "executing"; _reduce_ledger_status(mixed); assert mixed["status"] == "pending"
        results.append({"test": "mixed_and_all_superseded_reduction", "passed": True})
        all_sup = load_ledger(superseded_ledger); all_sup["waves"] = [{"id": "ONLY", "status": "superseded", "nextAction": "split", "worktreeState": None, "findings": {"p0": 0, "p1": 0}}]; all_sup["activeRuns"] = []; all_sup["activeRun"] = None; all_sup["status"] = "pending"
        with _ledger_lock(superseded_ledger): _save_ledger_unlocked(superseded_ledger, all_sup)
        for terminal_status in ("done", "full-stop"):
            try:
                call(cmd_ledger, argparse.Namespace(repo=None, file=str(superseded_ledger), ledger_action="set-state", status=terminal_status, stage=None, mode=None, max_concurrency=None, integration_branch=None, orchestrator_id=None, context_used=None, context_limit=None, handoff_inc=False, workspace_id=None, extreme_round=None, extreme_max_rounds=None, extreme_baseline=None, extreme_ui_track=None, override_actor=None, override_reason=None))
                raise AssertionError("all-superseded ledger entered completion")
            except PolicyViolationError as exc: assert "all waves are superseded" in str(exc)
        results.append({"test": "all_superseded_completion_rejected", "passed": True})
        active_sup = {"schemaVersion": 3, "status": "done", "waves": [{"id": "ACTIVE", "status": "superseded", "nextAction": "split", "worktreeState": None, "findings": {"p0": 0, "p1": 0}}], "activeRuns": [{"runId": "active-run", "waveId": "ACTIVE", "state": "running", "agentId": "agent", "deadlineAt": "2099-01-01T00:00:00Z"}], "activeRun": None, "execution": {"maxConcurrency": 1}}
        _sync_active_run_mirror(active_sup)
        completion_violations = _collect_ledger_completion_violations(active_sup, "done"); migration_violations = _collect_migration_v3_violations(active_sup)
        assert any("retains active run" in item for item in completion_violations) and any("retains active run" in item for item in migration_violations)
        results.append({"test": "superseded_active_run_completion_and_migration_guards", "passed": True})
        dep_data = {"waves": [{"id": "S", "status": "superseded", "dependsOn": []}, {"id": "N", "status": "executing", "dependsOn": ["S"]}]}
        try: _validate_dependencies(dep_data, dep_data["waves"][1]); raise AssertionError("superseded dependency accepted")
        except PolicyViolationError as exc: assert "dependency_not_complete" in str(exc)
        results.append({"test": "superseded_dependency_not_complete", "passed": True})
        released = {"waves": [{"id": "S", "status": "superseded", "ownedPaths": ["src"], "worktreeState": None}, {"id": "N", "status": "pending", "ownedPaths": ["src/sub"], "worktreeState": None}]}
        _assert_static_owned_paths_unique(released, released["waves"][1]); overlap_ledger = root / "superseded-overlap.json"; overlap_ledger.write_text(json.dumps({"schemaVersion": 3, "mode": "standard", "status": "pending", "waves": released["waves"], "execution": {"maxConcurrency": 1, "requiresPostIntegrationVerify": False, "integrationVerification": None}, "activeRuns": [], "activeRun": None}), encoding="utf-8"); code, _ = worktree_call(ff_repo, overlap_ledger, "check-overlap"); assert code == 0
        results.append({"test": "superseded_owned_paths_released", "passed": True})
        def sup_run(action: str, **values: Any) -> tuple[int, str]:
            defaults = {"repo": str(repo), "file": str(superseded_ledger), "run_action": action, "wave_id": "ONLY", "agent_id": "agent", "workspace_id": None, "timeout_sec": 60, "policy": "auto", "next_action": None, "force": False, "override_actor": None, "override_reason": None, "reservation_id": None, "ttl_sec": 120, "reason": None, "run_id": None, "note": None, "extend_sec": None, "state": "stopped", "error": None, "expected_tree": None}
            defaults.update(values)
            return call(cmd_run, argparse.Namespace(**defaults))
        for worktree_action, values in (("create", {"branch": "wave/superseded-create", "path": str(root / "superseded-create"), "base": None, "owned_paths": None}), ("bind", {"worktree": str(root / "superseded-bind"), "origin": "cli", "base_sha": None, "owned_paths": None}), ("integrate", {"mode": "ff", "dry_run": False})):
            try: worktree_call(repo, superseded_ledger, worktree_action, wave_id="ONLY", **values); raise AssertionError(f"superseded {worktree_action} accepted")
            except PolicyViolationError as exc: assert str(exc) == "wave 'ONLY' is superseded"
        for run_action, values in (("reserve", {"timeout_sec": 60}), ("start", {"agent_id": "agent-s1"})):
            try: sup_run(run_action, **values); raise AssertionError(f"superseded {run_action} accepted")
            except PolicyViolationError as exc: assert str(exc) == "wave 'ONLY' is superseded"
        with _ledger_lock(superseded_ledger):
            sup_data = load_ledger(superseded_ledger); sup_data["activeRuns"] = [{"runId": "reservation-only", "waveId": "ONLY", "state": "reserving", "agentId": None, "reservationId": "reservation-only", "expiresAt": "2099-01-01T00:00:00Z"}]; _sync_active_run_mirror(sup_data); _save_ledger_unlocked(superseded_ledger, sup_data)
        try: sup_run("commit-reservation", reservation_id="reservation-only", agent_id="agent-only"); raise AssertionError("superseded commit-reservation accepted")
        except PolicyViolationError as exc: assert str(exc) == "wave 'ONLY' is superseded"
        results.append({"test": "superseded_run_and_worktree_entry_guards", "passed": True})
        with _ledger_lock(superseded_ledger):
            sup_data = load_ledger(superseded_ledger); sup_data["activeRuns"] = []; sup_data["activeRun"] = {"runId": "failed-only", "waveId": "ONLY", "state": "failed", "agentId": "agent-only"}; _save_ledger_unlocked(superseded_ledger, sup_data)
        code, _ = sup_upsert("ONLY", "superseded", next_action="split again"); assert code == 0 and load_ledger(superseded_ledger).get("activeRun") is None
        results.append({"test": "superseded_clears_terminal_active_run_mirror", "passed": True})
        code, _ = sup_upsert("S4", "pending", stage="Stage 3: W2"); assert code == 0 and load_ledger(superseded_ledger)["stage"] == "Stage 3: W2"
        try: sup_upsert("S4", stage=" "); raise AssertionError("blank stage accepted")
        except ValueError as exc: assert str(exc) == "stage cannot be blank"
        results.append({"test": "upsert_wave_stage_update_and_blank_guard", "passed": True})
        sup_upsert("S5", "pending", next_action="old"); sup_upsert("S5", "done", next_action="old", snapshot_verified="true"); code, _ = sup_upsert("S5", next_action=""); assert code == 0 and _find_wave(load_ledger(superseded_ledger), "S5")["nextAction"] is None
        results.append({"test": "upsert_wave_next_action_clear", "passed": True})
        bad_sup = {"schemaVersion": 3, "status": "done", "waves": [{"id": "S", "status": "superseded", "worktreeState": "attached", "worktree": str(root / "attached")}], "activeRuns": [], "execution": {"maxConcurrency": 1}}
        assert any("retains active worktree" in item for item in _collect_ledger_completion_violations(bad_sup, "full-stop"))
        results.append({"test": "superseded_completion_gate_fail_closed", "passed": True})
        # add-reviewer --only-if-open atomic settlement guard (no TOCTOU overwrite, preserves revision on skip)
        code, _ = call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(superseded_ledger), ledger_action="add-reviewer", wave_id="S4", agent_id="rev-open-pending", model="codex/gpt-6.3-astra", status="running", verdict="pending", round="initial", p0=None, p1=None, p2=None, only_if_open=False))
        assert code == 0
        code, out = call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(superseded_ledger), ledger_action="add-reviewer", wave_id="S4", agent_id="rev-open-pending", model=None, status="done", verdict=None, round=None, p0=None, p1=None, p2=None, only_if_open=True))
        assert code == 0 and json.loads(out).get("skipped") is not True
        settled_rev = next(r for r in _find_wave(load_ledger(superseded_ledger), "S4")["reviewers"] if r["agentId"] == "rev-open-pending")
        assert settled_rev["status"] == "done" and settled_rev["verdict"] == "pending" and settled_rev["round"] == "initial"
        results.append({"test": "add_reviewer_only_if_open_settles_pending", "passed": True})
        rev_before_skip = load_ledger(superseded_ledger)["revision"]
        code, out = call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(superseded_ledger), ledger_action="add-reviewer", wave_id="S4", agent_id="rev-open-pending", model=None, status="failed", verdict=None, round=None, p0=None, p1=None, p2=None, only_if_open=True))
        assert code == 0 and json.loads(out).get("skipped") is True and json.loads(out).get("reason") == "reviewer_already_settled"
        assert load_ledger(superseded_ledger)["revision"] == rev_before_skip
        # Also refuse overwrite when status is still running but terminal verdict was already written, and skip unknown agent.
        with _ledger_lock(superseded_ledger):
            s4_data = load_ledger(superseded_ledger)
            _find_wave(s4_data, "S4")["reviewers"].append({"agentId": "rev-verdict-set", "model": "codex/gpt-6.3-astra", "status": "running", "verdict": "LGTM"})
            _save_ledger_unlocked(superseded_ledger, s4_data)
        rev_before_verdict_skip = load_ledger(superseded_ledger)["revision"]
        code, out = call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(superseded_ledger), ledger_action="add-reviewer", wave_id="S4", agent_id="rev-verdict-set", model=None, status="failed", verdict=None, round=None, p0=None, p1=None, p2=None, only_if_open=True))
        assert code == 0 and json.loads(out).get("skipped") is True and load_ledger(superseded_ledger)["revision"] == rev_before_verdict_skip
        code, out = call(cmd_ledger, argparse.Namespace(repo=str(repo), file=str(superseded_ledger), ledger_action="add-reviewer", wave_id="S4", agent_id="rev-missing", model=None, status="failed", verdict=None, round=None, p0=None, p1=None, p2=None, only_if_open=True))
        assert code == 0 and json.loads(out).get("skipped") is True and json.loads(out).get("reason") == "reviewer_not_found"
        results.append({"test": "add_reviewer_only_if_open_prevents_toctou_overwrite", "passed": True})
    print(json.dumps({"ok": True, "passed": len(results), "results": results}, ensure_ascii=False, indent=2)); return 0

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic snapshot, review-export & wave-ledger helper.")
    sub = p.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("snapshot"); sp.add_argument("--repo", default=None); sp.set_defaults(func=cmd_snapshot)
    vp = sub.add_parser("verify"); vp.add_argument("--repo", default=None); vp.add_argument("--expected-tree", required=True); vp.add_argument("--check-staged", action="store_true"); vp.set_defaults(func=cmd_verify)
    ep = sub.add_parser("export-review"); ep.add_argument("--repo", default=None); ep.add_argument("--baseline", default=None); ep.add_argument("--from-tree", default=None); ep.add_argument("--to-tree", default=None); ep.add_argument("--out", default=None); ep.add_argument("--readonly-snapshot", default=None); ep.add_argument("--max-bytes", type=int, default=0); ep.add_argument("--allow-truncate", action="store_true"); ep.set_defaults(func=cmd_export_review)
    dp = sub.add_parser("dirty-pack"); dp.add_argument("--repo", default=None); dp.add_argument("--out", required=True); dp.set_defaults(func=cmd_dirty_pack)
    lp = sub.add_parser("ledger"); lp.add_argument("--repo", default=None); lp.add_argument("--file", default=None); lsub = lp.add_subparsers(dest="ledger_action", required=True)
    li = lsub.add_parser("init"); li.add_argument("--goal", required=True); li.add_argument("--project", default=None); li.add_argument("--mode", choices=list(ALLOWED_MODES), default="standard"); li.add_argument("--schema-version", type=int, choices=[2, 3], default=DEFAULT_INIT_SCHEMA_VERSION); li.add_argument("--branch", default=None); li.add_argument("--baseline-sha", default=None); li.add_argument("--stage", default="Stage 0"); li.add_argument("--orchestrator-id", default=None); li.add_argument("--context-limit", type=int, default=350000); li.add_argument("--workspace-id", default=None); li.add_argument("--max-concurrency", type=int, default=None); li.add_argument("--integration-branch", default=None); li.add_argument("--extreme-round", default=None); li.add_argument("--extreme-max-rounds", type=int, default=None); li.add_argument("--extreme-baseline", default=None); li.add_argument("--extreme-ui-track", default=None); li.add_argument("--force", action="store_true")
    ls = lsub.add_parser("status")
    le = lsub.add_parser("emit-paseo-metadata")
    lst = lsub.add_parser("set-state"); lst.add_argument("--stage", default=None); lst.add_argument("--status", default=None); lst.add_argument("--mode", choices=list(ALLOWED_MODES), default=None); lst.add_argument("--max-concurrency", type=int, default=None); lst.add_argument("--integration-branch", default=None); lst.add_argument("--orchestrator-id", default=None); lst.add_argument("--context-used", type=int, default=None); lst.add_argument("--context-limit", type=int, default=None); lst.add_argument("--handoff-inc", action="store_true"); lst.add_argument("--workspace-id", default=None); lst.add_argument("--extreme-round", default=None); lst.add_argument("--extreme-max-rounds", type=int, default=None); lst.add_argument("--extreme-baseline", default=None); lst.add_argument("--extreme-ui-track", default=None); lst.add_argument("--override-actor", default=None); lst.add_argument("--override-reason", default=None)
    lm = lsub.add_parser("migrate"); lm.add_argument("--to-version", type=int, choices=[2, 3], required=True); lm.add_argument("--force", action="store_true"); lm.add_argument("--actor", default=None); lm.add_argument("--reason", default=None); lm.add_argument("--override-actor", default=None); lm.add_argument("--override-reason", default=None)
    la = lsub.add_parser("approve"); la.add_argument("--decision", choices=list(ALLOWED_APPROVAL_DECISIONS), required=True); la.add_argument("--actor", required=True); la.add_argument("--reason", required=True); la.add_argument("--scope", choices=list(ALLOWED_APPROVAL_SCOPES), default="full-stop"); la.add_argument("--wave-id", default=None); la.add_argument("--expected-revision", type=int, default=None)
    lu = lsub.add_parser("upsert-wave"); lu.add_argument("--wave-id", required=True); lu.add_argument("--title", default=None); lu.add_argument("--stage", default=None); lu.add_argument("--status", default=None); lu.add_argument("--depends-on", default=None); lu.add_argument("--requirements", default=None); lu.add_argument("--worktree", default=None); lu.add_argument("--branch", default=None); lu.add_argument("--workspace-id", default=None); lu.add_argument("--owned-paths", default=None); lu.add_argument("--exec-agent-id", default=None); lu.add_argument("--model", default=None); lu.add_argument("--review-tier", choices=["single", "dual"], default=None); lu.add_argument("--review-rationale", default=None); lu.add_argument("--snapshot-tree", default=None); lu.add_argument("--snapshot-verified", default=None); lu.add_argument("--repair-count", type=int, default=None); lu.add_argument("--delta-review-count", type=int, default=None); lu.add_argument("--p0", type=int, default=None); lu.add_argument("--p1", type=int, default=None); lu.add_argument("--p2", type=int, default=None); lu.add_argument("--p3-dropped", type=int, default=None); lu.add_argument("--commit-sha", default=None); lu.add_argument("--metrics", default=None); lu.add_argument("--next-action", default=None); lu.add_argument("--pushed", default=None); lu.add_argument("--deadline-at", default=None); lu.add_argument("--override-actor", default=None); lu.add_argument("--override-reason", default=None)
    lr = lsub.add_parser("add-reviewer"); lr.add_argument("--wave-id", required=True); lr.add_argument("--agent-id", required=True); lr.add_argument("--model", default=None); lr.add_argument("--status", default=None); lr.add_argument("--verdict", default=None); lr.add_argument("--round", choices=["initial", "delta"], default=None); lr.add_argument("--p0", type=int, default=None); lr.add_argument("--p1", type=int, default=None); lr.add_argument("--p2", type=int, default=None); lr.add_argument("--only-if-open", action="store_true")
    lc = lsub.add_parser("checkpoint"); lc.add_argument("--wave-id", default=None); lc.add_argument("--integration", action="store_true"); lc.add_argument("--repo", default=argparse.SUPPRESS); lc.add_argument("--file", default=argparse.SUPPRESS); lc.add_argument("--verified-cmd", default=None); lc.add_argument("--exit-code", type=int, default=None); lc.add_argument("--run", default=None); lc.add_argument("--no-cache", action="store_true"); lc.add_argument("--timeout-sec", type=int, default=600); lc.add_argument("--note", default=None); lc.add_argument("--expected-tree", default=None)
    for parser in (li, ls, le, lst, lm, la, lu, lr): parser.add_argument("--repo", default=argparse.SUPPRESS); parser.add_argument("--file", default=argparse.SUPPRESS)
    lp.set_defaults(func=cmd_ledger)
    rp = sub.add_parser("run"); rp.add_argument("--repo", default=None); rp.add_argument("--file", default=None); rsub = rp.add_subparsers(dest="run_action", required=True)
    rstart = rsub.add_parser("start"); rstart.add_argument("--repo", default=argparse.SUPPRESS); rstart.add_argument("--file", default=argparse.SUPPRESS); rstart.add_argument("--wave-id", required=True); rstart.add_argument("--agent-id", required=True); rstart.add_argument("--workspace-id", default=None); rstart.add_argument("--timeout-sec", type=int, default=1800); rstart.add_argument("--policy", choices=["auto", "liveness", "slice"], default="auto"); rstart.add_argument("--next-action", default=None); rstart.add_argument("--force", action="store_true"); rstart.add_argument("--override-actor", default=None); rstart.add_argument("--override-reason", default=None)
    rreserve = rsub.add_parser("reserve"); rreserve.add_argument("--repo", default=argparse.SUPPRESS); rreserve.add_argument("--file", default=argparse.SUPPRESS); rreserve.add_argument("--wave-id", required=True); rreserve.add_argument("--timeout-sec", type=int, required=True); rreserve.add_argument("--ttl-sec", type=int, default=120); rreserve.add_argument("--policy", choices=["auto", "liveness", "slice"], default="auto"); rreserve.add_argument("--override-actor", default=None); rreserve.add_argument("--override-reason", default=None)
    rcommit = rsub.add_parser("commit-reservation"); rcommit.add_argument("--repo", default=argparse.SUPPRESS); rcommit.add_argument("--file", default=argparse.SUPPRESS); rcommit.add_argument("--reservation-id", required=True); rcommit.add_argument("--agent-id", required=True); rcommit.add_argument("--workspace-id", default=None); rcommit.add_argument("--timeout-sec", type=int, default=1800); rcommit.add_argument("--next-action", default=None)
    rrelease = rsub.add_parser("release-reservation"); rrelease.add_argument("--repo", default=argparse.SUPPRESS); rrelease.add_argument("--file", default=argparse.SUPPRESS); rrelease.add_argument("--reservation-id", required=True); rrelease.add_argument("--reason", default=None)
    rheart = rsub.add_parser("heartbeat"); rheart.add_argument("--repo", default=argparse.SUPPRESS); rheart.add_argument("--file", default=argparse.SUPPRESS); rheart.add_argument("--run-id", default=None); rheart.add_argument("--wave-id", default=None); rheart.add_argument("--note", default=None); rheart.add_argument("--extend-sec", type=int, default=None)
    rstop = rsub.add_parser("stop"); rstop.add_argument("--repo", default=argparse.SUPPRESS); rstop.add_argument("--file", default=argparse.SUPPRESS); rstop.add_argument("--run-id", default=None); rstop.add_argument("--wave-id", default=None); rstop.add_argument("--state", choices=list(ALLOWED_RUN_STOP_STATES), default="stopped"); rstop.add_argument("--error", default=None)
    rrec = rsub.add_parser("reconcile"); rrec.add_argument("--repo", default=argparse.SUPPRESS); rrec.add_argument("--file", default=argparse.SUPPRESS); rrec.add_argument("--run-id", default=None); rrec.add_argument("--wave-id", default=None); rrec.add_argument("--expected-tree", default=None)
    rp.set_defaults(func=cmd_run)
    wp = sub.add_parser("worktree"); wp.add_argument("--repo", default=None); wp.add_argument("--file", default=None); wsub = wp.add_subparsers(dest="worktree_action", required=True)
    wb = wsub.add_parser("bind"); wb.add_argument("--repo", default=argparse.SUPPRESS); wb.add_argument("--file", default=argparse.SUPPRESS); wb.add_argument("--wave-id", required=True); wb.add_argument("--worktree", required=True); wb.add_argument("--workspace-id", default=None); wb.add_argument("--origin", choices=["paseo", "cli"], default="cli"); wb.add_argument("--base-sha", default=None); wb.add_argument("--owned-paths", default=None); wb.add_argument("--override-actor", default=None); wb.add_argument("--override-reason", default=None)
    wc = wsub.add_parser("create"); wc.add_argument("--repo", default=argparse.SUPPRESS); wc.add_argument("--file", default=argparse.SUPPRESS); wc.add_argument("--wave-id", required=True); wc.add_argument("--base", default=None); wc.add_argument("--branch", default=None); wc.add_argument("--path", default=None); wc.add_argument("--owned-paths", default=None); wc.add_argument("--override-actor", default=None); wc.add_argument("--override-reason", default=None)
    wcheck = wsub.add_parser("check-overlap"); wcheck.add_argument("--repo", default=argparse.SUPPRESS); wcheck.add_argument("--file", default=argparse.SUPPRESS); wcheck.add_argument("--wave-id", default=None)
    wprep = wsub.add_parser("prepare-remove"); wprep.add_argument("--repo", default=argparse.SUPPRESS); wprep.add_argument("--file", default=argparse.SUPPRESS); wprep.add_argument("--wave-id", required=True); wprep.add_argument("--force", action="store_true"); wprep.add_argument("--override-actor", default=None); wprep.add_argument("--override-reason", default=None)
    wfin = wsub.add_parser("finalize-remove"); wfin.add_argument("--repo", default=argparse.SUPPRESS); wfin.add_argument("--file", default=argparse.SUPPRESS); wfin.add_argument("--wave-id", required=True); wfin.add_argument("--removal-token", required=True); wfin.add_argument("--delete-branch", action="store_true"); wfin.add_argument("--force", action="store_true")
    wremove = wsub.add_parser("remove"); wremove.add_argument("--repo", default=argparse.SUPPRESS); wremove.add_argument("--file", default=argparse.SUPPRESS); wremove.add_argument("--wave-id", required=True); wremove.add_argument("--force", action="store_true"); wremove.add_argument("--delete-branch", action="store_true"); wremove.add_argument("--override-actor", default=None); wremove.add_argument("--override-reason", default=None)
    wint = wsub.add_parser("integrate"); wint.add_argument("--repo", default=argparse.SUPPRESS); wint.add_argument("--file", default=argparse.SUPPRESS); wint.add_argument("--wave-id", required=True); wint.add_argument("--mode", choices=["ff", "rebase"], default=None); wint.add_argument("--dry-run", action="store_true"); wint.add_argument("--override-actor", default=None); wint.add_argument("--override-reason", default=None)
    wp.set_defaults(func=cmd_worktree)
    stp = sub.add_parser("selftest"); stp.set_defaults(func=cmd_selftest)
    return p

def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except RunConflictError as exc:
        print(json.dumps({"ok": False, "code": "run_conflict", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except MigrationPolicyViolationError as exc:
        print(json.dumps({"ok": False, "code": "policy_violation", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return POLICY_VIOLATION_EXIT
    except PolicyViolationError as exc:
        print(json.dumps({"ok": False, "code": "policy_violation", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return POLICY_VIOLATION_EXIT
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
