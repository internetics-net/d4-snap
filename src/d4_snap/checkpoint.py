"""Programmatic shadow-git checkpoints for exact snapshot, restore, and diff.

This API is silent and root-aware. The interactive CLI keeps overlay restore
and ``no changes`` on a repeated save.
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from . import git_operations as git_ops
from .git_paths import gitignored_rel_paths, is_always_skipped_rel_path
from .path_safety import resolve_under_root

PathLike = Union[str, Path]
_HASH_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")


def _root_str(project_root: PathLike) -> str:
    """Return a resolved repository root for *project_root*."""
    root = Path(project_root).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Project root does not exist: {root}")
    return git_ops.get_repo_root(str(root))


def _normalize_hash(commit_hash: str) -> str:
    """Return a stripped snapshot hash, or raise ``ValueError``."""
    text = (commit_hash or "").strip()
    if not text or not _HASH_RE.match(text):
        raise ValueError(f"Invalid snapshot hash: {commit_hash!r}")
    return text


def _shadow_head(project_root: str) -> Optional[str]:
    """Return the shadow HEAD hash, or None when the shadow repo is empty."""
    result = git_ops.run_shadow_cmd(
        ["rev-parse", "--verify", "HEAD"],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=project_root,
    )
    if result.returncode != 0:
        return None
    value = (result.stdout or "").strip()
    return value or None


def _resolve_commit(project_root: str, commit_hash: str) -> str:
    """Resolve *commit_hash* to a full shadow commit id."""
    wanted = _normalize_hash(commit_hash)
    result = git_ops.run_shadow_cmd(
        ["rev-parse", "--verify", f"{wanted}^{{commit}}"],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=project_root,
    )
    resolved = (result.stdout or "").strip()
    if result.returncode != 0 or not resolved:
        raise ValueError(f"Unknown snapshot hash: {commit_hash}")
    return resolved


def _pin_tag(commit_hash: str) -> str:
    """Return the shadow tag name used to pin *commit_hash*."""
    return f"pin-{commit_hash}"


def _is_pinned(project_root: str, commit_hash: str) -> bool:
    """Return True when *commit_hash* is pinned by tag or metadata."""
    resolved = _resolve_commit(project_root, commit_hash)
    meta = git_ops.get_snapshot_metadata(resolved, project_root=project_root)
    if meta.get("pinned"):
        return True
    tagged = git_ops.run_shadow_cmd(
        ["rev-parse", "--verify", f"refs/tags/{_pin_tag(resolved)}"],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=project_root,
    )
    return tagged.returncode == 0


def _split_z(raw: str) -> List[str]:
    """Split NUL-delimited git output into normalized relative paths."""
    if not raw:
        return []
    parts = raw.split("\0") if "\0" in raw else raw.splitlines()
    paths: List[str] = []
    for part in parts:
        rel = git_ops.normalize_rel_path(part)
        if rel:
            paths.append(rel)
    return paths


def _main_git_paths(project_root: str, args: Sequence[str]) -> List[str]:
    """Run a main-repo git listing command and return relative paths."""
    result = git_ops.run_cmd(
        ["git", *args],
        capture_output=True,
        check=False,
        quiet=True,
        cwd=project_root,
    )
    if result.returncode != 0:
        return []
    return _split_z(result.stdout or "")


def snapshot_files(project_root: PathLike, commit_hash: str) -> List[str]:
    """Return normalized files stored in *commit_hash*."""
    root = _root_str(project_root)
    resolved = _resolve_commit(root, commit_hash)
    files = git_ops.get_commit_files(resolved, project_root=root)
    return [git_ops.normalize_rel_path(path) for path in files if path.strip()]


def capturable_worktree_files(project_root: PathLike) -> List[str]:
    """Return tracked plus untracked non-ignored files in the work tree."""
    root = _root_str(project_root)
    tracked = _main_git_paths(root, ["ls-files", "-z"])
    untracked = _main_git_paths(root, ["ls-files", "--others", "--exclude-standard", "-z"])
    candidates = []
    seen = set()
    for rel in [*tracked, *untracked]:
        if rel in seen or is_always_skipped_rel_path(rel):
            continue
        seen.add(rel)
        candidates.append(rel)
    ignored = gitignored_rel_paths(Path(root), candidates)
    kept: List[str] = []
    for rel in candidates:
        if rel in ignored:
            continue
        confined = resolve_under_root(Path(root), rel)
        if confined is None:
            continue
        if confined.is_file() or confined.is_symlink():
            kept.append(rel)
    return kept


def _count_text_lines(path: Path) -> int:
    """Return a text line count, or 0 for binary/unreadable files."""
    try:
        data = path.read_bytes()
    except OSError:
        return 0
    if b"\0" in data[:8192]:
        return 0
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = data.decode("latin-1")
        except Exception:  # noqa: BLE001
            return 0
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _is_binary_file(path: Path) -> bool:
    """Return True when *path* looks binary."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return b"\0" in data[:8192]


def checkpoint(
    project_root: PathLike,
    *,
    pin: bool = False,
    label: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or reuse a shadow checkpoint of *project_root*.

    Args:
        project_root: Repository path to snapshot.
        pin: When True, keep the returned hash across cleanup.
        label: Optional label stored in snapshot metadata.

    Returns:
        Mapping with ``hash``, ``created``, and ``pinned``.
    """
    root = _root_str(project_root)
    git_ops.init_shadow_repo(root)
    git_ops.stage_worktree_for_snapshot(root)

    head = _shadow_head(root)
    cached = git_ops.run_shadow_cmd(
        ["diff", "--cached", "--quiet"],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=root,
    )
    created = True
    commit_hash = head or ""
    if head and cached.returncode == 0:
        created = False
    else:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S%f")[:-3]
        branch = git_ops.get_current_branch(root)
        repo_name = os.path.basename(root)
        repo_hash = hashlib.md5(root.encode()).hexdigest()[:8]
        message = f"Checkpoint: {timestamp}\n\nBranch: {branch}\nRepo: {repo_name}\nHash: {repo_hash}"
        if label:
            message += f"\nLabel: {label}"
        commit_args = ["commit", "-m", message]
        if not head:
            # Empty repositories still need a handle for later restore/diff.
            indexed = git_ops.run_shadow_cmd(
                ["diff", "--cached", "--quiet"],
                capture_output=True,
                check=False,
                quiet=True,
                project_root=root,
            )
            if indexed.returncode == 0:
                commit_args = ["commit", "--allow-empty", "-m", message]
        result = git_ops.run_shadow_cmd(
            commit_args,
            capture_output=True,
            check=False,
            quiet=True,
            project_root=root,
        )
        output = f"{result.stdout or ''}\n{result.stderr or ''}"
        if result.returncode != 0 and "nothing to commit" not in output:
            raise RuntimeError(f"Failed to create checkpoint: {output.strip()}")
        commit_hash = _shadow_head(root) or ""
        if not commit_hash:
            raise RuntimeError("Checkpoint commit did not produce a hash")
        git_ops.set_snapshot_metadata(
            commit_hash,
            {
                "favorite": False,
                "notes": label or "",
                "renamed": label,
                "deleted": False,
                "pinned": False,
            },
            project_root=root,
        )

    pinned = _is_pinned(root, commit_hash)
    if pin:
        if not pinned:
            pin_checkpoint(root, commit_hash)
        pinned = True
    return {"hash": commit_hash, "created": created, "pinned": pinned}


def pin_checkpoint(project_root: PathLike, commit_hash: str) -> None:
    """Pin *commit_hash* so cleanup keeps the snapshot reachable.

    Args:
        project_root: Repository path that owns the shadow snapshot.
        commit_hash: Snapshot hash to pin.
    """
    root = _root_str(project_root)
    git_ops.init_shadow_repo(root)
    resolved = _resolve_commit(root, commit_hash)
    tag_name = _pin_tag(resolved)
    tagged = git_ops.run_shadow_cmd(
        ["rev-parse", "--verify", f"refs/tags/{tag_name}"],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=root,
    )
    meta = git_ops.get_snapshot_metadata(resolved, project_root=root)
    already_pinned = bool(meta.get("pinned")) and tagged.returncode == 0
    if already_pinned:
        return
    meta["pinned"] = True
    git_ops.set_snapshot_metadata(resolved, meta, project_root=root)
    if tagged.returncode != 0:
        git_ops.create_tag(tag_name, resolved, project_root=root)


def unpin_checkpoint(project_root: PathLike, commit_hash: str) -> None:
    """Remove the pin from *commit_hash*.

    Args:
        project_root: Repository path that owns the shadow snapshot.
        commit_hash: Snapshot hash to unpin.
    """
    root = _root_str(project_root)
    git_ops.init_shadow_repo(root)
    resolved = _resolve_commit(root, commit_hash)
    meta = git_ops.get_snapshot_metadata(resolved, project_root=root)
    meta["pinned"] = False
    git_ops.set_snapshot_metadata(resolved, meta, project_root=root)
    git_ops.delete_tag(_pin_tag(resolved), project_root=root)


def restore_checkpoint(project_root: PathLike, commit_hash: str) -> None:
    """Restore *project_root* to *commit_hash* without rewriting main history.

    Extra capturable files created after the snapshot are deleted, then git
    restores snapshot contents into the work tree.

    Args:
        project_root: Repository path to restore.
        commit_hash: Snapshot hash to restore.
    """
    root = _root_str(project_root)
    git_ops.init_shadow_repo(root)
    resolved = _resolve_commit(root, commit_hash)
    snap_files = set(snapshot_files(root, resolved))
    current_files = capturable_worktree_files(root)

    for rel in sorted(set(current_files) - snap_files):
        confined = resolve_under_root(Path(root), rel)
        if confined is None:
            continue
        if confined.is_symlink() or confined.is_file():
            confined.unlink()

    restore = git_ops.run_shadow_cmd(
        ["restore", f"--source={resolved}", "--worktree", "--", "."],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=root,
    )
    if restore.returncode != 0:
        checkout = git_ops.run_shadow_cmd(
            ["checkout", resolved, "--", "."],
            capture_output=True,
            check=False,
            quiet=True,
            project_root=root,
        )
        if checkout.returncode != 0:
            detail = (checkout.stderr or restore.stderr or "").strip()
            raise RuntimeError(f"Failed to restore checkpoint {resolved}: {detail}")


def _extra_untracked_files(project_root: str, commit_hash: str) -> List[str]:
    """Return capturable files present now but absent from *commit_hash*."""
    snap_files = set(snapshot_files(project_root, commit_hash))
    extras = []
    for rel in capturable_worktree_files(project_root):
        if rel not in snap_files:
            extras.append(rel)
    return extras


def diff_checkpoint(project_root: PathLike, commit_hash: str) -> str:
    """Return a diff of the work tree versus *commit_hash*.

    Untracked files created after the snapshot are appended because plain
    ``git diff`` does not show them.

    Args:
        project_root: Repository path to compare.
        commit_hash: Snapshot hash to diff against.
    """
    root = _root_str(project_root)
    git_ops.init_shadow_repo(root)
    resolved = _resolve_commit(root, commit_hash)
    result = git_ops.run_shadow_cmd(
        ["diff", resolved],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=root,
    )
    chunks = [(result.stdout or "").rstrip()]
    for rel in _extra_untracked_files(root, resolved):
        confined = resolve_under_root(Path(root), rel)
        if confined is None or not confined.is_file():
            continue
        chunks.append(f"diff --git a/{rel} b/{rel}")
        chunks.append("--- /dev/null")
        chunks.append(f"+++ b/{rel}")
        if _is_binary_file(confined):
            chunks.append("(binary file changed)")
            continue
        try:
            text = confined.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            chunks.append("(binary file changed)")
            continue
        for line in text.splitlines():
            chunks.append(f"+{line}")
    body = "\n".join(chunk for chunk in chunks if chunk)
    return body + ("\n" if body else "")


def change_stats_checkpoint(project_root: PathLike, commit_hash: str) -> List[Dict[str, Any]]:
    """Return numstat-like rows for changes since *commit_hash*.

    Args:
        project_root: Repository path to compare.
        commit_hash: Snapshot hash to diff against.
    """
    root = _root_str(project_root)
    git_ops.init_shadow_repo(root)
    resolved = _resolve_commit(root, commit_hash)
    result = git_ops.run_shadow_cmd(
        ["diff", "--numstat", resolved],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=root,
    )
    rows: List[Dict[str, Any]] = []
    seen = set()
    for line in (result.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added_raw, removed_raw, path = parts[0], parts[1], parts[2]
        rel = git_ops.normalize_rel_path(path)
        if not rel:
            continue
        try:
            added = 0 if added_raw == "-" else int(added_raw)
        except ValueError:
            added = 0
        try:
            removed = 0 if removed_raw == "-" else int(removed_raw)
        except ValueError:
            removed = 0
        rows.append({"path": rel, "added": added, "removed": removed})
        seen.add(rel)

    for rel in _extra_untracked_files(root, resolved):
        if rel in seen:
            continue
        confined = resolve_under_root(Path(root), rel)
        added = 0
        if confined is not None and confined.is_file() and not _is_binary_file(confined):
            added = _count_text_lines(confined)
        rows.append({"path": rel, "added": added, "removed": 0})
    rows.sort(key=lambda row: str(row["path"]))
    return rows
