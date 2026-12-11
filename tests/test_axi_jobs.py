"""``cwcli axi jobs list/show``: read the durable jobs the web UI's detached work writes.

An agent or script follows a job without the web UI: list the recorded jobs, then
read one job's state, result and a page of its events.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from caffeinated_whale_cli import jobs as job_store
from caffeinated_whale_cli.commands import axi as axi_mod
from caffeinated_whale_cli.utils import toon

from .test_axi import assert_is_one_toon_document

runner = CliRunner()

OLD = "20261201000000-aaaaaaaaaaaa"
NEW = "20261202000000-bbbbbbbbbbbb"


def _seed(job_id: str, *, project: str, created: str, state: dict, events: list[dict]) -> None:
    directory = job_store.job_dir(job_id)
    directory.mkdir(parents=True)
    spec = {
        "id": job_id,
        "verb": "unlock",
        "target": {"project": project, "site": "s.localhost"},
        "args": {"with_files": False},
        "origin": {"via": "page"},
        "created_at": created,
    }
    (directory / "spec.json").write_text(json.dumps(spec))
    (directory / "state.json").write_text(
        json.dumps({"id": job_id, "created_epoch": 0, "warnings": [], **state})
    )
    (directory / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CWCLI_HOME", str(tmp_path))
    _seed(
        OLD,
        project="alpha",
        created="2026-12-01T00:00:00Z",
        state={"state": "succeeded", "exit_code": 0, "finished_at": "2026-12-01T00:01:00Z"},
        events=[
            {"seq": 1, "at": "t1", "type": "job_started", "message": "unlock started"},
            # A lifecycle event keeps phase and ok inside its data.
            {
                "seq": 2,
                "at": "t2",
                "type": "job_finished",
                "message": "unlock succeeded",
                "data": {"phase": "job", "ok": True},
            },
        ],
    )
    _seed(
        NEW,
        project="beta",
        created="2026-12-02T00:00:00Z",
        state={
            "state": "failed",
            "exit_code": 1,
            "event_count": 4,
            "error": {
                "type": "docker",
                "code": "exec.failed",
                "message": "bench failed",
                "hint": "read its output",
                "detail": {"output": "a very long command output"},
            },
            "cause": {"title": "MariaDB refused the root password"},
            "warnings": [{"code": "w.one", "text": "a warning to act on"}],
        },
        events=[
            {"seq": 1, "at": "t1", "type": "job_started", "phase": "job", "message": "started"},
            {"seq": 2, "at": "t2", "type": "x_output", "stream": "stdout", "message": "a\nb, c"},
            {"seq": 3, "at": "t3", "type": "x_step_end", "phase": "migrate", "ok": False},
            {"seq": 4, "at": "t4", "type": "job_failed", "phase": "job", "message": "failed"},
        ],
    )
    return tmp_path


def _invoke(*args: str):
    return runner.invoke(axi_mod.app, list(args))


class TestJobsList:
    def test_lists_every_job_newest_first(self, home):
        result = _invoke("jobs", "list")

        assert result.exit_code == 0, result.output
        lines = result.stdout.splitlines()
        assert lines[0] == "jobs[2]{id,verb,project,site,state,created_at,finished_at,exit_code}:"
        assert lines[1].startswith(f"  {NEW},unlock,beta,s.localhost,failed,")
        assert lines[2].startswith(f"  {OLD},unlock,alpha,s.localhost,succeeded,")
        assert_is_one_toon_document(result.stdout)

    def test_project_narrows_to_that_instance(self, home):
        result = _invoke("jobs", "list", "--project", "alpha")

        assert result.exit_code == 0
        assert result.stdout.splitlines()[0].startswith("jobs[1]")
        assert OLD in result.stdout and NEW not in result.stdout

    def test_no_jobs_is_an_empty_success(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CWCLI_HOME", str(tmp_path))

        result = _invoke("jobs", "list")

        assert result.exit_code == 0
        assert result.stdout.strip() == (
            "jobs[0]{id,verb,project,site,state,created_at,finished_at,exit_code}:"
        )


class TestJobsShow:
    def test_shows_the_record_and_its_events(self, home):
        result = _invoke("jobs", "show", NEW)

        assert result.exit_code == 0, result.output
        out = result.stdout
        assert_is_one_toon_document(out)
        assert "state: failed" in out
        assert "exit_code: 1" in out
        assert "  project: beta" in out  # target, nested
        assert "  code: exec.failed" in out
        assert "title: MariaDB refused the root password" in out
        assert "events[4]{seq,at,type,phase,ok,stream,message}:" in out
        assert "warnings[1]:\n  a warning to act on" in out
        assert "next_after: 4" in out and "events_remaining: 0" in out

    def test_a_lifecycle_event_shows_the_phase_and_ok_it_keeps_in_its_data(self, home):
        out = _invoke("jobs", "show", OLD).stdout

        assert "  2,t2,job_finished,job,true,null,unlock succeeded" in out.splitlines()

    def test_the_error_carries_no_detail(self, home):
        # The full command output rides the events; the record stays bounded.
        assert "a very long command output" not in _invoke("jobs", "show", NEW).stdout

    def test_a_multi_line_message_stays_on_its_row(self, home):
        out = _invoke("jobs", "show", NEW).stdout

        assert '  2,t2,x_output,null,null,stdout,"a\\nb, c"' in out.splitlines()

    def test_pages_forward_from_a_cursor(self, home):
        first = _invoke("jobs", "show", NEW, "--limit", "2").stdout
        assert "events[2]" in first
        assert "next_after: 2" in first and "events_remaining: 2" in first

        rest = _invoke("jobs", "show", NEW, "--after", "2", "--limit", "2").stdout
        assert "events[2]" in rest
        assert "  3,t3,x_step_end,migrate,false,null,null" in rest.splitlines()
        assert "next_after: 4" in rest and "events_remaining: 0" in rest

    def test_a_cursor_past_the_end_returns_no_events_and_keeps_the_cursor(self, home):
        out = _invoke("jobs", "show", NEW, "--after", "4").stdout

        assert "events[0]:" in out
        assert "next_after: 4" in out and "events_remaining: 0" in out

    def test_an_unknown_job_is_not_found_and_names_the_list(self, home):
        result = _invoke("jobs", "show", "20261203000000-cccccccccccc")

        assert result.exit_code == 1
        assert result.stdout.startswith("error: ")
        assert "help: \"list the recorded jobs with 'cwcli axi jobs list'" in result.stdout

    def test_a_malformed_id_is_a_usage_error(self, home):
        result = _invoke("jobs", "show", "../escape")

        assert result.exit_code == 2
        assert "error: Invalid job id." in result.stdout


class TestToonEscapes:
    def test_line_breaks_and_tabs_are_escaped_inside_a_quoted_value(self):
        assert toon.kv("m", "a\nb\r\tc,") == 'm: "a\\nb\\r\\tc,"'
