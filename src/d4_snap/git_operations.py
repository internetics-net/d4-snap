"""Git operations module - low-level git commands and shadow repository management.

Module-Level Functions:
    - atomic_write_file(file_path: str, content: Any) -> None
    - cleanup_old_snapshots() -> None
    - cleanup_very_old_snapshots(days: int) -> None
    - create_tag(tag_name: str, commit_hash: str) -> None
    - delete_tag(tag_name: str) -> None
    - extract_file_from_snapshot(commit_hash: str, file_path: str, work_tree: str) -> bool
    - extract_snapshot_archive(commit_hash: str, work_tree: str) -> bool
    - get_commit_files(commit_hash: str, project_root: Optional[str]) -> List[str]
    - get_current_branch(project_root: Optional[str]) -> str
    - get_repo_root(project_root: Optional[str]) -> str
    - get_shadow_current_branch(project_root: Optional[str]) -> Optional[str]
    - get_shadow_repo_path(project_root: Optional[str]) -> Tuple[str, str]
    - get_snapshot_metadata(commit_hash: str, project_root: Optional[str]) -> Dict[str, Any]
    - init_shadow_repo(project_root: Optional[str]) -> str
    - normalize_rel_path(rel_path: str) -> str
    - run_cmd(cmd: List[str], check: bool, capture_output: bool, quiet: bool, binary: bool, cwd: Optional[str]) -> subprocess.CompletedProcess
    - run_shadow_cmd(args: List[str], capture_output: bool, check: bool, quiet: bool, binary: bool, project_root: Optional[str]) -> subprocess.CompletedProcess
    - safe_extract_tar(tar: tarfile.TarFile, path: str) -> None
    - set_snapshot_metadata(commit_hash: str, metadata: Dict[str, Any], project_root: Optional[str]) -> None
    - show_diff(commit_hash: str, path: Optional[str]) -> None
    - stage_worktree_for_snapshot(project_root: Optional[str]) -> None

GitOperations Class Methods:
    - __init__(checkpoint_dir: Optional[Path]) -> None
    - add_remote(repo_name: str, remote_path: str) -> bool
    - create_shadow_branch(branch_name: str) -> bool
    - get_current_branch() -> Optional[str]
    - get_repo_hash() -> Optional[str]
    - get_repo_name() -> Optional[str]
    - init_bare_repo(repo_name: str) -> bool
    - push_to_shadow(branch: str) -> bool

"""

import os
import subprocess
import hashlib
import json
import sys
import tarfile
import io
import tempfile
from pathlib import Path
from typing import Dict, Any, Tuple, Optional, List

from .path_safety import is_safe_relative_path, is_within_directory, resolve_under_root

# --- Shadow Git Checkpoints Config ---
# All snapshots live under ~/.d4/d4_snap/<repo-name>-<hash>/
CHECKPOINT_DIR = Path.home() / ".d4" / "d4_snap"


def _as_cwd(project_root: Optional[str]) -> Optional[str]:
    """Return a subprocess cwd string, or None to keep the process cwd."""
    if project_root is None:
        return None
    text = str(project_root).strip()
    return text or None


def run_cmd(
    cmd: List[str],
    check: bool = True,
    capture_output: bool = False,
    quiet: bool = False,
    binary: bool = False,
    cwd: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """Execute a command.

    Args:
        cmd: Command and arguments to execute.
        check: Whether to raise when the command exits with a nonzero status.
        capture_output: Whether to capture standard output and standard error.
        quiet: Whether to suppress command and failure messages.
        binary: Whether to preserve output as bytes.
        cwd: Optional working directory. Defaults to the process cwd.

    Returns:
        Completed command result.

    Raises:
        subprocess.CalledProcessError: If check is True and the command exits
            with a nonzero status.
    """
    if not quiet:
        print(f"\n> {' '.join(cmd)}")

    result = None
    try:
        run_kwargs: Dict[str, Any] = {
            "text": not binary,
            "capture_output": capture_output,
        }
        resolved_cwd = _as_cwd(cwd)
        if resolved_cwd is not None:
            run_kwargs["cwd"] = resolved_cwd
        result = subprocess.run(cmd, **run_kwargs)
        if check and result.returncode != 0:
            if not quiet:
                print(f"Command failed: {' '.join(cmd)}", file=sys.stderr)
                if capture_output:
                    stderr = result.stderr
                    if stderr:
                        if isinstance(stderr, bytes):
                            stderr = stderr.decode("utf-8", errors="replace")
                        if stderr:
                            print(stderr, file=sys.stderr)
            # Raise CalledProcessError as expected by the test
            raise subprocess.CalledProcessError(result.returncode, cmd, output=result.stdout, stderr=result.stderr)
        return result
    except Exception:
        # Ensure proper cleanup if result was created
        if result is not None and hasattr(result, "stdout") and isinstance(result.stdout, bytes):
            # Clean up any binary data if needed
            pass
        raise


def get_current_branch(project_root: Optional[str] = None) -> str:
    """Get the current git branch name.

    Args:
        project_root: Optional repository path. Defaults to the process cwd.
    """
    res = run_cmd(
        ["git", "branch", "--show-current"],
        capture_output=True,
        check=False,
        quiet=True,
        cwd=project_root,
    )
    return res.stdout.strip()


def get_repo_root(project_root: Optional[str] = None) -> str:
    """Get the root directory of the current git repository.

    Args:
        project_root: Optional repository path. Defaults to the process cwd.
    """
    res = run_cmd(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=False,
        quiet=True,
        cwd=project_root,
    )
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    if project_root:
        return str(Path(project_root).resolve())
    return os.getcwd()


def safe_extract_tar(tar: tarfile.TarFile, path: str) -> None:
    """Extract a tar archive without allowing members to escape the target path.

    Args:
        tar: Open tar archive to extract.
        path: Destination directory.

    Raises:
        RuntimeError: If an archive member or symlink target is outside path.
    """
    base = Path(path).resolve()

    for member in tar.getmembers():
        member_path = (base / member.name).resolve()
        if not is_within_directory(member_path, base):
            raise RuntimeError(f"Path traversal detected in tar: {member.name}")

        if member.islnk() or member.issym():
            link_target = Path(member.linkname)
            if link_target.is_absolute():
                target_path = link_target.resolve()
            else:
                target_path = (member_path.parent / member.linkname).resolve()
            if not is_within_directory(target_path, base):
                raise RuntimeError(f"Symlink escape detected in tar: {member.name} -> {member.linkname}")

    tar.extractall(path=path)


def atomic_write_file(file_path: str, content: Any) -> None:
    """Atomically write text or bytes to a file.

    Args:
        file_path: Destination file path.
        content: Text or binary content to write.

    Raises:
        TypeError: If content is neither str nor bytes.
    """
    os.makedirs(os.path.dirname(file_path) or ".", exist_ok=True)

    dir_path = os.path.dirname(file_path) or "."

    if not isinstance(content, (str, bytes)):
        raise TypeError(f"Content must be str or bytes, got {type(content)}")

    with tempfile.NamedTemporaryFile(dir=dir_path, delete=False, mode="wb") as tmp:
        if isinstance(content, str):
            tmp.write(content.encode("utf-8"))
        else:
            tmp.write(content)
        tmp_name = tmp.name

    try:
        os.replace(tmp_name, file_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def get_shadow_repo_path(project_root: Optional[str] = None) -> Tuple[str, str]:
    """Get the shadow repository path and work tree path.

    Args:
        project_root: Optional repository path. Defaults to the process cwd.
    """
    repo_root = get_repo_root(project_root)
    repo_hash = hashlib.md5(repo_root.encode()).hexdigest()[:12]
    repo_name = os.path.basename(repo_root)
    shadow_path = CHECKPOINT_DIR / f"{repo_name}-{repo_hash}"
    return str(shadow_path), repo_root


def init_shadow_repo(project_root: Optional[str] = None) -> str:
    """Initialize the shadow repository if it doesn't exist.

    Args:
        project_root: Optional repository path. Defaults to the process cwd.
    """
    shadow_path, work_tree = get_shadow_repo_path(project_root)
    if not os.path.exists(shadow_path):
        os.makedirs(shadow_path, exist_ok=True)
        run_cmd(["git", "init", "--bare", shadow_path], quiet=True)
        run_shadow_cmd(
            ["config", "notes.rewriteRef", "refs/notes/commits"],
            quiet=True,
            project_root=work_tree,
        )
    return shadow_path


def run_shadow_cmd(
    args: List[str],
    capture_output: bool = False,
    check: bool = True,
    quiet: bool = False,
    binary: bool = False,
    project_root: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """Execute a git command in the shadow repository.

    Args:
        args: Git arguments after ``--git-dir`` / ``--work-tree``.
        capture_output: Whether to capture standard output and standard error.
        check: Whether to raise when the command exits with a nonzero status.
        quiet: Whether to suppress command and failure messages.
        binary: Whether to preserve output as bytes.
        project_root: Optional repository path. Defaults to the process cwd.
    """
    shadow_path, work_tree = get_shadow_repo_path(project_root)
    cmd = ["git", f"--git-dir={shadow_path}", f"--work-tree={work_tree}"] + args
    return run_cmd(
        cmd,
        capture_output=capture_output,
        check=check,
        quiet=quiet,
        binary=binary,
        cwd=work_tree,
    )


def stage_worktree_for_snapshot(project_root: Optional[str] = None) -> None:
    """Stage working-tree changes for a snapshot, respecting .gitignore.

    Args:
        project_root: Optional repository path. Defaults to the process cwd.
    """
    from .git_paths import gitignored_rel_paths

    _, work_tree = get_shadow_repo_path(project_root)
    resolved_root = Path(work_tree).resolve()

    run_shadow_cmd(
        ["add", "-A", "--ignore-errors", "--", "."],
        quiet=True,
        check=False,
        project_root=work_tree,
    )

    to_unstage: list[str] = []

    ignored_tracked = run_shadow_cmd(
        ["ls-files", "-ci", "--exclude-standard"],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=work_tree,
    )
    if ignored_tracked.returncode == 0 and ignored_tracked.stdout.strip():
        to_unstage.extend(normalize_rel_path(line) for line in ignored_tracked.stdout.splitlines() if line.strip())

    indexed = run_shadow_cmd(
        ["ls-files"],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=work_tree,
    )
    if indexed.returncode == 0 and indexed.stdout.strip():
        indexed_paths = [normalize_rel_path(line) for line in indexed.stdout.splitlines() if line.strip()]
        ignored_indexed = gitignored_rel_paths(resolved_root, indexed_paths)
        to_unstage.extend(p for p in indexed_paths if p in ignored_indexed)

    unique = sorted(set(to_unstage))
    if unique:
        chunk_size = 200
        for start in range(0, len(unique), chunk_size):
            run_shadow_cmd(
                ["reset", "--", *unique[start : start + chunk_size]],
                quiet=True,
                check=False,
                project_root=work_tree,
            )


def normalize_rel_path(rel_path: str) -> str:
    """Normalize path separators and remove leading and trailing slashes."""
    return rel_path.replace("\\", "/").strip("/")


def get_snapshot_metadata(commit_hash: str, project_root: Optional[str] = None) -> Dict[str, Any]:
    """Get metadata for a snapshot.

    Args:
        commit_hash: Shadow snapshot commit.
        project_root: Optional repository path. Defaults to the process cwd.
    """
    res = run_shadow_cmd(
        ["notes", "show", commit_hash],
        check=False,
        capture_output=True,
        quiet=True,
        project_root=project_root,
    )
    if res.returncode == 0 and res.stdout.strip():
        try:
            return json.loads(res.stdout.strip())
        except json.JSONDecodeError:
            pass
    return {
        "favorite": False,
        "notes": "",
        "renamed": None,
        "deleted": False,
        "pinned": False,
    }


def set_snapshot_metadata(
    commit_hash: str,
    metadata: Dict[str, Any],
    project_root: Optional[str] = None,
) -> None:
    """Set metadata for a snapshot.

    Args:
        commit_hash: Shadow snapshot commit.
        metadata: JSON-serializable metadata mapping.
        project_root: Optional repository path. Defaults to the process cwd.
    """
    meta_str = json.dumps(metadata)
    run_shadow_cmd(
        ["notes", "add", "-f", "-m", meta_str, commit_hash],
        capture_output=True,
        quiet=True,
        project_root=project_root,
    )


def create_tag(tag_name: str, commit_hash: str, project_root: Optional[str] = None) -> None:
    """Create a git tag.

    Args:
        tag_name: Tag name in the shadow repository.
        commit_hash: Shadow snapshot commit.
        project_root: Optional repository path. Defaults to the process cwd.
    """
    run_shadow_cmd(
        ["tag", tag_name, commit_hash],
        check=False,
        capture_output=True,
        quiet=True,
        project_root=project_root,
    )


def delete_tag(tag_name: str, project_root: Optional[str] = None) -> None:
    """Delete a git tag.

    Args:
        tag_name: Tag name in the shadow repository.
        project_root: Optional repository path. Defaults to the process cwd.
    """
    run_shadow_cmd(
        ["tag", "-d", tag_name],
        check=False,
        capture_output=True,
        quiet=True,
        project_root=project_root,
    )


def get_commit_files(commit_hash: str, project_root: Optional[str] = None) -> List[str]:
    """Get list of files in a commit.

    Args:
        commit_hash: Shadow snapshot commit.
        project_root: Optional repository path. Defaults to the process cwd.
    """
    ls_result = run_shadow_cmd(
        ["ls-tree", "-r", "--name-only", commit_hash],
        capture_output=True,
        check=False,
        quiet=True,
        project_root=project_root,
    )
    if ls_result.returncode == 0:
        return ls_result.stdout.strip().split("\n")
    return []


def extract_snapshot_archive(commit_hash: str, work_tree: str) -> bool:
    """Extract a snapshot archive into a work tree.

    Args:
        commit_hash: Snapshot commit to extract.
        work_tree: Destination work-tree path.

    Returns:
        True if the archive is retrieved and extracted safely; otherwise, False.
    """
    result = run_shadow_cmd(
        ["archive", "--format=tar", commit_hash],
        capture_output=True,
        check=False,
        quiet=True,
        binary=True,
    )

    if result.returncode == 0 and result.stdout:
        tar_data = result.stdout
        if not tar_data:
            return False

        try:
            with tarfile.open(fileobj=io.BytesIO(tar_data), mode="r:*") as tar:
                safe_extract_tar(tar, work_tree)
            return True
        except (tarfile.TarError, RuntimeError):
            return False
    return False


def extract_file_from_snapshot(commit_hash: str, file_path: str, work_tree: str) -> bool:
    """Extract a snapshot file into a work tree.

    Args:
        commit_hash: Snapshot commit containing the file.
        file_path: Relative path of the file in the snapshot.
        work_tree: Destination work-tree path.

    Returns:
        True if the file is retrieved and written successfully; otherwise, False.
    """
    resolved = resolve_under_root(Path(work_tree), file_path)
    if resolved is None:
        return False

    safe_path = resolved.relative_to(Path(work_tree).resolve()).as_posix()
    result = run_shadow_cmd(
        ["show", f"{commit_hash}:{safe_path}"],
        capture_output=True,
        check=False,
        quiet=True,
        binary=True,
    )

    if result.returncode == 0:
        content = result.stdout
        if content is None:
            return False

        try:
            atomic_write_file(str(resolved), content)
            return True
        except (OSError, TypeError):
            return False
    return False


def show_diff(commit_hash: str, path: Optional[str] = None) -> None:
    """Show the diff between a snapshot and the current working directory.

    Args:
        commit_hash: Snapshot commit to compare.
        path: Optional relative path to limit the diff. Unsafe paths are ignored.
    """
    if path:
        if not is_safe_relative_path(path):
            return
        run_shadow_cmd(["diff", commit_hash, "--", path], check=False, quiet=False)
    else:
        run_shadow_cmd(["diff", commit_hash], check=False, quiet=False)


def get_shadow_current_branch(project_root: Optional[str] = None) -> Optional[str]:
    """Get the current branch from the shadow repository.

    Args:
        project_root: Optional repository path. Defaults to the process cwd.
    """
    try:
        result = run_shadow_cmd(
            ["rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            quiet=True,
            check=False,
            project_root=project_root,
        )
        if result.returncode == 0:
            return result.stdout.strip()
        return None
    except (OSError, subprocess.SubprocessError):
        return None


def cleanup_old_snapshots(project_root: Optional[str] = None) -> None:
    """Cleanup snapshots older than 30 days (except favorites).

    Args:
        project_root: Optional repository path. Defaults to the process cwd.
    """
    # Get current branch from shadow repository instead of main repo
    try:
        current_branch = get_shadow_current_branch(project_root)
        if not current_branch:
            current_branch = "master"  # fallback
    except (OSError, subprocess.SubprocessError):
        current_branch = "master"  # fallback

    ref_name = f"refs/heads/{current_branch}"
    try:
        run_shadow_cmd(
            ["reflog", "expire", "--expire=30.days", ref_name],
            quiet=True,
            project_root=project_root,
        )
    except subprocess.CalledProcessError:
        # Reflog might not exist, which is fine for new repositories
        pass

    try:
        run_shadow_cmd(["gc", "--prune=30.days"], quiet=True, project_root=project_root)
    except subprocess.CalledProcessError:
        # GC might fail if there's nothing to clean up
        pass


def cleanup_very_old_snapshots(days: int = 90, project_root: Optional[str] = None) -> None:
    """Clean up snapshots older than the specified number of days.

    Args:
        days: Positive retention period in days. Defaults to 90.
        project_root: Optional repository path. Defaults to the process cwd.

    Raises:
        ValueError: If days is not a positive integer.
    """
    # Validate days parameter
    if not isinstance(days, int) or days <= 0:
        raise ValueError(f"Invalid cleanup days: {days}. Must be a positive integer.")

    # Get current branch from shadow repository instead of main repo
    try:
        current_branch = get_shadow_current_branch(project_root)
        if not current_branch:
            current_branch = "master"  # fallback
    except (OSError, subprocess.SubprocessError):
        current_branch = "master"  # fallback

    ref_name = f"refs/heads/{current_branch}"
    try:
        run_shadow_cmd(
            ["reflog", "expire", f"--expire={days}.days", ref_name],
            quiet=True,
            project_root=project_root,
        )
    except subprocess.CalledProcessError:
        # Reflog might not exist, which is fine for new repositories
        pass

    try:
        run_shadow_cmd(
            ["gc", f"--prune={days}.days"],
            quiet=True,
            project_root=project_root,
        )
    except subprocess.CalledProcessError:
        # GC might fail if there's nothing to clean up
        pass


class GitOperations:
    """Git operations class providing a high-level interface to git operations."""

    def __init__(self, checkpoint_dir: Optional[Path] = None):
        """Initialize GitOperations with optional checkpoint directory."""
        # Use the provided checkpoint_dir or fall back to the default
        self.checkpoint_dir = checkpoint_dir if checkpoint_dir is not None else CHECKPOINT_DIR

    def get_repo_name(self) -> Optional[str]:
        """Get the repository name from current directory."""
        try:
            result = run_cmd(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True,
                check=False,
                quiet=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                return os.path.basename(result.stdout.strip())
            return None
        except (OSError, subprocess.SubprocessError):
            return None

    def get_repo_hash(self) -> Optional[str]:
        """Get a short hash for the repository."""
        try:
            result = run_cmd(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True,
                check=False,
                quiet=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                repo_root = result.stdout.strip()
                return hashlib.md5(repo_root.encode()).hexdigest()[:8]
            return None
        except (OSError, subprocess.SubprocessError):
            return None

    def init_bare_repo(self, repo_name: str) -> bool:
        """Initialize a bare repository."""
        try:
            bare_repo_path = self.checkpoint_dir / repo_name
            result = run_cmd(["git", "init", "--bare", str(bare_repo_path)], quiet=True)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def add_remote(self, repo_name: str, remote_path: str) -> bool:
        """Add a remote repository."""
        try:
            result = run_cmd(["git", "remote", "add", "shadow", remote_path], quiet=True)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def push_to_shadow(self, branch: str = "main") -> bool:
        """Push current branch to shadow repository."""
        try:
            result = run_cmd(["git", "push", "shadow", branch], quiet=True)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def create_shadow_branch(self, branch_name: str) -> bool:
        """Create a new branch for shadow operations."""
        try:
            result = run_cmd(["git", "checkout", "-b", branch_name], quiet=True)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def get_current_branch(self) -> Optional[str]:
        """Get the current git branch name."""
        try:
            result = run_cmd(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                quiet=True,
                check=False,
            )
            if result.returncode == 0:
                return result.stdout.strip()
            return None
        except (OSError, subprocess.SubprocessError):
            return None
