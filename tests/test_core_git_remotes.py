"""App git remotes: shown with credentials masked, inline credentials and unreachable
remotes flagged, and no credential ever in a DTO, a warning or an argv."""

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


@pytest.mark.parametrize(
    "user",
    [
        # Token formats GitHub and GitLab publish for their personal, OAuth,
        # fine-grained, deploy and CI job tokens, and the user names they document
        # for token auth over HTTPS.
        "ghp_" + "a1" * 18,
        "gho_" + "a1" * 18,
        "github_pat_" + "a1" * 20,
        "glpat-" + "a1" * 10,
        "glcbt-" + "a1" * 10,
        "gitlab-ci-token",
        "x-access-token",
        "oauth2",
        # An unprefixed token: long, letters and digits mixed.
        "9f8e7d6c5b4a39281706f5e4d3c2b1a0",
    ],
)
def test_a_token_shaped_lone_user_is_flagged_and_masked(user):
    masked, inline = git_remotes.mask_url(f"https://{user}@gitlab.com/org/app.git")
    assert masked == "https://***@gitlab.com/org/app.git"
    assert inline is True


def test_user_and_password_is_flagged():
    assert git_remotes.mask_url(f"https://alice:{SECRET}@bitbucket.org/org/app.git") == (
        "https://***@bitbucket.org/org/app.git",
        True,
    )


@pytest.mark.parametrize(
    "user",
    [
        "alice",
        "christopher-mckay",
        "jdoe2",
        "john.smith.developer1",
        "christopher-mckay-1990",
    ],
)
def test_a_plain_username_is_masked_but_not_flagged(user):
    # Bitbucket's own HTTPS clone URL is https://<user>@bitbucket.org/...; git still
    # asks the credential helper for the password, so nothing expires in the URL.
    url = f"https://{user}@bitbucket.org/org/app.git"
    masked, inline = git_remotes.mask_url(url)
    assert masked == "https://***@bitbucket.org/org/app.git"
    assert inline is False
    rows = git_remotes.to_remotes([("app", "origin", url)])
    assert git_remotes.warnings_for(rows, "proj", "/b") == []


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
    warnings = git_remotes.warnings_for(checked, "proj", bench)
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


@pytest.mark.parametrize("code", [b"124", b"137"])
def test_a_timeout_is_unchecked_not_unreachable(code):
    # GNU timeout exits 124 (or 137 after its -k KILL): no answer, which a slow but
    # healthy remote queued behind the credential bridge also gives. It must not be
    # reported as a remote a fetch will fail on.
    class Slow:
        def exec_run(self, cmd, workdir):
            return 0, b"app\tupstream\t" + code + b"\t\n"

    rows = git_remotes.to_remotes([("app", "upstream", "https://github.com/org/app")])
    [row] = git_remotes.check_reachable(Slow(), "/b", rows, timeout=8)
    assert row.reachable is None
    assert row.error == "no answer within 8s"
    assert git_remotes.warnings_for([row], "proj", "/b") == []


def test_the_inline_credential_remedy_names_the_credential_free_url():
    rows = git_remotes.to_remotes([("app", "upstream", f"https://u:{SECRET}@host/org/app")])
    [warning] = git_remotes.warnings_for(rows, "proj", "/workspace/b1")
    assert "remote set-url upstream https://host/org/app" in warning.text
    assert SECRET not in warning.text


def test_the_remedy_names_the_bench_it_applies_to():
    # Two benches with the same bad remote must give two distinguishable warnings,
    # each with an `open` command that lands in that bench (`--path` is open's flag).
    rows = git_remotes.to_remotes([("app", "upstream", f"https://u:{SECRET}@host/org/app")])
    [w1] = git_remotes.warnings_for(rows, "proj", "/workspace/b1")
    [w2] = git_remotes.warnings_for(rows, "proj", "/workspace/b2")
    assert "`cwcli open proj --path /workspace/b1`" in w1.text
    assert w1.text != w2.text
    assert w1.detail["bench"] == "/workspace/b1"


def test_the_ssh_remedy_keeps_the_ssh_login():
    # ssh://host/... without `git@` logs in as the container user and breaks the remote.
    rows = git_remotes.to_remotes([("app", "origin", f"ssh://git:{SECRET}@host/org/app")])
    [warning] = git_remotes.warnings_for(rows, "proj", "/b")
    assert "remote set-url origin ssh://git@host/org/app" in warning.text
    assert SECRET not in warning.text


def test_probes_run_in_bounded_batches(tmp_path, monkeypatch):
    # The credential bridge answers one request at a time, so all probes at once
    # would queue private remotes past the timeout. Each fake `git` records how many
    # probes are live at once.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    live = tmp_path / "live"
    live.mkdir()
    peak = tmp_path / "peak"
    (fake_bin / "git").write_text(
        "#!/bin/sh\n"
        f'touch "{live}/$$"; n=$(ls "{live}" | wc -l); echo "$n" >> "{peak}"\n'
        f'sleep 0.3; rm -f "{live}/$$"\n'
    )
    (fake_bin / "git").chmod(0o755)
    bench = tmp_path / "bench"
    lines = []
    for i in range(10):
        (bench / "apps" / f"a{i}").mkdir(parents=True)
        lines.append((f"a{i}", "origin", "https://github.com/org/app"))

    class Local:
        def exec_run(self, cmd, workdir):
            env = {"PATH": f"{fake_bin}:/usr/bin:/bin"}
            done = subprocess.run(cmd, cwd=workdir, capture_output=True, env=env)
            return done.returncode, done.stdout

    monkeypatch.setattr(git_remotes, "REMOTE_CONCURRENCY", 3)
    checked = git_remotes.check_reachable(Local(), str(bench), git_remotes.to_remotes(lines))
    assert all(r.reachable is True for r in checked)
    assert 1 < max(int(n) for n in peak.read_text().split()) <= 3
