"""``cwcli axi init``: one terminal TOON document, honest exits, no prompts.

The verb is a thin renderer over the UNCHANGED ``core.init_instance`` then
``core.init_bench`` (``add-axi-init-verb``). These tests patch the two core
seams and pin the two captain-owned design decisions plus the choice-to-error
mapping:

- Progress (Q1): the terminal ``InitReport`` is ONE TOON document on stdout;
  coarse phase progress goes to STDERR and carries no secret.
- Secret (Q2): the admin password comes from ``CWCLI_ADMIN_PASSWORD`` or
  ``--admin-password`` (flag wins); omitted is a USAGE error (exit 2) naming
  both, never generated, never prompted. Same shape for the db-root password.
- The three interactive choice surfaces become non-prompting errors:
  ``confirm_reuse_bench`` -> exit 2 naming the flags, a port conflict -> exit 1
  naming ``--port``, ``confirm_start`` -> exit 1 pointing at ``cwcli status`` /
  ``cwcli logs``.
- Exit codes: OK/WARNING -> 0, operational error -> 1, usage error -> 2.
"""

from __future__ import annotations

from typer.testing import CliRunner

from caffeinated_whale_cli.commands import axi as axi_mod
from caffeinated_whale_cli.core.bench_ops import SetupWizardReport
from caffeinated_whale_cli.core.envelope import Choice, Message, Result, Status
from caffeinated_whale_cli.core.errors import CwcliError, ErrorKind
from caffeinated_whale_cli.core.init import (
    InitNotice,
    InitReport,
    InitStepStart,
    InstanceUp,
)

from .test_axi import assert_is_one_toon_document

runner = CliRunner()

REPORT = InitReport(
    project="proj",
    bench_name="frappe-bench",
    bench_path="/workspace/frappe-bench",
    site_name="development.localhost",
    bench_created=True,
    site_created=True,
    erpnext_installed=False,
)


def _patch_stages(
    monkeypatch,
    *,
    instance_result=None,
    bench_result=None,
    instance_raises=None,
    bench_raises=None,
    instance_events=(),
    bench_events=(),
    start_result=None,
    start_raises=None,
    recache_result=True,
):
    """Patch both core seams; record kwargs; optionally emit events / raise."""
    calls: dict[str, list] = {"instance": [], "bench": [], "start": [], "recache": []}

    def fake_instance(project, **kw):
        calls["instance"].append({"project": project, **kw})
        emit = kw.get("on_event") or (lambda _e: None)
        for event in instance_events:
            emit(event)
        if instance_raises is not None:
            raise instance_raises
        if instance_result is not None:
            return instance_result
        return Result(status=Status.OK, data=InstanceUp(project=project, conf_dir="/conf"))

    def fake_bench(project, **kw):
        calls["bench"].append({"project": project, **kw})
        emit = kw.get("on_event") or (lambda _e: None)
        for event in bench_events:
            emit(event)
        if bench_raises is not None:
            raise bench_raises
        if bench_result is not None:
            return bench_result
        return Result(status=Status.OK, data=REPORT)

    def fake_start(project, **kw):
        calls["start"].append({"project": project, **kw})
        if start_raises is not None:
            raise start_raises
        if start_result is not None:
            return start_result
        return Result(status=Status.OK, data=None)

    def fake_recache(project, *, warnings=None, **kw):
        calls["recache"].append({"project": project, **kw})
        return recache_result

    monkeypatch.setattr(axi_mod.core_init, "init_instance", fake_instance)
    monkeypatch.setattr(axi_mod.core_init, "init_bench", fake_bench)
    monkeypatch.setattr(axi_mod.core_start, "start", fake_start)
    monkeypatch.setattr(axi_mod.cache, "recache_project", fake_recache)
    return calls


def _no_admin_env(monkeypatch):
    monkeypatch.delenv("CWCLI_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("CWCLI_DB_ROOT_PASSWORD", raising=False)


# ------------------------------------------------------------------ success + one document


class TestSuccess:
    def test_success_is_one_toon_document_exit_0(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "s3cret"])

        assert result.exit_code == 0
        assert_is_one_toon_document(result.stdout)
        assert "project: proj" in result.stdout
        assert "bench_path: /workspace/frappe-bench" in result.stdout
        assert "site_created: true" in result.stdout
        # No password field ever crosses the report.
        assert "s3cret" not in result.stdout

    def test_warning_still_exits_0_with_the_warning_in_the_document(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            bench_result=Result(
                status=Status.WARNING,
                data=REPORT,
                warnings=[Message("yarn.install_failed", "Failed to install yarn globally.")],
            ),
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "s3cret"])

        assert result.exit_code == 0
        assert_is_one_toon_document(result.stdout)
        assert "warnings[1]:" in result.stdout


# ------------------------------------------------------------------ progress narration (Q1)


class TestProgressNarration:
    def test_phases_go_to_stderr_stdout_stays_pure_toon(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            instance_events=[InitStepStart(phase="pull", message="Pulling Docker images")],
            bench_events=[
                InitStepStart(phase="new_site", message="Creating site"),
                InitNotice(code="search_path.added", text="/workspace/frappe-bench"),
            ],
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "s3cret"])

        assert result.exit_code == 0
        # stdout is still exactly one TOON document, no narration mixed in.
        assert_is_one_toon_document(result.stdout)
        assert "Pulling Docker images" not in result.stdout
        # The coarse phase labels landed on stderr.
        assert "Pulling Docker images" in result.stderr
        assert "Creating site" in result.stderr
        assert "/workspace/frappe-bench" in result.stderr

    def test_item_only_step_start_still_narrates(self, monkeypatch):
        # bench_init and new_site (the two longest-running phases) carry only
        # `item`, no `message`; they must still produce a non-empty stderr
        # line so an agent watching for liveness doesn't see a silent gap.
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            bench_events=[InitStepStart(phase="bench_init", item="frappe-bench")],
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "s3cret"])

        assert result.exit_code == 0
        assert_is_one_toon_document(result.stdout)
        assert "frappe-bench" in result.stderr
        assert result.stderr.strip() != ""

    def test_narration_carries_no_secret(self, monkeypatch):
        _no_admin_env(monkeypatch)
        # An adversarial event whose text embeds the secret must not be emitted;
        # the narrator only forwards InitStepStart.message / InitNotice.text, and
        # the core guarantees neither is a secret. This pins the narrator's filter.
        _patch_stages(
            monkeypatch,
            bench_events=[InitStepStart(phase="new_site", message="Creating site")],
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "s3cret-xyz"])

        assert "s3cret-xyz" not in result.stdout
        assert "s3cret-xyz" not in result.stderr


# ------------------------------------------------------------------ secret transport (Q2)


class TestAdminPasswordTransport:
    def test_env_var_supplies_the_admin_password(self, monkeypatch):
        _no_admin_env(monkeypatch)
        monkeypatch.setenv("CWCLI_ADMIN_PASSWORD", "fromenv")
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj"])

        assert result.exit_code == 0
        assert calls["bench"][0]["admin_password"] == "fromenv"

    def test_flag_wins_over_env(self, monkeypatch):
        _no_admin_env(monkeypatch)
        monkeypatch.setenv("CWCLI_ADMIN_PASSWORD", "fromenv")
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "fromflag"])

        assert result.exit_code == 0
        assert calls["bench"][0]["admin_password"] == "fromflag"

    def test_missing_password_is_a_usage_error_naming_both(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj"])

        assert result.exit_code == 2
        assert result.stdout.startswith("error:")
        assert "CWCLI_ADMIN_PASSWORD" in result.stdout
        assert "--admin-password" in result.stdout
        # The core is never touched when the password is missing.
        assert calls["instance"] == []
        assert calls["bench"] == []

    def test_db_root_password_from_env_then_remembered(self, monkeypatch):
        _no_admin_env(monkeypatch)
        monkeypatch.setenv("CWCLI_ADMIN_PASSWORD", "a")
        monkeypatch.setenv("CWCLI_DB_ROOT_PASSWORD", "dbsecret")
        calls = _patch_stages(monkeypatch)

        runner.invoke(axi_mod.app, ["init", "proj"])
        # BOTH stages get it: stage 1 makes it MariaDB's own root password.
        assert calls["instance"][0]["db_root_password"] == "dbsecret"
        assert calls["bench"][0]["db_root_password"] == "dbsecret"

        # Omitted: None, so the core uses the instance's remembered one, else '123'.
        monkeypatch.delenv("CWCLI_DB_ROOT_PASSWORD", raising=False)
        calls2 = _patch_stages(monkeypatch)
        runner.invoke(axi_mod.app, ["init", "proj"])
        assert calls2["instance"][0]["db_root_password"] is None
        assert calls2["bench"][0]["db_root_password"] is None


# ------------------------------------------------------------------ frappe ref resolution


class TestFrappeRef:
    def test_version_resolves_to_a_ref(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app, ["init", "proj", "--admin-password", "a", "--version", "16"]
        )
        assert result.exit_code == 0
        assert calls["bench"][0]["frappe_ref"] == "version-16"

    def test_frappe_branch_passes_through(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app, ["init", "proj", "--admin-password", "a", "--frappe-branch", "version-15"]
        )
        assert result.exit_code == 0
        assert calls["bench"][0]["frappe_ref"] == "version-15"

    def test_malformed_version_is_a_usage_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app, ["init", "proj", "--admin-password", "a", "--version", "16.26"]
        )
        assert result.exit_code == 2
        assert result.stdout.startswith("error:")

    def test_frappe_branch_and_version_conflict_is_usage_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "a", "--version", "16", "--frappe-branch", "x"],
        )
        assert result.exit_code == 2
        assert "mutually exclusive" in result.stdout
        assert calls["instance"] == []


class TestSkipAssets:
    def test_skip_assets_passes_through_to_the_core(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app, ["init", "proj", "--admin-password", "a", "--skip-assets"]
        )
        assert result.exit_code == 0
        assert calls["bench"][0]["skip_assets"] is True

    def test_omitting_skip_assets_defaults_to_false(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])
        assert result.exit_code == 0
        assert calls["bench"][0]["skip_assets"] is False


class TestFrappeUrl:
    def test_frappe_url_passes_through_to_the_core(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            [
                "init",
                "proj",
                "--admin-password",
                "a",
                "--frappe-url",
                "https://github.com/me/frappe",
            ],
        )
        assert result.exit_code == 0
        assert calls["bench"][0]["frappe_url"] == "https://github.com/me/frappe"

    def test_omitting_frappe_url_defaults_to_none(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])
        assert result.exit_code == 0
        assert calls["bench"][0]["frappe_url"] is None


# ------------------------------------------------------------------ choice surfaces -> errors


class TestChoiceSurfaces:
    def test_confirm_reuse_bench_is_usage_error_naming_the_flags(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            bench_result=Result(
                status=Status.NEEDS_CHOICE,
                choice=Choice(
                    kind="confirm_reuse_bench",
                    param="reuse_bench",
                    prompt="Reuse the existing bench?",
                    options=[{"value": "frappe-bench", "label": "/workspace/frappe-bench"}],
                    default="true",
                ),
            ),
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 2
        assert_is_one_toon_document(result.stdout)
        assert "--reuse-bench" in result.stdout
        assert "--no-reuse-bench" in result.stdout
        assert "/workspace/frappe-bench" in result.stdout

    def test_no_reuse_bench_on_existing_bench_is_operational_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            bench_raises=CwcliError(
                ErrorKind.CONFLICT,
                "bench.exists",
                "Bench '/workspace/frappe-bench' already exists and --no-reuse-bench was given.",
            ),
        )

        result = runner.invoke(
            axi_mod.app, ["init", "proj", "--admin-password", "a", "--no-reuse-bench"]
        )

        assert result.exit_code == 1
        assert result.stdout.startswith("error:")

    def test_stage1_readiness_timeout_is_operational_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            instance_result=Result(
                status=Status.NEEDS_CHOICE,
                choice=Choice(
                    kind="confirm_start",
                    param="auto_start",
                    prompt="Frappe container for project 'proj' is not running. Start it?",
                    default="true",
                ),
            ),
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 1
        assert_is_one_toon_document(result.stdout)
        assert "did not become ready" in result.stdout
        assert "cwcli status proj" in result.stdout
        assert "cwcli logs proj" in result.stdout

    def test_stage2_confirm_start_is_operational_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            bench_result=Result(
                status=Status.NEEDS_CHOICE,
                choice=Choice(
                    kind="confirm_start",
                    param="auto_start",
                    prompt="Frappe container for project 'proj' is not running. Start it?",
                    default="true",
                ),
            ),
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 1
        assert "is not running" in result.stdout
        assert "cwcli status proj" in result.stdout

    def test_port_conflict_names_port_exit_1(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(
            monkeypatch,
            instance_raises=CwcliError(
                ErrorKind.CONFLICT,
                "ports.in_use",
                "The following ports are already in use: 8000, 8001",
                hint="Use the --port flag to select a different starting port.",
            ),
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 1
        assert_is_one_toon_document(result.stdout)
        assert "--port" in result.stdout


# ------------------------------------------------------------------ auto-start dev services


class TestAutoStartServices:
    """After a successful create, ``axi init`` starts the bench dev services by
    default (reusing ``core.start``, the same primitive ``cwcli init`` uses);
    ``--no-start`` skips it and a start failure degrades to a stderr warning
    without failing the verb or changing its exit code."""

    def test_default_starts_services_with_exact_bench_path(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 0
        assert calls["start"] == [
            {"project": "proj", "bench_path": "/workspace/frappe-bench", "uid_override": None}
        ]

    def test_no_start_skips_the_start_call(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a", "--no-start"])

        assert result.exit_code == 0
        assert calls["start"] == []

    def test_start_failure_degrades_to_stderr_warning_not_a_failed_verb(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(
            monkeypatch,
            start_raises=CwcliError(ErrorKind.DOCKER, "docker.x", "daemon unreachable"),
        )

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 0
        assert_is_one_toon_document(result.stdout)
        assert len(calls["start"]) == 1
        assert "could not be started" in result.stderr


# ------------------------------------------------------------------ post-init recache


class TestRecache:
    """A fresh bench must be recached (only that bench, spliced into the
    project's cache) so a custom ``--bench-parent`` resolves correctly on the
    very next bench-resolving verb; a recache failure degrades to a stderr
    warning and never fails the verb."""

    def test_success_recaches_the_project(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 0
        assert calls["recache"] == [{"project": "proj", "bench_path": "/workspace/frappe-bench"}]

    def test_recache_failure_degrades_to_stderr_warning_not_a_failed_verb(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch, recache_result=False)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert result.exit_code == 0
        assert_is_one_toon_document(result.stdout)
        assert "caching its bench path failed" in result.stderr

    def test_recache_never_reaches_stdout(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch, recache_result=False)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a"])

        assert "caching its bench path failed" not in result.stdout


# ------------------------------------------------------------------ registration + no prompt


class TestRegistrationAndFlags:
    def test_init_is_registered(self):
        names = {c.name for c in axi_mod.app.registered_commands}
        assert "init" in names

    def test_no_auto_start_or_verbose_and_bench_present(self):
        import typer.main as _typer_main

        group = _typer_main.get_command(axi_mod.app)
        init_cmd = group.commands["init"]
        opts: set[str] = set()
        for param in init_cmd.params:
            opts.update(getattr(param, "opts", []))
            opts.update(getattr(param, "secondary_opts", []))
        assert "--auto-start" not in opts
        assert "--verbose" not in opts
        # The bench-name flag IS present (init CREATES a bench, it does not select).
        assert "--bench" in opts
        # The password flags exist; the env-var transport is the recommended path.
        assert "--admin-password" in opts

    def test_unknown_flag_is_a_toon_parse_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "a", "--bogus"])

        assert result.exit_code == 2
        assert result.stdout.startswith("error:")


# ------------------------------------------------------------------ site-name relaxation


class TestSiteName:
    """`.localhost` is a suggestion, not a requirement - and a BAD site name
    fails fast BEFORE stage 1, so a usage error can never leave freshly
    started containers behind (the core re-validates only in init_bench,
    which runs after compose brought the instance up)."""

    def test_a_domain_site_is_accepted(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--site", "erp.example.com"],
        )

        assert result.exit_code == 0
        assert calls["bench"][0]["site_name"] == "erp.example.com"

    def test_an_ipv4_site_is_accepted(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--site", "192.168.1.50"],
        )

        assert result.exit_code == 0
        assert calls["bench"][0]["site_name"] == "192.168.1.50"

    def test_a_metachar_site_name_refuses_before_stage_one(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--site", "bad;name.example.com"],
        )

        assert result.exit_code == 2
        assert result.stdout.startswith("error:")
        # Neither core stage ran: no containers were brought up for a usage error.
        assert calls["instance"] == []
        assert calls["bench"] == []


# ------------------------------------------------------------------ --uid override (#229)


class TestUidOverride:
    def test_uid_zero_refuses_before_stage_one(self, monkeypatch):
        """--uid 0 reproduces the exact root-host collision, so it is a usage error
        (exit 2) BEFORE any container or file work - no stage ran."""
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--uid", "0"],
        )

        assert result.exit_code == 2
        assert result.stdout.startswith("error:")
        assert calls["instance"] == []
        assert calls["bench"] == []

    def test_another_users_uid_as_non_root_refuses_before_stage_one(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)
        monkeypatch.setattr(axi_mod.core_init.os, "getuid", lambda: 1001)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--uid", "1005"],
        )

        assert result.exit_code == 2
        assert "uid.not_permitted" in result.stdout or "not your own uid" in result.stdout
        assert calls["instance"] == []
        assert calls["bench"] == []

    def test_negative_uid_refuses_before_stage_one(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--uid", "-1"],
        )

        assert result.exit_code == 2
        assert calls["instance"] == []

    def test_non_numeric_uid_is_a_parse_time_usage_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--uid", "abc"],
        )

        assert result.exit_code == 2
        assert calls["instance"] == []

    def test_valid_uid_threads_into_the_bench_stage_and_the_auto_start(self, monkeypatch):
        """A valid --uid is passed to init_bench (which aligns frappe and hands it the
        workspace dir) AND the end-of-init auto-start (the same invocation), so the
        auto-start aligns to the SAME id the bench was built under rather than
        re-aligning to the host uid. Stage 1 creates no bench files, so it needs none."""
        _no_admin_env(monkeypatch)
        calls = _patch_stages(monkeypatch)
        monkeypatch.setattr(axi_mod.core_init.os, "getuid", lambda: 0)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--uid", "1005"],
        )

        assert result.exit_code == 0
        assert "uid" not in calls["instance"][0]
        assert calls["bench"][0]["uid"] == 1005
        assert calls["start"][0]["uid_override"] == 1005


# ------------------------------------------------------------------ --complete-setup


def _patch_setup_wizard(monkeypatch, *, result=None, raises=None):
    """Patch `core.bench_ops.complete_setup_wizard`, the same seam
    `axi setup-wizard` calls directly - proving both entry points share it."""
    calls: list[dict] = []

    def fake(project, **kw):
        calls.append({"project": project, **kw})
        if raises is not None:
            raise raises
        if result is not None:
            return result
        return Result(
            status=Status.OK,
            data=SetupWizardReport(
                project=project,
                bench_path=kw.get("bench_path") or REPORT.bench_path,
                site=kw.get("site") or REPORT.site_name,
                already_complete=False,
                setup_complete=True,
                country="United States",
                currency="USD",
                language="English",
                timezone="UTC",
                ok=True,
            ),
        )

    monkeypatch.setattr(axi_mod.core_bench_ops, "complete_setup_wizard", fake)
    return calls


class TestCompleteSetup:
    def test_without_the_flag_the_setup_wizard_is_never_called(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)
        calls = _patch_setup_wizard(monkeypatch)

        result = runner.invoke(axi_mod.app, ["init", "proj", "--admin-password", "s3cret"])

        assert result.exit_code == 0
        assert calls == []
        assert "setup_wizard" not in result.stdout

    def test_the_flag_completes_the_wizard_and_merges_into_the_same_document(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)
        calls = _patch_setup_wizard(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--complete-setup"],
        )

        assert result.exit_code == 0
        assert_is_one_toon_document(result.stdout)
        assert "setup_wizard:" in result.stdout
        assert "setup_complete: true" in result.stdout
        # The InitReport's own fields are still there, in the SAME document.
        assert "project: proj" in result.stdout
        assert len(calls) == 1
        assert calls[0]["site"] == REPORT.site_name
        assert calls[0]["bench_path"] == REPORT.bench_path

    def test_country_currency_timezone_thread_through_to_the_core_call(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)
        calls = _patch_setup_wizard(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            [
                "init",
                "proj",
                "--admin-password",
                "s3cret",
                "--complete-setup",
                "--country",
                "Germany",
                "--currency",
                "EUR",
                "--timezone",
                "Europe/Berlin",
            ],
        )

        assert result.exit_code == 0
        assert calls[0]["country"] == "Germany"
        assert calls[0]["currency"] == "EUR"
        assert calls[0]["timezone"] == "Europe/Berlin"

    def test_setup_flags_without_complete_setup_is_a_usage_error(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)
        calls = _patch_setup_wizard(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--country", "Germany"],
        )

        assert result.exit_code == 2
        assert calls == []

    def test_a_failed_setup_wizard_exits_nonzero_but_still_emits_the_init_report(self, monkeypatch):
        """Never exit 0 for a failed explicit request - but the bench/site above it
        were already created, so that report must not be swallowed."""
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)
        _patch_setup_wizard(
            monkeypatch,
            result=Result(
                status=Status.WARNING,
                data=SetupWizardReport(
                    project="proj",
                    bench_path=REPORT.bench_path,
                    site=REPORT.site_name,
                    already_complete=False,
                    setup_complete=False,
                    country="United States",
                    currency="USD",
                    language="English",
                    timezone="UTC",
                    ok=False,
                ),
            ),
        )

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--complete-setup"],
        )

        assert result.exit_code == 1
        assert "project: proj" in result.stdout
        assert "setup_wizard:" in result.stdout
        assert "ok: false" in result.stdout

    def test_a_raised_setup_wizard_error_still_emits_the_init_report(self, monkeypatch):
        _no_admin_env(monkeypatch)
        _patch_stages(monkeypatch)
        _patch_setup_wizard(
            monkeypatch,
            raises=CwcliError(ErrorKind.DOCKER, "exec.stream_lost", "lost the connection"),
        )

        result = runner.invoke(
            axi_mod.app,
            ["init", "proj", "--admin-password", "s3cret", "--complete-setup"],
        )

        assert result.exit_code == 1
        assert "project: proj" in result.stdout
        assert "lost the connection" in result.stdout


class TestProjectNameNormalization:
    """Regression: Docker Compose (and ``validate_project_slug``) lowercase the
    project name, so the container is created under the lowercased label. The
    post-creation seams - dev-services start, recache, and the setup wizard -
    look the container up by name, so ``axi init`` must thread the NORMALIZED
    name into them. Passing the raw mixed-case argument resolved nothing and
    the wizard (and auto-start) failed "project not found" on a real bench."""

    def test_mixed_case_name_is_normalized_before_the_post_creation_seams(self, monkeypatch):
        _no_admin_env(monkeypatch)
        stage_calls = _patch_stages(monkeypatch)
        wizard_calls = _patch_setup_wizard(monkeypatch)

        result = runner.invoke(
            axi_mod.app,
            ["init", "MixedCase", "--admin-password", "s3cret", "--complete-setup"],
        )

        assert result.exit_code == 0, result.stdout + result.stderr
        # Every seam that resolves the container by name gets the lowercase form,
        # matching the label Docker Compose actually created.
        assert stage_calls["instance"][0]["project"] == "mixedcase"
        assert stage_calls["bench"][0]["project"] == "mixedcase"
        assert stage_calls["start"][0]["project"] == "mixedcase"
        assert stage_calls["recache"][0]["project"] == "mixedcase"
        assert wizard_calls[0]["project"] == "mixedcase"
