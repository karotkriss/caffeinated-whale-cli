"""A pnpm app installs and updates on a real bench, next to a yarn app.

bench's ``get-app`` and full ``setup requirements`` run ``yarn install --check-files``
in every app. frappe/suite develop moved its frontend to pnpm with a workspace
package (``"@suite/collab-client": "workspace:*"``), which Yarn 1 looks up on the
public registry and fails, failing the whole install or update. cwcli now routes a
pnpm app's install through pnpm (``core.node_deps``) and leaves yarn apps on bench's
own command.

On a throwaway v16 bench (suite needs Frappe 16+ and Python 3.14) this proves:

- ``apps install --fetch-only`` of suite develop succeeds, suite's ``node_modules`` is a pnpm
  install holding the workspace package, and frappe (a yarn app) keeps its yarn one;
- the frappe update's full ``bench setup requirements`` reinstalls suite's removed
  ``node_modules`` with pnpm and the update completes.

Builds and tears down its own instance, so it is ``standalone``; v16 leg only.
"""

from __future__ import annotations

import contextlib

import pytest

from . import harness

pytestmark = [pytest.mark.e2e, pytest.mark.standalone]

v16_only = pytest.mark.skipif(
    harness.FRAPPE_MAJOR != 16, reason="frappe/suite develop needs Frappe 16+ and Python 3.14"
)

_SUITE = "https://github.com/frappe/suite"
_BENCH = harness.DEFAULT_BENCH_PATH
_SITE = harness.DEFAULT_SITE


def _sh(project: str, script: str) -> str:
    code, out = harness.exec_in_frappe(project, script, workdir=_BENCH)
    assert code == 0, f"{script}\n{out}"
    return out


@pytest.fixture(scope="module")
def instance(port_allocator):
    harness.enforce_isolation()
    name = harness.project_name("pnpm")
    result = harness.run_cwcli(
        "init",
        name,
        "--port",
        str(port_allocator.next()),
        "--frappe-branch",
        harness.FRAPPE_BRANCH,
        "--admin-password",
        "admin",
        "--auto-start",
        timeout=harness.INIT_TIMEOUT,
    )
    try:
        assert result.returncode == 0, result.stdout + result.stderr
        harness.wait_for_site_ready(name, _SITE)
        yield name
    finally:
        harness.cwcli_rm(name)


@v16_only
def test_pnpm_app_installs_and_the_frappe_update_completes(instance):
    # --fetch-only: suite develop installs on the bench (get-app, where bench runs
    # yarn) but not on a v16 site, whose install needs Frappe develop modules.
    result = harness.run_cwcli(
        "apps", "install", instance, _SUITE, "--branch", "develop", "--fetch-only", "--yes"
    )
    assert result.returncode == 0, result.stdout + result.stderr

    # pnpm wrote suite's node_modules (its own state file, and the workspace package
    # Yarn 1 could not resolve); frappe kept bench's yarn install.
    _sh(instance, "test -f apps/suite/node_modules/.modules.yaml")
    _sh(instance, "test -e apps/suite/node_modules/@suite/collab-client/package.json")
    _sh(instance, "test -f apps/frappe/node_modules/.yarn-integrity")
    # pnpm is on the bench's PATH for Frappe's own asset build of the app.
    _sh(instance, "command -v pnpm")

    # The frappe update runs bench's full `setup requirements` (Node too) for every
    # app. Mirror frappe's upstream offline so the reset cannot move the code, and
    # remove suite's node_modules so the step has to reinstall it.
    mirror = "/tmp/cwe2e-frappe-mirror.git"
    _sh(instance, "rm -rf apps/suite/node_modules")
    _sh(
        instance,
        f"rm -rf {mirror} && git clone -q --bare apps/frappe {mirror} && "
        f"git -C apps/frappe remote set-url upstream {mirror}",
    )
    try:
        result = harness.run_cwcli("axi", "apps", "update", instance, "frappe", timeout=3600)
    finally:
        with contextlib.suppress(Exception):
            harness.exec_in_frappe(instance, f"rm -rf {mirror}")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "requirements: ok" in result.stdout
    _sh(instance, "test -e apps/suite/node_modules/@suite/collab-client/package.json")
