"""The package-manager detection and the ``yarn`` shim bench's installs run through."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types

import pytest

from caffeinated_whale_cli.core import node_deps
from caffeinated_whale_cli.core.errors import CwcliError

# The embedded source itself, as the container runs it: there is no second copy to drift.
_ns: dict = {"__name__": "yarn_shim", "__file__": "/bench/logs/.cwcli-bin/yarn"}
exec(compile(node_deps.SHIM_SOURCE, "yarn", "exec"), _ns)
shim = types.SimpleNamespace(**_ns)
yarn_shim_env = node_deps.yarn_shim_env  # the real one; conftest stubs it for the callers


def _app(tmp_path, package=None, *files):
    if package is not None:
        (tmp_path / "package.json").write_text(json.dumps(package))
    for name in files:
        (tmp_path / name).write_text("")
    return str(tmp_path)


SUITE = {
    "devEngines": {"packageManager": {"name": "pnpm", "version": "12.10.1", "onFail": "download"}},
    "dependencies": {"@suite/collab-client": "workspace:*"},
}


@pytest.mark.parametrize(
    "package, files, expected",
    [
        (SUITE, ("pnpm-lock.yaml", "pnpm-workspace.yaml"), ("pnpm", "12.10.1")),
        (
            {"devEngines": {"packageManager": [{"name": "pnpm", "version": "^10"}]}},
            (),
            ("pnpm", "^10"),
        ),
        ({"devEngines": {"packageManager": {"name": "pnpm"}}}, (), ("pnpm", None)),
        ({"packageManager": "pnpm@9.1.0+sha512.abc"}, (), ("pnpm", "9.1.0+sha512.abc")),
        ({"name": "x"}, ("pnpm-lock.yaml",), ("yarn", None)),  # a lockfile alone is not enough
        ({"name": "x"}, ("pnpm-workspace.yaml",), ("pnpm", None)),
        # An explicit declaration beats a stray lockfile.
        ({"packageManager": "yarn@1.22.22"}, ("pnpm-lock.yaml",), ("yarn", None)),
        ({"devEngines": {"packageManager": {"name": "npm"}}}, ("pnpm-lock.yaml",), ("yarn", None)),
        ({"name": "frappe", "dependencies": {"vue": "^3"}}, ("yarn.lock",), ("yarn", None)),
        (None, (), ("yarn", None)),
    ],
)
def test_detect_package_manager(tmp_path, package, files, expected):
    assert shim.detect_package_manager(_app(tmp_path, package, *files)) == expected


def test_unreadable_package_json_falls_back_to_the_files(tmp_path):
    (tmp_path / "package.json").write_text("{not json")
    assert shim.detect_package_manager(str(tmp_path)) == ("yarn", None)
    (tmp_path / "pnpm-workspace.yaml").write_text("")
    assert shim.detect_package_manager(str(tmp_path)) == ("pnpm", None)


def test_pnpm_install_is_frozen_only_with_a_lockfile(tmp_path):
    assert "--frozen-lockfile" not in shim.pnpm_install_args(str(tmp_path))
    (tmp_path / "pnpm-lock.yaml").write_text("")
    args = shim.pnpm_install_args(str(tmp_path))
    assert args == ["install", "--frozen-lockfile", "--config.confirm-modules-purge=false"]


class _Exec(Exception):
    pass


@pytest.fixture
def execs(monkeypatch):
    calls = []

    def record(*args):
        calls.append(args)
        raise _Exec

    monkeypatch.setattr(os, "execv", record)
    monkeypatch.setattr(os, "execvpe", record)

    class _Done:
        returncode = 0

    def run(*a, **k):
        calls.append(("run", a))
        return _Done()

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, path=None: {"yarn": "/nvm/bin/yarn", "corepack": "/nvm/bin/corepack"}.get(
            name
        ),
    )
    return calls


def test_shim_runs_pinned_pnpm_for_a_pnpm_app(tmp_path, monkeypatch, execs):
    monkeypatch.chdir(_app(tmp_path, SUITE, "pnpm-lock.yaml"))
    with pytest.raises(_Exec):
        shim.main(["install", "--check-files"])
    assert execs[0] == ("run", (["/nvm/bin/corepack", "enable", "pnpm"],))
    file, argv, env = execs[1]
    assert argv == [
        "/nvm/bin/corepack",
        "pnpm@12.10.1",
        "install",
        "--frozen-lockfile",
        "--config.confirm-modules-purge=false",
    ]
    assert env["COREPACK_ENABLE_DOWNLOAD_PROMPT"] == "0"


@pytest.mark.parametrize(
    "package, argv",
    [
        ({"name": "frappe"}, ["install", "--check-files"]),  # bench's exact yarn command
        (SUITE, ["run", "build"]),  # only an install is redirected
    ],
)
def test_shim_hands_everything_else_to_the_real_yarn(tmp_path, monkeypatch, execs, package, argv):
    monkeypatch.chdir(_app(tmp_path, package))
    with pytest.raises(_Exec):
        shim.main(argv)
    assert execs == [("/nvm/bin/yarn", ["yarn", *argv])]


@pytest.mark.slow_budget
def test_shim_env_puts_a_working_shim_first_on_the_container_path(tmp_path):
    class Container:
        def exec_run(self, cmd, stderr=True):
            self.cmd = cmd
            return 0, b"/nvm/bin:/usr/bin"

    c = Container()
    env = yarn_shim_env(c, "/workspace/bench/")
    assert env == {"PATH": "/workspace/bench/logs/.cwcli-bin:/nvm/bin:/usr/bin"}
    assert c.cmd[3] == "/workspace/bench/logs/.cwcli-bin/yarn"

    # Run the delivered file as `yarn`, first on PATH, the way bench calls it in a yarn
    # app: the real yarn later on PATH must get bench's exact `install --check-files`.
    shim_dir, real_dir = tmp_path / "shim", tmp_path / "real"
    shim_dir.mkdir()
    real_dir.mkdir()
    shim = shim_dir / "yarn"
    shim.write_text(c.cmd[4])
    shim.chmod(0o755)
    record = tmp_path / "argv"
    fake = real_dir / "yarn"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}"\n')
    fake.chmod(0o755)
    app = tmp_path / "app"
    app.mkdir()
    _app(app, {"name": "frappe"}, "yarn.lock")
    path = os.pathsep.join([str(shim_dir), str(real_dir), os.environ.get("PATH", "")])
    done = subprocess.run(
        [sys.executable, "-I", str(shim), "install", "--check-files"],
        cwd=app,
        env=dict(os.environ, PATH=path),
        timeout=20,
    )
    assert done.returncode == 0
    assert record.read_text().splitlines() == ["install", "--check-files"]


@pytest.mark.parametrize("result", [(1, b"/usr/bin"), (0, b""), RuntimeError("gone")])
def test_shim_env_failure_is_an_error_not_a_silent_fallback(result):
    class Container:
        def exec_run(self, cmd, stderr=True):
            if isinstance(result, Exception):
                raise result
            return result

    with pytest.raises(CwcliError) as err:
        yarn_shim_env(Container(), "/w/b")
    assert err.value.code == "node.yarn_shim_failed"
    assert "/w/b/logs/.cwcli-bin/yarn" in err.value.message


def test_a_read_only_node_dir_enables_pnpm_in_the_users_bin(tmp_path, monkeypatch, execs):
    class _Refused:
        returncode = 1

    runs = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: runs.append(argv) or _Refused())
    monkeypatch.chdir(_app(tmp_path, SUITE))
    with pytest.raises(_Exec):
        shim.main(["install"])
    assert runs[1][:4] == ["/nvm/bin/corepack", "enable", "pnpm", "--install-directory"]
    assert runs[1][4].endswith("/.local/bin")


@pytest.mark.parametrize(
    "package, files, pin",
    [
        ({"packageManager": "pnpm@9.1.0+sha512.abc"}, (), "pnpm@9.1.0"),  # npm rejects +hash
        ({"name": "x"}, ("pnpm-workspace.yaml",), "pnpm@latest"),
    ],
)
def test_without_corepack_the_shim_installs_pnpm_with_npm(
    tmp_path, monkeypatch, execs, package, files, pin
):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(shutil, "which", lambda name, path=None: None)
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(_app(app, package, *files))
    with pytest.raises(_Exec):
        shim.main(["install", "--check-files"])
    assert execs[0] == ("run", (["npm", "install", "-g", "--prefix", f"{home}/.local", pin],))
    file, argv, env = execs[1]
    assert file == f"{home}/.local/bin/pnpm"
    assert argv == [file, "install", "--config.confirm-modules-purge=false"]
