"""The E2E scope decision (`.github/scripts/e2e_scope.py`, run by e2e.yml).

The E2E matrix is required on develop and takes many minutes per leg, so it
must run on application logic or a real dependency change and skip everything
else. It used to run on ANY pyproject.toml/uv.lock change, so every release
bump (which only rewrites the project's own version in both, and `__version__`
in src) paid for the full matrix. Each test builds a throwaway git repo with a base commit and one change.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "e2e_scope.py"

PYPROJECT = """\
[project]
name = "caffeinated-whale-cli"
version = "{version}"
dependencies = [{deps}]

[tool.ruff]
line-length = {line_length}
"""

LOCK = """\
version = 1

[[package]]
name = "caffeinated-whale-cli"
version = "{version}"
source = {{ editable = "." }}
dependencies = [{{ name = "docker" }}]

[[package]]
name = "docker"
version = "{docker}"
source = {{ registry = "https://pypi.org/simple" }}
"""


def _write(root: Path, version="1.0.0", deps='"docker>=7"', docker="7.1.0", line_length=100):
    (root / "pyproject.toml").write_text(
        PYPROJECT.format(version=version, deps=deps, line_length=line_length)
    )
    (root / "uv.lock").write_text(LOCK.format(version=version, docker=docker))
    pkg = root / "src" / "caffeinated_whale_cli"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n')


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _write(tmp_path)
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "README.md").write_text("hi\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _decide(root: Path) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "change", "--allow-empty")
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "HEAD~1", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.strip().splitlines()[-1]


def test_version_only_bump_skips(repo: Path):
    _write(repo, version="1.1.0")
    (repo / "CHANGELOG.md").write_text("## 1.1.0\n")
    assert _decide(repo) == "run=false"


def test_version_file_with_new_code_runs(repo: Path):
    _write(repo, version="1.1.0")
    init = repo / "src" / "caffeinated_whale_cli" / "__init__.py"
    init.write_text(init.read_text() + "import os\n")
    assert _decide(repo) == "run=true"


def test_pyproject_dependency_change_runs(repo: Path):
    _write(repo, version="1.1.0", deps='"docker>=7", "rich>=14"')
    assert _decide(repo) == "run=true"


def test_lock_dependency_change_runs(repo: Path):
    _write(repo, docker="7.2.0")
    assert _decide(repo) == "run=true"


def test_src_change_runs(repo: Path):
    (repo / "src" / "a.py").write_text("x = 2\n")
    assert _decide(repo) == "run=true"


def test_e2e_suite_change_runs(repo: Path):
    (repo / "tests" / "e2e").mkdir(parents=True)
    (repo / "tests" / "e2e" / "test_x.py").write_text("")
    assert _decide(repo) == "run=true"


def test_docs_only_skips(repo: Path):
    (repo / "README.md").write_text("changed\n")
    assert _decide(repo) == "run=false"


def test_lint_tool_config_only_skips(repo: Path):
    _write(repo, line_length=120)
    assert _decide(repo) == "run=false"


def test_unparseable_pyproject_fails_safe_to_run(repo: Path):
    (repo / "pyproject.toml").write_text("not [valid toml\n")
    assert _decide(repo) == "run=true"
