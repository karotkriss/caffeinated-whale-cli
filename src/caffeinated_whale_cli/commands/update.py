"""``cwcli update`` - the DEPRECATED alias for ``cwcli apps update``, plus the shared
frontend both spellings render through.

The state machine itself lives in :mod:`..core.update`; everything here is
presentation: a renderer that turns the core's typed events into this CLI's own
`rich` output, the seven-way summary printed from the returned
:class:`~..core.update.UpdateReport`, and the exit code.

The two spellings are NOT interface-identical and both must keep working:
``cwcli apps update <proj> erpnext`` takes apps POSITIONALLY, while the deprecated
``cwcli update <proj> --app erpnext`` takes them as a repeatable ``--app``/``-a``
OPTION. Unifying the signatures would break every existing ``cwcli update ... --app
x`` invocation. They share ONE implementation (``run_app_update`` -> ``core.update``)
so they cannot drift, and the alias stays a frontend rather than a second core path.
"""

import dataclasses
import json
import shlex
import sys

import typer
from rich.markup import escape
from rich.padding import Padding
from rich.status import Status as RichStatus
from rich.table import Table

from ..core import bench_ops as core_bench_ops
from ..core import resolvers as core_resolvers
from ..core import update as core_update
from ..core import update as core_update_mod
from ..core import update_preflight
from ..core.envelope import Status
from ..core.errors import CwcliError
from ..core.update import (
    SafetyBackupDone,
    UpdateAborted,
    UpdateOutput,
    UpdatePreflight,
    UpdateReport,
    UpdateStepEnd,
    UpdateStepStart,
)
from ..utils.completion_utils import complete_app_names, complete_project_names
from ..utils.console import console, stderr_console
from ..utils.docker_utils import handle_docker_errors

# Per-phase presentation. Each entry is (verbose header, non-verbose spinner label,
# success line, failure line) with {item} / {index} / {total} placeholders; None
# means "say nothing at this point", which is what the quiet phases want.
_PHASES = {
    "preflight": {
        "header": (
            "[bold green]→[/bold green] Preflight: checking apps, remotes and sites "
            "before the core update"
        ),
        "spinner": "Preflight: checking apps, remotes and sites...",
    },
    "local_work": {
        "header": (
            "[bold green]→[/bold green] Checking the core apps for local work the reset "
            "would discard"
        ),
        "spinner": "Checking apps for local work...",
    },
    "safety_backup_site": {
        "header": "[bold green]→[/bold green] Backing up site: [cyan]{item}[/cyan]",
        "spinner": "Backing up site: {item} ({index}/{total})",
        "ok": "[bold green]✓[/bold green] {message}",
        "failed": "[bold red]✗[/bold red] The backup of '{item}' did not verify",
    },
    "pull": {
        "header": "[bold green]→[/bold green] Updating app: [cyan]{item}[/cyan]",
        "spinner": "Pulling app: {item} ({index}/{total})",
        "ok": "[bold green]✓[/bold green] Successfully updated '{item}'",
        "failed": "[bold red]✗[/bold red] Failed to update app '{item}'",
    },
    "unlock_all": {
        "spinner": "Clearing stale locks on every site...",
        "ok": "[bold green]✓[/bold green] Stale locks: {message}",
        "failed": "[bold red]✗[/bold red] Could not clear every site's locks",
    },
    "reset": {
        "header": "[bold green]→[/bold green] Resetting [cyan]{item}[/cyan] to its remote branch",
        "spinner": "Resetting {item} to its remote branch ({index}/{total})",
        "ok": "[bold green]✓[/bold green] '{item}' is at its remote branch",
        "failed": "[bold red]✗[/bold red] Failed to reset '{item}' to its remote branch",
    },
    "fix_branch": {"ok": "[bold green]✓[/bold green] --fix-branches: {message}"},
    "fix_refspec": {"ok": "[bold green]✓[/bold green] '{item}': {message}"},
    "requirements_skipped": {"ok": "[bold yellow]![/bold yellow] {message}"},
    "requirements": {
        "header": "[bold green]→[/bold green] Reinstalling the bench's requirements",
        "spinner": "Reinstalling requirements (bench setup requirements)...",
        "ok": "[bold green]✓[/bold green] Requirements reinstalled",
        "failed": "[bold red]✗[/bold red] bench setup requirements failed",
    },
    "force_reset": {
        "header": (
            "[bold yellow]![/bold yellow] --force: hard-resetting [cyan]{item}[/cyan] to its "
            "remote tracking branch (discarding local changes)"
        ),
        "spinner": "Force-resetting {item} to remote (discarding local changes)...",
        "ok": "[bold green]✓[/bold green] Force-reset '{item}' to remote and updated it",
        "failed": "[bold red]✗[/bold red] Failed to force-reset app '{item}'",
    },
    "migrate": {
        "header": "\n[bold]Migrating site {index}/{total}: {item}[/bold]",
        "spinner": "Migrating site: {item} ({index}/{total})",
        "ok": "[bold green]✓[/bold green] Migration completed for '{item}'",
        "failed": "[bold red]✗[/bold red] Migration failed for site '{item}'",
    },
    "build": {
        "header": "[bold green]→[/bold green] Building app: [cyan]{item}[/cyan]",
        "spinner": "Building app: {item} ({index}/{total})",
        "ok": "[bold green]✓[/bold green] Assets built successfully for '{item}'",
        "failed": "[bold red]✗[/bold red] Failed to build assets for '{item}'",
    },
    "clear_cache": {
        "spinner": "Clearing cache for '{item}'...",
        "ok": "[bold green]✓[/bold green] Cache cleared for '{item}'",
        "failed": "[bold red]✗[/bold red] Failed to clear cache for '{item}'",
    },
    "clear_website_cache": {
        "spinner": "Clearing website cache for '{item}'...",
        "ok": "[bold green]✓[/bold green] Website cache cleared for '{item}'",
        "failed": "[bold red]✗[/bold red] Failed to clear website cache for '{item}'",
    },
    "clear_locks": {
        "spinner": "Clearing locks for '{item}'...",
        "ok": "[bold green]✓[/bold green] Locks cleared for '{item}'",
    },
    "maintenance_disable": {
        "ok": "[bold green]✓[/bold green] Maintenance mode disabled for '{item}'",
        "failed": "[bold red]✗[/bold red] Site '{item}' left in maintenance mode",
    },
    "resync": {
        "header": "[bold green]→[/bold green] Restarting bench process: [cyan]{item}[/cyan]",
        "spinner": "Restarting bench process: {item}",
        "ok": "[bold green]✓[/bold green] Updated sites verified serving",
    },
}

# Printed once, before the phase's first step.
_PHASE_INTROS = {
    "maintenance_enable": "[bold cyan]Enabling maintenance mode...[/bold cyan]",
    "clear_cache": "\n[bold cyan]Clearing cache for {total} site(s)[/bold cyan]",
    "clear_website_cache": "\n[bold cyan]Clearing website cache for {total} site(s)[/bold cyan]",
    "clear_locks": "\n[bold cyan]Clearing locks for {total} site(s)[/bold cyan]",
    "recache": "\n[dim]Re-caching project to ensure accurate site data...[/dim]",
    "maintenance_disable": "\n[bold cyan]Disabling maintenance mode...[/bold cyan]",
    "build": "[bold cyan]Building assets for {total} app(s)[/bold cyan]",
}

# Phases whose intro only makes sense when the user asked to see the detail.
_VERBOSE_ONLY_INTROS = {"maintenance_disable", "build"}

# How much of each app's pull output to retain for the failure summary (git errors
# are short; the last few lines carry the actionable reason).
_PULL_TAIL_CHARS = 2000


class _Renderer:
    """Renders ``core.update``'s typed events in this CLI's style.

    The core decides WHAT happened; this decides whether and how to show it - the
    same division the exec-stream contract draws, where ``verbose`` picks a
    consumption mode rather than an exec mechanism. Non-verbose runs each step under
    a spinner that streaming would shred, so it renders step boundaries only.
    """

    def __init__(self, verbose: bool):
        self.verbose = verbose
        self._spinner: RichStatus | None = None
        self._intro_done: set[str] = set()
        self._migrate_total = 0
        # Per-app tail of the pull output, captured even when non-verbose (which
        # otherwise drops it) so the summary can show WHY a pull failed - git's own
        # error - instead of a bare "Git pull failed" (BUG-8, matching how
        # `apps checkout` forwards git's stderr by default).
        self._pull_tails: dict[str, str] = {}

    def __call__(self, event) -> None:
        if isinstance(event, UpdateStepStart):
            self._on_start(event)
        elif isinstance(event, UpdateOutput):
            self._on_output(event)
        elif isinstance(event, UpdateStepEnd):
            self._on_end(event)
        elif isinstance(event, SafetyBackupDone):
            self._stop_spinner()
            console.print(f"[bold green]✓[/bold green] Safety backup: {event.message}")
        elif isinstance(event, UpdatePreflight):
            # Rendered now, before the reset starts: a data-loss warning printed
            # after bench has run would warn about nothing.
            self._stop_spinner()
            _render_preflight(event)
        elif isinstance(event, UpdateAborted):
            # The run is unwinding, so this report will never be returned. Print it
            # here or lose a stuck site's remediation entirely.
            self._stop_spinner()
            _report_summary(event.report, self._pull_tails)

    # -- spinner ---------------------------------------------------------------

    def _start_spinner(self, label: str) -> None:
        self._stop_spinner()
        self._spinner = console.status(f"[bold green]{label}[/bold green]", spinner="dots")
        self._spinner.start()

    def _stop_spinner(self) -> None:
        if self._spinner is not None:
            self._spinner.stop()
            self._spinner = None

    # -- events ----------------------------------------------------------------

    def _on_start(self, event) -> None:
        self._stop_spinner()

        # Batch-boundary phases: their message depends on a count/condition rather
        # than a fixed template, so they are rendered directly instead of through
        # the generic _PHASES/_PHASE_INTROS tables below.
        if event.phase == "migrate_batch":
            self._migrate_total = event.total
            if self.verbose:
                if event.total == 0:
                    console.print("[dim]No sites require migration[/dim]\n")
                else:
                    console.print(
                        f"[bold cyan]Migrating {event.total} affected site(s)[/bold cyan]\n"
                    )
            return
        if event.phase == "discover":
            if self.verbose:
                console.print(f"\n[dim]Finding sites with '{event.item}' installed...[/dim]")
            return
        if event.phase == "recache_skipped":
            if self.verbose:
                console.print("\n[dim]Skipping recache (--no-recache flag set)...[/dim]")
            return

        spec = _PHASES.get(event.phase, {})
        fields = {"item": event.item, "index": event.index, "total": event.total}

        if event.message:
            stderr_console.print(f"[yellow]Note:[/yellow] {event.message}")

        intro = _PHASE_INTROS.get(event.phase)
        if intro and event.phase not in self._intro_done:
            self._intro_done.add(event.phase)
            if event.phase not in _VERBOSE_ONLY_INTROS or self.verbose:
                console.print(intro.format(**fields))

        if banner := spec.get("banner"):
            console.print(banner)

        if self.verbose:
            if header := spec.get("header"):
                console.print(header.format(**fields))
        elif label := spec.get("spinner"):
            self._start_spinner(label.format(**fields))

    def _on_output(self, event) -> None:
        # Capture the tail of each app's pull output regardless of verbosity, so the
        # summary can surface git's real error on a failed pull.
        if event.phase in ("pull", "reset", "migrate") and event.item:
            self._pull_tails[event.item] = (self._pull_tails.get(event.item, "") + event.text)[
                -_PULL_TAIL_CHARS:
            ]
        if not self.verbose:
            return
        # Raw stdout, not console.print: this is bench's own output, and rich would
        # re-wrap it and eat the carriage returns its progress bars depend on. Both
        # tags go to stdout in yield order, reproducing the combined stream.
        sys.stdout.write(event.text)
        sys.stdout.flush()

    def _on_end(self, event) -> None:
        self._stop_spinner()

        if event.phase == "migrate_batch":
            if self.verbose and self._migrate_total:
                console.print(
                    "[bold green]✓[/bold green] Migration complete for all affected sites\n"
                )
            return
        if event.phase == "discover":
            if self.verbose and event.message:
                console.print(f"  [dim]{event.message}[/dim]")
            return
        if event.phase == "maintenance_enable" and event.item is None:
            # Unconditional (not verbose-gated): the default path must still show
            # that live sites went down before migrations start.
            console.print(f"[bold green]✓[/bold green] {event.message}\n")
            return

        spec = _PHASES.get(event.phase, {})

        if event.status == "unknown":
            stderr_console.print(f"[bold red]✗[/bold red] {event.message}")
            return
        if event.status == "failed":
            # A message means the core had a more specific reason than "it failed"
            # (an app with no directory), and it replaces the generic line.
            line = event.message or spec.get("failed", "").format(item=event.item)
            if line:
                stderr_console.print(
                    line if event.message is None else f"[bold red]✗[/bold red] {line}"
                )
            elif event.phase == "recache":
                stderr_console.print(
                    "[yellow]Warning:[/yellow] Failed to recache project. "
                    "Site detection may be inaccurate."
                )
            return
        if line := spec.get("ok"):
            # The noisy per-item success lines are verbose-only, exactly as before;
            # the quiet run says nothing and lets the summary speak. The unlock step
            # always prints what it cleared (captain 2026-10-28: the log lists it), and
            # a fix step always says what it changed in another app's git state.
            if self.verbose or event.phase in (
                "unlock_all",
                "requirements_skipped",
                "fix_branch",
                "fix_refspec",
                "clear_cache",
                "clear_website_cache",
                "clear_locks",
            ):
                console.print(line.format(item=event.item, message=event.message or ""))


# Severity -> (group heading, row marker), in the order the groups print.
_PREFLIGHT_GROUPS = (
    (
        update_preflight.BLOCKER,
        "Blocking - the update would fail:",
        "[bold red]✗[/bold red]",
    ),
    (
        update_preflight.DATA_LOSS,
        "Data loss - the core reset discards this local work:",
        "[bold yellow]![/bold yellow]",
    ),
    (update_preflight.UNVERIFIED, "Could not verify:", "[yellow]?[/yellow]"),
    (update_preflight.NOTICE, "Notices:", "[dim]•[/dim]"),
)


def _render_preflight(event: UpdatePreflight) -> None:
    """Print the preflight's findings grouped by severity, each with its remedy."""
    title = "Local work check" if event.local_only else "Preflight"
    if not event.findings:
        console.print(f"[bold green]✓[/bold green] {title} passed: {escape(event.summary)}")
        return
    console.print(f"[bold]{title}:[/bold] {escape(event.summary)}")

    def subject(finding: update_preflight.PreflightFinding) -> str:
        if finding.app:
            return finding.app
        return f"site {finding.site}" if finding.site else "bench"

    width = max(len(subject(f)) for f in event.findings)
    for severity, heading, marker in _PREFLIGHT_GROUPS:
        group = [f for f in event.findings if f.severity == severity]
        if not group:
            continue
        console.print(f"\n  [bold]{heading}[/bold]")
        # A grid, so a long message or remedy wraps inside its own column instead of
        # falling back to column 0. "fold" breaks a token wider than the column (a
        # remedy's --path) rather than cutting it to an ellipsis.
        rows = Table.grid(padding=(0, 1))
        rows.add_column(no_wrap=True)
        rows.add_column(no_wrap=True, min_width=width + 1)
        rows.add_column(overflow="fold")
        for finding in group:
            rows.add_row(
                marker, f"[cyan]{escape(subject(finding))}[/cyan]", escape(finding.message)
            )
            if finding.remedy:
                rows.add_row("", "", f"[dim]fix: {escape(finding.remedy)}[/dim]")
        console.print(Padding(rows, (0, 0, 0, 4)))
    console.print()


def _split_local_work(report: UpdateReport) -> tuple[list[str], list[str]]:
    """``data_loss_apps`` split into apps with local work found and apps not checked."""
    losing = {f.app for f in report.preflight if f.severity == update_preflight.DATA_LOSS and f.app}
    return (
        [app for app in report.data_loss_apps if app in losing],
        [app for app in report.data_loss_apps if app not in losing],
    )


def _report_summary(report: UpdateReport, pull_tails: dict[str, str] | None = None) -> None:
    """Print the summary of every phase.

    Print-only, and the caller owns the exit (which reads ``report.ok``): this is
    also called from the renderer while an exception is unwinding
    (``UpdateAborted``), where raising would replace the in-flight error and lose it.
    Reporting used to sit after a try/finally, where a raise jumped clean over it and
    a stuck site lost its remediation line; now the report is a returned value and
    cannot be skipped at all.
    """
    if report.preflight_blocked or report.data_loss_refused:
        # The findings were rendered when the checks finished; this is the verdict.
        # "did not run" rather than "nothing changed": --force may have re-owned a repo.
        if report.preflight_blocked:
            blockers = [f for f in report.preflight if f.severity == update_preflight.BLOCKER]
            what = "The core update did not run." if report.frappe_reset else "Nothing was pulled."
            console.print(
                f"[bold red]Refusing to start: {len(blockers)} blocking problem(s). "
                f"{what}[/bold red]"
            )
            if any(
                f.code in ("app.required_app_missing", "app.required_app_not_installed")
                for f in blockers
            ):
                console.print(
                    "Re-run with --with-deps to fetch and install the required apps first."
                )
            console.print(
                (
                    "Re-run with --no-preflight to run bench anyway"
                    if report.frappe_reset
                    else "Re-run with --no-preflight to skip the checks"
                )
                + (
                    "; the local work below still needs --force."
                    if report.data_loss_refused
                    else "."
                )
            )
        if report.data_loss_refused:
            losing, unchecked = _split_local_work(report)
            parts = []
            if losing:
                parts.append(f"the core reset would discard local work in {', '.join(losing)}")
            if unchecked:
                parts.append(
                    "cwcli could not check for local work the core reset would discard "
                    f"in {', '.join(unchecked)}"
                )
            what = "; ".join(parts) or (
                "cwcli could not check for local work the core reset would discard"
            )
            console.print(
                f"[bold red]Refusing to start: {escape(what)}, so it did not run.[/bold red]"
            )
            console.print(
                "Commit and push that work, or re-run with --force to discard it; "
                "--no-preflight does not skip this check."
            )
        return

    successful_apps = len(report.apps) - len(report.failed_apps) - len(report.unknown_apps)

    if successful_apps > 0 and not report.aborted:
        # "Successfully" only when the run IS a success: a site the update could not
        # migrate makes it "updated the code, but" (captain, a staging server, 2026-10-28).
        site_trouble = bool(
            report.failed_migrations
            or report.unknown_migrations
            or report.unreadable_with_app
            or report.requirements in ("failed", "unknown")
            or report.failed_maintenance_enable
            or report.failed_maintenance_disable
        )
        if report.warned:
            console.print(
                f"\n[bold yellow]![/bold yellow] Updated {successful_apps} app(s), "
                "finished with warnings:"
            )
        elif not site_trouble:
            console.print(
                f"\n[bold green]✓ Successfully updated {successful_apps} app(s)[/bold green]"
            )
        else:
            console.print(
                f"\n[bold yellow]![/bold yellow] Updated the code of {successful_apps} app(s), "
                "but the run did not complete:"
            )

    # bench can fail before it reaches its git reset, so an unfinished run only MAY have
    # discarded the work - never state that loss as fact.
    reset_finished = not any(
        app in core_update_mod.CORE_APPS for app in report.failed_apps + report.unknown_apps
    )
    reset_lead = (
        "--force let the core reset"
        if reset_finished
        else "the core reset did not finish, so it may have"
    )
    if report.frappe_reset and report.data_loss_apps:
        # --force accepted it: bench hard-resets every app it reaches.
        losing, unchecked = _split_local_work(report)
        if losing:
            console.print(
                f"[bold yellow]![/bold yellow] {reset_lead} discard"
                f"{'' if reset_finished else 'ed'} local work in {len(losing)} app(s): "
                f"{', '.join(losing)}"
            )
        if unchecked:
            console.print(
                f"[bold yellow]![/bold yellow] {reset_lead} reset "
                f"{len(unchecked)} app(s) whose local work could not be checked: "
                f"{', '.join(unchecked)}"
            )

    if report.frappe_reset and any(
        not f.app for f in update_preflight.local_work(report.preflight)
    ):
        console.print(
            f"[bold yellow]![/bold yellow] {reset_lead} reset the core apps "
            "although cwcli could not check any app's local work"
        )

    if report.force_reset_apps:
        # A destructive recovery worth naming even on an otherwise-clean run: these
        # apps had local changes DISCARDED to force the update past a git conflict.
        console.print(
            f"[bold yellow]![/bold yellow] --force hard-reset "
            f"{len(report.force_reset_apps)} app(s) to upstream, discarding local changes: "
            f"{', '.join(report.force_reset_apps)}"
        )

    # Name the real directory operated on when apps/<app> is a symlink (e.g. a
    # .hdsrc source dir), even on a fully-clean run - the update went somewhere the
    # bare app name did not say. Informational, so it prints before the ok short-circuit.
    for imp in report.app_imports:
        if imp.is_symlink and imp.resolved_path and not imp.diverged:
            console.print(
                f"[dim]• apps/{imp.app} → {imp.resolved_path} (updated via symlink)[/dim]"
            )

    if report.ok:
        if report.warned:
            _report_unreadable(report)
            _report_bench_state(report)
        return

    console.print("\n[bold red]Update completed with errors:[/bold red]")

    diverged = [imp for imp in report.app_imports if imp.diverged]
    if diverged:
        console.print(
            f"[bold red]✗[/bold red] Updated the WRONG copy for {len(diverged)} app(s) - the "
            "running site imports a different copy, so it keeps executing stale code:"
        )
        for imp in diverged:
            console.print(
                f"  • {imp.app}: updated [cyan]{imp.resolved_path}[/cyan], but the bench "
                f"imports [cyan]{imp.imported_path}[/cyan]"
            )

    if report.aborted:
        # No per-site record exists for the sites the fan-out never reached, so say
        # honestly that it stopped early rather than implying it finished.
        console.print(
            "[bold red]✗[/bold red] Update stopped before completion - "
            "any remaining site was not migrated"
        )

    if report.failed_apps:
        console.print(f"[bold red]✗ Failed to update {len(report.failed_apps)} app(s):[/bold red]")
        for app in report.failed_apps:
            what = (
                "reset to its remote branch failed"
                if report.frappe_reset and app in core_update_mod.CORE_APPS
                else "Git pull failed"
            )
            console.print(f"  • {app}: {what}")
            # Fold in git's own error (network/auth/dubious-ownership/conflict) so
            # the default (non-verbose) output is actionable - not just "Git pull
            # failed". Rendered raw (markup=False) since git output is arbitrary
            # text; trimmed to the last few lines to stay compact.
            tail = (pull_tails or {}).get(app, "").strip()
            if tail:
                for text_line in tail.splitlines()[-4:]:
                    console.print("      " + text_line, markup=False, highlight=False, style="dim")

    if report.requirements == "failed":
        console.print(
            "[bold red]✗[/bold red] bench setup requirements failed, so no site was "
            "migrated onto the new code"
        )
        for text_line in report.requirements_cause:
            console.print("      " + text_line, markup=False, highlight=False, style="dim")
    elif report.requirements == "unknown":
        console.print(
            "[bold red]✗[/bold red] bench setup requirements did not report an outcome, "
            "so no site was migrated onto the new code"
        )
    if report.requirements in ("failed", "unknown"):
        console.print(
            "  Fix the failing dependency and re-run, or re-run with --skip-requirements "
            "to migrate without the reinstall."
        )

    if report.failed_maintenance_enable:
        console.print(
            f"[bold red]✗[/bold red] Could not enable maintenance mode for "
            f"{len(report.failed_maintenance_enable)} site(s), so they were not migrated:"
        )
        for site in report.failed_maintenance_enable:
            console.print(f"  • {site}: could not enter maintenance mode - not migrated")

    if report.failed_migrations:
        console.print(
            f"[bold red]✗ Failed to migrate {len(report.failed_migrations)} site(s):[/bold red]"
        )
        for site in report.failed_migrations:
            console.print(f"  • {site}: Migration failed")
            # The migrate's own last lines (the failing patch, fixture or lock) - the
            # reason lives nowhere else (captain, a staging server, 2026-10-28: the report
            # named the wrong stage).
            tail = (pull_tails or {}).get(site, "").strip()
            for text_line in tail.splitlines()[-4:]:
                console.print("      " + text_line, markup=False, highlight=False, style="dim")
    _report_unreadable(report)
    _report_bench_state(report)

    if report.failed_builds:
        console.print(
            f"[bold red]✗ Failed to build assets for {len(report.failed_builds)} app(s):[/bold red]"
        )
        for app in report.failed_builds:
            console.print(f"  • {app}: Build failed")

    if report.failed_cache_clears:
        console.print(
            f"[bold red]✗ Failed to clear cache for {len(report.failed_cache_clears)} site(s):[/bold red]"
        )
        for site in report.failed_cache_clears:
            console.print(f"  • {site}: Cache clearing failed")

    if report.failed_website_cache_clears:
        console.print(
            f"[bold red]✗ Failed to clear website cache for "
            f"{len(report.failed_website_cache_clears)} site(s):[/bold red]"
        )
        for site in report.failed_website_cache_clears:
            console.print(f"  • {site}: Website cache clearing failed")

    if report.unserved_sites or report.resync_error:
        console.print(
            "[bold red]✗[/bold red] The apps updated, but the bench could not be "
            "confirmed serving the new code:"
        )
        console.print(f"  • {report.resync_error}")
        for site in report.unserved_sites:
            console.print(
                f"  • {site}: check 'cwcli logs {shlex.quote(report.project)}', then "
                f"'cwcli restart {shlex.quote(report.project)}'"
            )

    # Unknown is reported APART from failed, and after it, because the two need
    # different actions: a failure can be retried, while something that may still be
    # running must be checked first. Retrying a live migration is harmful.
    _report_unknown(report)

    if report.failed_maintenance_disable:
        console.print(
            f"[bold red]✗ Could not disable maintenance mode for "
            f"{len(report.failed_maintenance_disable)} site(s):[/bold red]"
        )
        bench_flag = core_resolvers.bench_cli_flag(report.project, report.bench_path)
        for site in report.failed_maintenance_disable:
            command = core_bench_ops.clear_maintenance_command(report.project, bench_flag, site)
            console.print(f"  • {site}: still in maintenance mode - run: {command}")


def _report_unreadable(report: UpdateReport) -> None:
    """The sites discovery could not open, none of them migrated. One known to have an
    updated app fails the run (red); one nobody knows to have it is a warning (yellow)
    that leaves the run succeeded, still listed so it is never silent."""
    failing = [s for s in report.unreadable_sites if s in report.unreadable_with_app]
    unrelated = [s for s in report.unreadable_sites if s not in report.unreadable_with_app]
    if failing:
        console.print(
            f"[bold red]✗ {len(failing)} site(s) could not be opened, so they were not "
            "migrated:[/bold red]"
        )
        for site in failing:
            console.print(f"  • {site}: the warning above names the cause")
    if unrelated:
        console.print(
            f"[bold yellow]![/bold yellow] {len(unrelated)} site(s) could not be opened and "
            "are not known to have the updated app, so they were left untouched:"
        )
        for site in unrelated:
            console.print(f"  • {site}: the warning above names the cause")


def _report_bench_state(report: UpdateReport) -> None:
    """What the bench was left in when any site did not migrate: which sites did,
    which did not and why, and the maintenance state - never implied."""
    not_done = (
        set(report.failed_migrations)
        | set(report.unknown_migrations)
        | set(report.failed_maintenance_enable)
        | set(report.unreadable_sites)
        | (set(report.affected_sites) - set(report.migrated_sites))
    )
    if not not_done and not report.aborted:
        return
    done = [
        s
        for s in report.migrated_sites
        if s not in report.failed_migrations and s not in report.unknown_migrations
    ]
    console.print("[bold]Bench state after this run:[/bold]")
    console.print(f"  • migrated: {', '.join(done) if done else 'none'}")
    why = {}
    for s in report.failed_migrations:
        why[s] = "migration failed"
    for s in report.unknown_migrations:
        why[s] = "outcome unknown, may still be running"
    for s in report.failed_maintenance_enable:
        why[s] = "could not enter maintenance mode"
    for s in report.unreadable_sites:
        why[s] = (
            "could not be opened, so it was never migrated"
            if s in report.unreadable_with_app
            else "could not be opened; not known to have the updated app, so left untouched"
        )
    for s in sorted(set(report.affected_sites) - set(report.migrated_sites)):
        why.setdefault(s, "not reached")
    console.print(
        "  • not migrated: "
        + (", ".join(f"{s} ({r})" for s, r in sorted(why.items())) if why else "none")
    )
    stuck = report.failed_maintenance_disable
    console.print(
        "  • maintenance mode: "
        + (f"still ON for {', '.join(stuck)}" if stuck else "cleared on every site cwcli touched")
    )
    console.print("  • scheduler: never paused bench-wide (cwcli does not run bench's own update)")


def _report_unknown(report: UpdateReport) -> None:
    """Report every step whose outcome could not be established."""
    unknown = (
        ("app(s)", report.unknown_apps, "its update may still be running"),
        ("site(s)", report.unknown_migrations, "its migration may still be running"),
        ("app(s)", report.unknown_builds, "its build may still be running"),
        (
            "step(s)",
            ["bench setup requirements"] if report.requirements == "unknown" else [],
            "it may still be running",
        ),
    )
    for noun, items, what in unknown:
        if not items:
            continue
        console.print(
            f"[bold red]✗ Lost track of {len(items)} {noun} - outcome UNKNOWN:[/bold red]"
        )
        for item in items:
            console.print(f"  • {item}: {what}; check before retrying")


def run_app_update(
    project_name: str,
    apps: list[str] | None,
    *,
    bench: str | None = None,
    bench_path: str | None = None,
    verbose: bool = False,
    clear_cache: bool = False,
    clear_website_cache: bool = False,
    build: bool = False,
    skip_maintenance: bool = False,
    skip_requirements: bool = False,
    no_recache: bool = False,
    force: bool = False,
    no_preflight: bool = False,
    fix_branches: bool = False,
    with_deps: bool = False,
    dep_sources: dict[str, str] | None = None,
    no_backup: bool = False,
    yes: bool = False,
    sites: list[str] | None = None,
    json_output: bool = False,
):
    """Shared app-update entry point behind both ``cwcli apps update`` and the
    deprecated ``cwcli update``.

    Kept as one implementation so the two commands never drift. The interactive
    prologue (auto-start, bench resolution, the auto-inspect fallback) runs here,
    BEFORE any spinner, matching ``commands/backup.py``'s shipped pattern: a prompt
    painted over by a spinner can never receive input.

    ``json_output`` emits the report as ONE JSON document and nothing else on
    stdout: no banner, no renderer (the core's events are dropped), no summary.
    """
    from .utils import ensure_containers_running

    path_selector = bench_path

    if not apps:
        stderr_console.print("[bold red]Error:[/bold red] At least one app must be specified.")
        raise typer.Exit(code=1)

    if not json_output:
        console.print(f"[bold cyan]Updating project: {project_name}[/bold cyan]\n")

    # Ensure containers are running, prompting if not (auto-start with --yes). This
    # prologue is stderr-only, so it is safe in JSON mode.
    ensure_containers_running(project_name, require_running=True, verbose=verbose, auto_start=yes)

    bench_path = _resolve_bench_path(
        project_name, bench, bench_path, verbose, json_output=json_output
    )

    if verbose and not json_output:
        console.print(
            f"[bold cyan]Updating {len(apps)} app(s) for project '{project_name}'[/bold cyan]\n"
        )

    # None is the drain-and-discard consumption mode: in JSON mode the core's
    # events - bench output included - are dropped rather than rendered, so nothing
    # can corrupt the document.
    renderer = None if json_output else _Renderer(verbose)
    try:
        result = core_update.update(
            project_name,
            list(apps),
            bench=bench,
            bench_path=None if bench else bench_path,
            path_selector=path_selector,
            sites=list(sites) if sites else None,
            clear_cache=clear_cache,
            clear_website_cache=clear_website_cache,
            build=build,
            skip_maintenance=skip_maintenance,
            skip_requirements=skip_requirements,
            no_recache=no_recache,
            force=force,
            preflight=not no_preflight,
            dependency_checks=not no_preflight,
            fix_branches=fix_branches,
            with_deps=with_deps,
            dep_sources=dep_sources or None,
            backup=not no_backup,
            auto_start=yes,
            on_event=renderer,
        )
    except CwcliError as e:
        if renderer is not None:
            renderer._stop_spinner()
        stderr_console.print(f"[bold red]Error:[/bold red] {e.message}")
        if e.hint:
            stderr_console.print(f"[dim]{e.hint}[/dim]")
        # USAGE keeps exit 1 here (not axi's 2): --site matching nothing has always
        # exited 1 on this surface, and a migration does not get to change that.
        raise typer.Exit(code=1) from e

    if result.status is Status.NEEDS_CHOICE and result.choice is not None:
        # The prologue already resolved the bench and started the containers, so a
        # choice here means that resolution raced. Report rather than guess.
        stderr_console.print(f"[bold red]Error:[/bold red] {result.choice.prompt}")
        raise typer.Exit(code=1)

    report = result.data
    assert report is not None  # OK/WARNING always carries a report

    if json_output:
        typer.echo(json.dumps(dataclasses.asdict(report), indent=2))
    else:
        _report_summary(report, renderer._pull_tails if renderer is not None else None)
    for warning in result.warnings:
        if warning.code in _UNREAD_WARNING_CODES:
            stderr_console.print(f"[yellow]Warning:[/yellow] {warning.text}")
        elif warning.code in _BENCH_LEFT_DOWN_CODES:
            # A grid, so the long remedy wraps with a hanging indent under its mark.
            grid = Table.grid(padding=(0, 1))
            grid.add_row("[bold red]✗[/bold red]", warning.text)
            stderr_console.print(grid)

    # The exit code reads report.ok, NOT result.status: a partial failure is a
    # WARNING-shaped envelope, and every other verb maps WARNING to 0.
    if not report.ok:
        raise typer.Exit(code=1)


# A failed `bench update --reset` that left (or may have left) the whole bench in
# maintenance mode with its scheduler paused: every site is down, and the report's
# `bench_left_in_maintenance` flag alone does not say how to bring them back.
_BENCH_LEFT_DOWN_CODES = frozenset(
    {"frappe_reset.left_in_maintenance", "frappe_reset.maintenance_unknown"}
)

# Shared by all three surfaces (apps update, the deprecated update, axi apps update).
SKIP_REQUIREMENTS_HELP = (
    "Do not run 'bench setup requirements' before migrating. By default the bench's "
    "Python requirements are reinstalled for every app first, so a package the new code "
    "needs (from any app, frappe included) is installed before the sites migrate."
)
UPDATE_WITH_DEPS_HELP = (
    "When an app's new code requires an app (required_apps) the bench or a site lacks, "
    "fetch and install it on the sites that have the app first, then update. Without it "
    "the update refuses with nothing pulled."
)
FIX_BRANCHES_HELP = (
    "When an app's declared frappe-dependencies do not fit this bench "
    "(the preflight refuses otherwise), switch that app to the matching version-N branch "
    "first (cwcli apps checkout; a dirty tree still refuses), then re-check and update."
)
NO_PREFLIGHT_HELP = (
    "Skip the checks that run before the update: an app's required apps and Frappe "
    "range at its new tip, and for a core update the checks before the frappe/erpnext "
    "reset (app remotes and branches, sites, services, migrate locks). Use when a check is "
    "a false positive; bench then fails wherever it fails. The check for local work "
    "the reset would discard still runs; only --force passes it."
)

NO_BACKUP_HELP = (
    "Updating frappe or erpnext: do not back up the sites before the update (bench "
    "update's own --no-backup). By default every site of the bench is backed up to the "
    "backup store after the preflight passes and before anything changes."
)

FORCE_HELP = (
    "DESTRUCTIVE: accept losing local app changes. Updating frappe: run 'bench update "
    "--reset' even though it discards uncommitted or unpushed work in some app "
    "(refused without --force). Other apps: on a git conflict, hard-reset the app to "
    "its remote tracking branch instead of failing; a clean update is untouched. "
    "Either way, re-own app repos git refuses for dubious ownership."
)

# The benches and sites the post-pull recache and the site discovery could not
# read; no event narrates them, so the summary is followed by each one.
_UNREAD_WARNING_CODES = frozenset(
    {
        "inspect.bench_unread",
        "inspect.site_unread",
        "discover.bench_unreadable",
        "discover.site_unreadable",
        # --with-deps: why a required app was not fetched or installed.
        "app.required_app_install_failed",
        "app.dependencies_changed",
        "app.required_app_fetch_failed",
    }
)


def _resolve_bench_path(project_name, bench, bench_path, verbose, *, json_output=False) -> str:
    """Resolve the bench, auto-running a core inspect once if nothing is cached.

    The auto-inspect stays in the FRONTEND (now over ``core.inspect``, which owns
    the cache write): the flow around it - the "Running inspect..." notes and the
    JSON-mode skip - is presentation. ``core.update`` still falls back to the
    default path with a warning when it is handed nothing, which is what the agent
    surface gets.

    The JSON-mode SKIP predates the migration (the old inspect COMMAND rendered its
    tree to stdout, corrupting the one-document contract; the core populate renders
    nothing) and is kept so ``--json`` behavior is unchanged: the fallback is then
    the same one ``apps``'s other subcommands already take, and the same one `axi`
    gets: the default path, with the core carrying a warning.
    """
    from .utils import resolve_bench_path as cli_resolve_bench_path

    resolved = cli_resolve_bench_path(project_name, bench, bench_path, verbose=verbose)
    if resolved:
        if verbose:
            stderr_console.print(f"[dim]Using bench path: {resolved}[/dim]")
        return resolved

    if json_output:
        stderr_console.print(
            f"[yellow]Warning:[/yellow] No cached bench path found. Using default: "
            f"{core_update.resolvers.DEFAULT_BENCH_PATH}"
        )
        return core_update.resolvers.DEFAULT_BENCH_PATH

    stderr_console.print("[yellow]No cached bench path found. Running inspect...[/yellow]")
    try:
        from ..core import inspect as core_inspect
        from .inspect import render_error_exit

        core_inspect.inspect(project_name, refresh="auto")
        resolved = cli_resolve_bench_path(project_name, bench, None, verbose=verbose)
        if resolved:
            if verbose:
                stderr_console.print(f"[dim]Using cached bench path from inspect: {resolved}[/dim]")
            return resolved
        stderr_console.print(
            f"[yellow]Warning:[/yellow] Could not detect bench path. "
            f"Using default: {core_update.resolvers.DEFAULT_BENCH_PATH}"
        )
    except typer.Exit:
        raise
    except CwcliError as e:
        raise render_error_exit(project_name, e) from None
    except Exception as e:
        stderr_console.print(
            f"[yellow]Warning:[/yellow] Inspect failed. Using default bench path: "
            f"{core_update.resolvers.DEFAULT_BENCH_PATH}"
        )
        if verbose:
            stderr_console.print(f"[dim]Inspect error: {e}[/dim]")
    return core_update.resolvers.DEFAULT_BENCH_PATH


@handle_docker_errors
def update(
    project_name: str = typer.Argument(
        ..., help="The name of the project to update.", autocompletion=complete_project_names
    ),
    apps: list[str] = typer.Option(
        None,
        "--app",
        "-a",
        help="App name(s) to update. Specify multiple app names after --app or use --app multiple times.",
        autocompletion=complete_app_names,
    ),
    bench: str = typer.Option(
        None,
        "--bench",
        help="Which bench to target: its numeric index or label (from 'cwcli inspect').",
    ),
    bench_path: str = typer.Option(
        None,
        "--path",
        "-p",
        help="Explicit bench directory inside the container (lower-level alternative to --bench).",
    ),
    sites: list[str] = typer.Option(
        None,
        "--site",
        help="Narrow migration to the named site(s). Repeatable. Omit to migrate all affected sites.",
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Enable verbose output with streaming command output."
    ),
    clear_cache: bool = typer.Option(
        False, "--clear-cache", "-c", help="Clear cache for all affected sites after migration."
    ),
    clear_website_cache: bool = typer.Option(
        False,
        "--clear-website-cache",
        "-w",
        help="Clear website cache for all affected sites after migration.",
    ),
    build: bool = typer.Option(False, "--build", "-b", help="Build assets after updating apps."),
    skip_maintenance: bool = typer.Option(
        False,
        "--skip-maintenance",
        help="Skip enabling maintenance mode for affected sites during update.",
    ),
    skip_requirements: bool = typer.Option(
        False, "--skip-requirements", help=SKIP_REQUIREMENTS_HELP
    ),
    no_recache: bool = typer.Option(
        False,
        "--no-recache",
        help="Skip re-caching project after app updates (uses existing cache for site detection).",
    ),
    force: bool = typer.Option(False, "--force", help=FORCE_HELP),
    no_preflight: bool = typer.Option(
        False,
        "--no-preflight",
        help=NO_PREFLIGHT_HELP,
    ),
    fix_branches: bool = typer.Option(False, "--fix-branches", help=FIX_BRANCHES_HELP),
    with_deps: bool = typer.Option(False, "--with-deps", help=UPDATE_WITH_DEPS_HELP),
    no_backup: bool = typer.Option(False, "--no-backup", help=NO_BACKUP_HELP),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Auto-start stopped containers without prompting."
    ),
):
    """
    [DEPRECATED] Update apps - use 'cwcli apps update' instead.

    Kept as a working alias for 'cwcli apps update'. This command will:
    1. Navigate to each app directory and run 'git pull' (frappe/erpnext: fetch + reset to the remote branch)
       then reinstall the bench's Python requirements (unless --skip-requirements is used)
    2. Find all sites where the app is installed
    3. Enable maintenance mode for affected sites (unless --skip-maintenance is used)
    4. Run 'bench --site <site> migrate' for each site that entered maintenance mode
       (a site that could not be put into maintenance is skipped and reported, and
       the command exits non-zero)
    5. Optionally clear cache and/or website cache for each migrated site
    6. Optionally rebuild assets with 'bench build'
    7. Disable maintenance mode for affected sites after completion (unless --skip-maintenance is used)

    Example:
        cwcli update my-project --app erpnext custom_app
        cwcli update my-project --app erpnext --clear-cache --clear-website-cache --build
        cwcli update my-project --app erpnext --skip-maintenance
    """
    stderr_console.print(
        "[yellow]Warning:[/yellow] 'cwcli update' is deprecated; use "
        "[green]cwcli apps update[/green] instead."
    )
    run_app_update(
        project_name,
        apps,
        bench=bench,
        bench_path=bench_path,
        verbose=verbose,
        clear_cache=clear_cache,
        clear_website_cache=clear_website_cache,
        build=build,
        skip_maintenance=skip_maintenance,
        skip_requirements=skip_requirements,
        no_recache=no_recache,
        force=force,
        no_preflight=no_preflight,
        fix_branches=fix_branches,
        with_deps=with_deps is True,
        no_backup=no_backup is True,
        yes=yes,
        sites=sites,
    )
