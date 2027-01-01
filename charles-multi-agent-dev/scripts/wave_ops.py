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
ALLOWED_MODES = ("fast", "standard", "long-run", "extreme")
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
ALLOWED_RUN_POLICIES = ("liveness", "slice")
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


def parse_porcelain_v2(repo: Path) -> dict[str, Any]:
    """Parse Git's byte-oriented porcelain v2 status without lossy path handling."""
    res = run_git(
        repo,
        ["--no-optional-locks", "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z"],
        text=False,
    )
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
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
            value = raw[len(b"# branch.oid "):].decode("utf-8", errors="replace")
            head = None if value == "(initial)" else value
            continue
        if raw.startswith(b"# branch.head "):
            value = raw[len(b"# branch.head "):].decode("utf-8", errors="replace")
            branch = "HEAD" if value == "(detached)" else value
            continue
        if raw.startswith(b"1 "):
            parts = raw.split(b" ", 8)
            if len(parts) < 9:
                continue
            xy = parts[1]
            path = parts[8].decode("utf-8", errors="replace")
        elif raw.startswith(b"2 "):
            parts = raw.split(b" ", 9)
            if len(parts) < 10:
                continue
            xy = parts[1]
            path = parts[9].decode("utf-8", errors="replace")
            if i < len(entries):
                i += 1  # Skip the NUL-delimited original path.
        elif raw.startswith(b"u "):
            parts = raw.split(b" ", 10)
            if len(parts) < 11:
                continue
            xy = parts[1]
            path = parts[10].decode("utf-8", errors="replace")
        elif raw.startswith(b"? "):
            untracked.append(raw[2:].decode("utf-8", errors="replace"))
            continue
        elif raw.startswith(b"! "):
            continue
        else:
            continue
        if len(xy) >= 1 and xy[0] != ord("."):
            staged.append(path)
        if len(xy) >= 2 and xy[1] != ord("."):
            unstaged.append(path)
    return {
        "head": head,
        "branch": branch,
        "files": {
            "staged": sorted(set(staged)),
            "unstaged": sorted(set(unstaged)),
            "untracked": sorted(set(untracked)),
        },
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


def _normalize_ledger(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize defaults in-place while preserving schemaVersion and all unknown fields."""
    if not isinstance(data, dict):
        raise ValueError("Corrupt ledger: root JSON value must be an object")
    list_fields = ("waves", "checkpoints", "runHistory", "approvals", "auditLog")
    for field in list_fields:
        if field in data and data[field] is not None and not isinstance(data[field], list):
            raise ValueError(f"Corrupt ledger: {field} must be a list")
    for field in ("orchestrator", "health", "activeRun", "extreme", "uiApproval"):
        if field in data and data[field] is not None and not isinstance(data[field], dict):
            raise ValueError(f"Corrupt ledger: {field} must be an object")
    active_run = data.get("activeRun")
    if isinstance(active_run, dict) and "lastHeartbeatNote" in active_run:
        if active_run["lastHeartbeatNote"] is not None and not isinstance(active_run["lastHeartbeatNote"], str):
            raise ValueError("Corrupt ledger: activeRun.lastHeartbeatNote must be a string or null")
    if data.get("ownerWorkspaceId") is not None and not isinstance(data.get("ownerWorkspaceId"), str):
        raise ValueError("Corrupt ledger: ownerWorkspaceId must be a string")
    if data.get("waves") is not None:
        for index, wave in enumerate(data["waves"]):
            if not isinstance(wave, dict):
                raise ValueError(f"Corrupt ledger: waves[{index}] must be an object")
    raw_version = data.get("schemaVersion")
    if raw_version is None:
        has_v2_keys = any(k in data for k in ("ownerWorkspaceId", "activeRun", "runHistory", "health"))
        version = 2 if has_v2_keys else 1
        data["schemaVersion"] = version
    else:
        if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
            raise ValueError(f"Invalid schemaVersion: {raw_version!r}")
        version = raw_version
    data["ownerWorkspaceId"] = (data.get("ownerWorkspaceId") or "").strip() or None
    data.setdefault("revision", 0)
    data.setdefault("activeRun", None)
    data.setdefault("runHistory", [])
    if data.get("runHistory") is None:
        data["runHistory"] = []
    if data.get("orchestrator") is None:
        data["orchestrator"] = {}
    if data.get("health") is None:
        data["health"] = {}
    health = data.setdefault("health", {})
    if isinstance(health, dict):
        for key, value in _default_health().items():
            health.setdefault(key, value)
    if data.get("waves") is None:
        data["waves"] = []
    for wave in data.setdefault("waves", []):
        if isinstance(wave, dict):
            wave.setdefault("lastVerifiedTree", None)
            wave.setdefault("lastVerifiedCmd", None)
            wave.setdefault("lastVerifiedExitCode", None)
            wave.setdefault("pushed", None)
            wave.setdefault("deadlineAt", None)
    if data.get("checkpoints") is None:
        data["checkpoints"] = []
    data.setdefault("checkpoints", [])
    if version >= 3:
        data.setdefault("extreme", None)
        data.setdefault("uiApproval", None)
        if data.get("approvals") is None:
            data["approvals"] = []
        if data.get("auditLog") is None:
            data["auditLog"] = []
        data.setdefault("approvals", [])
        data.setdefault("auditLog", [])
    return data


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


def _collect_ledger_completion_violations(data: dict[str, Any], target_status: str) -> list[str]:
    if target_status not in {"committed", "done", "full-stop"}:
        return []
    violations: list[str] = []
    for wave in data.get("waves", []):
        if not isinstance(wave, dict):
            continue
        wave_id = str(wave.get("id") or "unknown")
        wave_status = str(wave.get("status") or "pending")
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
    return violations


def _collect_migration_v3_violations(data: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    for wave in data.get("waves", []):
        if not isinstance(wave, dict):
            continue
        wave_id = str(wave.get("id") or "unknown")
        wave_status = str(wave.get("status") or "pending")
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


def compute_git_delivery(repo: Path) -> dict[str, Any]:
    try:
        snap = compute_snapshot(repo)
        files = snap["files"]
        uncommitted_count = len(set(files["staged"]) | set(files["unstaged"]) | set(files["untracked"]))
        upstream_res = run_git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], check=False)
        upstream = upstream_res.stdout.strip() if upstream_res.returncode == 0 else None
        unpushed: int | None = None
        pushed: bool | None = None
        if upstream:
            cnt_res = run_git(repo, ["rev-list", "--count", f"{upstream}..HEAD"], check=False)
            if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit():
                unpushed = int(cnt_res.stdout.strip())
                pushed = unpushed == 0
        return {
            "dirty": snap["dirty"],
            "uncommittedCount": uncommitted_count,
            "unpushedCommits": unpushed,
            "pushed": pushed,
            "upstream": upstream,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "dirty": None,
            "uncommittedCount": None,
            "unpushedCommits": None,
            "pushed": None,
            "upstream": None,
            "error": str(exc),
        }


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
    statuses = {
        str(wave.get("status", "pending")).lower()
        for wave in data.get("waves", [])
        if isinstance(wave, dict)
    }
    if not statuses:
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


def cmd_ledger(args: argparse.Namespace) -> int:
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
            downgraded_mode = False
            if from_version >= 3 and to_version == 2:
                if data.get("mode") == "extreme":
                    if not force:
                        raise PolicyViolationError(
                            "Cannot roll back schemaVersion 3 -> 2 while mode is 'extreme' (pass --force to downgrade mode to 'standard')"
                        )
                    data["mode"] = "standard"
                    downgraded_mode = True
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
            allowed = set(ALLOWED_STAGE_STATUSES)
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


def cmd_run(args: argparse.Namespace) -> int:
    if args.file:
        ledger_path = Path(args.file).resolve()
        repo = _resolve_target_repo(args.repo, args.file, ledger_path, allow_fallback_path=False)
    else:
        repo = resolve_repo(args.repo)
        ledger_path = default_ledger_path(repo)
    action = args.run_action
    with _ledger_lock(ledger_path):
        data = load_ledger(ledger_path)
        now = dt.datetime.now(dt.timezone.utc)
        if action == "start":
            agent_id = (args.agent_id or "").strip()
            if not agent_id:
                raise ValueError("--agent-id must be non-empty")
            wave = _find_wave(data, args.wave_id)
            history = data.setdefault("runHistory", [])
            active = data.get("activeRun")
            if isinstance(active, dict) and active.get("state") == "running":
                if not getattr(args, "force", False):
                    raise RuntimeError("An active running lease already exists. Pass --force to supersede it.")
                superseded = dict(active)
                superseded["state"] = "superseded"
                superseded["endedAt"] = utc_now()
                superseded["lastError"] = "superseded by a forced run start"
                _archive_run(data, superseded)
            elif isinstance(active, dict) and active.get("state") in {"timed_out", "slice_reached"}:
                if not active.get("endedAt"):
                    active["endedAt"] = utc_now()
                _archive_run(data, active)
            raw_policy = (getattr(args, "policy", None) or "auto").strip().lower()
            if raw_policy == "auto":
                policy = "slice" if data.get("mode") == "long-run" else "liveness"
            elif raw_policy in ALLOWED_RUN_POLICIES:
                policy = raw_policy
            else:
                raise ValueError(
                    f"Invalid run policy: {raw_policy!r} (allowed: auto, {', '.join(ALLOWED_RUN_POLICIES)})"
                )
            prior = [int(r.get("attempt", 0)) for r in history if r.get("waveId") == args.wave_id]
            if isinstance(active, dict) and active.get("waveId") == args.wave_id:
                prior.append(int(active.get("attempt", 0)))
            attempt = max(prior, default=0) + 1
            snap = compute_snapshot(repo)
            deadline = now + dt.timedelta(seconds=args.timeout_sec)
            run = {
                "runId": uuid.uuid4().hex, "waveId": args.wave_id, "attempt": attempt,
                "agentId": agent_id, "workspaceId": args.workspace_id, "startTree": snap["tree"],
                "policy": policy,
                "deadlineAt": deadline.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                "lastHeartbeatAt": utc_now(), "lastHeartbeatNote": None,
                "state": "running", "lastError": None,
            }
            data["activeRun"] = run
            if wave.get("status") != "repairing":
                wave["status"] = "executing"
            if args.next_action is not None:
                wave["nextAction"] = args.next_action
            _reduce_ledger_status(data)
            _set_health(data, heartbeat=True)
            _save_ledger_unlocked(ledger_path, data)
            print(json.dumps({"ok": True, "activeRun": run}, ensure_ascii=False, indent=2))
            return 0

        active = data.get("activeRun")
        if action == "stop":
            if args.run_id:
                if isinstance(active, dict) and active.get("runId") == args.run_id:
                    if active.get("state") != "running":
                        if active.get("state") == args.state:
                            print(json.dumps({"ok": True, "idempotent": True, "activeRun": active}, ensure_ascii=False, indent=2))
                            return 0
                        raise RuntimeError(
                            f"Cannot stop a non-running lease (runId={active.get('runId')}, current state={active.get('state')})."
                        )
                else:
                    archived = next(
                        (item for item in reversed(data.get("runHistory", [])) if isinstance(item, dict) and item.get("runId") == args.run_id),
                        None,
                    )
                    if archived is not None:
                        if archived.get("state") == args.state:
                            print(json.dumps({"ok": True, "idempotent": True, "archived": True, "activeRun": archived}, ensure_ascii=False, indent=2))
                            return 0
                        raise RuntimeError(f"Run '{args.run_id}' already archived with state '{archived.get('state')}'.")
                    if not isinstance(active, dict):
                        raise RuntimeError("No active run in ledger.")
                    raise RuntimeError(f"Run '{args.run_id}' is not active.")
            else:
                if not isinstance(active, dict):
                    raise RuntimeError("No active run in ledger.")
                if active.get("state") != "running":
                    raise RuntimeError(
                        f"Cannot stop a non-running lease (runId={active.get('runId')}, current state={active.get('state')})."
                    )
            active["state"] = args.state
            active["lastError"] = args.error
            active["endedAt"] = utc_now()
            _archive_run(data, active)
            wave = _find_wave(data, active["waveId"])
            if args.state in {"failed", "timed_out"} and wave.get("status") not in {"committed", "done"}:
                wave["status"] = "blocked"
            elif args.state == "slice_reached" and wave.get("status") not in {"committed", "done"}:
                wave["status"] = "slice_reached"
            _reduce_ledger_status(data)
            _set_health(data, heartbeat=True)
            _save_ledger_unlocked(ledger_path, data)
            print(json.dumps({"ok": True, "idempotent": False, "activeRun": active}, ensure_ascii=False, indent=2))
            return 0
        if not isinstance(active, dict):
            raise RuntimeError("No active run in ledger.")
        if args.run_id and active.get("runId") != args.run_id:
            raise RuntimeError(f"Run '{args.run_id}' is not active.")
        if action == "heartbeat":
            if active.get("state") != "running":
                raise RuntimeError("Cannot heartbeat a non-running lease.")
            wave = _find_wave(data, active["waveId"])
            extend_sec = getattr(args, "extend_sec", None)
            if extend_sec is not None:
                if extend_sec <= 0:
                    raise ValueError("--extend-sec must be a positive integer")
                current_deadline = _parse_iso(active.get("deadlineAt"))
                base_dt = max(now, current_deadline) if current_deadline else now
                new_deadline = base_dt + dt.timedelta(seconds=extend_sec)
                active["deadlineAt"] = new_deadline.replace(microsecond=0).isoformat().replace("+00:00", "Z")
                active["lastHeartbeatAt"] = utc_now()
                active["graceExtensions"] = int(active.get("graceExtensions", 0) or 0) + 1
                if args.note is not None:
                    active["lastHeartbeatNote"] = args.note
                _set_health(data, heartbeat=True)
                _save_ledger_unlocked(ledger_path, data)
                print(json.dumps({"ok": True, "expired": False, "extended": True, "activeRun": active}, ensure_ascii=False, indent=2))
                return 0
            expired = bool(_parse_iso(active.get("deadlineAt")) and now > _parse_iso(active.get("deadlineAt")))
            if expired:
                active["state"] = "timed_out"
                active["endedAt"] = active.get("endedAt") or utc_now()
                active["lastError"] = "run deadline exceeded"
                if wave.get("status") not in {"committed", "done"}:
                    wave["status"] = "blocked"
                _archive_run(data, active)
            else:
                active["lastHeartbeatAt"] = utc_now()
                if args.note is not None:
                    active["lastHeartbeatNote"] = args.note
            if expired:
                _reduce_ledger_status(data)
            _set_health(data, heartbeat=not expired)
            _save_ledger_unlocked(ledger_path, data)
            print(json.dumps({"ok": True, "expired": expired, "activeRun": active}, ensure_ascii=False, indent=2))
            return 2 if expired else 0
        if action == "reconcile":
            if active.get("state") != "running":
                print(json.dumps({"ok": True, "expired": False, "drift": False, "activeRun": active}, ensure_ascii=False, indent=2))
                return 0
            snap = compute_snapshot(repo)
            expected = args.expected_tree or active.get("startTree")
            drift = bool(expected and snap["tree"] != expected)
            expired = bool(_parse_iso(active.get("deadlineAt")) and now > _parse_iso(active.get("deadlineAt")))
            wave = _find_wave(data, active["waveId"])
            if expired and active.get("state") == "running":
                active["state"] = "timed_out"
                active["endedAt"] = active.get("endedAt") or utc_now()
                active["lastError"] = "run deadline exceeded"
                if wave.get("status") not in {"committed", "done"}:
                    wave["status"] = "blocked"
            if drift:
                drift_msg = f"unexpected tree drift: expected {expected}, got {snap['tree']}"
                active["lastError"] = f"{active['lastError']}; {drift_msg}" if expired else drift_msg
                if wave.get("status") not in {"committed", "done"}:
                    wave["status"] = "blocked"
            if expired:
                _archive_run(data, active)
            changed = expired or drift
            if changed:
                _reduce_ledger_status(data)
                _set_health(data, heartbeat=False)
                _save_ledger_unlocked(ledger_path, data)
            payload = {
                "ok": not (expired or drift), "expired": expired, "drift": drift,
                "expectedTree": expected, "actualTree": snap["tree"],
                "suggestion": "inspect tree drift and repair or stop the run" if drift else ("restart the timed-out run" if expired else None),
                "activeRun": active, "waveStatus": wave.get("status"),
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 2 if (expired or drift) else 0
        raise ValueError(f"Unknown run action: {action}")

def cmd_selftest(_args: argparse.Namespace) -> int:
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
        repeat_stop_buf = io.StringIO()
        with contextlib.redirect_stdout(repeat_stop_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="timed_out", error="watchdog deadline")) == 0
        assert json.loads(repeat_stop_buf.getvalue())["idempotent"] is True
        assert load_ledger(ledger_file)["revision"] == rev_after_stop
        assert len(load_ledger(ledger_file)["runHistory"]) == hist_after_stop
        try:
            cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="completed", error=None))
            raise AssertionError("conflicting terminal state must be rejected")
        except RuntimeError:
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
        cleared_stop_buf = io.StringIO()
        with contextlib.redirect_stdout(cleared_stop_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="timed_out", error="watchdog deadline")) == 0
        cleared_payload = json.loads(cleared_stop_buf.getvalue())
        assert cleared_payload["idempotent"] is True and cleared_payload["archived"] is True
        # Supersede with a newer run, then confirm stopping the older archived timed_out run is still idempotent.
        with contextlib.redirect_stdout(io.StringIO()):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="start", wave_id="W1", agent_id="agent_idem2", workspace_id="wks", timeout_sec=1800, next_action="next", force=False)) == 0
        arch_stop_buf = io.StringIO()
        with contextlib.redirect_stdout(arch_stop_buf):
            assert cmd_run(argparse.Namespace(repo=str(repo), file=None, run_action="stop", run_id=idem_run_id, state="timed_out", error="watchdog deadline")) == 0
        arch_payload = json.loads(arch_stop_buf.getvalue())
        assert arch_payload["idempotent"] is True and arch_payload["archived"] is True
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
        run_git(diff_repo, ["reset", "--hard", "HEAD"])
        (diff_repo / "base.txt").write_text("worktree\n", encoding="utf-8")
        assert_snapshot_equivalent()  # worktree only
        (diff_repo / "未跟踪 文件.txt").write_text("untracked\n", encoding="utf-8")
        assert_snapshot_equivalent()  # untracked and UTF-8/space path
        run_git(diff_repo, ["clean", "-fd"])
        run_git(diff_repo, ["mv", "base.txt", "renamed file.txt"])
        assert_snapshot_equivalent()  # rename
        run_git(diff_repo, ["reset", "--hard", "HEAD"])
        run_git(diff_repo, ["rm", "base.txt"])
        assert_snapshot_equivalent()  # deletion
        run_git(diff_repo, ["reset", "--hard", "HEAD"])
        (diff_repo / "base.txt").unlink()
        assert_snapshot_equivalent()  # unstaged deletion
        run_git(diff_repo, ["reset", "--hard", "HEAD"])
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic snapshot, review-export & wave-ledger helper.")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("snapshot", help="Compute deterministic Git tree digest including untracked files.")
    sp.add_argument("--repo", default=None)
    sp.set_defaults(func=cmd_snapshot)

    vp = sub.add_parser("verify", help="Verify worktree (and optionally staged index) matches expected tree SHA.")
    vp.add_argument("--repo", default=None)
    vp.add_argument("--expected-tree", required=True)
    vp.add_argument("--check-staged", action="store_true")
    vp.set_defaults(func=cmd_verify)

    ep = sub.add_parser("export-review", help="Export full A->B or delta B->C changeset and optional read-only snapshot.")
    ep.add_argument("--repo", default=None)
    ep.add_argument("--baseline", default=None)
    ep.add_argument("--from-tree", default=None)
    ep.add_argument("--to-tree", default=None)
    ep.add_argument("--out", default=None)
    ep.add_argument("--readonly-snapshot", default=None)
    ep.add_argument("--max-bytes", type=int, default=0)
    ep.add_argument("--allow-truncate", action="store_true")
    ep.set_defaults(func=cmd_export_review)

    dp = sub.add_parser("dirty-pack", help="Export dirty uncommitted WIP non-destructively for worktree transfer.")
    dp.add_argument("--repo", default=None)
    dp.add_argument("--out", required=True)
    dp.set_defaults(func=cmd_dirty_pack)

    lp = sub.add_parser("ledger", help="Manage persistent machine-readable Wave Ledger & Paseo workspace metadata.")
    lp.add_argument("--repo", default=None)
    lp.add_argument("--file", default=None)
    lsub = lp.add_subparsers(dest="ledger_action", required=True)

    li = lsub.add_parser("init")
    li.add_argument("--goal", required=True)
    li.add_argument("--project", default=None)
    li.add_argument("--mode", choices=list(ALLOWED_MODES), default="standard")
    li.add_argument("--schema-version", type=int, choices=[2, 3], default=DEFAULT_INIT_SCHEMA_VERSION)
    li.add_argument("--branch", default=None)
    li.add_argument("--baseline-sha", default=None)
    li.add_argument("--stage", default="Stage 0")
    li.add_argument("--orchestrator-id", default=None)
    li.add_argument("--context-limit", type=int, default=350000)
    li.add_argument("--workspace-id", default=None)
    li.add_argument("--extreme-round", default=None)
    li.add_argument("--extreme-max-rounds", type=int, default=None)
    li.add_argument("--extreme-baseline", default=None)
    li.add_argument("--extreme-ui-track", default=None)
    li.add_argument("--force", action="store_true")

    ls = lsub.add_parser("status")
    ls.set_defaults(func=cmd_ledger)

    le = lsub.add_parser("emit-paseo-metadata")
    le.set_defaults(func=cmd_ledger)

    lst = lsub.add_parser("set-state")
    lst.add_argument("--stage", default=None)
    lst.add_argument("--status", default=None)
    lst.add_argument("--mode", choices=list(ALLOWED_MODES), default=None)
    lst.add_argument("--orchestrator-id", default=None)
    lst.add_argument("--context-used", type=int, default=None)
    lst.add_argument("--context-limit", type=int, default=None)
    lst.add_argument("--handoff-inc", action="store_true")
    lst.add_argument("--workspace-id", default=None)
    lst.add_argument("--extreme-round", default=None)
    lst.add_argument("--extreme-max-rounds", type=int, default=None)
    lst.add_argument("--extreme-baseline", default=None)
    lst.add_argument("--extreme-ui-track", default=None)
    lst.add_argument("--override-actor", default=None)
    lst.add_argument("--override-reason", default=None)

    lm = lsub.add_parser("migrate")
    lm.add_argument("--to-version", type=int, choices=[2, 3], required=True)
    lm.add_argument("--force", action="store_true")
    lm.add_argument("--actor", default=None)
    lm.add_argument("--reason", default=None)
    lm.add_argument("--override-actor", default=None)
    lm.add_argument("--override-reason", default=None)

    la = lsub.add_parser("approve")
    la.add_argument("--decision", choices=list(ALLOWED_APPROVAL_DECISIONS), required=True)
    la.add_argument("--actor", required=True)
    la.add_argument("--reason", required=True)
    la.add_argument("--scope", choices=list(ALLOWED_APPROVAL_SCOPES), default="full-stop")
    la.add_argument("--wave-id", default=None)
    la.add_argument("--expected-revision", type=int, default=None)

    lu = lsub.add_parser("upsert-wave")
    lu.add_argument("--wave-id", required=True)
    lu.add_argument("--title", default=None)
    lu.add_argument("--status", default=None)
    lu.add_argument("--depends-on", default=None)
    lu.add_argument("--requirements", default=None)
    lu.add_argument("--worktree", default=None)
    lu.add_argument("--branch", default=None)
    lu.add_argument("--workspace-id", default=None)
    lu.add_argument("--exec-agent-id", default=None)
    lu.add_argument("--model", default=None)
    lu.add_argument("--review-tier", choices=["single", "dual"], default=None)
    lu.add_argument("--review-rationale", default=None)
    lu.add_argument("--snapshot-tree", default=None)
    lu.add_argument("--snapshot-verified", default=None)
    lu.add_argument("--repair-count", type=int, default=None)
    lu.add_argument("--delta-review-count", type=int, default=None)
    lu.add_argument("--p0", type=int, default=None)
    lu.add_argument("--p1", type=int, default=None)
    lu.add_argument("--p2", type=int, default=None)
    lu.add_argument("--p3-dropped", type=int, default=None)
    lu.add_argument("--commit-sha", default=None)
    lu.add_argument("--metrics", default=None)
    lu.add_argument("--next-action", default=None)
    lu.add_argument("--pushed", default=None)
    lu.add_argument("--deadline-at", default=None)
    lu.add_argument("--override-actor", default=None)
    lu.add_argument("--override-reason", default=None)

    lr = lsub.add_parser("add-reviewer")
    lr.add_argument("--wave-id", required=True)
    lr.add_argument("--agent-id", required=True)
    lr.add_argument("--model", default=None)
    lr.add_argument("--status", default=None)
    lr.add_argument("--verdict", default=None)
    lr.add_argument("--round", choices=["initial", "delta"], default=None)
    lr.add_argument("--p0", type=int, default=None)
    lr.add_argument("--p1", type=int, default=None)
    lr.add_argument("--p2", type=int, default=None)

    lc = lsub.add_parser("checkpoint")
    lc.add_argument("--wave-id", required=True)
    lc.add_argument("--verified-cmd", default=None)
    lc.add_argument("--exit-code", type=int, default=None)
    lc.add_argument("--run", default=None)
    lc.add_argument("--no-cache", action="store_true")
    lc.add_argument("--timeout-sec", type=int, default=600)
    lc.add_argument("--note", default=None)
    lc.add_argument("--expected-tree", default=None)

    for lsub_parser in (li, ls, le, lst, lm, la, lu, lr, lc):
        lsub_parser.add_argument("--repo", default=argparse.SUPPRESS)
        lsub_parser.add_argument("--file", default=argparse.SUPPRESS)

    lp.set_defaults(func=cmd_ledger)

    rp = sub.add_parser("run", help="Manage an active wave execution lease.")
    rp.add_argument("--repo", default=None)
    rp.add_argument("--file", default=None)
    rsub = rp.add_subparsers(dest="run_action", required=True)
    rstart = rsub.add_parser("start")
    rstart.add_argument("--repo", default=argparse.SUPPRESS)
    rstart.add_argument("--file", default=argparse.SUPPRESS)
    rstart.add_argument("--wave-id", required=True)
    rstart.add_argument("--agent-id", required=True)
    rstart.add_argument("--workspace-id", default=None)
    rstart.add_argument("--timeout-sec", type=int, default=1800)
    rstart.add_argument("--policy", choices=["auto", "liveness", "slice"], default="auto")
    rstart.add_argument("--next-action", default=None)
    rstart.add_argument("--force", action="store_true")
    rheart = rsub.add_parser("heartbeat")
    rheart.add_argument("--repo", default=argparse.SUPPRESS)
    rheart.add_argument("--file", default=argparse.SUPPRESS)
    rheart.add_argument("--run-id", default=None)
    rheart.add_argument("--note", default=None)
    rheart.add_argument("--extend-sec", type=int, default=None)
    rstop = rsub.add_parser("stop")
    rstop.add_argument("--repo", default=argparse.SUPPRESS)
    rstop.add_argument("--file", default=argparse.SUPPRESS)
    rstop.add_argument("--run-id", default=None)
    rstop.add_argument("--state", choices=list(ALLOWED_RUN_STOP_STATES), default="stopped")
    rstop.add_argument("--error", default=None)
    rrec = rsub.add_parser("reconcile")
    rrec.add_argument("--repo", default=argparse.SUPPRESS)
    rrec.add_argument("--file", default=argparse.SUPPRESS)
    rrec.add_argument("--run-id", default=None)
    rrec.add_argument("--expected-tree", default=None)
    rp.set_defaults(func=cmd_run)

    stp = sub.add_parser("selftest", help="Run isolated temporary-repo fault-injection self-tests.")
    stp.set_defaults(func=cmd_selftest)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except PolicyViolationError as exc:
        print(json.dumps({"ok": False, "code": "policy_violation", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return POLICY_VIOLATION_EXIT
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
