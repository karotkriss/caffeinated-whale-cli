"""The human `cwcli start` shows the leftover-runtimes restore a failed scale names
as its retry: the progress on the spinner, and every ``scale.*`` warning without -v."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from caffeinated_whale_cli.commands import start as start_mod
from caffeinated_whale_cli.core.envelope import Message, Result, Status
from caffeinated_whale_cli.core.start import StartStepEnd, StartStepStart


class _Console:
    def __init__(self):
        self.printed = []
        self.spinner = []

    def print(self, text, *a, **k):
        self.printed.append(text)

    @contextmanager
    def status(self, text, **k):
        self.spinner.append(text)
        yield self

    def update(self, text):
        self.spinner.append(text)


@pytest.fixture
def console(monkeypatch):
    fake = _Console()
    monkeypatch.setattr(start_mod, "stderr_console", fake)

    def fake_start(name, *, on_event, **k):
        on_event(StartStepStart(phase="runtimes", message="Restoring the saved runtimes"))
        on_event(StartStepEnd(phase="runtimes"))
        return Result(
            status=Status.OK,
            data=None,
            warnings=[
                Message("scale.runtimes_not_restored", "archive kept at /workspace/x.tar"),
                Message("start.some_detail", "verbose-only detail"),
            ],
        )

    monkeypatch.setattr(start_mod.core_start, "start", fake_start)
    return fake


def test_run_start_shows_the_restore_and_its_failure_without_verbose(console):
    start_mod._run_start("proj", None, verbose=False)

    assert any("Restoring the saved runtimes" in s for s in console.spinner)
    assert "Starting 'proj'" in console.spinner[-1]
    assert any("archive kept at /workspace/x.tar" in p for p in console.printed)
    assert not any("verbose-only detail" in p for p in console.printed)


def test_start_project_shows_the_restore_failure_without_verbose(console):
    status = _Console()

    # __wrapped__ skips @handle_docker_errors' host-Docker preflight (no Docker in the unit tier).
    start_mod._start_project.__wrapped__("proj", status=status, bench_path_override="/workspace/b")

    assert any("Restoring the saved runtimes" in s for s in status.spinner)
    assert any("archive kept at /workspace/x.tar" in p for p in console.printed)
