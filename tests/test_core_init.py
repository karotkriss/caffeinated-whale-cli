"""``core.init`` - the two-call slice, every branch on fakes (migrate-init-core §2).

Pins the Decision 3 secret audit (secrets ride ``environment=`` and appear in NO
event, DTO field, warning, or command-echo trace), the three choice surfaces,
the tri-state ``reuse_bench`` matrix, exec-order preservation, the honest
lost-stream ``DOCKER`` error where ``exit code None`` used to print, core
silence, and plain-data DTOs.
"""

import dataclasses
import json
import shlex
import subprocess
import time
import urllib.request
from types import SimpleNamespace

import pytest

from caffeinated_whale_cli.core import db_access, supervision
from caffeinated_whale_cli.core import docker as core_docker
from caffeinated_whale_cli.core import exec_stream as exec_stream_mod
from caffeinated_whale_cli.core import init as core_init
from caffeinated_whale_cli.core.envelope import Status
from caffeinated_whale_cli.core.errors import CwcliError, ErrorKind
from caffeinated_whale_cli.utils import config_utils, db_utils

PROJECT = "proj"
# Docker reports a never-started container's State.StartedAt as the zero time.
STARTED_AT = "2026-10-01T00:00:00Z"
NEVER_STARTED_AT = "0001-01-01T00:00:00Z"
BENCH_PATH = "/workspace/frappe-bench"
SITE = "development.localhost"
SITE_PATH = f"{BENCH_PATH}/sites/{SITE}"

COMPOSE_TEMPLATE = """services:
  frappe:
    image: docker.io/frappe/bench:latest
    working_dir: /workspace/development
    ports:
      - "8000-8005:8000-8005"
      - "9000-9005:9000-9005"
"""

# COMPOSE_TEMPLATE as an earlier `init --port 18000` left it: an existing
# instance re-initialized with the same options finds nothing to change.
COMPOSE_CUSTOMIZED_18000 = """services:
  frappe:
    image: docker.io/frappe/bench:v5.25.0
    working_dir: /workspace
    ports:
      - "18000-18005:8000-8005"
      - "19000-19005:9000-9005"
"""

# The real upstream shape (frappe_docker devcontainer-example): the bench
# workspace is a bind mount and working_dir sits under it. Used for the
# workspace-mount rewrite tests, which need the exact lines init_instance
# rewrites when it creates a fresh instance.
COMPOSE_UPSTREAM = """services:
  mariadb:
    image: docker.io/mariadb:11.8
    volumes:
      - mariadb-data:/var/lib/mysql
  frappe:
    image: docker.io/frappe/bench:latest
    volumes:
      - ..:/workspace:cached
    working_dir: /workspace/development
    ports:
      - 8000-8005:8000-8005
      - 9000-9005:9000-9005
volumes:
  mariadb-data:
"""

# The live frappe_docker devcontainer template stopped publishing ports and now
# expects an editor to forward them. cwcli invokes Compose directly, so this is
# the regression input that must still produce explicit host mappings.
COMPOSE_UPSTREAM_PORTLESS = """services:
  mariadb:
    image: docker.io/mariadb:11.8
    volumes:
      - mariadb-data:/var/lib/mysql
  frappe:
    image: docker.io/frappe/bench:latest
    volumes:
      - ..:/workspace:cached
    working_dir: /workspace/development
    # Development ports are forwarded by devcontainer.json.
volumes:
  mariadb-data:
"""


class FakeApi:
    """Records ``exec_create`` calls; ``fail_command`` marks one failing exec."""

    def __init__(self, fail_command=None, fail_output=b"", lose_stream_on=None):
        self.exec_calls: list[dict] = []
        self.fail_command = fail_command
        self.fail_output = fail_output
        self.lose_stream_on = lose_stream_on
        self._fails: dict[str, bool] = {}
        self._lost: dict[str, bool] = {}

    def exec_create(self, container_id, cmd, **kwargs):
        command = cmd[2] if isinstance(cmd, (list, tuple)) and len(cmd) == 3 else " ".join(cmd)
        exec_id = f"exec-{len(self.exec_calls)}"
        self.exec_calls.append({"command": command, "environment": kwargs.get("environment")})
        self._fails[exec_id] = self.fail_command is not None and self.fail_command in command
        self._lost[exec_id] = self.lose_stream_on is not None and self.lose_stream_on in command
        return {"Id": exec_id}

    def exec_start(self, exec_id, stream=False, demux=False, **kwargs):
        if self._lost[exec_id]:
            # A dropped connection: CancellableStream turns it into a silent,
            # clean-looking end of stream.
            return iter([])
        output = self.fail_output if self._fails[exec_id] else b""
        return iter([(output, None)] if output else [])

    def exec_inspect(self, exec_id):
        if self._lost[exec_id]:
            # The exec is still running as far as the daemon knows.
            return {"ExitCode": None, "Running": True}
        return {"ExitCode": 1 if self._fails[exec_id] else 0, "Running": False}


class FakeContainer:
    """A frappe container whose probes and buffered helpers answer from maps."""

    def __init__(self, api=None, dirs_exist=(), status="running", exec_run_responses=None):
        self.id = "fake-frappe"
        self.status = status
        self.labels = {"com.docker.compose.service": "frappe"}
        self.attrs = {"State": {"StartedAt": STARTED_AT}}
        self.client = SimpleNamespace(api=api or FakeApi())
        self.dirs_exist = set(dirs_exist)
        # substring -> (exit_code, bytes) for buffered exec_run calls
        self.exec_run_responses = exec_run_responses or {}
        self.exec_run_calls: list[str] = []

    def reload(self):
        pass

    def exec_run(self, cmd, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "id":
            # `id -u/-g frappe` probe for the host-uid alignment: report the resolved
            # alignment target (not the raw host ids, which differ on a root host) so
            # the align step is a clean no-op in these fakes.
            uid, gid, _ = core_docker.resolve_frappe_alignment_ids()
            return 0, str(uid if "-u" in cmd else gid).encode()
        script = cmd[2] if isinstance(cmd, (list, tuple)) and len(cmd) == 3 else ""
        self.exec_run_calls.append(script)
        for needle, response in self.exec_run_responses.items():
            if needle in script:
                return response
        if script.startswith("mkdir -p"):
            return 0, b""
        if script.startswith("test -d"):
            path = script.split()[-1].strip("'\"")
            return (0 if path in self.dirs_exist else 1), b""
        return 0, b""


class _BridgeSpy:
    """Stand-in for ``credbridge.credential_bridge`` that records that it wrapped a
    fetch and which execs ran inside it.

    ``credential_bridge`` is a real context manager, so this is called
    ``spy(container, bench_path)`` and then entered; it snapshots the container's
    streamed-exec count at ``__enter__``/``__exit__`` so a test can assert the
    ``bench init`` clone ran strictly between them (genuinely wrapped, not skipped).
    """

    def __init__(self):
        self.calls: list[tuple] = []
        self.enter_len: int | None = None
        self.exit_len: int | None = None
        self._container = None

    def __call__(self, container, bench_path):
        self.calls.append((container, bench_path))
        self._container = container
        return self

    def __enter__(self):
        self.enter_len = len(self._container.client.api.exec_calls)
        return None

    def __exit__(self, *exc):
        self.exit_len = len(self._container.client.api.exec_calls)
        return False


@pytest.fixture
def patched(monkeypatch, tmp_path):
    """Common seams: cache clear, search paths, no real sleeping, an isolated
    CWCLI_HOME so the bench-image-tag cache never touches a real ~/.cwcli."""
    cleared: list[str] = []
    added: list[str] = []
    monkeypatch.setenv("CWCLI_HOME", str(tmp_path / "cwcli-home"))
    monkeypatch.setattr(db_utils, "clear_cache_for_project", lambda name: cleared.append(name))
    monkeypatch.setattr(config_utils, "add_custom_path", lambda path: (added.append(path), True)[1])
    monkeypatch.setattr(core_init.time, "sleep", lambda _s: None)
    # The post-create database-user widen reads the new site's site_config.json and
    # MariaDB, neither of which these fakes model; tests/test_core_db_access.py owns it.
    monkeypatch.setattr(db_access, "widen_after_create", lambda *a, **k: (False, None))
    return SimpleNamespace(cleared=cleared, added=added)


def use_container(monkeypatch, container, *, project_containers=None):
    monkeypatch.setattr(core_init.core_docker, "get_frappe_container", lambda name: container)
    # The self-conflict port skip reads the project's OWN containers. Patched here
    # so no unit test reaches a real Docker daemon to answer it; the default is an
    # absent project, which is the state that KEEPS the port check running.
    monkeypatch.setattr(
        core_init.core_docker,
        "get_project_containers",
        lambda name: list(project_containers or []),
    )
    # Force a non-root host so the uid-alignment step is a clean no-op regardless of
    # the runner's own uid (CI runs as root, where the real resolver would emit the
    # root-host fallback note). Mirrors the FakeContainer `id` probe above, which
    # neutralizes the container side; this neutralizes the host side. A test that
    # cares about the root-host path overrides this after calling use_container.
    monkeypatch.setattr(
        core_init.core_docker,
        "resolve_frappe_alignment_ids",
        lambda uid=None, **_: ((uid, uid, None) if uid else (1000, 1000, None)),
    )
    # ...and make that host the invoking user too, so the workspace-dir re-own that
    # follows a target other than the invoking uid stays a no-op on any runner uid.
    monkeypatch.setattr(core_init.core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_init.core_docker.os, "getgid", lambda: 1000)


def bench_kwargs(**overrides):
    params = dict(
        bench_name="frappe-bench",
        site_name=SITE,
        bench_parent="/workspace",
        frappe_ref="version-16",
        admin_password="pw-x",
        erpnext_branch="version-16",
    )
    params.update(overrides)
    return params


# ------------------------------------------------------------------ validators


class TestValidators:
    def test_project_slug_required(self):
        with pytest.raises(CwcliError) as exc:
            core_init.validate_project_slug("  ")
        assert exc.value.kind is ErrorKind.USAGE
        assert exc.value.message == "Project name is required."

    def test_project_slug_invalid_chars(self):
        with pytest.raises(CwcliError) as exc:
            core_init.validate_project_slug("my proj!")
        assert exc.value.message == (
            "Project name must contain only lowercase letters, " "numbers, dashes, or underscores."
        )

    def test_project_slug_bad_edges(self):
        with pytest.raises(CwcliError) as exc:
            core_init.validate_project_slug("-proj")
        assert exc.value.message == "Project name cannot start or end with '-' or '_'."

    def test_bench_slug_uses_bench_label(self):
        with pytest.raises(CwcliError) as exc:
            core_init.validate_bench_slug("")
        assert exc.value.message == "Bench name is required."

    def test_slug_normalizes_to_lowercase(self):
        assert core_init.validate_project_slug("  My-Proj  ") == "my-proj"

    def test_site_name_required(self):
        with pytest.raises(CwcliError) as exc:
            core_init.validate_new_site_name(" ")
        assert exc.value.message == "Site name is required."

    def test_site_name_accepts_a_real_domain(self):
        # .localhost is a SUGGESTION for local dev, not a requirement.
        assert core_init.validate_new_site_name("mysite.example.com") == "mysite.example.com"

    def test_site_name_accepts_an_ipv4_address(self):
        assert core_init.validate_new_site_name("192.168.1.50") == "192.168.1.50"

    def test_site_name_accepts_a_single_label_hostname(self):
        assert core_init.validate_new_site_name("mysite") == "mysite"

    def test_site_name_rejects_a_malformed_ipv4(self):
        # All-numeric dotted names read as an IP, so a broken one must not
        # slip through as a "hostname".
        with pytest.raises(CwcliError) as exc:
            core_init.validate_new_site_name("192.168.1.999")
        assert exc.value.code == "site.invalid"

    @pytest.mark.parametrize(
        "bad",
        [
            "-mysite.example.com",  # label starts with a hyphen
            "mysite-.example.com",  # label ends with a hyphen
            "my..site.localhost",  # empty label
            ".mysite.localhost",  # leading dot
            "mysite.localhost.",  # trailing dot
            "a" * 64 + ".localhost",  # label longer than 63 chars
            "a." * 127 + "toolong",  # name longer than 253 chars
        ],
    )
    def test_site_name_rejects_malformed_hostnames(self, bad):
        with pytest.raises(CwcliError) as exc:
            core_init.validate_new_site_name(bad)
        assert exc.value.code == "site.invalid"

    @pytest.mark.parametrize("bad", ["my_site.localhost", "my site.localhost", "x;rm.com"])
    def test_site_name_invalid_chars(self, bad):
        # The shell-safety charset guard is unchanged by the suffix relaxation.
        with pytest.raises(CwcliError) as exc:
            core_init.validate_new_site_name(bad)
        assert exc.value.message == (
            "Site name may only include lowercase letters, numbers, hyphens, and periods."
        )

    def test_site_name_normalizes(self):
        assert core_init.validate_new_site_name(" Dev.LocalHost ") == "dev.localhost"


class TestResolveFrappeRef:
    def test_bare_major_resolves_to_branch(self):
        assert core_init.resolve_frappe_ref("16") == "version-16"

    def test_semver_resolves_to_tag(self):
        assert core_init.resolve_frappe_ref("16.26.3") == "v16.26.3"

    def test_malformed_is_typed_usage_error_with_todays_message(self):
        with pytest.raises(CwcliError) as exc:
            core_init.resolve_frappe_ref("16.26")
        assert exc.value.kind is ErrorKind.USAGE
        assert exc.value.message == (
            "Invalid --version value '16.26': expected a bare major version "
            "(e.g. 16 -> version-16) or a full semantic version "
            "(e.g. 16.26.3 -> v16.26.3)."
        )


# ------------------------------------------------------------------ stage 1


def instance_setup(
    monkeypatch,
    tmp_path,
    *,
    seed_compose=True,
    container=None,
    hub_tags=None,
    running=False,
    project_containers=None,
):
    """Wire stage 1's host seams; returns the recorded host calls and paths."""
    host_calls: list[dict] = []
    downloads: list[str] = []

    def fake_run(cmd, cwd=None, capture_output=False, **kwargs):
        if list(cmd) == ["docker", "compose", "version"]:
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        host_calls.append({"cmd": list(cmd), "cwd": cwd})
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    def fake_urlopen(req, timeout=None):
        if hub_tags is None:
            raise OSError("offline")
        body = json.dumps({"results": [{"name": t} for t in hub_tags]}).encode()

        class Resp:
            def read(self):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return Resp()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(urllib.request, "urlretrieve", lambda url, dest: downloads.append(url))
    monkeypatch.setattr(config_utils, "PROJECTS_DIR", tmp_path)
    # Stub the port-availability probe at its seam: it otherwise binds REAL host
    # sockets on 18000-18005/19000-19005, so a test run on a box that genuinely
    # has those ports bound (another running instance) would false-fail here
    # with nothing to do with the behavior under test. Tests that specifically
    # exercise "port in use" override this afterward with their own
    # `monkeypatch.setattr(core_init, "check_ports_in_use", ...)` call.
    monkeypatch.setattr(core_init, "check_ports_in_use", lambda ports: {p: False for p in ports})
    own = container or FakeContainer()
    if project_containers is None:
        project_containers = [own] if running else []
    use_container(monkeypatch, own, project_containers=project_containers)

    conf_dir = tmp_path / PROJECT / "conf"
    compose_path = conf_dir / "docker-compose.yml"
    if seed_compose:
        conf_dir.mkdir(parents=True, exist_ok=True)
        compose_path.write_text(COMPOSE_TEMPLATE)

    return SimpleNamespace(host_calls=host_calls, downloads=downloads, compose_path=compose_path)


class TestInitInstance:
    def test_success_customizes_compose_and_runs_pull_then_up(self, monkeypatch, tmp_path, patched):
        s = instance_setup(monkeypatch, tmp_path)
        result = core_init.init_instance(PROJECT, port=18000)

        assert result.status is Status.OK
        assert result.data is not None
        assert result.data.project == PROJECT
        assert result.data.conf_dir == str(tmp_path / PROJECT / "conf")

        assert [c["cmd"] for c in s.host_calls] == [
            ["docker", "compose", "-p", PROJECT, "-f", "docker-compose.yml", "pull", "--quiet"],
            ["docker", "compose", "-p", PROJECT, "-f", "docker-compose.yml", "up", "-d"],
        ]
        content = s.compose_path.read_text()
        assert "18000-18005:8000-8005" in content
        assert "19000-19005:9000-9005" in content
        # Docker Hub unreachable -> fail-open to the pinned fallback, never :latest.
        assert "docker.io/frappe/bench:v5.29.1" in content
        assert ":latest" not in content
        # The vestigial devcontainer working_dir is repointed at the mount root, so
        # the Docker daemon never creates a root-owned /workspace/development inside
        # the bind-mounted CWCLI_HOME (the shared-/tmp root-owned-file leak).
        assert "working_dir: /workspace\n" in content
        assert "/workspace/development" not in content
        # The compose file was already present, so nothing was downloaded.
        assert s.downloads == []

    def test_stream_output_drops_pull_quiet(self, monkeypatch, tmp_path, patched):
        s = instance_setup(monkeypatch, tmp_path)
        core_init.init_instance(PROJECT, port=18000, stream_output=True)
        assert s.host_calls[0]["cmd"][-1] == "pull"

    def test_docker_hub_success_pins_latest_semver_tag(self, monkeypatch, tmp_path, patched):
        s = instance_setup(monkeypatch, tmp_path, hub_tags=["latest", "v5.99.0", "v5.98.0"])
        events = []
        core_init.init_instance(PROJECT, port=18000, on_event=events.append)
        assert "docker.io/frappe/bench:v5.99.0" in s.compose_path.read_text()
        traces = [e.text for e in events if isinstance(e, core_init.InitTrace)]
        assert "Resolved latest bench image tag: v5.99.0" in traces

    def test_bench_tag_is_cached_across_calls(self, monkeypatch, tmp_path, patched):
        # GH #230: a second init within the TTL must not hit Docker Hub again.
        s = instance_setup(monkeypatch, tmp_path, hub_tags=["latest", "v5.99.0"])
        core_init.init_instance(PROJECT, port=18000)
        assert "docker.io/frappe/bench:v5.99.0" in s.compose_path.read_text()

        conf_dir = tmp_path / PROJECT / "conf"
        conf_dir.mkdir(parents=True, exist_ok=True)
        compose_path = conf_dir / "docker-compose.yml"
        compose_path.write_text(COMPOSE_TEMPLATE)

        def _boom(*a, **k):
            raise AssertionError("cached tag lookup must not hit the network again")

        monkeypatch.setattr(urllib.request, "urlopen", _boom)
        events = []
        core_init.init_instance(PROJECT, port=18000, on_event=events.append)
        assert "docker.io/frappe/bench:v5.99.0" in compose_path.read_text()
        traces = [e.text for e in events if isinstance(e, core_init.InitTrace)]
        assert "Using cached bench image tag: v5.99.0" in traces

    def test_stale_cache_falls_back_to_a_live_lookup(self, monkeypatch, tmp_path, patched):
        cache_file = core_init._bench_tag_cache_file()
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"tag": "v0.0.1", "checked_at": time.time() - 999_999}))
        s = instance_setup(monkeypatch, tmp_path, hub_tags=["latest", "v5.99.0"])
        core_init.init_instance(PROJECT, port=18000)
        assert "docker.io/frappe/bench:v5.99.0" in s.compose_path.read_text()

    def test_unreadable_cache_fails_open_to_a_live_lookup(self, monkeypatch, tmp_path, patched):
        cache_file = core_init._bench_tag_cache_file()
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text("not json")
        s = instance_setup(monkeypatch, tmp_path, hub_tags=["latest", "v5.99.0"])
        core_init.init_instance(PROJECT, port=18000)
        assert "docker.io/frappe/bench:v5.99.0" in s.compose_path.read_text()

    def test_explicit_pin_skips_the_lookup_and_the_cache_entirely(
        self, monkeypatch, tmp_path, patched
    ):
        s = instance_setup(monkeypatch, tmp_path, hub_tags=["latest", "v5.99.0"])

        def _boom(*a, **k):
            raise AssertionError("an explicit image pin must never hit the network")

        monkeypatch.setattr(urllib.request, "urlopen", _boom)
        events = []
        core_init.init_instance(
            PROJECT, port=18000, bench_image_tag="v1.2.3", on_event=events.append
        )
        assert "docker.io/frappe/bench:v1.2.3" in s.compose_path.read_text()
        assert not core_init._bench_tag_cache_file().exists()
        traces = [e.text for e in events if isinstance(e, core_init.InitTrace)]
        assert "Using pinned bench image tag: v1.2.3" in traces

    def test_missing_compose_is_downloaded(self, monkeypatch, tmp_path, patched):
        s = instance_setup(monkeypatch, tmp_path, seed_compose=False)

        def fake_retrieve(url, dest):
            s.downloads.append(url)
            dest.write_text(COMPOSE_TEMPLATE)

        monkeypatch.setattr(urllib.request, "urlretrieve", fake_retrieve)
        core_init.init_instance(PROJECT, port=18000)
        assert len(s.downloads) == 1

    def test_portless_upstream_compose_gets_explicit_host_mappings(
        self, monkeypatch, tmp_path, patched
    ):
        """A fresh compose remains host-reachable when upstream omits ports."""
        s = instance_setup(monkeypatch, tmp_path, seed_compose=False)

        def fake_retrieve(url, dest):
            s.downloads.append(url)
            dest.write_text(COMPOSE_UPSTREAM_PORTLESS)

        monkeypatch.setattr(urllib.request, "urlretrieve", fake_retrieve)
        core_init.init_instance(PROJECT, port=18000)

        content = s.compose_path.read_text()
        assert '      - "18000-18005:8000-8005"' in content
        assert '      - "19000-19005:9000-9005"' in content
        assert content.count("    ports:\n") == 1

    def test_ports_missing_failure_removes_downloaded_compose_for_retry(
        self, monkeypatch, tmp_path, patched
    ):
        s = instance_setup(monkeypatch, tmp_path, seed_compose=False)

        def fake_retrieve(url, dest):
            s.downloads.append(url)
            dest.write_text("services:\n  frappe:\n    image: docker.io/frappe/bench:latest\n")

        monkeypatch.setattr(urllib.request, "urlretrieve", fake_retrieve)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)

        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "compose.ports_missing"
        assert not s.compose_path.exists()

        with pytest.raises(CwcliError) as retry_exc:
            core_init.init_instance(PROJECT, port=18000)
        assert retry_exc.value.code == "compose.ports_missing"
        assert len(s.downloads) == 2

    def test_download_failure_is_typed_precondition(self, monkeypatch, tmp_path, patched):
        instance_setup(monkeypatch, tmp_path, seed_compose=False)

        def failing_retrieve(url, dest):
            raise OSError("boom")

        monkeypatch.setattr(urllib.request, "urlretrieve", failing_retrieve)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "compose.download_failed"
        assert "Failed to download" in exc.value.message

    def test_compose_failure_is_typed_docker_with_stderr_detail(
        self, monkeypatch, tmp_path, patched
    ):
        instance_setup(monkeypatch, tmp_path)

        def failing_run(cmd, cwd=None, capture_output=False, **kwargs):
            if list(cmd) == ["docker", "compose", "version"]:
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"pull exploded")

        monkeypatch.setattr(subprocess, "run", failing_run)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.kind is ErrorKind.DOCKER
        assert exc.value.code == "compose.failed"
        assert "Host command failed:" in exc.value.message
        assert exc.value.detail == {"output": "pull exploded"}

    def test_pull_retries_a_credential_helper_failure_then_succeeds(
        self, monkeypatch, tmp_path, patched
    ):
        instance_setup(monkeypatch, tmp_path)
        pulls = []

        def flaky_run(cmd, cwd=None, capture_output=False, **kwargs):
            if "pull" in cmd:
                pulls.append(cmd)
                if len(pulls) == 1:
                    return SimpleNamespace(
                        returncode=1,
                        stdout=b"",
                        stderr=b"error getting credentials - err: exit status 1, out: ``",
                    )
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", flaky_run)
        monkeypatch.setattr(core_init.time, "sleep", lambda _s: None)
        core_init.init_instance(PROJECT, port=18000)
        assert len(pulls) == 2

    def test_pull_names_the_credential_helper_when_retries_run_out(
        self, monkeypatch, tmp_path, patched
    ):
        instance_setup(monkeypatch, tmp_path)
        docker_config = tmp_path / "dockercfg"
        docker_config.mkdir()
        (docker_config / "config.json").write_text('{"credsStore": "desktop.exe"}')
        monkeypatch.setenv("DOCKER_CONFIG", str(docker_config))
        pulls = []

        def failing_run(cmd, cwd=None, capture_output=False, **kwargs):
            if "pull" in cmd:
                pulls.append(cmd)
                return SimpleNamespace(
                    returncode=1,
                    stdout=b"",
                    stderr=b"error getting credentials - err: exit status 1, out: ``",
                )
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", failing_run)
        monkeypatch.setattr(core_init.time, "sleep", lambda _s: None)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.code == "compose.credential_helper"
        assert "desktop.exe" in exc.value.message
        assert "retrying the job" in exc.value.message
        assert len(pulls) == 1 + len(core_init._CREDENTIAL_RETRY_DELAYS)

    @pytest.mark.parametrize(
        ("missing", "named"),
        [
            (
                b'error getting credentials - err: exec: "docker-credential-desktop.exe": '
                b"executable file not found in $PATH, out: ``",
                "docker-credential-desktop.exe is not installed",
            ),
            (
                b"error getting credentials - err: exit status 1, out: "
                b"`Cannot autolaunch D-Bus without X11 $DISPLAY`",
                "failed: Cannot autolaunch D-Bus without X11 $DISPLAY.",
            ),
        ],
    )
    def test_a_permanent_credential_helper_failure_is_named_and_not_retried(
        self, monkeypatch, tmp_path, patched, missing, named
    ):
        instance_setup(monkeypatch, tmp_path)
        pulls = []

        def failing_run(cmd, cwd=None, capture_output=False, **kwargs):
            if "pull" in cmd:
                pulls.append(cmd)
                return SimpleNamespace(returncode=1, stdout=b"", stderr=missing)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", failing_run)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.code == "compose.credential_helper"
        assert named in exc.value.message
        assert "retrying" not in exc.value.message
        assert exc.value.detail == {"output": missing.decode()}
        assert len(pulls) == 1

    def test_other_pull_failures_are_not_retried(self, monkeypatch, tmp_path, patched):
        instance_setup(monkeypatch, tmp_path)
        pulls = []

        def failing_run(cmd, cwd=None, capture_output=False, **kwargs):
            if "pull" in cmd:
                pulls.append(cmd)
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"pull exploded")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", failing_run)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.code == "compose.failed"
        assert len(pulls) == 1

    def test_missing_compose_plugin_refuses_before_any_mutation(
        self, monkeypatch, tmp_path, patched
    ):
        s = instance_setup(monkeypatch, tmp_path, seed_compose=False)

        def no_plugin_run(cmd, cwd=None, capture_output=False, **kwargs):
            if list(cmd) == ["docker", "compose", "version"]:
                return SimpleNamespace(
                    returncode=1, stdout=b"", stderr=b"docker: 'compose' is not a docker command"
                )
            raise AssertionError(f"unexpected host command before the compose preflight: {cmd}")

        monkeypatch.setattr(subprocess, "run", no_plugin_run)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "compose.unavailable"
        assert "docker-compose-plugin" in (exc.value.hint or "")
        # Refused before the compose file was even downloaded.
        assert s.downloads == []
        assert not s.compose_path.exists()

    def test_port_conflict_is_typed_conflict(self, monkeypatch, tmp_path, patched):
        instance_setup(monkeypatch, tmp_path)
        monkeypatch.setattr(
            core_init, "check_ports_in_use", lambda ports: {p: p == 18000 for p in ports}
        )
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.kind is ErrorKind.CONFLICT
        assert exc.value.code == "ports.in_use"
        assert "The following ports are already in use: 18000" in exc.value.message
        assert "--port" in (exc.value.hint or "")

    def test_transient_port_conflict_clears_within_the_retry_budget(
        self, monkeypatch, tmp_path, patched
    ):
        # A just-removed instance's own port bindings can take a moment to fully
        # release (docker-proxy teardown lag); a rapid remove-then-reinit must not
        # be a hard failure if the conflict clears within the retry window.
        instance_setup(monkeypatch, tmp_path)
        calls = {"n": 0}

        def flaky_check(ports):
            calls["n"] += 1
            in_use = calls["n"] < 3
            return {p: in_use for p in ports}

        monkeypatch.setattr(core_init, "check_ports_in_use", flaky_check)
        sleeps: list[float] = []
        monkeypatch.setattr(core_init.time, "sleep", lambda s: sleeps.append(s))
        events: list = []
        result = core_init.init_instance(PROJECT, port=18000, on_event=events.append)

        assert result.status is Status.OK
        assert calls["n"] == 3
        assert len(sleeps) == 2, "must retry (and wait) between attempts, not just once"
        notices = [e for e in events if isinstance(e, core_init.InitNotice)]
        assert any(n.code == "ports.retry" for n in notices)

    def test_persistent_port_conflict_still_raises_after_the_retry_budget(
        self, monkeypatch, tmp_path, patched
    ):
        instance_setup(monkeypatch, tmp_path)
        calls = {"n": 0}

        def always_in_use(ports):
            calls["n"] += 1
            return {p: True for p in ports}

        monkeypatch.setattr(core_init, "check_ports_in_use", always_in_use)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.kind is ErrorKind.CONFLICT
        assert exc.value.code == "ports.in_use"
        assert calls["n"] == core_init._PORT_CHECK_ATTEMPTS
        # Actionable for the transient case (the field-confirmed mechanism) as
        # well as the genuine, persistent conflict.
        assert "wait" in (exc.value.hint or "").lower()
        assert "--port" in (exc.value.hint or "")

    def test_auto_start_retry_skips_self_port_conflict(self, monkeypatch, tmp_path, patched):
        # The auto_start=True call is the frontend's stage-1 retry AFTER
        # ensure_containers_running already started this project's own
        # containers, which bind exactly these ports - not a real conflict.
        instance_setup(monkeypatch, tmp_path)
        monkeypatch.setattr(core_init, "check_ports_in_use", lambda ports: {p: True for p in ports})
        result = core_init.init_instance(PROJECT, port=18000, auto_start=True)
        assert result.status is Status.OK

    def test_a_live_instances_own_ports_are_not_a_conflict(self, monkeypatch, tmp_path, patched):
        """Re-running init against a RUNNING instance is the ordinary way to add a
        bench or a site to it (`cwcli init existing --reuse-bench --site other`),
        and there every port the check finds bound is bound by that very instance.

        The old check refused it outright and told the caller to pick a different
        --port - advice that cannot be followed, because an existing instance's
        ports are frozen in its compose file. Same self-conflict the auto_start
        retry above already skipped, reached by the other route.
        """
        instance_setup(monkeypatch, tmp_path, running=True)
        monkeypatch.setattr(core_init, "check_ports_in_use", lambda ports: {p: True for p in ports})
        result = core_init.init_instance(PROJECT, port=18000)
        assert result.status is Status.OK

    def test_pull_and_up_are_skipped_against_an_already_running_frappe(
        self, monkeypatch, tmp_path, patched
    ):
        """Adding a bench to a live instance must not touch `compose pull`/`up -d`.

        Both commands re-fetch and (without `--no-deps`) can silently RECREATE a
        container whose image drifted upstream since this instance was created -
        for the frappe service that kills every already-serving bench's
        supervisord with nothing in the report to say so (the defect this pins).
        Skipping them when frappe is already running makes a bench-add
        structurally unable to trigger that recreate at all.
        """
        events: list = []
        services = [
            SimpleNamespace(status="running", labels={"com.docker.compose.service": service})
            for service in core_init._EXPECTED_COMPOSE_SERVICES
        ]
        s = instance_setup(monkeypatch, tmp_path, project_containers=services)
        result = core_init.init_instance(PROJECT, port=18000, on_event=events.append)

        assert result.status is Status.OK
        assert s.host_calls == []
        notices = [e for e in events if isinstance(e, core_init.InitNotice)]
        assert any(n.code == "instance.already_running" for n in notices)

    def test_missing_siblings_start_without_pulling_or_touching_frappe(
        self, monkeypatch, tmp_path, patched
    ):
        containers = [
            SimpleNamespace(status="running", labels={"com.docker.compose.service": "frappe"}),
            SimpleNamespace(status="running", labels={"com.docker.compose.service": "redis-cache"}),
            SimpleNamespace(status="running", labels={"com.docker.compose.service": "redis-queue"}),
            SimpleNamespace(status="exited", labels={"com.docker.compose.service": "mariadb"}),
        ]
        s = instance_setup(monkeypatch, tmp_path, project_containers=containers)

        result = core_init.init_instance(PROJECT, port=18000)

        assert result.status is Status.OK
        assert [call["cmd"] for call in s.host_calls] == [
            [
                "docker",
                "compose",
                "-p",
                PROJECT,
                "-f",
                "docker-compose.yml",
                "up",
                "-d",
                "--no-deps",
                "--no-recreate",
                "mariadb",
            ]
        ]

    def test_up_still_runs_when_a_sibling_container_is_up_but_frappe_is_not(
        self, monkeypatch, tmp_path, patched
    ):
        """The running-frappe skip is scoped to the frappe SERVICE, not "any container up".

        A stopped frappe beside a running mariadb/redis must still go through
        compose to come back up - skipping there would leave frappe down.
        """
        s = instance_setup(monkeypatch, tmp_path)
        s.compose_path.write_text(COMPOSE_CUSTOMIZED_18000)
        sibling = SimpleNamespace(
            status="running", labels={"com.docker.compose.service": "mariadb"}
        )
        monkeypatch.setattr(core_init.core_docker, "get_project_containers", lambda name: [sibling])
        result = core_init.init_instance(PROJECT, port=18000)

        assert result.status is Status.OK
        assert [c["cmd"][-3:] for c in s.host_calls] == [["up", "-d", "--no-recreate"]]

    def test_a_stopped_instance_is_started_without_pulling_or_recreating(
        self, monkeypatch, tmp_path, patched
    ):
        """Re-initializing a STOPPED instance to reuse its bench must start its
        containers as they are.

        frappe/bench tags are re-pushed upstream, so `pull` can move the pinned
        tag to an image with different pyenv patch versions, and a plain `up -d`
        then recreates frappe on it: /home/frappe reverts and the bench venv's
        env/bin/python dangles (the reported defect). `--no-recreate` also covers
        a tag another instance's pull already moved.
        """
        events: list = []
        stopped = [
            SimpleNamespace(
                status="exited",
                labels={"com.docker.compose.service": service},
                attrs={"State": {"StartedAt": STARTED_AT}},
            )
            for service in core_init._EXPECTED_COMPOSE_SERVICES
        ]
        s = instance_setup(monkeypatch, tmp_path, project_containers=stopped)
        s.compose_path.write_text(COMPOSE_CUSTOMIZED_18000)

        result = core_init.init_instance(PROJECT, port=18000, on_event=events.append)

        assert result.status is Status.OK
        assert [c["cmd"] for c in s.host_calls] == [
            [
                "docker",
                "compose",
                "-p",
                PROJECT,
                "-f",
                "docker-compose.yml",
                "up",
                "-d",
                "--no-recreate",
            ]
        ]
        notices = [e for e in events if isinstance(e, core_init.InitNotice)]
        assert any(n.code == "instance.existing" for n in notices)

    def test_a_stopped_instance_refuses_a_changed_port_and_keeps_its_compose(
        self, monkeypatch, tmp_path, patched
    ):
        """A retry with a new --port cannot reach containers started with
        `--no-recreate`, so init refuses instead of rewriting the compose file
        to claim ports the live containers do not publish."""
        stopped = [
            SimpleNamespace(
                status="exited",
                labels={"com.docker.compose.service": service},
                attrs={"State": {"StartedAt": STARTED_AT}},
            )
            for service in core_init._EXPECTED_COMPOSE_SERVICES
        ]
        s = instance_setup(monkeypatch, tmp_path, project_containers=stopped)
        original = COMPOSE_TEMPLATE.replace(
            "docker.io/frappe/bench:latest", "docker.io/frappe/bench:v5.25.0"
        )
        original = original.replace(
            "working_dir: /workspace/development", "working_dir: /workspace"
        )
        s.compose_path.write_text(original)

        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=19000)

        assert exc.value.kind is ErrorKind.CONFLICT
        assert exc.value.code == "instance.settings_changed"
        assert "port 8000 -> 19000" in str(exc.value)
        assert s.compose_path.read_bytes() == original.encode()
        assert s.host_calls == []

    def test_a_never_started_instance_is_recreated_on_a_new_port(
        self, monkeypatch, tmp_path, patched
    ):
        """A first init whose `up` failed leaves frappe `created`, never started,
        with no bench to protect. Retrying with a new --port (the `ports.in_use`
        remedy) must recreate it on that port, not refuse."""
        created = [
            SimpleNamespace(
                status="created",
                labels={"com.docker.compose.service": service},
                attrs={"State": {"StartedAt": NEVER_STARTED_AT}},
            )
            for service in core_init._EXPECTED_COMPOSE_SERVICES
        ]
        s = instance_setup(monkeypatch, tmp_path, project_containers=created)

        result = core_init.init_instance(PROJECT, port=19000)

        assert result.status is Status.OK
        assert [c["cmd"][6:] for c in s.host_calls] == [["pull", "--quiet"], ["up", "-d"]]
        assert '"19000-19005:8000-8005"' in s.compose_path.read_text()

    def test_a_stopped_pre_migration_instance_is_not_refused_for_init_owned_rewrites(
        self, monkeypatch, tmp_path, patched
    ):
        """An instance created before init rewrote `working_dir` and pinned the
        bench image still carries both; re-initializing it with its own port
        changes no user option, so it starts as it is instead of refusing."""
        stopped = [
            SimpleNamespace(
                status="exited",
                labels={"com.docker.compose.service": service},
                attrs={"State": {"StartedAt": STARTED_AT}},
            )
            for service in core_init._EXPECTED_COMPOSE_SERVICES
        ]
        s = instance_setup(monkeypatch, tmp_path, project_containers=stopped)
        s.compose_path.write_text(
            COMPOSE_TEMPLATE.replace("8000-8005:8000-8005", "18000-18005:8000-8005").replace(
                "9000-9005:9000-9005", "19000-19005:9000-9005"
            )
        )

        result = core_init.init_instance(PROJECT, port=18000)

        assert result.status is Status.OK
        assert [c["cmd"][-3:] for c in s.host_calls] == [["up", "-d", "--no-recreate"]]

    def test_a_stopped_instance_still_gets_the_port_check(self, monkeypatch, tmp_path, patched):
        """The skip is scoped to a RUNNING project. A stopped one holds no ports, so
        a bound port there genuinely belongs to somebody else and must still refuse."""
        stopped = FakeContainer(status="exited")
        instance_setup(monkeypatch, tmp_path, container=stopped, running=True)
        monkeypatch.setattr(
            core_init, "check_ports_in_use", lambda ports: {p: p == 18000 for p in ports}
        )
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000)
        assert exc.value.code == "ports.in_use"

    def test_poll_timeout_offers_confirm_start(self, monkeypatch, tmp_path, patched):
        stopped = FakeContainer(status="exited")
        instance_setup(monkeypatch, tmp_path, container=stopped)
        result = core_init.init_instance(PROJECT, port=18000)
        assert result.status is Status.NEEDS_CHOICE
        assert result.choice is not None
        assert result.choice.kind == "confirm_start"
        assert result.choice.param == "auto_start"

    def test_readiness_poll_is_bounded(self, monkeypatch, tmp_path, patched):
        # The old _wait_for_containers_running's bound, now the core poll's:
        # ~10 silent attempts, then the choice - never an unbounded spin (and
        # structurally never a prompt: the core cannot prompt at all).
        stopped = FakeContainer(status="exited")
        reloads: list[int] = []
        stopped.reload = lambda: reloads.append(1)  # type: ignore[method-assign]
        instance_setup(monkeypatch, tmp_path, container=stopped)
        result = core_init.init_instance(PROJECT, port=18000)
        assert result.status is Status.NEEDS_CHOICE
        assert len(reloads) == 10

    def test_poll_timeout_with_auto_start_fails_closed(self, monkeypatch, tmp_path, patched):
        # The structural cap: the caller claimed the start was handled and the
        # containers are still down -> typed NOT_RUNNING, never a loop.
        stopped = FakeContainer(status="exited")
        instance_setup(monkeypatch, tmp_path, container=stopped)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000, auto_start=True)
        assert exc.value.kind is ErrorKind.NOT_RUNNING

    def test_bad_slug_fails_before_any_work(self, monkeypatch, tmp_path, patched):
        s = instance_setup(monkeypatch, tmp_path)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance("Bad Name!", port=18000)
        assert exc.value.kind is ErrorKind.USAGE
        assert s.host_calls == []


class TestWorkspaceMount:
    """The bench workspace becomes a per-project host bind mount from
    ``{project}/data`` at the resolved ``--bench-parent`` (the ephemeral-bench
    fix); existing instances keep their frozen mount."""

    def _fresh(self, monkeypatch, tmp_path, *, bench_parent="/workspace"):
        s = instance_setup(monkeypatch, tmp_path, seed_compose=False)
        monkeypatch.setattr(
            urllib.request,
            "urlretrieve",
            lambda url, dest: dest.write_text(COMPOSE_UPSTREAM),
        )
        core_init.init_instance(PROJECT, port=18000, bench_parent=bench_parent)
        return s.compose_path.read_text()

    def test_default_parent_binds_data_dir_at_workspace(self, monkeypatch, tmp_path, patched):
        content = self._fresh(monkeypatch, tmp_path)
        assert "- ../data:/workspace:cached" in content
        assert "- ..:/workspace:cached" not in content
        # working_dir sits at the mount root, inside the mounted subtree.
        assert "working_dir: /workspace\n" in content
        assert "/workspace/development" not in content

    def test_custom_parent_binds_data_dir_at_that_path(self, monkeypatch, tmp_path, patched):
        content = self._fresh(monkeypatch, tmp_path, bench_parent="/opt/benches")
        assert "- ../data:/opt/benches:cached" in content
        assert "working_dir: /opt/benches\n" in content

    def test_no_new_named_volume_and_mariadb_untouched(self, monkeypatch, tmp_path, patched):
        content = self._fresh(monkeypatch, tmp_path)
        # The bind mount adds nothing to the volumes: block.
        assert content.split("volumes:")[-1].strip() == "mariadb-data:"
        assert "- mariadb-data:/var/lib/mysql" in content

    def test_host_data_dir_is_created(self, monkeypatch, tmp_path, patched):
        self._fresh(monkeypatch, tmp_path)
        assert (tmp_path / PROJECT / "data").is_dir()

    def test_reinit_mismatched_parent_is_usage_error_naming_mounted_parent(
        self, monkeypatch, tmp_path, patched
    ):
        # An existing instance whose frozen compose mounts /workspace.
        s = instance_setup(monkeypatch, tmp_path)
        s.compose_path.write_text(COMPOSE_UPSTREAM)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000, bench_parent="/opt/elsewhere")
        assert exc.value.kind is ErrorKind.USAGE
        assert exc.value.code == "bench_parent.mismatch"
        assert "/workspace" in exc.value.message
        # No containers were touched.
        assert s.host_calls == []

    def test_reinit_matching_parent_proceeds_without_rewriting_frozen_compose(
        self, monkeypatch, tmp_path, patched
    ):
        s = instance_setup(monkeypatch, tmp_path)
        s.compose_path.write_text(COMPOSE_UPSTREAM)
        result = core_init.init_instance(PROJECT, port=18000, bench_parent="/workspace")
        assert result.status is Status.OK
        # Frozen: the old bind mount is preserved byte-for-byte, not re-targeted.
        content = s.compose_path.read_text()
        assert "- ..:/workspace:cached" in content
        assert "../data" not in content


# ------------------------------------------------------------------ stage 2


class TestInitBenchTriState:
    def test_fresh_bench_creates_everything(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs())

        assert result.status is Status.OK
        report = result.data
        assert report is not None
        assert report.bench_created is True
        assert report.site_created is True
        assert report.erpnext_installed is False
        assert report.bench_path == BENCH_PATH
        assert patched.added == [BENCH_PATH]
        # Caching the new bench is the caller's scoped recache, not a clear here.
        assert patched.cleared == []

    def test_existing_bench_with_reuse_true_skips_bench_init(self, monkeypatch, patched):
        container = FakeContainer(dirs_exist={BENCH_PATH})
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=True))

        assert result.data is not None
        assert result.data.bench_created is False
        assert result.data.site_created is True
        commands = [c["command"] for c in container.client.api.exec_calls]
        assert not any("bench init" in c for c in commands)
        assert patched.added == [BENCH_PATH]

    def test_existing_bench_with_reuse_false_is_conflict(self, monkeypatch, patched):
        container = FakeContainer(dirs_exist={BENCH_PATH})
        use_container(monkeypatch, container)
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=False))
        assert exc.value.kind is ErrorKind.CONFLICT
        assert exc.value.code == "bench.exists"
        assert exc.value.message == (
            f"Bench '{BENCH_PATH}' already exists and --no-reuse-bench was given. "
            "Pass a different --bench name to create a new bench."
        )
        # Refusal happens before any bench work or search-path registration.
        assert container.client.api.exec_calls == []
        assert patched.added == []

    def test_existing_bench_with_no_answer_is_confirm_reuse_bench(self, monkeypatch, patched):
        container = FakeContainer(dirs_exist={BENCH_PATH})
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=None))

        assert result.status is Status.NEEDS_CHOICE
        choice = result.choice
        assert choice is not None
        assert choice.kind == "confirm_reuse_bench"
        assert choice.param == "reuse_bench"
        assert choice.options == [{"value": "frappe-bench", "label": BENCH_PATH}]
        # The decision precedes registration and every exec.
        assert patched.added == []
        assert container.client.api.exec_calls == []

    def test_a_bench_another_run_creates_meanwhile_is_refused_before_bench_init(
        self, monkeypatch, patched
    ):
        container = FakeContainer()
        use_container(monkeypatch, container)
        probes = {"n": 0}

        def exists(_container, path):
            if path != BENCH_PATH:
                return False
            probes["n"] += 1
            return probes["n"] > 1  # absent at the first probe, present by bench init

        monkeypatch.setattr(core_init, "_directory_exists", exists)
        events: list = []
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=False), on_event=events.append)
        assert exc.value.code == "bench.exists"
        assert "another run" in exc.value.message
        commands = [c["command"] for c in container.client.api.exec_calls]
        assert not any("bench init" in c for c in commands)
        assert not any(
            isinstance(e, core_init.InitStepStart) and e.phase == "bench_init" for e in events
        )

    def test_fresh_bench_with_reuse_false_proceeds(self, monkeypatch, patched):
        # --no-reuse-bench against a fresh name just asserts freshness.
        container = FakeContainer()
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=False))
        assert result.data is not None
        assert result.data.bench_created is True


class TestInitBenchChoicesAndErrors:
    def test_stopped_container_is_confirm_start_race_backstop(self, monkeypatch, patched):
        container = FakeContainer(status="exited")
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs())
        assert result.status is Status.NEEDS_CHOICE
        assert result.choice is not None
        assert result.choice.kind == "confirm_start"

    def test_mkdir_failure_is_typed_precondition(self, monkeypatch, patched):
        container = FakeContainer(exec_run_responses={"mkdir -p": (1, b"denied")})
        use_container(monkeypatch, container)
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs())
        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "init.mkdir_failed"
        assert "Failed to create directory '/workspace': denied" in exc.value.message

    def test_failed_exec_is_typed_with_todays_message(self, monkeypatch, patched):
        api = FakeApi(fail_command="set-config -g db_host", fail_output=b"nope")
        container = FakeContainer(api=api)
        use_container(monkeypatch, container)
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs())
        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "init.exec_failed"
        assert exc.value.message.startswith("Command failed with exit code 1: ")

    def test_enospc_on_drained_exec_is_disk_full(self, monkeypatch, patched):
        api = FakeApi(fail_command="bench init", fail_output=b"fatal: ENOSPC")
        container = FakeContainer(api=api)
        use_container(monkeypatch, container)
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs())
        assert exc.value.code == "init.disk_full"
        assert exc.value.message == (
            "No space left on device inside the container. " "Free up disk space and try again."
        )

    def test_enospc_on_streamed_exec_is_disk_full(self, monkeypatch, patched):
        # stream_output=True renders chunks live (nothing fully buffered), but a
        # bounded tail still feeds the ENOSPC scan - disk exhaustion is most
        # likely during a long streaming bench build, so the hint must fire here.
        api = FakeApi(fail_command="bench init", fail_output=b"fatal: ENOSPC")
        container = FakeContainer(api=api)
        use_container(monkeypatch, container)
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs(stream_output=True))
        assert exc.value.code == "init.disk_full"

    def test_lost_stream_is_typed_docker_never_exit_code_none(self, monkeypatch, patched):
        # The batch's disclosed error-path hardening: a dropped connection used
        # to print "Command failed with exit code None"; it is now the
        # contract's honest typed DOCKER error.
        monkeypatch.setattr(exec_stream_mod, "_EXIT_CODE_POLL_TIMEOUT", 0.01)
        monkeypatch.setattr(exec_stream_mod, "_EXIT_CODE_POLL_INTERVAL", 0.001)
        api = FakeApi(lose_stream_on="bench init")
        container = FakeContainer(api=api)
        use_container(monkeypatch, container)
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs())
        assert exc.value.kind is ErrorKind.DOCKER
        assert exc.value.code == "exec.stream_lost"
        assert "None" not in exc.value.message


class TestExecOrderAndSecrets:
    def test_exec_order_is_preserved(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs(install_erpnext=True))

        commands = [c["command"] for c in container.client.api.exec_calls]
        assert commands == [
            "cd /workspace && bench init --skip-redis-config-generation "
            "--frappe-branch version-16 frappe-bench",
            "cd /workspace/frappe-bench && bench set-config -g db_host mariadb",
            "cd /workspace/frappe-bench && bench set-config -g redis_cache "
            "redis://redis-cache:6379",
            "cd /workspace/frappe-bench && bench set-config -g redis_queue "
            "redis://redis-queue:6379",
            "cd /workspace/frappe-bench && bench set-config -g redis_socketio "
            "redis://redis-queue:6379",
            "cd /workspace/frappe-bench && bench new-site --db-root-password "
            '"$CWCLI_DB_ROOT_PASSWORD" --admin-password "$CWCLI_ADMIN_PASSWORD" '
            "--mariadb-user-host-login-scope=% development.localhost --verbose",
            "cd /workspace/frappe-bench && bench --site development.localhost "
            "set-config developer_mode 1",
            "cd /workspace/frappe-bench && bench set-config -g server_script_enabled 1",
            "cd /workspace/frappe-bench && bench get-app --branch version-16 "
            "--resolve-deps erpnext",
            "cd /workspace/frappe-bench && bench --site development.localhost "
            "install-app erpnext",
        ]

    def test_bench_init_verbose_is_gated_behind_stream_output(self, monkeypatch, patched):
        # bench's OWN --verbose streams ~23k lines cwcli would otherwise just
        # decode and discard (GH #230); it must only appear when cwcli's own
        # --verbose (stream_output) is set.
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs(stream_output=True))

        bench_init_cmd = container.client.api.exec_calls[0]["command"]
        assert bench_init_cmd == (
            "cd /workspace && bench init --skip-redis-config-generation "
            "--frappe-branch version-16 frappe-bench --verbose"
        )

    def test_secrets_ride_environment_and_reach_no_surface(self, monkeypatch, patched):
        # The Decision 3 audit, pinned: values in environment= ONLY; no event,
        # warning, DTO field, or command-echo trace carries either secret.
        secret = "s3cret-admin-pw"
        db_secret = "db-r00t-pw"
        events: list = []
        container = FakeContainer()
        use_container(monkeypatch, container)
        result = core_init.init_bench(
            PROJECT,
            **bench_kwargs(admin_password=secret, db_root_password=db_secret),
            on_event=events.append,
        )

        new_site = next(
            c for c in container.client.api.exec_calls if "bench new-site" in c["command"]
        )
        assert new_site["environment"] == {
            "CWCLI_DB_ROOT_PASSWORD": db_secret,
            "CWCLI_ADMIN_PASSWORD": secret,
        }
        assert '"$CWCLI_ADMIN_PASSWORD"' in new_site["command"]
        assert secret not in new_site["command"]

        for event in events:
            blob = repr(dataclasses.asdict(event))
            assert secret not in blob
            assert db_secret not in blob

        report_blob = repr(dataclasses.asdict(result.data))
        assert secret not in report_blob
        assert db_secret not in report_blob
        for warning in result.warnings:
            assert secret not in repr(warning)

    def test_command_echo_trace_carries_dollar_refs(self, monkeypatch, patched):
        events: list = []
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs(), on_event=events.append)

        echoes = [
            e.text
            for e in events
            if isinstance(e, core_init.InitTrace) and e.code == "exec.command"
        ]
        new_site_echo = next(e for e in echoes if "bench new-site" in e)
        assert '"$CWCLI_ADMIN_PASSWORD"' in new_site_echo
        assert '"$CWCLI_DB_ROOT_PASSWORD"' in new_site_echo

    def test_idempotent_rerun_skips_new_site(self, monkeypatch, patched):
        container = FakeContainer(dirs_exist={BENCH_PATH, SITE_PATH})
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=True))
        assert result.data is not None
        assert result.data.site_created is False
        commands = [c["command"] for c in container.client.api.exec_calls]
        assert not any("bench new-site" in c for c in commands)


# The dev Procfile frappe/bench writes for a new bench (bench/config/templates/Procfile).
BENCH_PROCFILE = """redis_cache: redis-server config/redis_cache.conf
redis_queue: redis-server config/redis_queue.conf
web: bench serve --port 8000
socketio: /usr/bin/node apps/frappe/socketio.js
watch: bench watch
schedule: bench schedule
worker: bench worker 1>> logs/worker.log 2>> logs/worker.error.log
"""


class _LocalShell:
    def exec_run(self, cmd, **kwargs):
        done = subprocess.run(list(cmd), capture_output=True)
        return done.returncode, done.stdout


def _programs_after_init(tmp_path, container) -> list[str]:
    """Replay init's Procfile execs on a real bench Procfile, then read it as `start` does."""
    (tmp_path / "Procfile").write_text(BENCH_PROCFILE)
    for call in container.client.api.exec_calls:
        command = call["command"]
        if "Procfile" in command:
            local = command.replace(shlex.quote(BENCH_PATH), shlex.quote(str(tmp_path)))
            subprocess.run(["bash", "-c", local], check=True)
    return supervision.procfile_programs(_LocalShell(), str(tmp_path))


class TestSkipAssets:
    """`skip_assets` reaches `bench init --skip-assets`; the default build is unchanged."""

    def test_skip_assets_leaves_no_watch_program(self, monkeypatch, patched, tmp_path):
        container = FakeContainer()
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(skip_assets=True))
        programs = _programs_after_init(tmp_path, container)
        assert "watch" not in programs
        assert {"web", "socketio", "schedule", "worker"} <= set(programs)
        (skipped,) = [w for w in result.warnings if w.code == "init.assets_skipped"]
        assert f"cwcli run {PROJECT} --path {BENCH_PATH} setup procfile" in skipped.text

    def test_default_keeps_the_watch_program(self, monkeypatch, patched, tmp_path):
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs())
        assert "watch" in _programs_after_init(tmp_path, container)

    def test_skip_assets_reaches_bench_init_and_erpnext_get_app(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        result = core_init.init_bench(
            PROJECT, **bench_kwargs(skip_assets=True, install_erpnext=True)
        )
        commands = [c["command"] for c in container.client.api.exec_calls]
        assert next(c for c in commands if "bench init" in c) == (
            "cd /workspace && bench init --skip-redis-config-generation "
            "--frappe-branch version-16 --skip-assets frappe-bench"
        )
        # ERPNext's get-app builds assets too, so it must skip them as well.
        assert next(c for c in commands if "bench get-app" in c).endswith(
            "--resolve-deps --skip-assets erpnext"
        )
        # The user is told the UI needs a build, with a command they can run.
        skipped = [w for w in result.warnings if w.code == "init.assets_skipped"]
        assert len(skipped) == 1
        # It names the new bench, so it is runnable on a multi-bench instance.
        assert f"cwcli run {PROJECT} --path {BENCH_PATH} build" in skipped[0].text

    def test_default_never_skips_assets(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(install_erpnext=True))
        commands = [c["command"] for c in container.client.api.exec_calls]
        assert not any("--skip-assets" in c for c in commands)
        assert all(w.code != "init.assets_skipped" for w in result.warnings)

    def test_reused_bench_reports_no_skipped_assets(self, monkeypatch, patched):
        # A reused bench runs no bench init, so nothing was skipped by this run.
        container = FakeContainer(dirs_exist={BENCH_PATH})
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=True, skip_assets=True))
        assert all(w.code != "init.assets_skipped" for w in result.warnings)

    def test_reused_bench_warns_when_erpnext_get_app_skipped_assets(self, monkeypatch, patched):
        container = FakeContainer(dirs_exist={BENCH_PATH})
        use_container(monkeypatch, container)
        result = core_init.init_bench(
            PROJECT, **bench_kwargs(reuse_bench=True, skip_assets=True, install_erpnext=True)
        )
        commands = [c["command"] for c in container.client.api.exec_calls]
        assert not any("bench init" in c for c in commands)
        assert any("--skip-assets erpnext" in c for c in commands)
        skipped = [w for w in result.warnings if w.code == "init.assets_skipped"]
        assert len(skipped) == 1
        assert "watch" not in skipped[0].text


class TestCustomFrappeUrl:
    """A fork's repo URL reaches `bench init --frappe-path`; omitting it is unchanged."""

    def test_frappe_url_reaches_bench_init_as_frappe_path(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(
            PROJECT,
            **bench_kwargs(frappe_url="https://github.com/me/frappe", frappe_ref="my-feature"),
        )
        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init = next(c for c in commands if "bench init" in c)
        # The custom repo is passed to bench's own --frappe-path, and the ref stays
        # the branch/tag to check out within it.
        assert "--frappe-path https://github.com/me/frappe" in bench_init
        assert "--frappe-branch my-feature" in bench_init

    def test_omitting_frappe_url_never_adds_frappe_path(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs())
        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init = next(c for c in commands if "bench init" in c)
        # Default (upstream frappe/frappe) build: no --frappe-path at all.
        assert "--frappe-path" not in bench_init

    def test_frappe_url_is_shell_quoted(self, monkeypatch, patched):
        # A URL with a shell metacharacter (a query string's `&`) must not break
        # out of the bench init command line.
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(
            PROJECT, **bench_kwargs(frappe_url="https://example.com/frappe.git?a=1&b=2")
        )
        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init = next(c for c in commands if "bench init" in c)
        assert "'https://example.com/frappe.git?a=1&b=2'" in bench_init

    def test_private_frappe_url_fetch_is_wrapped_in_the_credential_bridge(
        self, monkeypatch, patched
    ):
        # A private fork's `bench init` clone must run INSIDE the credential
        # bridge so it authenticates through the host's gh/glab, exactly as
        # apps install/update do - not silently unwrapped (PR fix).
        container = FakeContainer()
        use_container(monkeypatch, container)
        spy = _BridgeSpy()
        monkeypatch.setattr(core_init.credbridge, "credential_bridge", spy)

        core_init.init_bench(
            PROJECT,
            **bench_kwargs(frappe_url="https://github.com/me/frappe", frappe_ref="my-feature"),
        )

        # Stood up for THIS frappe container, keyed on the bench under the mount.
        assert spy.calls == [(container, BENCH_PATH)]
        # ...and the `bench init` clone ran while the bridge was active (between
        # __enter__ and __exit__), proving the fetch is genuinely wrapped.
        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init_idx = next(i for i, c in enumerate(commands) if "bench init" in c)
        assert spy.enter_len <= bench_init_idx < spy.exit_len

    def test_default_init_never_stands_up_the_credential_bridge(self, monkeypatch, patched):
        # No custom fork -> upstream public frappe/frappe; the common path is
        # left untouched (the bridge is never stood up).
        container = FakeContainer()
        use_container(monkeypatch, container)
        spy = _BridgeSpy()
        monkeypatch.setattr(core_init.credbridge, "credential_bridge", spy)

        core_init.init_bench(PROJECT, **bench_kwargs())

        assert spy.calls == []


class TestVersionGating:
    def _v14_container(self, api=None):
        return FakeContainer(
            api=api,
            exec_run_responses={
                "ls ~/.pyenv/versions": (0, b"3.10.14 3.11.2"),
                "ls ~/.nvm/versions/node/": (0, b"v16.20.2 v22.22.0"),
                "npm install -g yarn": (0, b""),
            },
        )

    def test_v14_gates_python_node_and_mariadb_flag(self, monkeypatch, patched):
        container = self._v14_container()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs(frappe_ref="version-14"))

        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init = next(c for c in commands if "bench init" in c)
        assert "PYENV_VERSION=3.10.14" in bench_init
        assert "nvm use v16.20.2" in bench_init
        new_site = next(c for c in commands if "bench new-site" in c)
        assert "--no-mariadb-socket" in new_site
        assert "--mariadb-user-host-login-scope" not in new_site

    def test_v14_tag_gates_like_its_branch(self, monkeypatch, patched):
        container = self._v14_container()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs(frappe_ref="v14.80.0"))
        commands = [c["command"] for c in container.client.api.exec_calls]
        new_site = next(c for c in commands if "bench new-site" in c)
        assert "--no-mariadb-socket" in new_site

    def test_v16_uses_container_defaults(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs())
        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init = next(c for c in commands if "bench init" in c)
        assert "PYENV_VERSION" not in bench_init
        assert "nvm use" not in bench_init
        # No pyenv installation or version probe on the modern default.
        assert not any("pyenv install" in s for s in container.exec_run_calls)

    def test_yarn_failure_is_a_warning_not_an_error(self, monkeypatch, patched):
        container = FakeContainer(
            exec_run_responses={
                "ls ~/.pyenv/versions": (0, b"3.10.14"),
                "ls ~/.nvm/versions/node/": (0, b"v16.20.2"),
                "npm install -g yarn": (1, b"yarn kaboom"),
            },
        )
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(frappe_ref="version-14"))
        assert result.status is Status.WARNING
        assert any(w.code == "yarn.install_failed" for w in result.warnings)
        # The run still completed.
        assert result.data is not None and result.data.site_created is True

    def test_pyenv_install_failure_is_soft(self, monkeypatch, patched):
        container = FakeContainer(
            exec_run_responses={
                "ls ~/.pyenv/versions": (0, b""),  # nothing installed
                "pyenv install --list": (0, b"  3.10.13\n  3.10.14\n"),
                "pyenv install 3.10.14": (1, b"build failed"),
                "ls ~/.nvm/versions/node/": (0, b"v16.20.2"),
                "npm install -g yarn": (0, b""),
            },
        )
        use_container(monkeypatch, container)
        events: list = []
        result = core_init.init_bench(
            PROJECT, **bench_kwargs(frappe_ref="version-14"), on_event=events.append
        )
        assert result.status is Status.WARNING
        assert any(w.code == "python.install_failed" for w in result.warnings)
        # bench init ran WITHOUT the pyenv prefix (soft fall-through, as today).
        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init = next(c for c in commands if "bench init" in c)
        assert "PYENV_VERSION" not in bench_init
        notices = [e for e in events if isinstance(e, core_init.InitNotice)]
        assert any(n.code == "python.installing" for n in notices)

    def test_v13_pins_setuptools_and_failure_is_a_warning(self, monkeypatch, patched):
        container = FakeContainer(
            exec_run_responses={
                "ls ~/.pyenv/versions": (0, b"3.9.19"),
                "ls ~/.nvm/versions/node/": (0, b"v14.21.3"),
                "npm install -g yarn": (0, b""),
                "setuptools<82": (1, b"pip exploded"),
            },
        )
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(frappe_ref="version-13"))
        assert any("setuptools<82" in s for s in container.exec_run_calls)
        assert any(w.code == "setuptools.pin_failed" for w in result.warnings)

    def test_v13_installs_with_pip_not_uv(self, monkeypatch, patched):
        # The image's uv rejects PyPDF2 1.26.0's pre-POSIX tar sdist, so v13's
        # bench init and ERPNext fetch must run with bench's uv switched off.
        container = FakeContainer(
            exec_run_responses={
                "ls ~/.pyenv/versions": (0, b"3.9.19"),
                "ls ~/.nvm/versions/node/": (0, b"v14.21.3"),
                "npm install -g yarn": (0, b""),
            },
        )
        use_container(monkeypatch, container)
        core_init.init_bench(
            PROJECT,
            **bench_kwargs(
                frappe_ref="version-13", install_erpnext=True, erpnext_branch="version-13"
            ),
        )
        commands = [c["command"] for c in container.client.api.exec_calls]
        bench_init = next(c for c in commands if "bench init" in c)
        assert "BENCH_DISABLE_UV=1 PYENV_VERSION=3.9.19 bench init" in bench_init
        get_app = next(c for c in commands if "get-app" in c)
        assert "BENCH_DISABLE_UV=1 bench get-app" in get_app

    def test_v14_keeps_uv(self, monkeypatch, patched):
        container = self._v14_container()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs(frappe_ref="version-14"))
        commands = [c["command"] for c in container.client.api.exec_calls]
        assert not any("BENCH_DISABLE_UV" in c for c in commands)


class TestAxiInitVerbIsRegistered:
    """The ``axi init`` verb SHIPPED (``add-axi-init-verb``, captain-approved
    2026-07-16 in principle, go 2026-07-17). It was DEFERRED, never refused, by
    ``migrate-init-core`` design Decision 9: unlike ``axi open`` (whose
    interactive branch consumes the process that owes the TOON document), this
    verb is buildable, and the two-call core shape made it thin. It is a thin
    TOON-rendering frontend over the UNCHANGED ``core.init_instance`` then
    ``core.init_bench``. This test replaces the former deferral assertion so the
    shipped verb cannot silently regress out of the registry."""

    def test_axi_registry_has_an_init_command(self):
        from caffeinated_whale_cli.commands import axi as axi_mod

        registered = {c.name for c in axi_mod.app.registered_commands}
        assert "init" in registered


class TestCorePurity:
    def test_the_core_prints_nothing_at_all(self, monkeypatch, tmp_path, patched, capsys):
        s = instance_setup(monkeypatch, tmp_path)
        core_init.init_instance(PROJECT, port=18000)
        container = FakeContainer()
        use_container(monkeypatch, container)
        core_init.init_bench(PROJECT, **bench_kwargs(install_erpnext=True))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""
        assert s.host_calls  # the run actually did the work

    def test_dtos_are_plain_data(self, monkeypatch, patched):
        container = FakeContainer()
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs())
        report = dataclasses.asdict(result.data)
        assert report == {
            "project": PROJECT,
            "bench_name": "frappe-bench",
            "bench_path": BENCH_PATH,
            "site_name": SITE,
            "bench_created": True,
            "site_created": True,
            "erpnext_installed": False,
            "processes_restarted": [],
            "ok": True,
        }
        up = dataclasses.asdict(core_init.InstanceUp(project=PROJECT, conf_dir="/x"))
        assert up == {"project": PROJECT, "conf_dir": "/x"}


# ------------------------------------------------------------------ database root password

# The live frappe_docker template's MariaDB service, verbatim in the lines the
# password rewrite touches: the hardcoded root password a new instance used to
# keep no matter what password init was given.
COMPOSE_WITH_MARIADB_ENV = """services:
  mariadb:
    image: docker.io/mariadb:11.8
    environment:
      MYSQL_ROOT_PASSWORD: 123
      MARIADB_AUTO_UPGRADE: 1
    volumes:
      - mariadb-data:/var/lib/mysql
  frappe:
    image: docker.io/frappe/bench:latest
    volumes:
      - ..:/workspace:cached
    working_dir: /workspace/development
volumes:
  mariadb-data:
"""


def _fresh_compose(monkeypatch, tmp_path, *, volume_exists=False):
    s = instance_setup(monkeypatch, tmp_path, seed_compose=False)
    monkeypatch.setattr(
        urllib.request, "urlretrieve", lambda url, dest: dest.write_text(COMPOSE_WITH_MARIADB_ENV)
    )
    monkeypatch.setattr(core_init, "_mariadb_volume_exists", lambda _p: volume_exists)
    return s


class TestDbRootPassword:
    """The password given to init is the one MariaDB is created with (the 1045 bug)."""

    def test_given_password_becomes_mariadbs_root_password(self, monkeypatch, tmp_path, patched):
        s = _fresh_compose(monkeypatch, tmp_path)
        result = core_init.init_instance(PROJECT, port=18000, db_root_password="Ch0sen-pw")

        assert result.status is Status.OK
        content = s.compose_path.read_text()
        assert "MYSQL_ROOT_PASSWORD" not in content
        assert "MARIADB_ROOT_PASSWORD_FILE: /run/secrets/db_root_password" in content
        assert "file: ./db-root-password" in content
        # The value itself never lands in the compose file.
        assert "Ch0sen-pw" not in content
        secret = s.compose_path.parent / "db-root-password"
        assert secret.read_text() == "Ch0sen-pw"
        assert secret.stat().st_mode & 0o777 == 0o600

    def test_blank_or_default_password_leaves_the_compose_as_downloaded(
        self, monkeypatch, tmp_path, patched
    ):
        for given in (None, "", "123"):
            s = _fresh_compose(monkeypatch, tmp_path)
            core_init.init_instance(PROJECT, port=18000, db_root_password=given)
            assert "MYSQL_ROOT_PASSWORD: 123" in s.compose_path.read_text()
            assert not (s.compose_path.parent / "db-root-password").exists()
            s.compose_path.unlink()

    def test_existing_database_is_never_repointed_and_says_so(self, monkeypatch, tmp_path, patched):
        s = _fresh_compose(monkeypatch, tmp_path, volume_exists=True)
        events: list = []
        core_init.init_instance(
            PROJECT, port=18000, db_root_password="Ch0sen-pw", on_event=events.append
        )

        assert "MYSQL_ROOT_PASSWORD: 123" in s.compose_path.read_text()
        assert not (s.compose_path.parent / "db-root-password").exists()
        # An event, so a frontend shows it even when the init then fails.
        notices = [e.code for e in events if isinstance(e, core_init.InitNotice)]
        assert "init.db_password_not_applied" in notices

    def test_unknown_database_state_refuses_rather_than_starting_mariadb_with_123(
        self, monkeypatch, tmp_path, patched
    ):
        s = _fresh_compose(monkeypatch, tmp_path, volume_exists=None)
        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000, db_root_password="Ch0sen-pw")

        assert exc.value.kind is ErrorKind.DOCKER
        assert exc.value.code == "init.db_state_unknown"
        assert not s.compose_path.exists()
        assert not (s.compose_path.parent / "db-root-password").exists()

    def test_unsupported_template_leaves_no_compose_so_the_retry_is_a_fresh_instance(
        self, monkeypatch, tmp_path, patched
    ):
        s = instance_setup(monkeypatch, tmp_path, seed_compose=False)
        reshaped = COMPOSE_WITH_MARIADB_ENV.replace("      MYSQL_ROOT_PASSWORD: 123\n", "")
        monkeypatch.setattr(
            urllib.request, "urlretrieve", lambda url, dest: dest.write_text(reshaped)
        )
        monkeypatch.setattr(core_init, "_mariadb_volume_exists", lambda _p: False)

        with pytest.raises(CwcliError) as exc:
            core_init.init_instance(PROJECT, port=18000, db_root_password="Ch0sen-pw")
        assert exc.value.code == "compose.db_password_unsupported"
        assert not s.compose_path.exists()

        # The hint's retry, without a password, still gets every fresh-instance customization.
        core_init.init_instance(PROJECT, port=18000)
        content = s.compose_path.read_text()
        assert "- ../data:/workspace:cached" in content
        assert '      - "18000-18005:8000-8005"' in content

    def test_new_site_uses_the_remembered_password_when_none_is_given(
        self, monkeypatch, tmp_path, patched
    ):
        _fresh_compose(monkeypatch, tmp_path)
        core_init.init_instance(PROJECT, port=18000, db_root_password="Ch0sen-pw")
        api = FakeApi()
        use_container(monkeypatch, FakeContainer(api=api))

        core_init.init_bench(PROJECT, **bench_kwargs())

        new_site = next(c for c in api.exec_calls if "bench new-site" in c["command"])
        assert new_site["environment"]["CWCLI_DB_ROOT_PASSWORD"] == "Ch0sen-pw"
        assert "Ch0sen-pw" not in new_site["command"]

    def test_rejected_root_password_is_named_in_the_error(self, monkeypatch, patched):
        # The captain's failure, streamed the way the web UI job streams it.
        api = FakeApi(
            fail_command="bench new-site",
            fail_output=b'Traceback...\nMySQLdb.OperationalError: (1045, "Access denied for '
            b"user 'root'@'172.23.0.5' (using password: YES)\")\n",
        )
        use_container(monkeypatch, FakeContainer(api=api))
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs(stream_output=True))

        assert exc.value.code == "init.exec_failed"
        assert exc.value.message.startswith("MariaDB rejected the password for database user")
        assert "1045" in exc.value.detail["output"]


class TestRetryAfterFailedPull:
    """A creation whose image pull failed leaves conf/ and data/ behind; the retry continues."""

    def test_same_inputs_continue_from_the_leftover_project_instead_of_refusing(
        self, monkeypatch, tmp_path, patched
    ):
        s = _fresh_compose(monkeypatch, tmp_path)
        downloads = []
        monkeypatch.setattr(
            urllib.request,
            "urlretrieve",
            lambda url, dest: downloads.append(url) or dest.write_text(COMPOSE_WITH_MARIADB_ENV),
        )
        healthy_run = subprocess.run
        pulls = []

        def failing_pull(cmd, cwd=None, capture_output=False, **kwargs):
            if "pull" in cmd:
                pulls.append(cmd)
                return SimpleNamespace(
                    returncode=1,
                    stdout=b"",
                    stderr=b"error getting credentials - err: exit status 1, out: ``",
                )
            return healthy_run(cmd, cwd=cwd, capture_output=capture_output, **kwargs)

        monkeypatch.setattr(subprocess, "run", failing_pull)
        monkeypatch.setattr(core_init.time, "sleep", lambda _s: None)
        with pytest.raises(CwcliError) as failed:
            core_init.init_instance(PROJECT, port=18000, db_root_password="Ch0sen-pw")
        assert failed.value.code == "compose.credential_helper"
        left_behind = s.compose_path.read_text()
        assert (s.compose_path.parent.parent / "data").is_dir()

        monkeypatch.setattr(subprocess, "run", healthy_run)
        result = core_init.init_instance(PROJECT, port=18000, db_root_password="Ch0sen-pw")

        assert result.status is Status.OK
        assert downloads == [core_init._COMPOSE_URL]  # the leftover compose was reused
        content = s.compose_path.read_text()
        assert content == left_behind
        assert "- ../data:/workspace:cached" in content
        assert '      - "18000-18005:8000-8005"' in content
        assert (s.compose_path.parent / "db-root-password").read_text() == "Ch0sen-pw"


class TestInitBenchChecksTheRootPasswordFirst:
    """A wrong MariaDB root password used to fail only at ``bench new-site``,
    minutes into the build; it is now refused before the first build step."""

    DENIED = (1, (None, b"ERROR 1045 (28000): Access denied for user 'root'@'172.21.0.5'"))

    def test_a_wrong_password_builds_nothing(self, monkeypatch, patched):
        container = FakeContainer(exec_run_responses={"SELECT 1": self.DENIED})
        use_container(monkeypatch, container)
        with pytest.raises(CwcliError) as exc:
            core_init.init_bench(PROJECT, **bench_kwargs(db_root_password="wrong"))
        assert exc.value.code == "db.root_password_wrong"
        assert container.client.api.exec_calls == []  # no bench init, no new-site
        assert patched.added == []  # not even registered as a search path

    def test_a_site_that_already_exists_needs_no_password(self, monkeypatch, patched):
        container = FakeContainer(
            dirs_exist={BENCH_PATH, SITE_PATH}, exec_run_responses={"SELECT 1": self.DENIED}
        )
        use_container(monkeypatch, container)
        result = core_init.init_bench(PROJECT, **bench_kwargs(reuse_bench=True))
        assert result.status is not Status.NEEDS_CHOICE
        assert not any("SELECT 1" in c for c in container.exec_run_calls)
