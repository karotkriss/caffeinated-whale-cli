"""``--detach``/``--request-id`` on the job-backed axi verbs, ``axi jobs interrupt``, and
``axi new-site --generate-admin-password``.

The job system itself is pinned in ``tests/test_jobs.py``; these pin what each verb
hands it, and that a generated password never reaches stdout.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from caffeinated_whale_cli import jobs as job_store
from caffeinated_whale_cli.commands import axi as axi_mod
from caffeinated_whale_cli.core import new_site as core_new_site
from caffeinated_whale_cli.core.envelope import Result, Status

from .test_axi import assert_is_one_toon_document

runner = CliRunner()


@pytest.fixture
def started(monkeypatch):
    calls = []

    def fake(verb, target, args, **kwargs):
        calls.append({"verb": verb, "target": target, "args": args, **kwargs})
        return {"id": "20261204000000-abcdefabcdef", "verb": verb, "state": "queued"}, False

    monkeypatch.setattr(job_store, "start_detached", fake)
    monkeypatch.delenv("CWCLI_ADMIN_PASSWORD", raising=False)
    return calls


def _invoke(*args: str):
    return runner.invoke(axi_mod.app, list(args))


def test_new_site_detached_with_a_generated_password(started):
    result = _invoke(
        "new-site",
        "p",
        "erp.example.com",
        "--bench",
        "1",
        "--generate-admin-password",
        "--detach",
        "--request-id",
        "op-1",
    )

    assert result.exit_code == 0, result.output
    assert_is_one_toon_document(result.stdout)
    assert "job: 20261204000000-abcdefabcdef" in result.stdout and "reused: false" in result.stdout
    (call,) = started
    assert call["verb"] == "new-site" and call["request_id"] == "op-1"
    assert call["target"] == {"project": "p", "site": "erp.example.com", "bench": "1"}
    assert call["args"]["remember_generated_admin"] is True
    password = call["secret_values"]["admin_password"]
    assert len(password) >= 20 and password not in result.stdout


def test_a_generated_password_and_a_given_one_conflict(started):
    result = _invoke(
        "new-site", "p", "s.example.com", "--generate-admin-password", "--admin-password", "x"
    )

    assert result.exit_code == 2 and "admin_password_conflict" not in result.stdout
    assert "cannot be combined" in result.stdout and started == []


def test_a_request_id_needs_detach(started):
    result = _invoke("rm-site", "p", "s.example.com", "--yes", "--request-id", "op-2")

    assert result.exit_code == 2 and "--detach" in result.stdout and started == []


def test_blocking_new_site_keeps_the_generated_password_and_never_prints_it(monkeypatch):
    monkeypatch.delenv("CWCLI_ADMIN_PASSWORD", raising=False)
    seen = {}

    def fake_new_site(project, **kwargs):
        seen.update(kwargs)
        return Result(
            status=Status.OK,
            data=core_new_site.NewSiteReport(
                project=project, bench_path="/w/b", site=kwargs["site"], admin_password_kept=True
            ),
        )

    monkeypatch.setattr(core_new_site, "new_site", fake_new_site)
    monkeypatch.setattr(axi_mod.cache, "recache_project", lambda *a, **k: True)

    result = _invoke("new-site", "p", "s.example.com", "--generate-admin-password")

    assert result.exit_code == 0, result.output
    assert seen["keep_admin_password"] is True and len(seen["admin_password"]) >= 20
    assert seen["admin_password"] not in result.stdout
    assert "admin_password_kept: true" in result.stdout


def test_rm_site_detached_carries_consent_and_if_present(started):
    result = _invoke("rm-site", "p", "s.example.com", "--yes", "--if-present", "--detach")

    assert result.exit_code == 0, result.output
    (call,) = started
    assert call["verb"] == "rm-site" and call["consent"] is True
    assert call["args"] == {"if_present": True}


def test_apps_install_detached_keeps_the_already_installed_refusal(started):
    result = _invoke(
        "apps",
        "install",
        "p",
        "https://git.example.org/a/app.git",
        "--site",
        "s.example.com",
        "--detach",
    )

    assert result.exit_code == 0, result.output
    args = started[0]["args"]
    assert started[0]["verb"] == "apps-install"
    assert args["require_absent"] is True and args["if_not_present"] is False
    assert args["apps"] == ["https://git.example.org/a/app.git"] and args["sites"] == [
        "s.example.com"
    ]


def test_apps_update_detached_narrows_to_the_site(started):
    result = _invoke("apps", "update", "p", "myapp", "--site", "s.example.com", "--detach")

    assert result.exit_code == 0, result.output
    assert started[0]["verb"] == "apps-update"
    assert started[0]["args"]["apps"] == ["myapp"] and started[0]["args"]["sites"] == [
        "s.example.com"
    ]


def test_publish_detached_refuses_a_local_name_before_starting(started):
    result = _invoke("publish", "p", "dev.localhost", "--detach")

    assert result.exit_code == 2 and started == []


def test_publish_detached_starts_the_publish_job(started):
    result = _invoke("publish", "p", "erp.example.com", "--detach", "--request-id", "op-3")

    assert result.exit_code == 0, result.output
    assert started[0]["verb"] == "publish-site"
    assert started[0]["target"] == {"project": "p", "site": "erp.example.com"}


def test_a_busy_instance_is_an_error_naming_the_job(monkeypatch):
    from caffeinated_whale_cli.core.errors import CwcliError, ErrorKind

    def busy(*a, **k):
        raise CwcliError(ErrorKind.CONFLICT, "job.project_busy", "Job 'x' is already changing 'p'.")

    monkeypatch.setattr(job_store, "start_detached", busy)

    result = _invoke("rm-site", "p", "s.example.com", "--yes", "--detach")

    assert result.exit_code == 1 and "already changing" in result.stdout


def test_interrupt_reports_the_state_it_left(monkeypatch):
    monkeypatch.setattr(
        job_store,
        "interrupt_job",
        lambda job: {"id": job, "verb": "apps-update", "state": "interrupting"},
    )

    result = _invoke("jobs", "interrupt", "20261204000000-abcdefabcdef")

    assert result.exit_code == 0
    assert "state: interrupting" in result.stdout and "interrupt_requested: true" in result.stdout


def test_a_detached_apps_update_keeps_the_checks_the_blocking_verb_keeps(started, monkeypatch):
    seen = {}

    def update(project, apps, **kwargs):
        seen.update(kwargs)
        return Result(status=Status.OK, data={"ok": True})

    monkeypatch.setattr(job_store.core_update, "update", update)
    result = _invoke("apps", "update", "p", "erpnext", "--no-preflight", "--no-recache", "--detach")
    assert result.exit_code == 0, result.output
    (call,) = started

    job_store._dispatch("apps-update", call["target"], call["args"], False, {}, lambda _e: None)

    assert seen["preflight"] is False and seen["dependency_checks"] is True
    assert seen["no_recache"] is True
