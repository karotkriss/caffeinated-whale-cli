"""Regression tests for host-uid alignment and its matching-id/platform no-op paths."""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from caffeinated_whale_cli.core import docker as core_docker
from caffeinated_whale_cli.core.errors import CwcliError, ErrorKind

# The frappe/bench image's own /etc/passwd (v5.31): the system accounts a remapped
# `frappe` must never share a uid with, then `frappe` itself.
IMAGE_PASSWD = """root:x:0:0:root:/root:/bin/bash
daemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin
www-data:x:33:33:www-data:/var/www:/usr/sbin/nologin
nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin
systemd-network:x:998:998:systemd Network Management:/:/usr/sbin/nologin
redis:x:100:101::/var/lib/redis:/usr/sbin/nologin
frappe:x:{uid}:1000::/home/frappe:/bin/sh
"""


class FakeContainer:
    """Answers the ``id -u/-g frappe``, app-source discovery, and ``stat`` probes,
    captures the remap exec.

    ``workspace_owner`` is what a ``stat -c '%u:%g' <path>`` returns for a bench path
    or app source with no explicit owner (defaults to the container frappe user's own
    uid/gid, the migrated workspace's real owner); ``owners`` overrides it per path
    (so a half-fixed instance can report the bench as already-correct while an app
    repo is not); ``app_sources`` is what the ``apps/*`` symlink-resolution probe
    returns (the real out-of-bench app source dirs a devcontainer bench points at);
    ``workspace_present=False`` makes stat report the path absent (a fresh init whose
    bench dir does not exist yet). ``passwd`` is the container's ``/etc/passwd``
    (defaults to the frappe/bench image's own system accounts plus ``frappe``);
    ``stats`` records every owner probe, so a test can assert none ran."""

    def __init__(
        self,
        *,
        frappe_uid,
        frappe_gid,
        remap_code=0,
        remap_out=b"",
        workspace_owner=None,
        workspace_present=True,
        app_sources=None,
        owners=None,
        passwd=None,
    ):
        self.frappe_uid = frappe_uid
        self.frappe_gid = frappe_gid
        self.remap_code = remap_code
        self.remap_out = remap_out
        self.workspace_owner = workspace_owner or f"{frappe_uid}:{frappe_gid}"
        self.workspace_present = workspace_present
        self.app_sources = list(app_sources or [])
        self.owners = dict(owners or {})
        self.passwd = IMAGE_PASSWD.format(uid=frappe_uid) if passwd is None else passwd
        self.remap_scripts: list[str] = []
        self.remap_user: str | None = None
        self.events: list[str] = []
        self.stats: list[str] = []

    def kill(self, signal):
        self.events.append(signal)

    def exec_run(self, cmd, **kwargs):
        if cmd == ["kill", "-CONT", "1"]:
            self.events.append("in-container SIGCONT")
            return 0, b""
        if cmd and cmd[0] == "id":
            val = self.frappe_uid if "-u" in cmd else self.frappe_gid
            return 0, (b"" if val is None else f"{val}\n".encode())
        if cmd == ["cat", "/etc/passwd"]:
            return (1, b"") if self.passwd is False else (0, self.passwd.encode())
        if cmd and cmd[0] == "stat":
            self.stats.append(cmd[3])
            if not self.workspace_present:
                return 1, b"stat: cannot statx: No such file or directory\n"
            owner = self.owners.get(cmd[3], self.workspace_owner)
            return 0, f"{owner}\n".encode()
        # the app-source discovery probe (`for d in <bench>/apps/*/ ... readlink -f`)
        if cmd and cmd[0] == "bash" and "for d in" in cmd[2] and "readlink -f" in cmd[2]:
            return 0, ("\n".join(self.app_sources) + "\n").encode()
        # the `bash -c "<remap>"` root exec
        self.events.append("remap")
        self.remap_user = kwargs.get("user")
        self.remap_scripts.append(cmd[2])
        return self.remap_code, self.remap_out


@pytest.fixture
def host_1001(monkeypatch):
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)


def test_matching_ids_still_repair_home_when_requested(monkeypatch):
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1000)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    assert core_docker.align_container_user_to_host(c, chown_home=True) == (False, None)
    assert c.remap_scripts
    assert "chown 1000:1000 /home/frappe" in c.remap_scripts[0]


def test_matching_ids_without_home_repair_are_a_noop(monkeypatch):
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1000)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    assert core_docker.align_container_user_to_host(c) == (False, None)
    assert c.remap_scripts == []


def test_remaps_uid_and_gid_as_root_with_home_chown(host_1001):
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    remapped, err = core_docker.align_container_user_to_host(c, chown_home=True)
    assert (remapped, err) == (True, None)
    assert c.remap_user == "root"
    script = c.remap_scripts[0]
    assert "groupmod -o -g 1001 frappe" in script
    assert "chown 1001:1001 /home/frappe" in script
    # NEVER a full recursive chown of the home tree - that is what forced the
    # baked pyenv/nvm toolchain's overlayfs copy-up (79s measured; see
    # core/docker.py's _CHOWN_HOME_* constants for the narrowed replacement).
    assert "chown -R 1001:1001 /home/frappe " not in script
    assert not script.rstrip().endswith("chown -R 1001:1001 /home/frappe")


def test_an_identity_change_runs_with_pid1_frozen(host_1001):
    """A PID 1 running as `frappe` must not be able to die mid-remap: its exit would
    kill the exec and strand the bench and `frappe` on different uids."""
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c)
    assert c.events == ["SIGSTOP", "remap"]


@pytest.mark.parametrize("fail_at", [None, "chown", "sed"])
def test_the_remap_script_thaws_pid1_itself_after_the_chain(host_1001, tmp_path, fail_at):
    """The thaw rides in the in-container script, after the whole chain whatever its
    outcome, so an interrupted cwcli cannot thaw PID 1 while the chain still runs.
    Executed under a real bash with the container tools stubbed on PATH."""
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c)
    log = tmp_path / "log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("chown", "groupmod", "sed"):
        stub = bin_dir / tool
        stub.write_text(
            f'#!/bin/sh\necho {tool} >> "{log}"\n[ "$FAIL_AT" = {tool} ] && exit 3\nexit 0\n'
        )
        stub.chmod(0o755)
    bash_env = tmp_path / "env.sh"
    bash_env.write_text(f'kill() {{ echo "kill $*" >> "{log}"; }}\n')

    proc = subprocess.run(
        ["bash", "-c", c.remap_scripts[0]],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "BASH_ENV": str(bash_env),
            "FAIL_AT": fail_at or "",
        },
    )

    ran = log.read_text().splitlines()
    assert ran[-1] == "kill -CONT 1", ran
    assert ran.count("kill -CONT 1") == 1
    if fail_at is None:
        assert ran == ["chown", "groupmod", "sed", "kill -CONT 1"]
        assert proc.returncode == 0
    else:
        assert ran[-2] == fail_at and proc.returncode == 3


def test_a_pre_exec_interrupt_leaves_pid1_for_the_next_start_to_thaw(host_1001):
    """An interrupt before Docker starts the exec has no in-container thaw; the next
    core.start owns recovery through an in-container SIGCONT before its liveness check."""

    class Interrupted(FakeContainer):
        def exec_run(self, cmd, **kwargs):
            if cmd and cmd[0] == "bash":
                raise KeyboardInterrupt
            return super().exec_run(cmd, **kwargs)

    c = Interrupted(frappe_uid=1000, frappe_gid=1000)
    with pytest.raises(KeyboardInterrupt):
        core_docker.align_container_user_to_host(c)
    assert c.events == ["SIGSTOP"]


def test_pid1_is_thawed_even_when_the_remap_exec_fails(host_1001):
    from docker.errors import APIError

    class DiesMidExec(FakeContainer):
        def exec_run(self, cmd, **kwargs):
            if cmd and cmd[0] == "bash":
                raise APIError("connection lost")
            return super().exec_run(cmd, **kwargs)

    c = DiesMidExec(frappe_uid=1000, frappe_gid=1000)
    remapped, err = core_docker.align_container_user_to_host(c)
    assert remapped is False and err is not None
    assert c.events == ["SIGSTOP", "in-container SIGCONT"]


def test_a_home_repair_without_an_identity_change_does_not_freeze(monkeypatch):
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1000)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c, chown_home=True)
    assert c.events == ["remap"]


def test_uid_change_never_uses_usermod(host_1001):
    """`usermod -u` unconditionally chowns the target's entire $HOME as a
    documented side effect (measured ~90s / a full 1.28 GB overlayfs copy-up on
    a real image, reproduced twice) - the actual cost this function used to
    blame entirely on the separate `chown -R`. The uid must be changed by
    editing /etc/passwd directly, which does not walk the filesystem at all;
    `usermod` reappearing here would silently reintroduce that walk."""
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c, chown_home=True)
    assert "usermod" not in c.remap_scripts[0]


def _host_sed_is_gnu() -> bool:
    try:
        out = subprocess.run(["sed", "--version"], capture_output=True, text=True)
    except OSError:
        return False
    return out.returncode == 0 and "GNU" in out.stdout


# The edit runs inside the Debian frappe container, so only GNU sed is a faithful
# oracle; BSD sed (macOS) parses `sed -i '<expr>'` as a backup suffix and fails.
@pytest.mark.skipif(not _host_sed_is_gnu(), reason="needs GNU sed, as in the frappe container")
def test_sed_uid_edit_matches_real_usermod_output():
    """The sed replacement must produce the exact /etc/passwd row `usermod -u`
    would have (verified against a real `usermod` run): only the uid field
    (3rd column) changes, gid/home/shell and every other user's row untouched."""
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    with tempfile.TemporaryDirectory() as tmp:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(core_docker.os, "getuid", lambda: 1001)
            m.setattr(core_docker.os, "getgid", lambda: 1000)  # gid unchanged this run
            core_docker.align_container_user_to_host(c)
        script = c.remap_scripts[0]
        sed_cmd = re.search(r"sed -i '[^']*' /etc/passwd", script).group(0)

        passwd = Path(tmp) / "passwd"
        passwd.write_text(
            "root:x:0:0:root:/root:/bin/bash\n"
            "frappe:x:1000:1000::/home/frappe:/bin/sh\n"
            "other:x:1000:1000::/home/other:/bin/sh\n"
        )
        # `-i.bak`: BSD sed (a macOS host) reads a bare `-i`'s next word as the suffix.
        host_cmd = sed_cmd.replace("sed -i ", "sed -i.bak ", 1).replace("/etc/passwd", str(passwd))
        subprocess.run(host_cmd, shell=True, check=True)

        lines = passwd.read_text().splitlines()
        assert lines[0] == "root:x:0:0:root:/root:/bin/bash"
        assert lines[1] == "frappe:x:1001:1000::/home/frappe:/bin/sh"
        # A different user sharing the OLD uid must be left alone - the edit
        # is anchored to the "frappe:" row, not a blind uid substitution.
        assert lines[2] == "other:x:1000:1000::/home/other:/bin/sh"


def test_home_chown_is_narrowed_to_provisioning_write_paths(host_1001):
    """The chown must re-own only what `_install_pyenv_python`/`_install_nvm_node`
    (core/init.py) actually write, never the baked toolchain beneath them - a
    drifted list here silently re-introduces the full-tree chown's slowness."""
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c, chown_home=True)
    script = c.remap_scripts[0]
    steps = script.split(" && ")
    recursive_steps = [step for step in steps if "chown -R" in step]
    shallow_steps = [
        step
        for step in steps
        if "chown -R" not in step
        and any(path in step for path in core_docker._CHOWN_HOME_SHALLOW_DIRS)
    ]

    for path in core_docker._CHOWN_HOME_RECURSIVE_DIRS:
        assert any(path in step for step in recursive_steps)
    for path in core_docker._CHOWN_HOME_SHALLOW_DIRS:
        assert any(path in step for step in shallow_steps)

    # Mutable manager state must be recursive: login shells rewrite pyenv's
    # existing shims, while pyenv, nvm, and npm all write beneath private cache
    # or alias directories. Leaving their baked files at the old uid makes the
    # first post-remap login shell or v14 tool install fail with EACCES.
    for path in (
        "/home/frappe/.npm",
        "/home/frappe/.pyenv/cache",
        "/home/frappe/.pyenv/shims",
        "/home/frappe/.nvm/.cache",
        "/home/frappe/.nvm/alias",
    ):
        assert any(path in step for step in recursive_steps)

    # Installed interpreters remain shallow. Recursing into either tree is the
    # expensive baked-toolchain copy-up this change exists to avoid.
    for path in ("/home/frappe/.pyenv/versions", "/home/frappe/.nvm/versions/node"):
        assert any(path in step for step in shallow_steps)
        assert not any(path in step for step in recursive_steps)


def test_home_chown_skips_missing_paths_without_hiding_failures(host_1001):
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c, chown_home=True)
    script = c.remap_scripts[0]

    assert "|| true" not in script
    paths = (*core_docker._CHOWN_HOME_RECURSIVE_DIRS, *core_docker._CHOWN_HOME_SHALLOW_DIRS)
    for path in paths:
        assert f"[ ! -e {path} ] || chown" in script


def test_uid_change_repairs_runtime_home_state_without_copying_the_toolchain(host_1001):
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c)  # chown_home defaults False
    script = c.remap_scripts[0]

    # A recreated container needs this even outside first provisioning: its login
    # shell runs `pyenv rehash`, which fails before the requested command when the
    # existing shims still belong to the image uid.
    assert "chown -R 1001:1001 /home/frappe/.pyenv/shims" in script
    assert "chown 1001:1001 /home/frappe/.pyenv/versions" in script
    assert "chown -R 1001:1001 /home/frappe/.pyenv/versions" not in script
    assert "chown -R 1001:1001 /home/frappe/.nvm/versions/node" not in script


def test_gid_only_change_does_not_repair_home_without_request(monkeypatch):
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    core_docker.align_container_user_to_host(c)
    assert "chown" not in c.remap_scripts[0]


def test_failed_remap_is_a_soft_warning_not_a_raise(host_1001):
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000, remap_code=1, remap_out=b"boom")
    remapped, err = core_docker.align_container_user_to_host(c)
    assert remapped is False
    assert err is not None and "boom" in err


def test_unreadable_ids_are_a_soft_warning(monkeypatch):
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    c = FakeContainer(frappe_uid=None, frappe_gid=None)
    remapped, err = core_docker.align_container_user_to_host(c)
    assert remapped is False
    assert err is not None
    assert c.remap_scripts == []  # never attempted the remap on unknown ids


def test_no_op_on_a_platform_without_getuid(monkeypatch):
    """Windows Python has no os.getuid/getgid; must no-op, never AttributeError."""
    monkeypatch.delattr(core_docker.os, "getuid", raising=False)
    monkeypatch.delattr(core_docker.os, "getgid", raising=False)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    assert core_docker.align_container_user_to_host(c, chown_home=True) == (False, None)
    assert c.remap_scripts == []


class TestEnsureComposeAvailable:
    """The ``docker compose version`` preflight init/scale both run up front, so
    a bare Docker Engine host missing the v2 plugin fails clean before either
    command creates any state, instead of mid-run as a raw subprocess error."""

    def test_present_is_a_silent_no_op(self, monkeypatch):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(
                returncode=0, stdout=b"Docker Compose version v2.29.1", stderr=b""
            )

        monkeypatch.setattr(core_docker.subprocess, "run", fake_run)
        core_docker.ensure_compose_available()  # must not raise
        assert calls == [["docker", "compose", "version"]]

    def test_nonzero_exit_is_a_typed_precondition_with_an_install_hint(self, monkeypatch):
        def fake_run(cmd, **kwargs):
            return SimpleNamespace(
                returncode=1, stdout=b"", stderr=b"docker: 'compose' is not a docker command"
            )

        monkeypatch.setattr(core_docker.subprocess, "run", fake_run)
        with pytest.raises(CwcliError) as exc:
            core_docker.ensure_compose_available()
        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "compose.unavailable"
        assert "docker-compose-plugin" in (exc.value.hint or "")

    def test_missing_docker_binary_is_also_a_typed_precondition(self, monkeypatch):
        def fake_run(cmd, **kwargs):
            raise FileNotFoundError("docker not found")

        monkeypatch.setattr(core_docker.subprocess, "run", fake_run)
        with pytest.raises(CwcliError) as exc:
            core_docker.ensure_compose_available()
        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "compose.unavailable"

    def test_hanging_probe_is_bounded_and_typed(self, monkeypatch):
        def fake_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

        monkeypatch.setattr(core_docker.subprocess, "run", fake_run)
        with pytest.raises(CwcliError) as exc:
            core_docker.ensure_compose_available()
        assert exc.value.kind is ErrorKind.PRECONDITION
        assert exc.value.code == "compose.unavailable"


# --------------------------- shared-mode alignment (stable service uid/gid) ------


def test_shared_mode_aligns_to_service_uid_not_host(monkeypatch):
    """Shared mode targets the STABLE cwcli service uid/gid, never os.getuid().

    Aligning to whoever ran cwcli is what ping-pongs the frappe uid between users
    on a shared container (report 2.4/6.2). Here the host uid (1001) must be
    IGNORED in favour of the service account (9000)."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 9000)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 9000)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    remapped, err = core_docker.align_container_user_to_host(
        c, bench_paths=["/workspace/frappe-bench"]
    )
    assert (remapped, err) == (True, None)
    script = c.remap_scripts[0]
    assert "groupmod -o -g 9000 frappe" in script
    assert "chown 9000:9000 /home/frappe" in script
    assert "1001" not in script  # the host uid is deliberately not used in shared mode
    # The remap moves `frappe` off the pre-shared uid that owns a migrated
    # instance's bind-mounted workspace, so align must ALSO re-own each resolved
    # bench dir to the new id - otherwise the remapped `frappe` user can no longer
    # write `<bench>/logs/bench.log` and `bench start` crash-loops the instance.
    assert (
        "[ ! -e /workspace/frappe-bench ] || chown -R 9000:9000 /workspace/frappe-bench" in script
    )


def test_every_reown_runs_before_the_identity_edit(monkeypatch):
    """The passwd edit kills a container whose PID 1 is a bench stack running as
    `frappe` (a devcontainer compose), and Docker kills this exec with it. With the
    re-owns queued AFTER the edit they never ran, so the next boot ran PID 1 as the
    remapped `frappe` against a bench still owned by the old uid and the instance was
    bricked (staging, 2026-09-29). Every chown must precede groupmod and the sed, the
    identity edit must be last, and `&&` must chain them so a failed re-own never
    reaches the edit."""
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 996)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 996)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_owner="1000:1000")
    assert core_docker.align_container_user_to_host(
        c, bench_paths=["/workspace/development/frappe-bench"]
    ) == (True, None)
    chain = re.search(r"\( (.*) \) \|\| rc=\$\?", c.remap_scripts[0]).group(1)
    steps = chain.split(" && ")
    edits = [i for i, step in enumerate(steps) if step.startswith(("groupmod", "sed -i"))]
    chowns = [i for i, step in enumerate(steps) if "chown" in step]
    assert edits == [len(steps) - 2, len(steps) - 1], steps
    assert chowns and max(chowns) < min(edits), steps
    assert "chown -R 996:996 /workspace/development/frappe-bench" in steps[max(chowns)]


def test_shared_mode_falls_back_to_host_when_service_account_absent(monkeypatch):
    """A half-provisioned shared box (no service account yet) degrades to the
    per-user host target rather than crashing."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: None)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: None)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
    remapped, err = core_docker.align_container_user_to_host(c)
    assert (remapped, err) == (True, None)
    assert "chown 1001:1001 /home/frappe" in c.remap_scripts[0]


def test_normal_box_remap_never_chowns_the_workspace(monkeypatch):
    """On a normal box align targets os.getuid(), which already owns the workspace
    it built, so even a real id change (a CI runner is uid 1001, the image frappe
    is 1000) must leave the bench dirs untouched when the caller passes them."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_owner="1001:1001")
    remapped, err = core_docker.align_container_user_to_host(
        c, chown_home=True, bench_paths=["/workspace/frappe-bench"]
    )
    assert (remapped, err) == (True, None)
    assert "/workspace/frappe-bench" not in c.remap_scripts[0]


def test_shared_mode_matching_owner_skips_the_workspace_reown(monkeypatch):
    """The true no-op: the frappe ids match the target AND the workspace is already
    owned by that identity, so align must not chown it even in shared mode with
    chown_home forcing the /home/frappe repair."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1000)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 1000)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 1000)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_owner="1000:1000")
    remapped, err = core_docker.align_container_user_to_host(
        c, chown_home=True, bench_paths=["/workspace/frappe-bench"]
    )
    assert (remapped, err) == (False, None)
    assert "/workspace/frappe-bench" not in c.remap_scripts[0]


def test_shared_mode_matching_ids_still_recover_a_v3_1_0_armed_workspace(monkeypatch):
    """A v3.1.0-armed instance already has `frappe` remapped to the service uid, so
    the ids match now (no id change), yet its bind-mounted workspace is still owned
    by the pre-shared uid and `bench start` crash-loops writing its log. Gating the
    re-own on the real owner MISMATCH recovers it in place: align must chown the
    bench dir to the service identity even though no id changed this call."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 9000)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 9000)
    # frappe is ALREADY at the service uid (armed by v3.1.0), but the workspace is
    # still owned by the pre-shared uid 500.
    c = FakeContainer(frappe_uid=9000, frappe_gid=9000, workspace_owner="500:500")
    remapped, err = core_docker.align_container_user_to_host(
        c, bench_paths=["/workspace/frappe-bench"]
    )
    assert err is None
    assert remapped is False  # no id change this call
    script = c.remap_scripts[0]
    assert (
        "[ ! -e /workspace/frappe-bench ] || chown -R 9000:9000 /workspace/frappe-bench" in script
    )


def test_shared_mode_absent_bench_dir_is_a_noop(monkeypatch):
    """A fresh init whose bench dir does not exist yet stats as absent, so there is
    no workspace to reconcile and no reown step is emitted."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1000)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 1000)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 1000)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_present=False)
    remapped, err = core_docker.align_container_user_to_host(
        c, bench_paths=["/workspace/frappe-bench"]
    )
    assert (remapped, err) == (False, None)
    assert c.remap_scripts == []


# ----------------- shared-mode: app repos symlinked outside the bench (.hdsrc) ----


def test_shared_mode_reowns_app_source_symlinked_out_of_bench(monkeypatch):
    """A devcontainer bench points `apps/<app>` at a shared source tree outside the
    bench (e.g. /workspace/.hdsrc/erpnext), which a `chown -R <bench>` never follows.
    Even when the bench dir is ALREADY correctly owned (the v3.1.1 re-own fixed it),
    an app source still owned by the pre-shared uid is exactly git's dubious-ownership
    refusal on the next `apps update` - so align must re-own that app source too, and
    the bench dir being fine must not hide it."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 9000)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 9000)
    # frappe already at the service uid (bench re-owned by v3.1.1), but the external
    # app source is still owned by the pre-shared uid 500.
    c = FakeContainer(
        frappe_uid=9000,
        frappe_gid=9000,
        app_sources=["/workspace/.hdsrc/erpnext"],
        owners={"/workspace/frappe-bench": "9000:9000", "/workspace/.hdsrc/erpnext": "500:500"},
    )
    remapped, err = core_docker.align_container_user_to_host(
        c, bench_paths=["/workspace/frappe-bench"]
    )
    assert err is None
    assert remapped is False  # no id change this call
    script = c.remap_scripts[0]
    assert (
        "[ ! -e /workspace/.hdsrc/erpnext ] || chown -R 9000:9000 /workspace/.hdsrc/erpnext"
        in script
    )
    # the already-correct bench dir must NOT be re-owned
    assert "chown -R 9000:9000 /workspace/frappe-bench" not in script


def test_shared_mode_native_app_dirs_add_no_extra_reown(monkeypatch):
    """A cwcli-native bench holds its apps as real dirs under <bench>/apps, so the
    discovery probe returns no out-of-bench sources and only the bench dir is
    re-owned - the native path is unchanged."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 9000)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 9000)
    c = FakeContainer(frappe_uid=1000, frappe_gid=1000, app_sources=[])
    remapped, err = core_docker.align_container_user_to_host(
        c, bench_paths=["/workspace/frappe-bench"]
    )
    assert (remapped, err) == (True, None)
    script = c.remap_scripts[0]
    assert (
        "[ ! -e /workspace/frappe-bench ] || chown -R 9000:9000 /workspace/frappe-bench" in script
    )
    assert ".hdsrc" not in script


def test_shared_mode_matching_app_source_owner_skips_the_reown(monkeypatch):
    """An external app source already owned by the target identity is not re-owned:
    a healthy shared instance whose app repos already match pays no chown."""
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 1000)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 1000)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
    monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 1000)
    monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 1000)
    c = FakeContainer(
        frappe_uid=1000,
        frappe_gid=1000,
        app_sources=["/workspace/.hdsrc/erpnext"],
        owners={"/workspace/frappe-bench": "1000:1000", "/workspace/.hdsrc/erpnext": "1000:1000"},
    )
    remapped, err = core_docker.align_container_user_to_host(
        c, bench_paths=["/workspace/frappe-bench"]
    )
    assert (remapped, err) == (False, None)
    assert c.remap_scripts == []


# ------------------- reown_app_repo_to_frappe (apps update --force) ---------------


class ReownFake:
    """Answers `id`, the `readlink -f`+`stat` probe, and captures the chown exec.

    ``real_path`` is what `readlink -f <app_path>` resolves to (the real out-of-bench
    repo); ``owner`` is that repo's current `uid:gid`; ``probe_code`` non-zero makes
    the resolve fail (unreadable)."""

    def __init__(
        self,
        *,
        uid=9000,
        gid=9000,
        real_path="/workspace/.hdsrc/erpnext",
        owner="500:500",
        probe_code=0,
        chown_code=0,
        chown_out=b"",
    ):
        self.uid = uid
        self.gid = gid
        self.real_path = real_path
        self.owner = owner
        self.probe_code = probe_code
        self.chown_code = chown_code
        self.chown_out = chown_out
        self.chown_cmd: str | None = None
        self.chown_user: str | None = None

    def exec_run(self, cmd, **kwargs):
        if cmd and cmd[0] == "id":
            val = self.uid if "-u" in cmd else self.gid
            return 0, f"{val}\n".encode()
        if cmd and cmd[0] == "bash" and "readlink -f" in cmd[2] and "stat -c" in cmd[2]:
            if self.probe_code != 0:
                return self.probe_code, b""
            return 0, f"{self.real_path}\n{self.owner}\n".encode()
        if cmd and cmd[0] == "bash" and cmd[2].startswith("chown -R"):
            self.chown_cmd = cmd[2]
            self.chown_user = kwargs.get("user")
            return self.chown_code, self.chown_out
        raise AssertionError(f"unexpected exec: {cmd}")


def test_reown_app_repo_chowns_a_mismatched_symlinked_repo():
    c = ReownFake(uid=9000, gid=9000, real_path="/workspace/.hdsrc/erpnext", owner="500:500")
    reowned, err = core_docker.reown_app_repo_to_frappe(c, "/workspace/frappe-bench/apps/erpnext")
    assert (reowned, err) == (True, None)
    # chowned the RESOLVED real path (not the symlink), recursively, as root
    assert c.chown_cmd == "chown -R 9000:9000 /workspace/.hdsrc/erpnext"
    assert c.chown_user == "root"


def test_reown_app_repo_is_a_noop_when_already_owned():
    c = ReownFake(uid=9000, gid=9000, owner="9000:9000")
    reowned, err = core_docker.reown_app_repo_to_frappe(c, "/workspace/frappe-bench/apps/erpnext")
    assert (reowned, err) == (False, None)
    assert c.chown_cmd is None  # nothing re-owned when the repo already matches


def test_reown_app_repo_degrades_when_unresolvable():
    """An unresolvable repo is not a failure to raise on: --force falls through to the
    pull's own error rather than the reown blowing up the run."""
    c = ReownFake(probe_code=1)
    reowned, err = core_docker.reown_app_repo_to_frappe(c, "/workspace/frappe-bench/apps/erpnext")
    assert (reowned, err) == (False, None)
    assert c.chown_cmd is None


def test_reown_app_repo_reports_a_failed_chown():
    c = ReownFake(owner="500:500", chown_code=1, chown_out=b"chown: cannot access\n")
    reowned, err = core_docker.reown_app_repo_to_frappe(c, "/workspace/frappe-bench/apps/erpnext")
    assert reowned is False
    assert err is not None and "could not re-own" in err


# ------------------- root-host uid alignment (issue #229) ------------------------
# On a host running as uid 0, remapping the container `frappe` user to 0 collides
# with the container's own root row in /etc/passwd, so `docker exec -u frappe`
# resolves HOME=/root, drops bench's PATH, and `bench init` fails with exit 127.
# resolve_frappe_alignment_ids is the shared target decision; align must never
# emit a remap to uid 0 or onto another image account; align_workspace_dir_owner
# keeps the workspace dir writable by the fallback uid.


class TestResolveFrappeAlignmentIds:
    """The uid/gid decision table shared by align and init's data-dir chown."""

    def test_non_root_host_no_override_uses_the_host_ids(self, host_1001):
        assert core_docker.resolve_frappe_alignment_ids() == (1001, 1001, None)

    def test_root_host_no_override_falls_back_to_the_image_default_with_a_note(self, monkeypatch):
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        uid, gid, note = core_docker.resolve_frappe_alignment_ids()
        assert (uid, gid) == (
            core_docker.DEFAULT_FRAPPE_UID,
            core_docker.DEFAULT_FRAPPE_GID,
        )
        assert note is not None and "root" in note and "--uid" in note

    def test_explicit_override_wins_and_carries_no_note(self, monkeypatch):
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        # Even on a root host, an explicit --uid is honoured verbatim (no fallback).
        assert core_docker.resolve_frappe_alignment_ids(1005) == (1005, 1005, None)

    def test_shared_service_uid_wins_over_a_root_host(self, monkeypatch):
        """A properly provisioned shared install on a root host resolves to its
        non-zero service uid FIRST, so the root fallback is never reached - the
        service uid wins over root."""
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
        monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 9000)
        monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 9000)
        assert core_docker.resolve_frappe_alignment_ids() == (9000, 9000, None)

    def test_shared_mode_unprovisioned_on_root_host_falls_back(self, monkeypatch):
        """A half-set-up shared box degrades to os.getuid(); on a root host that is
        0, so the root fallback still applies rather than aligning frappe to 0."""
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
        monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: None)
        monkeypatch.setattr(core_docker.shared_home, "gid", lambda: None)
        uid, gid, note = core_docker.resolve_frappe_alignment_ids()
        assert (uid, gid) == (
            core_docker.DEFAULT_FRAPPE_UID,
            core_docker.DEFAULT_FRAPPE_GID,
        )
        assert note is not None

    def test_non_posix_host_has_nothing_to_align_to(self, monkeypatch):
        monkeypatch.delattr(core_docker.os, "getuid", raising=False)
        assert core_docker.resolve_frappe_alignment_ids() == (None, None, None)


class TestAlignNeverRemapsFrappeToRoot:
    def test_root_host_leaves_a_default_frappe_untouched(self, monkeypatch):
        """Frappe already at the image default (1000): a root host resolves the same
        1000 target, so there is no id change and NO remap to 0 is ever emitted."""
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
        remapped, err = core_docker.align_container_user_to_host(c, chown_home=True)
        assert err is None
        # No step anywhere sets frappe's uid to 0.
        joined = " ".join(c.remap_scripts)
        assert ":0:" not in joined and "chown 0:0" not in joined and "-g 0 " not in joined

    def test_root_host_remaps_a_stray_uid_to_the_default_not_zero(self, monkeypatch):
        """If frappe is at some other uid, a root host remaps it to the image default
        1000 (making it host-removable by root), never to 0."""
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        c = FakeContainer(frappe_uid=1234, frappe_gid=1234)
        remapped, err = core_docker.align_container_user_to_host(c, chown_home=True)
        assert (remapped, err) == (True, None)
        script = c.remap_scripts[0]
        assert "groupmod -o -g 1000 frappe" in script
        assert "frappe:\\1:1000:" in script  # sed sets the passwd uid to 1000
        assert ":0:" not in script

    def test_explicit_override_on_a_root_host_remaps_to_that_uid(self, monkeypatch):
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        c = FakeContainer(frappe_uid=1000, frappe_gid=1000)
        remapped, err = core_docker.align_container_user_to_host(c, uid_override=1005)
        assert (remapped, err) == (True, None)
        script = c.remap_scripts[0]
        assert "groupmod -o -g 1005 frappe" in script
        assert "frappe:\\1:1005:" in script


def _root_host(monkeypatch):
    monkeypatch.setattr(core_docker.os, "getuid", lambda: 0)
    monkeypatch.setattr(core_docker.os, "getgid", lambda: 0)
    monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)


class TestUnusableUidsFallBack:
    """Any uid another account in the image already holds is as broken as 0: the
    exec's HOME comes from that account's row, bench's PATH is gone, `bench init`
    exits 127. The fallback is the image's own frappe uid, with a note."""

    TAKEN = {0: "root", 100: "redis", 998: "systemd-network"}

    def test_a_host_uid_a_system_account_holds_falls_back_keeping_the_gid(self, monkeypatch):
        """A runner whose own user is a system account (uid 998) on a box where the
        image's systemd-network is 998: frappe gets 1000, the harmless gid stays."""
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 998)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 998)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        uid, gid, note = core_docker.resolve_frappe_alignment_ids(taken=self.TAKEN)
        assert (uid, gid) == (1000, 998)
        assert note is not None
        assert "systemd-network" in note
        assert "--uid" not in note  # a non-root user may not pass another uid

    def test_a_shared_service_uid_a_system_account_holds_falls_back(self, monkeypatch):
        """`cwcli setup shared` creates its service account with `useradd --system`,
        so its uid lands in exactly the range the image's system accounts use. The
        service GID is kept, so group members keep their access to the workspace."""
        _root_host(monkeypatch)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
        monkeypatch.setattr(core_docker.shared_home, "service_uid", lambda: 998)
        monkeypatch.setattr(core_docker.shared_home, "gid", lambda: 995)
        uid, gid, note = core_docker.resolve_frappe_alignment_ids(taken=self.TAKEN)
        assert (uid, gid) == (1000, 995)
        assert note is not None and "systemd-network" in note

    def test_a_free_uid_is_used_verbatim(self, host_1001):
        assert core_docker.resolve_frappe_alignment_ids(taken=self.TAKEN) == (1001, 1001, None)

    def test_an_override_onto_a_system_account_still_falls_back(self, host_1001):
        """--uid 100 would hand bench redis's home just as a host uid 100 would."""
        uid, _gid, note = core_docker.resolve_frappe_alignment_ids(100, taken=self.TAKEN)
        assert uid == 1000
        assert note is not None and "redis" in note

    def test_an_override_reowns_a_bench_built_under_another_uid(self, host_1001):
        """--uid aligns frappe away from the invoking user, so a bench owned by the
        invoking uid is handed to the override too (it is what bench will write as)."""
        c = FakeContainer(frappe_uid=1001, frappe_gid=1001, workspace_owner="1001:1001")
        remapped, err = core_docker.align_container_user_to_host(
            c, bench_paths=["/workspace/frappe-bench"], uid_override=1005
        )
        assert (remapped, err) == (True, None)
        assert "chown -R 1005:1005 /workspace/frappe-bench" in c.remap_scripts[0]


class TestContainerAccountUids:
    def test_reads_every_account_but_frappe(self):
        c = FakeContainer(frappe_uid=998, frappe_gid=998)
        accounts = core_docker.container_account_uids(c)
        assert accounts[0] == "root" and accounts[998] == "systemd-network"
        assert "frappe" not in accounts.values()

    def test_the_first_row_wins_for_a_duplicated_uid(self):
        passwd = "root:x:0:0::/root:/bin/bash\ntoor:x:0:0::/root:/bin/sh\nbad:x:abc:1::/:/bin/sh\n"
        c = FakeContainer(frappe_uid=1000, frappe_gid=1000, passwd=passwd)
        assert core_docker.container_account_uids(c) == {0: "root"}

    def test_an_unreadable_passwd_is_empty_and_keeps_the_root_guard(self, monkeypatch):
        _root_host(monkeypatch)
        c = FakeContainer(frappe_uid=1000, frappe_gid=1000, passwd=False)
        assert core_docker.container_account_uids(c) == {}
        uid, _gid, note = core_docker.frappe_alignment_target(c)
        assert uid == 1000 and note is not None


class TestAlignRepairsAWorkspaceOwnedByTheWrongUid:
    """The repair path for an instance an older cwcli broke: `frappe` was remapped
    onto a system account and the workspace it wrote is owned by that uid. The next
    `cwcli start` moves frappe to a usable uid AND re-owns the bench to it."""

    BENCH = "/workspace/frappe-bench"

    def test_root_host_moves_frappe_off_a_system_account_and_reowns_the_bench(self, monkeypatch):
        _root_host(monkeypatch)
        c = FakeContainer(frappe_uid=998, frappe_gid=998, workspace_owner="998:998")
        remapped, err = core_docker.align_container_user_to_host(c, bench_paths=[self.BENCH])
        assert (remapped, err) == (True, None)
        script = c.remap_scripts[0]
        assert "frappe:\\1:1000:" in script and "groupmod -o -g 1000 frappe" in script
        assert f"[ ! -e {self.BENCH} ] || chown -R 1000:1000 {self.BENCH}" in script
        assert ":998:" not in script.split("sed -i")[-1]

    def test_root_host_reowns_a_bench_built_as_root_even_with_ids_already_right(self, monkeypatch):
        """frappe already at 1000 (a re-run of a fixed cwcli) but the bench an older
        build left owned by uid 0: the owner mismatch alone triggers the re-own."""
        _root_host(monkeypatch)
        c = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_owner="0:0")
        remapped, err = core_docker.align_container_user_to_host(c, bench_paths=[self.BENCH])
        assert (remapped, err) == (False, None)
        assert f"chown -R 1000:1000 {self.BENCH}" in c.remap_scripts[0]

    def test_root_host_with_a_matching_workspace_changes_nothing(self, monkeypatch):
        _root_host(monkeypatch)
        c = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_owner="1000:1000")
        assert core_docker.align_container_user_to_host(c, bench_paths=[self.BENCH]) == (
            False,
            None,
        )
        assert c.remap_scripts == []

    def test_a_normal_box_never_probes_the_workspace_owner(self, host_1001):
        """Byte-identical to before: frappe already aligned to the invoking user, who
        owns the workspace, so not even the owner probe runs."""
        c = FakeContainer(frappe_uid=1001, frappe_gid=1001, workspace_owner="1001:1001")
        assert core_docker.align_container_user_to_host(c, bench_paths=[self.BENCH]) == (
            False,
            None,
        )
        assert c.stats == []
        assert c.remap_scripts == []

    def test_a_normal_box_remap_leaves_a_bench_the_invoker_owns_alone(self, host_1001):
        """A container recreation reset frappe to 1000; the bench is still the
        invoker's, so the remap probes the owner once and re-owns nothing."""
        c = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_owner="1001:1001")
        assert core_docker.align_container_user_to_host(c, bench_paths=[self.BENCH]) == (
            True,
            None,
        )
        assert c.stats
        assert self.BENCH not in c.remap_scripts[0]

    def test_a_plain_start_after_a_sudo_start_gives_the_bench_back(self, monkeypatch):
        """uid 1001 runs `sudo cwcli start` once (root: frappe -> 1000 and the bench
        re-owned to 1000), then a plain `cwcli start`: frappe moves back to 1001 AND
        the bench comes back with it, or frappe could not write its own logs."""
        _root_host(monkeypatch)
        c = FakeContainer(frappe_uid=1001, frappe_gid=1001, workspace_owner="1001:1001")
        assert core_docker.align_container_user_to_host(c, bench_paths=[self.BENCH]) == (
            True,
            None,
        )
        assert f"chown -R 1000:1000 {self.BENCH}" in c.remap_scripts[0]

        monkeypatch.setattr(core_docker.os, "getuid", lambda: 1001)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 1001)
        c2 = FakeContainer(frappe_uid=1000, frappe_gid=1000, workspace_owner="1000:1000")
        assert core_docker.align_container_user_to_host(c2, bench_paths=[self.BENCH]) == (
            True,
            None,
        )
        script = c2.remap_scripts[0]
        assert f"[ ! -e {self.BENCH} ] || chown -R 1001:1001 {self.BENCH}" in script
        assert script.index("chown -R 1001:1001") < script.index("sed -i")


class TestAlignWorkspaceDirOwner:
    """The workspace dir benches are created in follows frappe's uid when that is
    not the invoking user's (a root host's data dir is made by root)."""

    class _Recorder:
        def __init__(self, out=b"REOWNED\n"):
            self.out = out
            self.calls: list[tuple] = []

        def exec_run(self, cmd, **kwargs):
            self.calls.append((cmd, kwargs.get("user")))
            return 0, self.out

    class _Shell:
        """Runs the align script in a real local shell instead of the container."""

        def exec_run(self, cmd, **kwargs):
            r = subprocess.run(cmd, capture_output=True)
            return r.returncode, r.stdout

    def test_root_host_reowns_the_dir_as_root_only_when_its_owner_differs(self, monkeypatch):
        _root_host(monkeypatch)
        c = self._Recorder()
        assert core_docker.align_workspace_dir_owner(c, "/workspace", 1000, 1000) is True
        ((cmd, user),) = c.calls
        assert user == "root"
        script = cmd[2]
        assert '[ "$(stat -c %u:%g /workspace)" != "1000:1000" ]' in script
        assert "chown 1000:1000 /workspace" in script and "chown -R" not in script

    def test_an_already_owned_dir_reports_no_change(self, monkeypatch):
        _root_host(monkeypatch)
        assert (
            core_docker.align_workspace_dir_owner(self._Recorder(out=b""), "/workspace", 1000, 1000)
            is False
        )

    def test_the_invoking_user_s_own_uid_is_a_noop(self, host_1001):
        c = self._Recorder()
        assert core_docker.align_workspace_dir_owner(c, "/workspace", 1001, 1001) is False
        assert c.calls == []

    def test_a_system_account_host_reowns_to_the_fallback(self, monkeypatch):
        """A non-root host whose uid an image account holds (998): chowning from
        inside the container works where a host-side chown to 1000 would be EPERM,
        and the invoking user keeps write access through its own group."""
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 998)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 998)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        c = self._Recorder()
        assert core_docker.align_workspace_dir_owner(c, "/workspace", 1000, 998) is True

    def test_a_non_root_uid_override_reowns_the_dir_without_group_write(self, host_1001):
        """init --uid 1005 as uid 1001: the dir goes to 1005 from inside the container
        (a host-side chown to another uid would be EPERM), and the override's own gid
        is not the invoking user's group, so no group write is added."""
        c = self._Recorder()
        assert core_docker.align_workspace_dir_owner(c, "/workspace", 1005, 1005) is True
        script = c.calls[0][0][2]
        assert "chown 1005:1005 /workspace" in script
        assert "chmod" not in script

    def test_a_system_account_host_keeps_group_write_on_the_dir_only(self, monkeypatch, tmp_path):
        """The script, run by a real shell on a 0755 dir: the dir gains group write
        (so the credential bridge can still write it), its contents and other users
        gain nothing. The chown itself needs root and is not what this checks."""
        monkeypatch.setattr(core_docker.os, "getuid", lambda: 998)
        monkeypatch.setattr(core_docker.os, "getgid", lambda: 998)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: False)
        workspace = tmp_path / "workspace"
        (workspace / "bench").mkdir(parents=True)
        workspace.chmod(0o755)
        (workspace / "bench").chmod(0o755)

        core_docker.align_workspace_dir_owner(self._Shell(), str(workspace), 1000, 998)
        assert workspace.stat().st_mode & 0o777 == 0o775
        assert (workspace / "bench").stat().st_mode & 0o777 == 0o755

    def test_a_root_host_grants_no_group_write(self, monkeypatch, tmp_path):
        """On a root host the gid is the image default too, not the invoking user's
        group, so nothing is loosened."""
        _root_host(monkeypatch)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        workspace.chmod(0o755)
        core_docker.align_workspace_dir_owner(self._Shell(), str(workspace), 1000, 1000)
        assert workspace.stat().st_mode & 0o777 == 0o755

    def test_shared_mode_is_skipped(self, monkeypatch):
        _root_host(monkeypatch)
        monkeypatch.setattr(core_docker.shared_home, "shared_mode", lambda: True)
        c = self._Recorder()
        assert core_docker.align_workspace_dir_owner(c, "/workspace", 1000, 1000) is False
        assert c.calls == []

    def test_a_path_is_shell_quoted(self, monkeypatch):
        _root_host(monkeypatch)
        c = self._Recorder()
        core_docker.align_workspace_dir_owner(c, "/work space", 1000, 1000)
        assert "'/work space'" in c.calls[0][0][2]


class _FakeNet:
    def __init__(self, name, net_id="new-id"):
        self.name = name
        self.id = net_id
        self.connected = []

    def connect(self, container, aliases=None):
        self.connected.append((container.name, aliases))


class _FakeNetworks:
    def __init__(self):
        self.created = []
        self.nets = {}

    def get(self, name):
        from docker.errors import NotFound

        if name not in self.nets:
            raise NotFound("gone")
        return self.nets[name]

    def create(self, name, driver, labels):
        self.created.append((name, driver, labels))
        self.nets[name] = _FakeNet(name)
        return self.nets[name]


def _stopped(name, service, networks, mode=None, version="5.1.3", net_id="old-id"):
    nets = {n: {"Aliases": [name, service], "NetworkID": net_id} for n in networks}
    return SimpleNamespace(
        name=name,
        labels={
            "com.docker.compose.service": service,
            "com.docker.compose.version": version,
        },
        attrs={
            "NetworkSettings": {"Networks": nets},
            "HostConfig": {"NetworkMode": mode or next(iter(networks), "default")},
        },
    )


class TestRecreateMissingProjectNetworks:
    """A WSL/Docker crash drops ``<project>_default``; start rebuilds it like compose."""

    @pytest.fixture
    def client(self, monkeypatch):
        fake = SimpleNamespace(networks=_FakeNetworks())
        monkeypatch.setattr(core_docker.docker, "from_env", lambda: fake)
        return fake

    def test_a_missing_own_network_is_recreated_with_compose_labels_and_aliases(self, client):
        db = _stopped("p-mariadb-1", "mariadb", ["p_default"])
        app = _stopped("p-frappe-1", "frappe", ["p_default"])

        assert core_docker.recreate_missing_project_networks("p", [db, app]) == ["p_default"]

        assert client.networks.created == [
            (
                "p_default",
                "bridge",
                {
                    "com.docker.compose.project": "p",
                    "com.docker.compose.network": "default",
                    "com.docker.compose.version": "5.1.3",
                },
            )
        ]
        # Reconnected (replacing the stale id) with the aliases each container had,
        # not recreated: compose's service-name DNS (`mariadb`) keeps working.
        assert client.networks.nets["p_default"].connected == [
            ("p-mariadb-1", ["p-mariadb-1", "mariadb"]),
            ("p-frappe-1", ["p-frappe-1", "frappe"]),
        ]

    def test_an_existing_network_is_left_alone(self, client):
        client.networks.nets["p_default"] = _FakeNet("p_default", "live-id")
        db = _stopped("p-mariadb-1", "mariadb", ["p_default"], net_id="live-id")

        assert core_docker.recreate_missing_project_networks("p", [db]) == []
        assert client.networks.created == []
        assert client.networks.nets["p_default"].connected == []

    def test_a_network_recreated_outside_cwcli_reconnects_the_stale_containers(self, client):
        # The user followed a printed `docker network create` hint (or an earlier start
        # failed after creating it): the network exists, but each stopped container
        # still holds the crashed network's id, so its start would 404 by that id.
        client.networks.nets["p_default"] = _FakeNet("p_default", "live-id")
        db = _stopped("p-mariadb-1", "mariadb", ["p_default"])
        app = _stopped("p-frappe-1", "frappe", ["p_default"], net_id="live-id")

        assert core_docker.recreate_missing_project_networks("p", [db, app]) == []
        assert client.networks.created == []
        assert client.networks.nets["p_default"].connected == [
            ("p-mariadb-1", ["p-mariadb-1", "mariadb"])
        ]

    def test_a_failed_reconnect_names_the_exact_remedy(self, client):
        from docker.errors import APIError

        net = client.networks.nets["p_default"] = _FakeNet("p_default", "live-id")

        def boom(*a, **k):
            raise APIError("endpoint busy")

        net.connect = boom
        c = _stopped("p-mariadb-1", "mariadb", ["p_default"])

        with pytest.raises(CwcliError) as exc:
            core_docker.recreate_missing_project_networks("p", [c])

        assert exc.value.code == "network.reconnect_failed"
        assert (
            "docker network connect --alias p-mariadb-1 --alias mariadb p_default p-mariadb-1"
            in (exc.value.hint or "")
        )

    def test_builtin_networks_are_never_touched(self, client):
        c = _stopped("p-x-1", "x", ["bridge"], mode="host")

        assert core_docker.recreate_missing_project_networks("p", [c]) == []
        assert client.networks.created == []

    def test_a_missing_network_the_project_does_not_own_is_refused_with_the_remedy(self, client):
        c = _stopped("p-x-1", "x", ["shared-proxy"])

        with pytest.raises(CwcliError) as exc:
            core_docker.recreate_missing_project_networks("p", [c])

        assert exc.value.code == "network.external_missing"
        assert "docker network create shared-proxy" in (exc.value.hint or "")
        assert client.networks.created == []  # never invents a foreign network

    def test_a_failed_creation_names_the_exact_remedy(self, client, monkeypatch):
        from docker.errors import APIError

        def boom(*a, **k):
            raise APIError("pool overlaps")

        monkeypatch.setattr(client.networks, "create", boom)
        c = _stopped("p-x-1", "x", ["p_default"])

        with pytest.raises(CwcliError) as exc:
            core_docker.recreate_missing_project_networks("p", [c])

        assert exc.value.code == "network.recreate_failed"
        assert "docker network create --label com.docker.compose.project=p" in (
            exc.value.hint or ""
        )
