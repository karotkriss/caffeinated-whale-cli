"""Tests for the ``--yes`` / ``-y`` contract across the confirmation commands.

Mirrors the established restore/rm behavior:
  - ``--yes`` proceeds without prompting,
  - a non-TTY WITHOUT ``--yes`` refuses a destructive op and exits non-zero,
  - an interactive decline exits non-zero.

Covers the shared ``confirm_or_exit`` helper, ``config cache clear --all``,
``start``'s port-conflict auto-confirm, and ``ensure_containers_running``'s
auto-start path (which run/backup/update/open/unlock/inspect thread ``--yes`` into).
"""

import pytest
import typer

from caffeinated_whale_cli.commands import config as config_mod
from caffeinated_whale_cli.commands import start as start_mod
from caffeinated_whale_cli.commands import utils as cmd_utils
from caffeinated_whale_cli.core import start as core_start
from caffeinated_whale_cli.core.envelope import Result, Status
from caffeinated_whale_cli.core.errors import CwcliError, ErrorKind
from caffeinated_whale_cli.core.start import ProcessLaunch, StartOutcome
from caffeinated_whale_cli.utils import docker_utils


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value

    def unsafe_ask(self):
        return self.value


def _set_tty(monkeypatch, is_tty):
    class _Stdin:
        def isatty(self):
            return is_tty

    monkeypatch.setattr(cmd_utils.sys, "stdin", _Stdin())


def _set_start_tty(monkeypatch, is_tty):
    """``start._check_port_conflicts`` reads ``start.sys.stdin`` (its own import)."""

    class _Stdin:
        def isatty(self):
            return is_tty

    monkeypatch.setattr(start_mod.sys, "stdin", _Stdin())


# ------------------------------------------------------------- confirm_or_exit


class TestConfirmOrExit:
    def test_assume_yes_proceeds(self, monkeypatch):
        """`confirm_or_exit` proceeds under --yes without ever prompting."""

        # Never even consults the TTY / prompt.
        def _boom(*a, **k):
            raise AssertionError("must not prompt under --yes")

        monkeypatch.setattr(cmd_utils.questionary, "confirm", _boom)
        # returns None (no exception) == proceed
        assert cmd_utils.confirm_or_exit("ok?", assume_yes=True, refuse_message="no") is None

    def test_non_tty_without_yes_refuses(self, monkeypatch):
        _set_tty(monkeypatch, False)
        monkeypatch.setattr(
            cmd_utils.questionary,
            "confirm",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not prompt")),
        )
        with pytest.raises(typer.Exit) as exc:
            cmd_utils.confirm_or_exit("ok?", assume_yes=False, refuse_message="refused")
        assert exc.value.exit_code == 1

    def test_tty_decline_exits_nonzero(self, monkeypatch):
        _set_tty(monkeypatch, True)
        monkeypatch.setattr(cmd_utils.questionary, "confirm", lambda *a, **k: _Answer(False))
        with pytest.raises(typer.Exit) as exc:
            cmd_utils.confirm_or_exit("ok?", assume_yes=False, refuse_message="refused")
        assert exc.value.exit_code == 1

    def test_tty_accept_proceeds(self, monkeypatch):
        """`confirm_or_exit` proceeds when the TTY prompt is accepted."""
        _set_tty(monkeypatch, True)
        monkeypatch.setattr(cmd_utils.questionary, "confirm", lambda *a, **k: _Answer(True))
        assert cmd_utils.confirm_or_exit("ok?", assume_yes=False, refuse_message="refused") is None


# ---------------------------------------------------------- config cache clear


class TestConfigCacheClearYes:
    def test_yes_clears_without_prompt(self, monkeypatch):
        cleared = []
        monkeypatch.setattr(config_mod.db_utils, "clear_all_cache", lambda: cleared.append(True))
        monkeypatch.setattr(
            cmd_utils.questionary,
            "confirm",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not prompt")),
        )
        config_mod.clear_cache(project_name=None, all=True, yes=True)
        assert cleared == [True]

    def test_non_tty_without_yes_refuses_and_preserves_cache(self, monkeypatch):
        _set_tty(monkeypatch, False)
        cleared = []
        monkeypatch.setattr(config_mod.db_utils, "clear_all_cache", lambda: cleared.append(True))
        with pytest.raises(typer.Exit) as exc:
            config_mod.clear_cache(project_name=None, all=True, yes=False)
        assert exc.value.exit_code == 1
        assert cleared == []  # cache NOT wiped


# --------------------------------------------------------------- start --yes


class TestStartPortConflictYes:
    def _wire_conflict(self, monkeypatch):
        """One frappe project holds the port; freed after it is stopped."""
        state = {"checks": 0}

        monkeypatch.setattr(start_mod, "get_project_ports", lambda name: [8000])
        monkeypatch.setattr(
            start_mod,
            "find_project_using_ports",
            lambda ports, exclude_project=None: {8000: "other"},
        )

        def check_ports(ports, verbose=False):
            state["checks"] += 1
            # In use on the first check, free after the conflicting project stops.
            in_use = state["checks"] == 1
            return {p: in_use for p in ports}

        monkeypatch.setattr(start_mod, "check_ports_in_use", check_ports)
        stopped = []
        # stop_project_best_effort is imported inside the function from .stop
        from caffeinated_whale_cli.commands import stop as stop_mod

        monkeypatch.setattr(
            stop_mod,
            "stop_project_best_effort",
            lambda name, verbose=False: stopped.append(name) or 1,
        )
        return stopped

    def test_yes_auto_stops_conflicts_without_prompt(self, monkeypatch):
        stopped = self._wire_conflict(monkeypatch)
        monkeypatch.setattr(
            start_mod.questionary,
            "confirm",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not prompt under --yes")),
        )
        assert start_mod._check_port_conflicts("proj", verbose=False, assume_yes=True) is True
        assert stopped == ["other"]

    def test_without_yes_prompts(self, monkeypatch):
        """The port-conflict check prompts on an interactive TTY (and stops the conflicting container)."""
        stopped = self._wire_conflict(monkeypatch)
        # Interactive TTY: the prompt is offered (a non-TTY without --yes refuses,
        # covered separately in test_exit_codes.py).
        _set_start_tty(monkeypatch, True)
        asked = []

        def confirm(*a, **k):
            asked.append(True)
            return _Answer(True)

        monkeypatch.setattr(start_mod.questionary, "confirm", confirm)
        assert start_mod._check_port_conflicts("proj", verbose=False, assume_yes=False) is True
        assert asked == [True]  # the prompt DID fire without --yes
        assert stopped == ["other"]


# ------------------------------------------------ ensure_containers_running(auto_start)


class _StoppedContainer:
    status = "exited"

    def reload(self):
        pass


class TestEnsureContainersAutoStart:
    def test_auto_start_starts_without_prompt(self, monkeypatch):
        monkeypatch.setattr(cmd_utils, "get_frappe_container", lambda name: _StoppedContainer())
        started = []
        monkeypatch.setattr(
            cmd_utils,
            "_start_containers_for_command",
            lambda name, verbose=False: started.append(name),
        )
        monkeypatch.setattr(
            cmd_utils.questionary,
            "confirm",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("must not prompt under auto_start")
            ),
        )
        result = cmd_utils.ensure_containers_running("proj", require_running=True, auto_start=True)
        assert result is True
        assert started == ["proj"]


# ------------------------------------------------------------------ logs --yes


class TestLogsYes:
    """``logs`` threads ``--yes`` into ``ensure_containers_running(auto_start=...)``
    exactly like run/backup/update/open/unlock, so a stopped project auto-starts."""

    def test_yes_threads_auto_start(self, monkeypatch):
        from caffeinated_whale_cli.commands import logs as logs_mod
        from caffeinated_whale_cli.core import docker as core_docker

        recorded = {}

        def rec_ensure(project_name, **kwargs):
            recorded.update(kwargs)
            recorded["project_name"] = project_name
            return True

        monkeypatch.setattr(logs_mod, "ensure_containers_running", rec_ensure)
        # Stop right after the gate: an empty container list makes core.logs_plan
        # raise NOT_FOUND, which the frontend renders and exits 1. The resolve moved
        # to the core, so get_project_containers is patched THERE, not on logs_mod.
        monkeypatch.setattr(core_docker, "get_project_containers", lambda name: [])
        # Neutralize the @handle_docker_errors docker preflight.
        monkeypatch.setattr(docker_utils.shutil, "which", lambda _n: "/usr/bin/docker")
        monkeypatch.setattr(
            docker_utils.docker, "from_env", lambda: type("C", (), {"ping": lambda s: True})()
        )

        with pytest.raises(typer.Exit):
            logs_mod.logs(
                project_name="proj",
                follow=True,
                lines=100,
                bench=None,
                process=None,
                yes=True,
                verbose=False,
            )

        assert recorded["auto_start"] is True
        assert recorded["require_running"] is True
        assert recorded["project_name"] == "proj"


# ------------------------------------------------ reseated _start_project wrapper


def _outcome(project="proj", bench_path="/workspace/frappe-bench", already_running=False):
    return StartOutcome(
        project=project,
        container=f"{project}-frappe-1",
        bench_path=bench_path,
        supervisor="honcho",
        log_path=f"{bench_path}/logs/bench-start.log",
        already_running=already_running,
        processes=[ProcessLaunch(label="web", pid=101 if already_running else None)],
    )


class TestStartProjectWrapper:
    """The reseated ``_start_project`` (restart / auto-start callers) delegates to
    ``core.start`` and preserves the return contract those callers rely on."""

    def _neutralize(self, monkeypatch):
        monkeypatch.setattr(docker_utils.shutil, "which", lambda _n: "/usr/bin/docker")
        monkeypatch.setattr(
            docker_utils.docker, "from_env", lambda: type("C", (), {"ping": lambda s: True})()
        )

    def test_override_is_used_verbatim_and_resolve_is_skipped(self, monkeypatch):
        # An explicit bench_path_override is passed to core.start VERBATIM and
        # resolve_bench_path is NOT consulted (the post-restore restart must hit
        # the SAME bench it just migrated, never the first sorted one).
        self._neutralize(monkeypatch)

        def _fail_resolve(*a, **k):
            raise AssertionError("resolve_bench_path must not be called when an override is given")

        monkeypatch.setattr(start_mod, "resolve_bench_path", _fail_resolve)
        captured = {}

        def fake_core_start(
            name, *, bench=None, bench_path=None, auto_start=False, restart=False, on_event=None
        ):
            captured["bench_path"] = bench_path
            return Result(status=Status.OK, data=_outcome(bench_path=bench_path))

        monkeypatch.setattr(start_mod.core_start, "start", fake_core_start)

        override = "/workspace/second-bench"
        log_file = start_mod._start_project(
            "proj", verbose=False, status=None, bench_path_override=override
        )
        assert captured["bench_path"] == override
        assert log_file == "/workspace/second-bench/logs/bench-start.log"

    def test_missing_project_exits_one(self, monkeypatch):
        self._neutralize(monkeypatch)
        monkeypatch.setattr(start_mod, "resolve_bench_path", lambda *a, **k: None)
        monkeypatch.setattr(core_start, "get_project_containers", lambda name: [])
        with pytest.raises(typer.Exit) as exc:
            start_mod._start_project("ghost", verbose=False, status=None)
        assert exc.value.exit_code == 1

    def test_web_not_ready_warning_is_surfaced(self, monkeypatch, capsys):
        # Used by whole-stack `cwcli restart` and the auto-start path: a
        # web-readiness timeout must not be silently dropped here either.
        self._neutralize(monkeypatch)
        from caffeinated_whale_cli.core.envelope import Message

        def fake_core_start(
            name, *, bench=None, bench_path=None, auto_start=False, restart=False, on_event=None
        ):
            return Result(
                status=Status.OK,
                data=_outcome(bench_path=bench_path or "/workspace/frappe-bench"),
                warnings=[Message("start.web_not_ready", "web did not begin serving on :8000")],
            )

        monkeypatch.setattr(start_mod.core_start, "start", fake_core_start)
        start_mod._start_project(
            "proj", verbose=False, status=None, bench_path_override="/workspace/frappe-bench"
        )
        assert "web did not begin serving" in capsys.readouterr().err


# ------------------------------------------------ start multi-project loop


class TestStartMultiProjectLoop:
    """A ``typer.Exit`` from starting one project must not abort its siblings in a
    ``cwcli start a b c`` run: a non-zero exit (not-found, ambiguous multi-bench)
    skips just that project but makes the whole command exit 1 at the end (honest
    failures-collector), while an exit code 0 aborts the whole run immediately."""

    def _wire(self, monkeypatch):
        # Non-interactive stdin so the loop does not try to read piped names.
        class _Stdin:
            def isatty(self):
                return True

        monkeypatch.setattr(start_mod.sys, "stdin", _Stdin())
        # Containers not already running, and no port conflicts for any project.
        monkeypatch.setattr(start_mod, "_frappe_running", lambda name: False)
        monkeypatch.setattr(start_mod, "_check_port_conflicts", lambda *a, **k: True)

    def test_failing_project_is_skipped_others_continue(self, monkeypatch, capsys):
        self._wire(monkeypatch)
        processed = []

        def fake_run(name, bench_selector, verbose, autorestart=True):
            processed.append(name)
            if name == "b":
                raise typer.Exit(code=1)
            return _outcome(project=name)

        monkeypatch.setattr(start_mod, "_run_start", fake_run)
        # 'b' is skipped, but 'a' and 'c' are still processed - and because 'b'
        # failed, the whole command exits 1 at the end (not silently 0).
        with pytest.raises(typer.Exit) as exc:
            start_mod.start(verbose=False, bench=None, yes=False, project_name=["a", "b", "c"])
        assert exc.value.exit_code == 1
        assert processed == ["a", "b", "c"]
        out = capsys.readouterr().out
        assert "Instance 'a' started." in out
        assert "Instance 'c' started." in out
        # The skipped project does NOT get the "started" line.
        assert "Instance 'b' started." not in out
        assert "Skipping project 'b'" in out

    def test_exit_zero_aborts_whole_run(self, monkeypatch):
        self._wire(monkeypatch)
        processed = []

        def fake_run(name, bench_selector, verbose, autorestart=True):
            processed.append(name)
            if name == "b":
                raise typer.Exit(code=0)
            return _outcome(project=name)

        monkeypatch.setattr(start_mod, "_run_start", fake_run)
        with pytest.raises(typer.Exit) as exc:
            start_mod.start(verbose=False, bench=None, yes=False, project_name=["a", "b", "c"])
        assert exc.value.exit_code == 0
        # Aborted at 'b'; 'c' is never reached.
        assert processed == ["a", "b"]

    def test_ctrlc_aborts_whole_run_option_b(self, monkeypatch, capsys):
        """A KeyboardInterrupt at the port-conflict confirm (Option B) aborts
        the entire multi-project run (non-zero exit), and later projects are
        never reached."""
        self._wire(monkeypatch)
        processed = []

        def fake_run(name, bench_selector, verbose, autorestart=True):
            processed.append(name)
            if name != "a":
                raise AssertionError("_run_start should not be reached after b's abort")
            return _outcome(project=name)

        monkeypatch.setattr(start_mod, "_run_start", fake_run)

        checks = []

        def fake_check(name, verbose=False, assume_yes=False):
            checks.append(name)
            if name == "b":
                raise KeyboardInterrupt()
            return True

        monkeypatch.setattr(start_mod, "_check_port_conflicts", fake_check)

        with pytest.raises(typer.Exit) as exc:
            start_mod.start(verbose=False, bench=None, yes=False, project_name=["a", "b", "c"])
        assert exc.value.exit_code == 1, "Ctrl-C must exit non-zero"
        assert checks == ["a", "b"], "aborted at b; c never checked"
        # 'a' started successfully, 'b' aborted the run.
        assert processed == ["a"]


class TestStartFrappeNotFoundSoftSkip:
    """Interactive `cwcli start` on a project whose containers came up but has NO
    `frappe` service SOFT-skips: it warns "Skipping bench start" and exits 0,
    matching the internal `_start_project` handler and the pre-migration behavior -
    NOT the hard-fail path. A rare degenerate state with no E2E fixture, so it is
    pinned here (the captain's Option A decision on the migration review)."""

    def _wire(self, monkeypatch):
        class _Stdin:
            def isatty(self):
                return True

        monkeypatch.setattr(start_mod.sys, "stdin", _Stdin())
        monkeypatch.setattr(start_mod, "_frappe_running", lambda name: False)
        monkeypatch.setattr(start_mod, "_check_port_conflicts", lambda *a, **k: True)

    def test_frappe_not_found_is_soft_skip_not_failure(self, monkeypatch, capsys):
        self._wire(monkeypatch)

        def _raise(*a, **k):
            raise CwcliError(
                ErrorKind.NOT_FOUND,
                "frappe.not_found",
                "No 'frappe' service found for project 'proj'.",
            )

        monkeypatch.setattr(start_mod.core_start, "start", _raise)

        # No had_failure -> start() returns normally (exit 0); it must NOT raise
        # typer.Exit(1) the way the hard-fail path would.
        start_mod.start(verbose=False, bench=None, yes=False, project_name=["proj"])

        out = capsys.readouterr()
        combined = out.out + out.err
        assert "Instance 'proj' started." in out.out
        assert "Skipping bench start" in combined
        # NOT the hard-fail ("could not start") path.
        assert "could not start" not in combined
