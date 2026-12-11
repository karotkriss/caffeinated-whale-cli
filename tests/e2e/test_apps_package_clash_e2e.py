"""Real-Docker E2E: a repository is identified by its package name before it is cloned.

bench get-app clones a repository into ``apps/<repo>`` and then renames the clone to
its package name (pyproject.toml, then setup.cfg, then setup.py). A repository named
unlike the app it holds, whose package the bench already has from another repository,
used to pass ``axi apps plan`` as the bench's own app while ``axi apps install`` cloned
it and failed on that rename (``Directory not empty``). Both now refuse it before
anything is cloned, and the plan reports a ``requires-python`` or ``engines.node`` the
bench's real Python and node do not meet.

The repositories are served from the HOST on loopback, where the plan reads them; the
container cannot reach that address, so a regression that let install run bench
get-app could not land anything in the shared bench either. Nothing is installed: the
bench's ``apps/`` listing is asserted unchanged.
"""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest

from . import harness

pytestmark = pytest.mark.e2e


class _Quiet(WSGIRequestHandler):
    def log_message(self, *_args):
        pass


def _serve(root: Path):
    """A git smart-HTTP server (git http-backend) on a free loopback port."""

    def app(environ, start):
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length) if length else b""
        env = {
            "GIT_PROJECT_ROOT": str(root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": environ.get("PATH_INFO", ""),
            "QUERY_STRING": environ.get("QUERY_STRING", ""),
            "REQUEST_METHOD": environ["REQUEST_METHOD"],
            "CONTENT_TYPE": environ.get("CONTENT_TYPE", ""),
            "GIT_PROTOCOL": environ.get("HTTP_GIT_PROTOCOL", ""),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        out = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True)
        head, _, payload = out.stdout.partition(b"\r\n\r\n")
        status, headers = "200 OK", []
        for line in head.decode().split("\r\n"):
            key, _, value = line.partition(": ")
            if key.lower() == "status":
                status = value
            elif key:
                headers.append((key, value))
        start(status, headers)
        return [payload]

    server = make_server("127.0.0.1", 0, app, handler_class=_Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _bare_repo(root: Path, name: str, files: dict[str, str]) -> None:
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    src = root.parent / f"src-{name}"
    for path, text in files.items():
        (src / path).parent.mkdir(parents=True, exist_ok=True)
        (src / path).write_text(text)
    git = ["git", "-c", "user.name=cwe2e", "-c", "user.email=cwe2e@example.invalid"]
    git += ["-c", "commit.gpgSign=false"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True, env=env)
    subprocess.run([*git, "-C", str(src), "add", "-A"], check=True, env=env)
    subprocess.run([*git, "-C", str(src), "commit", "-qm", "init"], check=True, env=env)
    bare = root / "acme" / f"{name}.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True, env=env)
    subprocess.run(["git", "-C", str(bare), "config", "uploadpack.allowFilter", "true"], env=env)


@pytest.fixture(scope="module")
def remotes(tmp_path_factory):
    root = tmp_path_factory.mktemp("package-clash") / "srv"
    # A repository named my-frappe whose package is frappe, which every bench holds.
    _bare_repo(
        root,
        "my-frappe",
        {
            "pyproject.toml": '[project]\nname = "frappe"\ndynamic = ["version"]\n',
            "frappe/__init__.py": '__version__ = "99.0.0"\n',
            "frappe/hooks.py": 'app_name = "frappe"\n',
        },
    )
    # An app no bench can install: a Python and a node from the future.
    _bare_repo(
        root,
        "py-future",
        {
            "pyproject.toml": '[project]\nname = "py_future"\nrequires-python = ">=3.99"\n',
            "py_future/__init__.py": '__version__ = "0.1.0"\n',
            "py_future/hooks.py": 'app_name = "py_future"\n',
            "package.json": '{"name": "py_future", "engines": {"node": ">=99"}}\n',
        },
    )
    server = _serve(root)
    try:
        yield f"http://127.0.0.1:{server.server_port}/acme"
    finally:
        server.shutdown()


def _apps(inst) -> str:
    code, out = harness.exec_in_frappe(inst.name, "ls -1 apps", workdir=inst.bench)
    assert code == 0, out
    return out


def test_a_package_the_bench_holds_from_another_repository_is_refused_before_the_clone(
    running_instance, remotes
):
    inst = running_instance
    url = f"{remotes}/my-frappe.git"
    before = _apps(inst)

    plan = harness.run_cwcli("axi", "apps", "plan", inst.name, url, "--site", inst.site)
    assert plan.returncode == 1, plan.stdout + plan.stderr
    assert "blocker,app.package_clash,frappe," in plan.stdout, plan.stdout
    assert "apps/frappe" in plan.stdout and "to apply this plan" not in plan.stdout

    install = harness.run_cwcli("axi", "apps", "install", inst.name, url, "--site", inst.site)
    text = harness.collapse_ws(install.stdout + install.stderr)
    assert install.returncode == 1, text
    assert "Nothing was fetched or installed" in text and "package name frappe" in text, text
    assert "bench get-app" not in install.stderr, install.stderr
    assert _apps(inst) == before  # nothing cloned, nothing renamed


def test_the_plan_reports_a_python_and_node_the_bench_cannot_meet(running_instance, remotes):
    inst = running_instance
    before = _apps(inst)
    plan = harness.run_cwcli(
        "axi", "apps", "plan", inst.name, f"{remotes}/py-future.git", "--site", inst.site
    )
    out = plan.stdout
    assert plan.returncode == 1, out + plan.stderr
    # Compared with the bench's own Python and node, read in the container.
    assert "blocker,app.python_range_mismatch,py_future," in out, out
    assert "this bench runs Python 3." in out, out
    assert "blocker,app.node_range_mismatch,py_future," in out, out
    assert "this bench runs Node " in out, out
    assert _apps(inst) == before
