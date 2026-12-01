"""Decide whether a pull request's diff needs the real-Docker E2E matrix.

Usage: e2e_scope.py <base-sha> <head-sha>

Prints `run=true` or `run=false` on the last stdout line (the workflow appends
it to `$GITHUB_OUTPUT`), with the reason on the lines above.

E2E runs only on application logic (`src/`), the E2E suite itself
(`tests/e2e/`), or a real dependency change. A release bump rewrites the
project's own version in `pyproject.toml`, `uv.lock` and the package
`__init__.py` without changing any logic or anything that gets installed, so
those three files are compared with that version removed (the two TOML files
PARSED, not by file presence). Every other change to them still runs the
matrix. Any error (git, TOML parse) answers `run=true`, because the E2E contexts
are required checks and an unneeded run is always safe.
"""

from __future__ import annotations

import re
import subprocess
import sys

import tomllib

LOGIC_PATHS = re.compile(r"^(src/|tests/e2e/)")
VERSION_FILE = "src/caffeinated_whale_cli/__init__.py"
VERSION_LINE = re.compile(r'^__version__ = "[^"]*"$', re.MULTILINE)

# pyproject tables that only configure formatters, linters, the type checker and
# coverage reporting; they change nothing that is installed or exercised by E2E.
INERT_TOOL_TABLES = ("black", "ruff", "mypy", "coverage")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _text_at(rev: str, path: str) -> str | None:
    try:
        return _git("show", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return None  # file absent on this side


def _toml_at(rev: str, path: str) -> dict | None:
    text = _text_at(rev, path)
    return None if text is None else tomllib.loads(text)


def _version_file_view(rev: str) -> str | None:
    text = _text_at(rev, VERSION_FILE)
    return None if text is None else VERSION_LINE.sub("", text)


def _pyproject_view(doc: dict | None) -> dict | None:
    if doc is None:
        return None
    project = {k: v for k, v in doc.get("project", {}).items() if k != "version"}
    tool = {k: v for k, v in doc.get("tool", {}).items() if k not in INERT_TOOL_TABLES}
    return {**doc, "project": project, "tool": tool}


def _lock_view(doc: dict | None) -> dict | None:
    if doc is None:
        return None
    packages = []
    for pkg in doc.get("package", []):
        source = pkg.get("source", {})
        # The project's own entry (editable/virtual source) carries its version.
        if "editable" in source or "virtual" in source:
            pkg = {k: v for k, v in pkg.items() if k != "version"}
        packages.append(pkg)
    return {**doc, "package": packages}


VIEWS = {"pyproject.toml": _pyproject_view, "uv.lock": _lock_view}


def decide(base: str, head: str) -> tuple[bool, str]:
    merge_base = _git("merge-base", base, head).strip()
    changed = [f for f in _git("diff", "--name-only", f"{merge_base}..{head}").splitlines() if f]
    logic = [f for f in changed if LOGIC_PATHS.match(f)]
    if VERSION_FILE in logic and _version_file_view(merge_base) == _version_file_view(head):
        logic.remove(VERSION_FILE)
    if logic:
        return True, f"logic change: {', '.join(logic)}"
    for path, view in VIEWS.items():
        if path in changed and view(_toml_at(merge_base, path)) != view(_toml_at(head, path)):
            return True, f"dependency change in {path}"
    touched = [p for p in (*VIEWS, VERSION_FILE) if p in changed]
    if touched:
        return False, f"version-only or tooling-only change in {', '.join(touched)}"
    return False, "no logic or dependency change"


def main(argv: list[str]) -> int:
    try:
        run, reason = decide(argv[1], argv[2])
    except Exception as exc:  # noqa: BLE001 - fail safe toward running the matrix
        run, reason = True, f"scope check failed ({exc!r}); running the matrix (fail-safe)"
    print(reason)
    print(f"run={'true' if run else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
