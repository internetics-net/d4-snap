"""Real-git tests for the programmatic checkpoint API."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from d4_snap.checkpoint import (
    change_stats_checkpoint,
    checkpoint,
    diff_checkpoint,
    restore_checkpoint,
)
from d4_snap.git_operations import cleanup_very_old_snapshots, get_shadow_repo_path


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create an isolated git repo and shadow store."""
    shadow_root = tmp_path / "shadow-store"
    shadow_root.mkdir()
    monkeypatch.setattr("d4_snap.git_operations.CHECKPOINT_DIR", shadow_root)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".venv/\n.ruff_cache/\n", encoding="utf-8")
    _git(repo, "add", "app.py", ".gitignore")
    _git(repo, "commit", "-m", "init")
    return repo


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_checkpoint_reuses_hash_when_tree_unchanged(git_repo: Path):
    """Reuse the existing hash when the work tree has not changed."""
    first = checkpoint(git_repo)
    second = checkpoint(git_repo)

    assert first["hash"]
    assert first["created"] is True
    assert second["hash"] == first["hash"]
    assert second["created"] is False


def test_exact_restore_removes_extra_file_and_keeps_prior_edits(git_repo: Path):
    """Restore snapshot content and delete files created after the checkpoint."""
    (git_repo / "app.py").write_text("def main():\n    return 2\n", encoding="utf-8")
    snap = checkpoint(git_repo)
    (git_repo / "app.py").write_text("def main():\n    return 9\n", encoding="utf-8")
    (git_repo / "extra.py").write_text("x = 1\n", encoding="utf-8")

    restore_checkpoint(git_repo, snap["hash"])

    assert "return 2" in (git_repo / "app.py").read_text(encoding="utf-8")
    assert not (git_repo / "extra.py").exists()


def test_restore_does_not_move_main_head(git_repo: Path):
    """Leave the main repository HEAD unchanged after restore."""
    start = _head(git_repo)
    snap = checkpoint(git_repo)
    (git_repo / "app.py").write_text("def main():\n    return 9\n", encoding="utf-8")

    restore_checkpoint(git_repo, snap["hash"])

    assert _head(git_repo) == start
    assert "return 1" in (git_repo / "app.py").read_text(encoding="utf-8")


def test_restore_leaves_ignored_cache_files(git_repo: Path):
    """Keep ignored cache and virtualenv files during exact restore."""
    snap = checkpoint(git_repo)
    cache_dir = git_repo / ".ruff_cache"
    cache_dir.mkdir()
    cache_file = cache_dir / "state"
    cache_file.write_text("keep-me\n", encoding="utf-8")
    venv_file = git_repo / ".venv" / "marker.txt"
    venv_file.parent.mkdir()
    venv_file.write_text("venv\n", encoding="utf-8")
    (git_repo / "extra.py").write_text("x = 1\n", encoding="utf-8")

    restore_checkpoint(git_repo, snap["hash"])

    assert cache_file.read_text(encoding="utf-8") == "keep-me\n"
    assert venv_file.read_text(encoding="utf-8") == "venv\n"
    assert not (git_repo / "extra.py").exists()


def test_diff_and_stats_include_new_untracked_file(git_repo: Path):
    """Include a new untracked file in checkpoint diff and change stats."""
    snap = checkpoint(git_repo)
    (git_repo / "extra.py").write_text("x = 1\n", encoding="utf-8")

    diff = diff_checkpoint(git_repo, snap["hash"])
    stats = change_stats_checkpoint(git_repo, snap["hash"])

    assert "extra.py" in diff
    assert "+x = 1" in diff
    extra_rows = [row for row in stats if row["path"] == "extra.py"]
    assert extra_rows == [{"path": "extra.py", "added": 1, "removed": 0}]


def test_checkpoint_api_uses_explicit_root_not_cwd(git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Honor an explicit project root even when cwd is a different directory."""
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)

    snap = checkpoint(git_repo)
    (git_repo / "app.py").write_text("def main():\n    return 9\n", encoding="utf-8")
    restore_checkpoint(git_repo, snap["hash"])

    assert Path.cwd() == other
    assert "return 1" in (git_repo / "app.py").read_text(encoding="utf-8")


def test_pinned_checkpoint_survives_cleanup(git_repo: Path):
    """Keep a pinned checkpoint tag after a cleanup call."""
    snap = checkpoint(git_repo, pin=True, label="workflow")
    assert snap["pinned"] is True

    cleanup_very_old_snapshots(1, project_root=str(git_repo))

    shadow_path, _ = get_shadow_repo_path(str(git_repo))
    tagged = subprocess.run(
        [
            "git",
            f"--git-dir={shadow_path}",
            "rev-parse",
            "--verify",
            f"refs/tags/pin-{snap['hash']}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tagged.returncode == 0
    restore_checkpoint(git_repo, snap["hash"])
    assert os.path.isdir(shadow_path)


def test_repin_unchanged_checkpoint_is_silent(git_repo: Path, capsys):
    """Re-pinning an unchanged tree must not leak git notes/tag stderr."""
    first = checkpoint(git_repo, pin=True, label="workflow")
    capsys.readouterr()
    second = checkpoint(git_repo, pin=True, label="workflow")
    captured = capsys.readouterr()
    combined = f"{captured.out}\n{captured.err}"
    assert second["hash"] == first["hash"]
    assert second["created"] is False
    assert second["pinned"] is True
    assert "already exists" not in combined
    assert "Overwriting existing notes" not in combined
    assert "fatal:" not in combined.lower()
