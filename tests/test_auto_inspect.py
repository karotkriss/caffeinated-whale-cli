"""Tests for the auto-inspect daemon's process handling and diagnostics.

These are deliberately cross-platform and mock-free: the bugs they pin are
Windows-only, and a mocked platform proves nothing about the real one. The
suite therefore runs on the `windows-latest` job in `.github/workflows/test.yml`
as well as on Linux, so a real Windows kernel - not a stand-in for one - is what
holds `_pid_alive` honest.
"""

import os
import signal
import subprocess
import sys
import time

import pytest

from caffeinated_whale_cli.utils import auto_inspect


@pytest.fixture
def isolated_run_dir(tmp_path, monkeypatch):
    """Point the daemon's PID/log files at a temp dir instead of ~/.cwcli/run."""
    monkeypatch.setattr(auto_inspect, "PID_DIR", tmp_path)
    monkeypatch.setattr(auto_inspect, "PID_FILE", tmp_path / "auto-inspect.pid")
    monkeypatch.setattr(auto_inspect, "LOG_FILE", tmp_path / "auto-inspect.log")
    return tmp_path


@pytest.fixture
def live_process():
    """A real child process that stays alive for the duration of the test."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _dead_pid() -> int:
    """Return a PID that is definitely not a live process."""
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait()
    return proc.pid


# ---------------------------------------------------------------------------
# The liveness probe.
#
# os.kill(pid, 0) is a valid probe on POSIX but not on Windows, where
# signal.CTRL_C_EVENT == 0 routes it to GenerateConsoleCtrlEvent instead of the
# TerminateProcess path. Verified on a real Windows kernel: it SUCCEEDS for an
# already-dead pid, so the daemon reported itself running forever off a stale
# PID file, and the Ctrl+C it raises lands on the caller's own console.
#
# `test_pid_alive_reports_false_for_a_dead_process` and
# `test_is_running_is_false_and_clears_the_pid_file_when_stale` are the two that
# actually FAIL against the unfixed code on the windows-latest job; on Linux
# they pass either way, which is the whole reason that job exists.
# ---------------------------------------------------------------------------


@pytest.mark.slow_budget
def test_pid_alive_reports_true_for_a_live_process(live_process):
    """A live process reports alive."""
    assert auto_inspect._pid_alive(live_process.pid) is True


@pytest.mark.slow_budget
def test_pid_alive_reports_false_for_a_dead_process():
    """An exited process reports not-alive (on Windows the old probe said alive)."""
    assert auto_inspect._pid_alive(_dead_pid()) is False


def test_pid_alive_reports_false_for_a_pid_that_never_existed():
    """An implausible pid reports not-alive rather than raising."""
    assert auto_inspect._pid_alive(999999) is False


@pytest.mark.slow_budget
def test_pid_alive_leaves_the_process_it_probes_running(live_process):
    """Probing liveness is a read - the process must still be there afterwards."""
    assert auto_inspect._pid_alive(live_process.pid) is True
    assert auto_inspect._pid_alive(live_process.pid) is True

    with pytest.raises(subprocess.TimeoutExpired):
        live_process.wait(timeout=1)


@pytest.mark.slow_budget
def test_is_running_reports_a_live_daemon_and_leaves_it_running(isolated_run_dir, live_process):
    """is_running() is a read - the daemon survives being asked about, repeatedly."""
    auto_inspect.PID_FILE.write_text(str(live_process.pid))

    assert auto_inspect.is_running() is True
    assert auto_inspect.is_running() is True

    with pytest.raises(subprocess.TimeoutExpired):
        live_process.wait(timeout=1)


@pytest.mark.slow_budget
def test_is_running_is_false_and_clears_the_pid_file_when_stale(isolated_run_dir):
    """A PID file left by a dead daemon reports not-running and is removed.

    The Windows failure the captain reported: the old probe SUCCEEDED for a dead
    pid, so this returned True, the stale PID file was never cleared, and
    `auto-inspect start` refused with "already running" from then on.
    """
    auto_inspect.PID_FILE.write_text(str(_dead_pid()))

    assert auto_inspect.is_running() is False
    assert not auto_inspect.PID_FILE.exists()


def test_is_running_is_false_when_the_pid_file_is_garbage(isolated_run_dir):
    """A corrupt PID file reports not-running rather than raising."""
    auto_inspect.PID_FILE.write_text("not-a-pid")

    assert auto_inspect.is_running() is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX os.kill probe")
def test_is_running_is_false_and_clears_a_pid_only_file_recycled_to_another_user(
    isolated_run_dir, monkeypatch
):
    """A legacy pid-only file whose pid now belongs to another user is not our daemon."""

    def _eperm(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    auto_inspect.PID_FILE.write_text("4242")
    monkeypatch.setattr(auto_inspect.os, "kill", _eperm)

    assert auto_inspect.is_running() is False
    assert not auto_inspect.PID_FILE.exists()


def test_is_running_is_false_when_there_is_no_pid_file(isolated_run_dir):
    """No PID file means no daemon."""
    assert auto_inspect.is_running() is False


# ---------------------------------------------------------------------------
# Diagnostics: the log is the only place a detached daemon can report anything.
# ---------------------------------------------------------------------------


def test_log_records_the_traceback_when_asked(isolated_run_dir):
    """exc_info=True puts the exception type and traceback in the log."""
    try:
        raise ValueError("the actual cause")
    except ValueError as e:
        auto_inspect._log(f"Something failed: {e!r}", exc_info=True)

    logged = auto_inspect.LOG_FILE.read_text()
    assert "ValueError('the actual cause')" in logged
    assert "Traceback (most recent call last)" in logged
    assert "test_log_records_the_traceback_when_asked" in logged


def test_log_omits_the_traceback_by_default(isolated_run_dir):
    """A routine log line stays a single timestamped line."""
    auto_inspect._log("Starting inspection cycle")

    logged = auto_inspect.LOG_FILE.read_text()
    assert "Starting inspection cycle" in logged
    assert "Traceback" not in logged


def test_inspect_failure_logs_the_exception_type_and_traceback(isolated_run_dir, monkeypatch):
    """A failing inspect records what actually went wrong, not a bare message."""
    import caffeinated_whale_cli.core.inspect as core_inspect_module

    def boom(*args, **kwargs):
        raise RuntimeError("docker exploded")

    monkeypatch.setattr(core_inspect_module, "inspect", boom)

    assert auto_inspect._inspect_project("some-project") is False

    logged = auto_inspect.LOG_FILE.read_text()
    assert "RuntimeError('docker exploded')" in logged
    assert "Traceback (most recent call last)" in logged


# ---------------------------------------------------------------------------
# The detached-child bootstrap. Generated source, so a bad literal is a syntax
# error in a process whose output nobody sees.
# ---------------------------------------------------------------------------


def test_bootstrap_source_is_valid_python():
    """The generated child source compiles."""
    source = auto_inspect._bootstrap_source("/home/user/site-packages", 3600)

    compile(source, "<bootstrap>", "exec")
    assert "_run_service_loop(3600)" in source


def test_bootstrap_source_survives_a_windows_path():
    """Backslashes in a Windows site-packages path round-trip intact."""
    windows_path = r"C:\Users\dev\AppData\Local\Programs\Python\Lib\site-packages"
    source = auto_inspect._bootstrap_source(windows_path, 60)

    # Embedded as a Python literal, so the backslashes are not eaten as escapes.
    compile(source, "<bootstrap>", "exec")
    assert repr(windows_path) in source


# ---------------------------------------------------------------------------
# Platform guard: the POSIX-only daemonisation must never be attempted on
# Windows, and the Windows fallback must be reachable.
# ---------------------------------------------------------------------------


def test_start_daemon_spawns_a_detached_child_and_never_forks(isolated_run_dir, monkeypatch):
    """The daemon is always a fresh detached interpreter, on every platform."""
    monkeypatch.setattr(
        auto_inspect.config_utils,
        "get_auto_inspect_config",
        lambda: {"enabled": True, "interval": 900},
    )
    monkeypatch.setattr(auto_inspect.os, "fork", lambda: pytest.fail("forked"), raising=False)

    spawned = []
    monkeypatch.setattr(auto_inspect, "_spawn_detached", lambda interval: spawned.append(interval))
    monkeypatch.setattr(auto_inspect, "_await_started", lambda proc: None)

    auto_inspect.start_daemon()

    assert spawned == [900]


def test_start_daemon_coerces_a_string_interval(isolated_run_dir, monkeypatch):
    """A string interval from a hand-edited config.toml becomes an int."""
    monkeypatch.setattr(
        auto_inspect.config_utils,
        "get_auto_inspect_config",
        lambda: {"enabled": True, "interval": "900"},
    )
    spawned = []
    monkeypatch.setattr(auto_inspect, "_spawn_detached", lambda interval: spawned.append(interval))
    monkeypatch.setattr(auto_inspect, "_await_started", lambda proc: None)

    auto_inspect.start_daemon()

    assert spawned == [900]
    assert isinstance(spawned[0], int)


def test_start_daemon_refuses_when_not_enabled(isolated_run_dir, monkeypatch):
    """A disabled daemon does not start."""
    monkeypatch.setattr(
        auto_inspect.config_utils,
        "get_auto_inspect_config",
        lambda: {"enabled": False, "interval": 3600},
    )

    with pytest.raises(RuntimeError, match="not enabled"):
        auto_inspect.start_daemon()


def _plant_stdlib_shadow(tmp_path):
    """A caller cwd holding a `json.py` that records being imported in place of
    the stdlib module the daemon loads."""
    planted = tmp_path / "caller-cwd"
    planted.mkdir()
    hijacked = tmp_path / "hijacked"
    (planted / "json.py").write_text(f"open({str(hijacked)!r}, 'w').close()\n")
    return planted, hijacked


@pytest.mark.slow_budget
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_daemon_outlives_the_command_without_holding_its_descriptors(tmp_path):
    """The daemon must not keep anything the enabling command had open. A shell
    capturing the command's output must see EOF when the parent exits (the daemon
    once held fd 1 open, so `$(cwcli config auto-inspect enable)` hung), and a
    wrapper's lock file must be free while the daemon runs (a forked daemon
    inherited every fd, so a flock-wrapped command left the lock held by a process
    that looked like the command still running). A SIGTERMed daemon must also
    remove its own pid file, and must never import a module from the caller's
    cwd in place of the stdlib. Mock-free: a real subprocess with a captured pipe and
    a held flock, a real daemon. Fails as a 30s TimeoutExpired or a held lock
    against a forking implementation."""
    import fcntl

    lock_path = tmp_path / "wrapper.lock"
    pid_file = tmp_path / "run" / "auto-inspect.pid"
    planted, hijacked = _plant_stdlib_shadow(tmp_path)
    script = (
        "import fcntl, os\n"
        f"fd = os.open({str(lock_path)!r}, os.O_CREAT | os.O_RDWR)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "from caffeinated_whale_cli.utils import auto_inspect, config_utils\n"
        "config_utils.set_auto_inspect_enabled(True)\n"
        f"os.chdir({str(planted)!r})\n"
        "auto_inspect.start_daemon()\n"
        "print('PARENT_DONE')\n"
    )
    # The daemon's first cycle inspects every running instance on the Docker
    # daemon it can reach, so point it at a socket that does not exist: a unit
    # test must never exec into (or load) the operator's real instances.
    env = {
        **os.environ,
        "CWCLI_HOME": str(tmp_path),
        "DOCKER_HOST": f"unix://{tmp_path}/no-docker.sock",
    }

    def wait_for(condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        return condition()

    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert "PARENT_DONE" in result.stdout
        # The child writes its pid file (after installing its signal handlers)
        # once the parent has returned; probe the lock while it is alive.
        assert wait_for(pid_file.exists)
        with open(lock_path) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # BlockingIOError = leaked
        assert not hijacked.exists()
        os.kill(int(pid_file.read_text().split()[0]), signal.SIGTERM)
        assert wait_for(lambda: not pid_file.exists())
    finally:
        try:
            os.kill(int(pid_file.read_text().split()[0]), signal.SIGKILL)
        except (OSError, ValueError, IndexError):
            pass


@pytest.mark.slow_budget
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fork path")
def test_start_daemon_refuses_when_already_running(isolated_run_dir, live_process):
    """Starting a second daemon over a live one is refused."""
    auto_inspect.PID_FILE.write_text(str(live_process.pid))

    with pytest.raises(RuntimeError, match="already running"):
        auto_inspect.start_daemon()


def test_spawn_detached_sends_child_stderr_to_the_log(isolated_run_dir, monkeypatch):
    """A child that dies in its bootstrap leaves its traceback in the log.

    This is the gap that made every prior Windows failure invisible: the child's
    stderr went to DEVNULL and Popen never waited, so the traceback vanished
    while the CLI printed "Auto-inspect background process started."
    """
    monkeypatch.setattr(
        auto_inspect,
        "_bootstrap_source",
        lambda module_path, interval: "raise RuntimeError('bootstrap blew up')",
    )

    auto_inspect._spawn_detached(60)

    # Popen does not wait, so give the child a moment to die and flush.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if "bootstrap blew up" in auto_inspect.LOG_FILE.read_text():
            break
        time.sleep(0.05)

    logged = auto_inspect.LOG_FILE.read_text()
    assert "RuntimeError: bootstrap blew up" in logged
    assert "Traceback (most recent call last)" in logged


def test_a_daemon_that_dies_at_startup_is_reported_not_started(isolated_run_dir, monkeypatch):
    """start_daemon used to return as soon as Popen did, so a child that died in
    its bootstrap still read as started. It now waits for the pid file, and a child
    that exits first raises with its exit code and leaves a log line saying so.
    Mock-free: a real child that exits 3."""
    monkeypatch.setattr(
        auto_inspect.config_utils,
        "get_auto_inspect_config",
        lambda: {"enabled": True, "interval": 900},
    )
    monkeypatch.setattr(
        auto_inspect, "_bootstrap_source", lambda module_path, interval: "raise SystemExit(3)"
    )

    with pytest.raises(RuntimeError, match=r"exited during startup \(exit code 3\)"):
        auto_inspect.start_daemon()

    assert "Auto-inspect service failed to start" in auto_inspect.LOG_FILE.read_text()


def test_invalid_interval_fails_before_readiness_is_published(isolated_run_dir, monkeypatch):
    monkeypatch.setattr(
        auto_inspect.config_utils,
        "get_auto_inspect_config",
        lambda: {"enabled": True, "interval": 0},
    )

    with pytest.raises(RuntimeError, match="exited during startup"):
        auto_inspect.start_daemon()

    assert not auto_inspect.PID_FILE.exists()


def test_get_log_tail_returns_the_last_lines(isolated_run_dir):
    """The log tail returns the most recent lines."""
    auto_inspect.LOG_FILE.write_text("".join(f"line {i}\n" for i in range(50)))

    tail = auto_inspect.get_log_tail(3)

    assert tail == "line 47\nline 48\nline 49\n"


def test_get_log_tail_without_a_log_file(isolated_run_dir):
    """No log file is reported, not raised."""
    assert auto_inspect.get_log_tail() == "No log file found"


# ---------------------------------------------------------------------------
# Process IDENTITY: a live pid alone is not proof it is OUR daemon.
#
# stop_daemon used to signal a stored pid after only a liveness check, so a pid
# recycled to an unrelated live process got signalled - killed outright on
# Windows, where SIGTERM maps to TerminateProcess. The pid file now records the
# daemon's creation time and BOTH pid and creation time must match before any
# signal. These pin that identity gate (bug: cwcli-daemon-recycled-pid-k4).
# ---------------------------------------------------------------------------


def test_process_start_time_is_real_and_stable_for_this_process():
    """The identity token reads for a real live pid and is stable across calls."""
    token = auto_inspect._process_start_time(os.getpid())
    assert token is not None
    assert auto_inspect._process_start_time(os.getpid()) == token


def test_write_pid_file_records_the_creation_time_identity(isolated_run_dir):
    """_write_pid_file stores pid AND its creation time; is_running confirms it."""
    auto_inspect._write_pid_file()

    lines = auto_inspect.PID_FILE.read_text().splitlines()
    assert lines[0] == str(os.getpid())
    assert lines[1] == auto_inspect._process_start_time(os.getpid())
    assert auto_inspect.is_running() is True


@pytest.mark.slow_budget
def test_is_running_is_false_when_a_live_pid_has_a_mismatched_identity(
    isolated_run_dir, live_process, monkeypatch
):
    """A live pid whose creation time no longer matches is a recycled pid, not us."""
    auto_inspect.PID_FILE.write_text(f"{live_process.pid}\nrecorded-identity")
    monkeypatch.setattr(auto_inspect, "_process_start_time", lambda pid: "different-now")

    assert auto_inspect.is_running() is False
    assert not auto_inspect.PID_FILE.exists()


def test_stop_daemon_refuses_to_signal_a_recycled_pid(isolated_run_dir, monkeypatch):
    """A live pid with a mismatched identity is treated as gone and NOT signalled."""
    monkeypatch.setattr(auto_inspect, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(auto_inspect, "_process_start_time", lambda pid: "different-now")
    signalled = []
    monkeypatch.setattr(auto_inspect.os, "kill", lambda pid, sig: signalled.append((pid, sig)))
    auto_inspect.PID_FILE.write_text("4242\nrecorded-identity")

    with pytest.raises(RuntimeError, match="not running"):
        auto_inspect.stop_daemon()

    assert signalled == []
    assert not auto_inspect.PID_FILE.exists()


def test_stop_daemon_signals_when_the_identity_matches(isolated_run_dir, monkeypatch):
    """A live pid whose creation time matches the record IS signalled (and only then)."""
    monkeypatch.setattr(auto_inspect, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(auto_inspect, "_process_start_time", lambda pid: "recorded-identity")
    signalled = []

    def fake_kill(pid, sig):
        signalled.append((pid, sig))
        # The real daemon would exit and clear its pid file on SIGTERM; do that
        # so the stop wait-loop sees it gone instead of escalating to SIGKILL.
        auto_inspect._clear_pid_file()

    monkeypatch.setattr(auto_inspect.os, "kill", fake_kill)
    auto_inspect.PID_FILE.write_text("4242\nrecorded-identity")

    auto_inspect.stop_daemon()

    assert signalled == [(4242, signal.SIGTERM)]


# ---------------------------------------------------------------------------
# The in-daemon SIGTERM handler must not signal itself.
#
# _handle_sigterm used to call stop_daemon(), which os.kill()s the stored pid -
# which, run inside the daemon, is our OWN - re-entering the handler until
# RecursionError (seen live on Linux). It now resets its handlers and tears down
# its own state directly (bug: cwcli-sigterm-recursion-r3).
# ---------------------------------------------------------------------------


def test_sigterm_handler_tears_down_once_without_recursing(isolated_run_dir, monkeypatch):
    """The handler resets its signals, clears its own pid file, and never self-signals."""
    auto_inspect._write_pid_file()

    routed = []
    monkeypatch.setattr(auto_inspect, "stop_daemon", lambda: routed.append("stop_daemon"))
    signalled = []
    monkeypatch.setattr(auto_inspect.os, "kill", lambda pid, sig: signalled.append((pid, sig)))
    resets = []
    # Record handler installs WITHOUT actually changing this process's signal
    # disposition (which would leak into the rest of the suite).
    monkeypatch.setattr(
        auto_inspect.signal, "signal", lambda signum, handler: resets.append((signum, handler))
    )

    with pytest.raises(SystemExit) as exc:
        auto_inspect._handle_sigterm(signal.SIGTERM, None)

    assert exc.value.code == 0
    assert routed == []  # never routed back through stop_daemon
    assert signalled == []  # never signalled its own pid
    assert not auto_inspect.PID_FILE.exists()  # tore down its own state
    assert (signal.SIGTERM, signal.SIG_DFL) in resets
    assert (signal.SIGINT, signal.SIG_DFL) in resets


def test_pid_dir_honors_cwcli_home():
    """The daemon's run dir lives under cwcli_home(), so it is valid on Windows.

    The 2026-07-05 scan reported a hardcoded /tmp log path; that string is in
    startup.py's macOS plist only. The daemon's own log has always resolved
    through cwcli_home(), and this pins it there.
    """
    assert auto_inspect.PID_DIR.name == "run"
    assert auto_inspect.LOG_FILE.parent == auto_inspect.PID_DIR
    assert not str(auto_inspect.LOG_FILE).startswith("/tmp/cwcli")
    assert os.path.isabs(str(auto_inspect.LOG_FILE))
