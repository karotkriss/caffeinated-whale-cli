"""Install each app's JavaScript dependencies with the package manager it declares.

bench's ``get-app`` and full ``setup requirements`` run ``yarn install --check-files``
in every app that has a ``package.json`` (bench/app.py ``install_app``). Yarn 1 cannot
read a pnpm workspace, so an app whose frontend moved to pnpm (frappe/suite develop:
``"@suite/collab-client": "workspace:*"``) makes yarn ask the public registry for its
local package and the whole step fails.

cwcli does not patch bench. It puts a ``yarn`` shim first on the PATH of exactly the
bench commands that install apps: in a pnpm app, ``yarn install`` becomes a pnpm
install through corepack, pinned to the declared version; every other call goes to
the real yarn with its arguments untouched, so a yarn app keeps bench's exact command.

The shim is :data:`SHIM_SOURCE`, embedded as text so every build (the compiled
Windows exe included) carries it; :func:`yarn_shim_env` writes it into the container,
where the system ``python3`` runs it, so it must stay stdlib-only.
"""

from __future__ import annotations

from .errors import CwcliError, ErrorKind

SHIM_DIR = "logs/.cwcli-bin"  # under the bench, next to supervision's launcher

SHIM_SOURCE = r'''#!/usr/bin/python3
"""cwcli's ``yarn`` shim, written into the bench by cwcli (core/node_deps.py)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys


def detect_package_manager(app_dir: str) -> tuple[str, str | None]:
    """``("pnpm", version or None)`` for a pnpm app, else ``("yarn", None)``.

    A declaration in ``package.json`` (``devEngines.packageManager``, then
    ``packageManager``) wins; without one, a ``pnpm-workspace.yaml`` marks the
    app as pnpm. A bare ``pnpm-lock.yaml`` does not: yarn may still install it.
    """
    try:
        with open(os.path.join(app_dir, "package.json"), encoding="utf-8") as f:
            pkg = json.load(f)
    except (OSError, ValueError):
        pkg = {}
    if not isinstance(pkg, dict):
        pkg = {}

    declared = None
    dev = pkg.get("devEngines")
    entry = dev.get("packageManager") if isinstance(dev, dict) else None
    if isinstance(entry, list):  # alternatives, most preferred first
        entry = entry[0] if entry else None
    if isinstance(entry, dict) and isinstance(entry.get("name"), str):
        version = entry.get("version")
        declared = (entry["name"], version if isinstance(version, str) and version else None)
    elif isinstance(pkg.get("packageManager"), str):
        name, _, version = pkg["packageManager"].partition("@")
        declared = (name, version or None)

    if declared is not None:
        return ("pnpm", declared[1]) if declared[0] == "pnpm" else ("yarn", None)
    if os.path.exists(os.path.join(app_dir, "pnpm-workspace.yaml")):
        return ("pnpm", None)
    return ("yarn", None)


def pnpm_install_args(app_dir: str) -> list[str]:
    """``pnpm install``'s arguments: frozen when a lockfile ships, never prompting.

    No terminal is attached, and an older pnpm aborts rather than recreate a
    node_modules another manager left behind unless told not to ask.
    """
    frozen = (
        ["--frozen-lockfile"] if os.path.exists(os.path.join(app_dir, "pnpm-lock.yaml")) else []
    )
    return ["install", *frozen, "--config.confirm-modules-purge=false"]


def _pnpm_command(version: str | None) -> list[str]:
    """The argv prefix that runs the pinned pnpm, making ``pnpm`` available on PATH too.

    Corepack first (``corepack enable pnpm`` puts the ``pnpm`` command Frappe's own
    asset build calls on PATH, and leaves yarn alone). Without corepack (Node older
    than 16.9, or 25+), pnpm's documented fallback: ``npm install -g pnpm``.
    """
    # The node install can belong to another uid (the container user is remapped to
    # the host's), so a refused write falls back to ~/.local/bin, which is on PATH.
    local_bin = os.path.expanduser("~/.local/bin")
    corepack = shutil.which("corepack")
    if corepack:
        if subprocess.run([corepack, "enable", "pnpm"], check=False).returncode != 0:
            enable = [corepack, "enable", "pnpm", "--install-directory", local_bin]
            subprocess.run(enable, check=False)
        return [corepack, f"pnpm@{version}" if version else "pnpm"]
    if not shutil.which("pnpm"):
        pin = version.split("+")[0] if version else "latest"
        install = ["npm", "install", "-g", "--prefix", os.path.dirname(local_bin), f"pnpm@{pin}"]
        subprocess.run(install, check=False)
    return [shutil.which("pnpm") or os.path.join(local_bin, "pnpm")]


def _real_yarn(own_dir: str) -> str | None:
    """The first ``yarn`` on PATH that is not this shim."""
    rest = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != own_dir]
    return shutil.which("yarn", path=os.pathsep.join(rest))


def main(argv: list[str]) -> int:
    """The ``yarn`` shim: pnpm for a pnpm app's install, the real yarn for everything else."""
    own_dir = os.path.dirname(os.path.abspath(__file__))
    cwd = os.getcwd()
    if argv[:1] == ["install"]:
        manager, version = detect_package_manager(cwd)
        if manager == "pnpm":
            cmd = _pnpm_command(version) + pnpm_install_args(cwd)
            print("cwcli: this app uses pnpm, running: " + " ".join(cmd), flush=True)
            env = dict(os.environ, COREPACK_ENABLE_DOWNLOAD_PROMPT="0")
            os.execvpe(cmd[0], cmd, env)
    real = _real_yarn(own_dir)
    if real is None:
        print("cwcli: yarn is not installed in this container", file=sys.stderr)
        return 127
    os.execv(real, ["yarn", *argv])
    return 0  # unreachable: execv replaces the process


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''


# The in-container writer: atomic, so concurrent cwcli runs never execute a half file.
_WRITE_SHIM_PROG = (
    "import os, sys\n"
    "path, text = sys.argv[1], sys.argv[2]\n"
    "os.makedirs(os.path.dirname(path), exist_ok=True)\n"
    "tmp = f'{path}.{os.getpid()}'\n"
    "with open(tmp, 'w') as f:\n"
    "    f.write(text)\n"
    "os.chmod(tmp, 0o755)\n"
    "os.replace(tmp, path)\n"
    "print(os.environ.get('PATH', ''), end='')\n"
)


def yarn_shim_env(container, bench_path: str) -> dict[str, str]:
    """Write the shim into the bench and return the exec environment that puts it first.

    Raises :class:`CwcliError` when the shim cannot be written: running bench without
    it would fail a pnpm app the same way it always did, so the step must fail visibly.
    """
    shim_dir = f"{bench_path.rstrip('/')}/{SHIM_DIR}"
    try:
        # The system python, not pyenv's `python3` shim: that one prepends its own
        # dirs to PATH, and the PATH printed here becomes bench's PATH.
        code, out = container.exec_run(
            ["/usr/bin/python3", "-c", _WRITE_SHIM_PROG, f"{shim_dir}/yarn", SHIM_SOURCE],
            stderr=False,
        )
        path = out.decode("utf-8", "replace").strip() if code == 0 else ""
    except Exception:  # noqa: BLE001 - any failure is the one error below
        path = ""
    if not path:
        raise CwcliError(
            ErrorKind.PRECONDITION,
            "node.yarn_shim_failed",
            f"Could not write cwcli's yarn shim to {shim_dir}/yarn in the container, so "
            "bench cannot install a pnpm app's JavaScript dependencies with pnpm.",
        )
    return {"PATH": f"{shim_dir}:{path}"}
