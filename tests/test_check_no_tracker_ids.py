"""The tracker-ID check fails loudly rather than passing silently.

The check's whole value is in CI, where nothing is staged, so it reads
``--base REF...HEAD``. An empty diff is how it spells "nothing to reject", and a
failing ``git diff`` also yields an empty diff, so ignoring git's exit code turns
every git failure into a pass. A base absent from the clone, which is what a
shallow checkout produces, is exactly that case: it exits 128 and the check used
to report success over a branch that adds an ID."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_no_tracker_ids.py"
_ABSENT = "0" * 40


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with a clean base commit and a branch on top of it."""
    _git(tmp_path, "init", "-q", "-b", "base")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "CHANGELOG.md").write_text("nothing to see\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "checkout", "-qb", "feature")
    return tmp_path


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def _add_line(repo: Path, line: str, *, commit: bool) -> None:
    path = repo / "CHANGELOG.md"
    path.write_text(path.read_text() + line + "\n")
    _git(repo, "add", "CHANGELOG.md")
    if commit:
        _git(repo, "commit", "-qm", "change")


def test_a_branch_adding_an_id_is_rejected(repo: Path) -> None:
    _add_line(repo, "- fixed in DESIM-3on", commit=True)
    assert _run(repo, "--base", "base").returncode == 1


def test_a_clean_branch_is_accepted(repo: Path) -> None:
    _add_line(repo, "- fixed the thing", commit=True)
    assert _run(repo, "--base", "base").returncode == 0


def test_a_base_absent_from_the_clone_fails_rather_than_passing(repo: Path) -> None:
    """The defect this guards. git exits 128, the diff is empty, and without the
    exit-code check the planted ID below is reported as clean."""
    _add_line(repo, "- fixed in DESIM-3on", commit=True)
    result = _run(repo, "--base", _ABSENT)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "git diff failed" in result.stderr


def test_the_staged_diff_is_what_the_hook_reads(repo: Path) -> None:
    """With no --base it reads the index, which is what pre-commit wants."""
    _add_line(repo, "- fixed in DESIM-3on", commit=False)
    assert _run(repo).returncode == 1


def test_an_id_already_in_the_file_is_grandfathered(repo: Path) -> None:
    """Only added lines are checked, so editing a file that already names one for
    an unrelated reason stays possible."""
    _git(repo, "checkout", "-q", "base")
    path = repo / "CHANGELOG.md"
    path.write_text("- an old note about DESIM-3on\n")
    _git(repo, "add", "CHANGELOG.md")
    _git(repo, "commit", "-qm", "grandfathered")
    _git(repo, "checkout", "-q", "-B", "feature")
    _add_line(repo, "- an unrelated edit", commit=True)
    assert _run(repo, "--base", "base").returncode == 0
