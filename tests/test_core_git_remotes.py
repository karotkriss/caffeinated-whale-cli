"""App git remotes: shown with credentials masked, inline credentials and unreachable
remotes flagged, and no credential ever in a DTO, a warning or an argv."""

import dataclasses
import subprocess

import pytest

from caffeinated_whale_cli.core import git_remotes

SECRET = "glcbt-SECRET123"


@pytest.mark.parametrize(
    "url, masked, inline",
    [
        ("https://github.com/frappe/frappe", "https://github.com/frappe/frappe", False),
        (
            f"https://gitlab-ci-token:{SECRET}@gitlab.com/org/app.git",
            "https://***@gitlab.com/org/app.git",
            True,
        ),
        (f"https://{SECRET}@github.com/org/app", "https://***@github.com/org/app", True),
        ("ssh://git@github.com/org/app.git", "ssh://git@github.com/org/app.git", False),
        (f"ssh://git:{SECRET}@host/org/app", "ssh://git:***@host/org/app", True),
        ("git@github.com:org/app.git", "git@github.com:org/app.git", False),
    ],
)
def test_mask_url(url, masked, inline):
    assert git_remotes.mask_url(url) == (masked, inline)


def test_mask_text_masks_any_url_in_an_error():
    text = f"fatal: Authentication failed for 'https://u:{SECRET}@gitlab.com/org/app.git/'"
    assert SECRET not in git_remotes.mask_text(text)
    assert "https://***@gitlab.com/org/app.git/" in git_remotes.mask_text(text)


def test_rows_are_masked_and_in_fetch_order():
    rows = git_remotes.to_remotes(
        [
            ("app", "origin", "https://github.com/me/app"),
            ("app", "upstream", f"https://x:{SECRET}@gitlab.com/org/app"),
        ]
    )
    assert [(r.name, r.url, r.inline_credentials) for r in rows] == [
        ("upstream", "https://***@gitlab.com/org/app", True),
        ("origin", "https://github.com/me/app", False),
    ]
    assert SECRET not in repr(rows)


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class _LocalContainer:
    """Runs the real scripts on this machine, against real git checkouts."""

    def __init__(self):
        self.calls = []

    def exec_run(self, cmd, workdir):
        self.calls.append(cmd)
        done = subprocess.run(cmd, cwd=workdir, capture_output=True)
        return done.returncode, done.stdout


def test_the_real_check_answers_per_remote_and_never_leaks_the_credential(tmp_path):
    origin = tmp_path / "origin.git"
    _git("init", "-q", "--bare", str(origin), cwd=tmp_path)
    app = tmp_path / "bench" / "apps" / "myapp"
    app.mkdir(parents=True)
    _git("init", "-q", cwd=app)
    _git("remote", "add", "upstream", origin.as_uri(), cwd=app)
    _git("remote", "add", "gone", (tmp_path / "missing.git").as_uri(), cwd=app)
    # Port 1 on loopback refuses at once: an auth-bearing URL that cannot be reached.
    _git("remote", "add", "ci", f"https://ci:{SECRET}@127.0.0.1:1/org/app.git", cwd=app)

    container = _LocalContainer()
    bench = str(tmp_path / "bench")
    remotes = git_remotes.read_remotes(container, bench)
    checked = git_remotes.check_reachable(container, bench, remotes, timeout=5)
    by_name = {r.name: r for r in checked}

    assert by_name["upstream"].reachable is True
    assert by_name["gone"].reachable is False and by_name["gone"].error
    assert by_name["ci"].reachable is False
    assert by_name["ci"].inline_credentials is True
    warnings = git_remotes.warnings_for(checked, "proj")
    assert {w.code for w in warnings} == {
        "app.remote_inline_credentials",
        "app.remote_unreachable",
    }
    assert SECRET not in repr(checked) + repr(warnings) + repr(container.calls)


def test_a_check_that_cannot_run_leaves_every_remote_unchecked():
    class Broken:
        def exec_run(self, cmd, workdir):
            return 1, b""

    rows = git_remotes.to_remotes([("app", "upstream", "https://github.com/org/app")])
    assert git_remotes.check_reachable(Broken(), "/b", rows) == rows
    assert rows[0].reachable is None


def test_a_timeout_is_reported_as_unreachable():
    class Slow:
        def exec_run(self, cmd, workdir):
            return 0, b"app\tupstream\t124\t\n"

    rows = git_remotes.to_remotes([("app", "upstream", "https://github.com/org/app")])
    [row] = git_remotes.check_reachable(Slow(), "/b", rows, timeout=8)
    assert row == dataclasses.replace(rows[0], reachable=False, error="no answer within 8s")


def test_the_inline_credential_remedy_names_the_credential_free_url():
    rows = git_remotes.to_remotes([("app", "upstream", f"https://u:{SECRET}@host/org/app")])
    [warning] = git_remotes.warnings_for(rows, "proj")
    assert "remote set-url upstream https://host/org/app" in warning.text
    assert SECRET not in warning.text
