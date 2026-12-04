"""``cwcli axi publish`` / ``cwcli axi unpublish``: renderers over ``core.publish``.

The steps themselves are pinned in ``tests/test_core_publish.py``; these pin the
agent surface: one TOON document, the exit code read from the report's ``ok``,
typed errors, and a stopped project as a usage error naming ``cwcli start``.
"""

from __future__ import annotations

from typer.testing import CliRunner

from caffeinated_whale_cli.commands import axi as axi_mod
from caffeinated_whale_cli.core import publish as core_publish
from caffeinated_whale_cli.core.envelope import Choice, Result, Status
from caffeinated_whale_cli.core.errors import CwcliError, ErrorKind

from .test_axi import assert_is_one_toon_document

runner = CliRunner()


def _report(ok: bool) -> core_publish.PublishReport:
    return core_publish.PublishReport(
        ok=ok,
        domain="erp.example.com",
        url="https://erp.example.com",
        parts={
            "dns": {"state": "done", "message": "A record points at 203.0.113.7"},
            "proxy": {"state": "done", "message": "erp.example.com -> 10.0.0.2:21000"},
            "certificate": {"state": "done" if ok else "failed", "message": "issued"},
            "verify": {"state": "done" if ok else "waiting", "message": ""},
        },
    )


def test_a_published_site_is_one_document_and_exit_zero(monkeypatch):
    calls = []

    def fake(project, site, **kwargs):
        calls.append((project, site, kwargs.get("bench")))
        return Result(status=Status.OK, data=_report(True))

    monkeypatch.setattr(core_publish, "publish_site", fake)

    result = runner.invoke(axi_mod.app, ["publish", "proj", "erp.example.com", "--bench", "1"])

    assert result.exit_code == 0, result.output
    assert calls == [("proj", "erp.example.com", "1")]
    assert_is_one_toon_document(result.stdout)
    assert "ok: true" in result.stdout and 'url: "https://erp.example.com"' in result.stdout
    assert "  proxy:" in result.stdout


def test_a_failed_step_is_exit_one_with_the_report(monkeypatch):
    monkeypatch.setattr(
        core_publish,
        "publish_site",
        lambda *a, **k: Result(status=Status.WARNING, data=_report(False)),
    )

    result = runner.invoke(axi_mod.app, ["publish", "proj", "erp.example.com"])

    assert result.exit_code == 1
    assert "ok: false" in result.stdout and "state: failed" in result.stdout


def test_no_integration_is_a_typed_error(monkeypatch):
    def refuse(*a, **k):
        raise CwcliError(
            ErrorKind.PRECONDITION, "publish.no_integration", "Turn on Cloudflare DNS."
        )

    monkeypatch.setattr(core_publish, "publish_site", refuse)

    result = runner.invoke(axi_mod.app, ["publish", "proj", "erp.example.com"])

    assert result.exit_code == 1
    assert result.stdout.startswith("error: Turn on Cloudflare DNS.")


def test_a_local_name_is_refused_as_usage_before_anything_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("CWCLI_HOME", str(tmp_path))

    result = runner.invoke(axi_mod.app, ["publish", "proj", "dev.localhost"])

    assert result.exit_code == 2
    assert "is not a public name" in result.stdout


def test_a_stopped_project_names_cwcli_start(monkeypatch):
    choice = Choice(kind="confirm_start", param="auto_start", prompt="Start it?")
    monkeypatch.setattr(
        core_publish,
        "publish_site",
        lambda *a, **k: Result(status=Status.NEEDS_CHOICE, choice=choice),
    )

    result = runner.invoke(axi_mod.app, ["publish", "proj", "erp.example.com"])

    assert result.exit_code == 2
    assert "cwcli start" in result.stdout


def test_unpublish_reports_what_it_removed_and_left(monkeypatch):
    report = core_publish.UnpublishReport(
        ok=True, domain="erp.example.com", removed=["proxy", "dns"], left=["certificate"]
    )
    monkeypatch.setattr(
        core_publish, "unpublish_site", lambda domain, **k: Result(status=Status.OK, data=report)
    )

    result = runner.invoke(axi_mod.app, ["unpublish", "erp.example.com"])

    assert result.exit_code == 0
    assert "removed[2]: proxy,dns" in result.stdout and "left[1]: certificate" in result.stdout


def test_an_unpublish_that_could_not_finish_is_exit_one(monkeypatch):
    report = core_publish.UnpublishReport(ok=False, domain="erp.example.com", failed=["proxy"])
    monkeypatch.setattr(
        core_publish,
        "unpublish_site",
        lambda domain, **k: Result(status=Status.WARNING, data=report),
    )

    result = runner.invoke(axi_mod.app, ["unpublish", "erp.example.com"])

    assert result.exit_code == 1 and "failed[1]: proxy" in result.stdout


def test_a_name_never_published_is_a_success_with_nothing_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("CWCLI_HOME", str(tmp_path))

    result = runner.invoke(axi_mod.app, ["unpublish", "never.example.com"])

    assert result.exit_code == 0
    assert "ok: true" in result.stdout and "removed[0]:" in result.stdout
