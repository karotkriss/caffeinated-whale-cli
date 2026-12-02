"""``core.apps`` - ``apps list`` / ``install`` / ``uninstall`` as UI-pure logic.

Batch 5 of the logic-core rework (openspec `migrate-apps-core`), finishing the
module batch 4 left half-migrated: ``apps update`` already returned a typed report
from :mod:`core.update` while its three siblings still hand-rolled
``results = [{"app", "site", "action", "ok"}]`` and printed it themselves. That
hand-rolled shape is what :class:`~.envelope.Result` was modeled on in the first
place (`core-logic-foundation/design.md:8`), so this retires the original now that
the typed form exists.

The three functions own their resolution, container I/O and fan-out, and RETURN a
typed report. They print, prompt and exit nothing: a stopped container or an
ambiguous multi-bench project comes back as ``NEEDS_CHOICE``, the destructive
uninstall gate comes back as ``NEEDS_CHOICE``/``confirm_uninstall``, hard failures
raise :class:`~.errors.CwcliError`.

Three things here are deliberate and load-bearing:

- **Plain functions with an optional ``on_event`` callback, NOT generators.**
  Same shape as :func:`core.update.update` (batch 4). Note the reason is only
  shape-consistency: ``update``'s generator hazard was that a ``try/finally``
  disabling maintenance mode does not run when an abandoned generator lands in a
  reference cycle. There is no such cleanup block here, so an abandoned generator
  would leak a socket, not corrupt state. Do not cite that hazard as if it applied.
- **The cache refresh is NOT here.** ``core/update.py`` reaches into the ``inspect``
  COMMAND only because its recache runs mid-fan-out and cannot be hoisted; these two
  recache as a post-mutation epilogue gated on a condition already in the returned
  report, so it hoists to the frontend for free and that reach stays the ONE place.
- **Resolution stops at container + bench.** No default-site, no site-name
  validation, no bench-dir probe: ``apps`` uses none of them today and adding them
  would ADD failures ``cwcli apps`` does not have (batch 3's Decision 8 trap).
  ``--site`` here is a FILTER, not a site to resolve.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath

from docker.errors import DockerException

from ..utils import bench_sites
from . import app_deps, bench_read, credbridge, git_remotes, node_deps, resolvers, supervision
from .app_catalog import remote_key
from .envelope import Choice, Message, Result, Status
from .errors import CwcliError, ErrorKind
from .exec_stream import ExecChunk, exec_stream
from .git_remotes import fetch_rank

# ------------------------------------------------------------------------------ DTOs


@dataclass(frozen=True, slots=True, kw_only=True)
class AppsListing:
    """What ``apps list`` found: available apps, and (when asked) installed per site."""

    project: str
    bench_path: str
    available: list[str]
    # site -> its installed apps, or None when that site's read FAILED. The None is
    # load-bearing: "no apps" and "could not tell" are different facts, and only the
    # second one makes the command exit non-zero.
    installed: dict[str, list[str] | None] = field(default_factory=dict)
    # Per available app: whether apps/<app> is a symlink, and whether the bench
    # imports a DIFFERENT copy than apps/<app> (the BUG-10 hint). See
    # resolvers.resolve_app_imports.
    app_copies: list[resolvers.AppImport] = field(default_factory=list)
    # Every app's git remotes, credentials masked; checked with a bounded ls-remote
    # only under check_remotes. None when the remotes could not be read. See core.git_remotes.
    remotes: list[git_remotes.AppRemote] | None = None
    ok: bool = True  # False iff any site's read failed


@dataclass(frozen=True, slots=True, kw_only=True)
class AppResult:
    """One (app, site) step's outcome.

    Deliberately the same four fields the hand-rolled dict already carried
    (`apps.py:342` pre-migration), so the human ``--json`` shape is preserved
    without a translation layer.
    """

    app: str
    site: str | None  # None for the bench-wide get-app step
    action: str  # "get-app" | "install-app" | "skip-install" | "uninstall-app" | "restart-processes" | a git step
    ok: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class AppsReport:
    """The aggregate of a fan-out. ``ok`` is False iff ANY step failed."""

    project: str
    bench_path: str
    results: list[AppResult]
    # Set by verbs that change an app's code on disk (update/checkout): where each
    # touched app physically lives vs where the bench actually imports it from, so a
    # symlinked source is named and a wrong-copy update is caught. Empty for verbs
    # that do not resolve it. See resolvers.resolve_app_imports.
    app_imports: list[resolvers.AppImport] = field(default_factory=list)
    ok: bool


# ---------------------------------------------------------------------------- events


@dataclass(frozen=True, slots=True, kw_only=True)
class AppsAnnounce:
    """A step the user should be told about is starting ("Fetching x...").

    Separate from :class:`AppsCommand` because the two interleave: the pre-migration
    code announces the fetch, THEN reads ``apps/`` (echoing that read under
    ``--verbose``), THEN echoes the get-app itself. Fusing them into one event would
    reorder ``--verbose`` stderr. Not every command is announced - install's
    internal ``apps/`` reads are echoed but never narrated.
    """

    phase: str  # "get-app" | "install-app" | "uninstall-app" | "restart-processes"
    app: str | None = None
    site: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AppsCommand:
    """A command is about to run: the ``--verbose`` echo, verbatim."""

    command: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AppsOutput:
    """A chunk of a bench command's output, tagged with the stream it came from."""

    phase: str
    app: str | None
    site: str | None
    stream: str  # "stdout" | "stderr", carried through from ExecChunk
    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AppsStepEnd:
    """A step finished. ``ok`` is the honest per-step outcome."""

    phase: str
    app: str | None = None
    site: str | None = None
    ok: bool


AppsEvent = AppsAnnounce | AppsCommand | AppsOutput | AppsStepEnd

OnEvent = Callable[[AppsEvent], None]


def validate_checkout_app_name(app: str) -> None:
    if (
        not app
        or not app.strip()
        or app in {".", ".."}
        or PurePosixPath(app).name != app
        or "\0" in app
    ):
        raise CwcliError(
            ErrorKind.USAGE,
            "app.invalid_component",
            f"Invalid app name '{app}'. It must be one plain directory name.",
        )


def _noop(_event: AppsEvent) -> None:
    """The drain-and-discard consumption mode: what a non-narrating caller passes."""


# --------------------------------------------------------------------------- helpers


def _decode(output) -> str:
    if isinstance(output, (bytes, bytearray)):
        return bytes(output).decode("utf-8", errors="replace")
    return str(output) if output is not None else ""


def _resolve(
    project_name: str,
    bench: str | None,
    bench_path: str | None,
    *,
    auto_start: bool = False,
) -> tuple[object, str, list[Message]] | Result:
    """The container + bench prologue all three verbs share.

    Promoted to :func:`core.resolvers.resolve_container_and_bench` when
    ``core.bench_ops`` became its second caller; this stays as the module's own
    spelling so every call site here is unchanged. Behaviour is identical.
    """
    return resolvers.resolve_container_and_bench(
        project_name, bench, bench_path, auto_start=auto_start
    )


def _available_apps(frappe_container, bench_path: str) -> tuple[str, list[str]]:
    """Available apps = the directories under ``apps/`` (a live read).

    Returns ``(command_for_echo, apps)``. Run via ``workdir`` rather than
    interpolating ``bench_path`` into the command - that is a deliberate quoting
    guard against a hostile ``--path`` value, not an accident.

    A failed read is an empty list, NOT an error: `apps list` makes no claim it
    cannot back up, and `install`'s before/after diff simply falls through to
    deriving the name from the target. Pre-migration behaviour, preserved.
    """
    command = f"ls -1 apps (in {bench_path})"
    exit_code, output = frappe_container.exec_run("ls -1 apps", workdir=bench_path)
    if exit_code != 0:
        return command, []
    return command, [a for a in _decode(output).split("\n") if a.strip()]


def app_remotes(frappe_container, bench_path: str) -> dict[str, list[str]] | None:
    """``apps/<dir> -> [normalized remote, ...]`` for every git checkout on the bench.

    Each list starts with the url ``apps checkout`` fetches from, and holds every url of
    every remote. Read from each ``.git/config`` as a file, not through ``git``, so a
    checkout git would refuse as "dubious ownership" still answers. Only ``[remote ...]``
    sections count: a ``[submodule ...]`` url is another repository, not this checkout.
    One exec for the whole bench; a failed read is None, never an empty map that would
    read as "no remotes" (the fetch then falls back to the directory name).
    """
    lines = git_remotes.remote_lines(frappe_container, bench_path)
    return None if lines is None else remote_keys(lines)


def remote_keys(lines: list[tuple[str, str, str]]) -> dict[str, list[str]]:
    """:func:`app_remotes` over an already-read :func:`git_remotes.remote_lines`."""
    remotes: dict[str, dict[str, list[str]]] = {}
    for app, name, url in lines:
        key = remote_key(url)
        if key:
            remotes.setdefault(app, {}).setdefault(name, []).append(key)
    return {
        app: list(dict.fromkeys(k for n in sorted(named, key=fetch_rank) for k in named[n]))
        for app, named in remotes.items()
    }


def _bench_copy_of(frappe_container, bench_path: str, target: str, before: set[str]) -> str | None:
    """The ``apps/`` directory that already holds ``target``, or None to fetch it.

    ``bench get-app`` clones into ``apps/<repo slug>`` and only then renames the
    clone to the app's real name, so a repository whose slug is not its app name
    (``field-service`` holding ``field_service``) dodges bench's own "already
    exists" check and dies on the rename (``Directory not empty``) when the app is
    already on the bench. Match by the checkout's remote first, so the real app
    name is found whatever the repository is called; the slug is only a fallback
    for a checkout whose remote cannot be read.
    """
    key = remote_key(target)
    if key:
        for name, keys in sorted((app_remotes(frappe_container, bench_path) or {}).items()):
            if name in before and key in keys:
                return name
    name = derive_app_name(target)
    return name if name in before else None


def _app_registered(frappe_container, bench_path: str, app_name: str) -> bool | None:
    """Is ``app_name`` a real, installed bench app (listed in ``sites/apps.txt``)?

    A DIRECTORY under ``apps/`` is NOT proof the app is a valid install: a
    ``bench get-app`` that cloned but failed at the ``pip install`` step leaves the
    dir behind WITHOUT registering the app, so a later run would see the dir, skip
    the fetch, report a false ``get-app ok``, then dump a ``ModuleNotFoundError``
    traceback at install-app forever. ``sites/apps.txt`` is bench's own registry and
    is written only after the pip install succeeds, so membership distinguishes a
    genuinely pre-warmed app from a leftover clone.

    Returns None (fail-honest) when ``apps.txt`` cannot be read: an unknown state
    must not REFUSE a legitimately pre-warmed base, so the caller proceeds as before.
    """
    exit_code, output = frappe_container.exec_run("cat sites/apps.txt", workdir=bench_path)
    if exit_code not in (0, None):
        return None
    listed = {line.strip() for line in _decode(output).splitlines() if line.strip()}
    return app_name in listed


def _remove_app_dir(frappe_container, bench_path: str, dirname: str, *, emit: OnEvent) -> None:
    """Remove one ``apps/<dirname>`` directory. Guarded against traversal.

    Only ever a plain child of ``apps/`` (no ``/`` component, never ``.``/``..``), and
    the caller only ever passes a dir THIS invocation just created (in ``after`` but
    not ``before`` the fetch), so a pre-existing app dir is never deleted. Run via
    ``workdir`` so ``bench_path`` is never interpolated into the command.
    """
    if not dirname or dirname in (".", "..") or "/" in dirname:
        return
    cmd = f"rm -rf apps/{shlex.quote(dirname)}"
    emit(AppsCommand(command=f"{cmd} (in {bench_path})"))
    frappe_container.exec_run(cmd, workdir=bench_path)


def _read_installed_apps(
    frappe_container, bench_path: str, sites: list[str], *, emit: OnEvent
) -> dict[str, tuple[list[str] | None, str | None]]:
    """Authoritative apps installed on each of ``sites``, keyed in ``sites`` order.

    Each value is ``(apps, None)``, or ``(None, cause)`` when the read failed; the
    cause names the bench and the failed step. An empty answer is a failure too:
    every real site has at least ``frappe``.

    ``bench list-apps`` prefers the ``Installed Applications`` singleton on Frappe
    v14. That singleton can remain stale after an app is uninstalled, removed from
    the bench, then installed again: the install updates the authoritative
    ``installed_apps`` global, but not the singleton. The agent install guard must
    read the global directly or it can miss an installed app and re-run its hooks,
    so this asks ``frappe.get_installed_apps()``, as ``bench execute`` does, in one
    exec and one Frappe process for the whole bench (``core.bench_read``).
    """
    if not sites:
        return {}
    try:
        batch = bench_read.read_benches(frappe_container, [bench_path], sites=sites, installed=True)
    except DockerException as e:
        raise CwcliError(
            ErrorKind.DOCKER,
            "exec.start_failed",
            f"Could not start the command in the container: {e}",
        ) from e
    emit(
        AppsCommand(
            command=(
                f"read installed apps of {', '.join(sites)} in {bench_path} "
                f"-> exit {batch.exit_code}"
            )
        )
    )
    read = batch.benches.get(bench_path)
    if read is None:
        cause = f"{bench_path}: {batch.errors[bench_path]}"
        return {site: (None, cause) for site in sites}
    found: dict[str, tuple[list[str] | None, str | None]] = {}
    for site in read.sites or []:
        if site.installed:
            found[site.name] = (list(site.installed), None)
        elif site.installed is not None:
            found[site.name] = (None, f"{bench_path}: Frappe reported no installed apps")
        else:
            found[site.name] = (None, f"{bench_path}: {site.error}")
    return found


def _run_step(
    frappe_container,
    cmd: str,
    workdir: str,
    *,
    emit: OnEvent,
    phase: str,
    app: str | None = None,
    site: str | None = None,
    environment: dict[str, str] | None = None,
) -> int:
    """Run one bench command, narrating it as events. Returns the exit code.

    Every chunk is emitted rather than written anywhere: the frontend picks its
    consumption mode (render to stdout in human mode, buffer in ``--json`` mode),
    which is the choice that belongs to a renderer and not to this module.
    """
    emit(AppsCommand(command=cmd))
    exit_code = 1
    for event in exec_stream(frappe_container, cmd, workdir=workdir, environment=environment):
        if isinstance(event, ExecChunk):
            emit(AppsOutput(phase=phase, app=app, site=site, stream=event.stream, text=event.text))
        else:
            exit_code = event.exit_code
    emit(AppsStepEnd(phase=phase, app=app, site=site, ok=exit_code == 0))
    return exit_code


def _target_sites(frappe_container, bench_path: str, sites: list[str] | None) -> list[str]:
    """The target site set: explicit ``--site`` values, else every site on the bench.

    Multi-site is the default. ``--site`` is a FILTER, de-duplicated with its order
    preserved; the fan-out set is sorted so the order is deterministic.
    """
    if sites:
        return list(dict.fromkeys(sites))
    found = bench_sites.list_sites(frappe_container, bench_path)
    return sorted(found) if found else []


def _resync_after_mutation(
    frappe_container,
    bench_path: str,
    sites: list[str] | None,
    results: list[AppResult],
    warnings: list[Message],
    *,
    emit: OnEvent,
) -> None:
    """Resynchronise the running bench to the code this verb just changed on disk.

    The defect this closes: ``bench install-app`` changes what is on disk, but the
    bench's processes were started BEFORE it and keep serving the interpreter they
    booted with, so requests can 500 on a module the process cannot import while the
    command reports plain success. Uninstall is the same fault mirrored (the old
    process serves an app whose files and tables are gone) and ``checkout`` is the
    quietest version of all: nothing 500s, the bench simply keeps running the branch
    the developer just moved off. So this is ONE shared step for all three verbs,
    reached through :func:`core.supervision.resync_after_code_change`, which
    ``core.update`` calls too.

    All this adds is the report shape: which sites this verb changed goes in, and a
    ``restart-processes`` row plus a warning comes out. Every rule about what may be
    restarted and what counts as proof lives in the shared step, so ``apps`` cannot
    drift from ``update``.

    The restart is DISCLOSED, as its own announced step and its own result row, on
    the human, ``--json`` and ``axi`` surfaces alike. Replacing a silent breakage
    with a silent restart would fix the outcome and keep the habit.
    """
    if sites is None:
        outcome = supervision.ResyncOutcome(
            attempted=False,
            restarted=[],
            unserved_sites=[],
            error="cwcli could not identify the sites affected by the code change.",
        )
    else:
        outcome = supervision.resync_after_code_change(
            frappe_container,
            bench_path,
            sites=sites,
            on_restart=lambda program: emit(AppsAnnounce(phase="restart-processes", app=program)),
        )
    if outcome.error:
        results.append(AppResult(app="bench", site=None, action="restart-processes", ok=False))
        warnings.append(
            Message("app.resync_failed", f"App mutation completed, but {outcome.error}")
        )
    elif outcome.restarted:
        # No row for a bench cwcli did not restart (an unsupervised manager is only
        # probed): the row reports a disturbance, and there was none.
        results.append(
            AppResult(
                app=" ".join(outcome.restarted),
                site=None,
                action="restart-processes",
                ok=True,
            )
        )


def _sites_with_app_installed(
    frappe_container, bench_path: str, app: str, warnings: list[Message]
) -> list[str] | None:
    """The bench's sites that have ``app`` installed - ``checkout``'s affected set.

    ``checkout`` names no site, which is exactly why it was left out of the first
    fix; but the sites its change reaches are not unknowable, they are simply the
    inverse question ``_read_installed_apps`` already answers per site. Built from THIS
    module's own primitive rather than by widening ``core.update._sites_with_app``,
    which reads a different data shape and drops an unreadable site deliberately
    because it feeds a filter.

    An unreadable site is REPORTED and left out, never silently treated as
    unaffected: saying "cwcli did not check this one" is honest, where verifying it
    anyway would fail a checkout over a sibling site that was already broken.
    """
    try:
        sites = bench_sites.list_sites(frappe_container, bench_path)
    except Exception as error:  # noqa: BLE001
        detail = error.message if isinstance(error, CwcliError) else str(error)
        warnings.append(
            Message(
                "app.site_scope_unknown",
                f"Could not list the bench sites, so cwcli could not identify which sites "
                f"to check after the checkout of '{app}' ({detail or type(error).__name__}).",
            )
        )
        return None
    if sites is None:
        warnings.append(
            Message(
                "app.site_scope_unknown",
                f"Could not list the bench sites, so cwcli could not identify which sites "
                f"to check after the checkout of '{app}'.",
            )
        )
        return None

    ordered = sorted(sites)
    detail = ""
    try:
        by_site = _read_installed_apps(frappe_container, bench_path, ordered, emit=_noop)
    except Exception as error:  # noqa: BLE001
        by_site = {}
        detail = error.message if isinstance(error, CwcliError) else str(error)

    found: list[str] = []
    for site in ordered:
        installed, cause = by_site.get(site, (None, detail))
        if installed is None:
            suffix = f" ({cause})" if cause else ""
            warnings.append(
                Message(
                    "app.site_scope_unknown",
                    f"Could not read the installed apps for site '{site}', so it was not "
                    f"checked after the checkout of '{app}'{suffix}.",
                )
            )
            continue
        if app in installed:
            found.append(site)
    return found


def derive_app_name(target: str) -> str:
    """Fallback app name when the ``apps/`` before/after diff cannot tell us.

    Used only when ``bench get-app`` added zero or more than one new ``apps/`` entry
    (an already-present app, or an ambiguous multi-dir fetch). A plain name is
    itself; a git URL clones into ``apps/<repo-basename>`` (minus a trailing
    ``.git``) by convention, which is the name ``install-app`` expects.
    """
    if "://" in target or target.endswith(".git") or "@" in target or "/" in target:
        base = target.rstrip("/").split("/")[-1]
        return base[:-4] if base.endswith(".git") else base
    return target


# ------------------------------------------------------------------------------ list


def list_apps(
    project_name: str,
    *,
    bench: str | None = None,
    bench_path: str | None = None,
    sites: list[str] | None = None,
    installed: bool = False,
    check_remotes: bool = False,
    auto_start: bool = False,
    on_event: OnEvent | None = None,
) -> Result[AppsListing]:
    """List apps available in a bench, and (with ``sites``/``installed``) per site.

    Each app's git remotes are always read (credentials masked). Only
    ``check_remotes`` opens the credential bridge and probes each one with a bounded
    ``git ls-remote``; otherwise ``reachable`` stays None and nothing leaves the
    container.

    A pure read: it emits no progress and no output, only the :class:`AppsCommand`
    trace of the reads it performs, so a ``--verbose`` frontend can echo them. The
    proposal specified NO callback here ("nothing to report progress about"), which
    was right about progress and wrong about the trace: routing it through
    ``warnings`` instead put a debug echo in the agent surface's structured
    document, where it is noise. Traces ride the event channel across this whole
    module (as they do in ``core.update``); ``warnings`` stays for genuine notes an
    agent should act on, and a caller that wants neither passes nothing.
    """
    emit: OnEvent = on_event or _noop

    resolved = _resolve(project_name, bench, bench_path, auto_start=auto_start)
    if isinstance(resolved, Result):
        return resolved
    frappe_container, path, warnings = resolved

    command, available = _available_apps(frappe_container, path)
    emit(AppsCommand(command=command))

    # Flag any app whose apps/<app> is a symlink, or whose imported copy differs from
    # apps/<app> (BUG-10). One exec; a probe failure degrades to unchecked, never an
    # error - `apps list` must stay a read even on a bench whose venv cannot be probed.
    imports = resolvers.resolve_app_imports(frappe_container, path, available)
    app_copies = [imports[name] for name in available if name in imports]

    # Show each remote and flag the ones an update would fail on. Warnings only: a
    # bad remote is a fact about the bench, not a failure of this read.
    remotes = git_remotes.read_remotes(frappe_container, path)
    if remotes is None:
        warnings.append(Message("app.remotes_unread", "Could not read the apps' git remotes."))
    else:
        if check_remotes:
            remotes = git_remotes.check_reachable(frappe_container, path, remotes)
        warnings.extend(git_remotes.warnings_for(remotes, project_name, path))
        unchecked = sorted({f"{r.app}/{r.name}" for r in remotes if r.reachable is None})
        if check_remotes and unchecked:
            warnings.append(
                Message(
                    "app.remotes_unchecked",
                    "Could not check whether these app remotes can be reached: "
                    f"{', '.join(unchecked)}.",
                    detail={"remotes": unchecked, "bench": path},
                )
            )

    installed_by_site: dict[str, list[str] | None] = {}
    if installed or sites:
        targets = _target_sites(frappe_container, path, sites)
        for site, (site_apps, cause) in _read_installed_apps(
            frappe_container, path, targets, emit=emit
        ).items():
            installed_by_site[site] = site_apps
            if site_apps is None:
                warnings.append(
                    Message(
                        "app.installed_unknown",
                        f"Could not read the installed apps on site '{site}' ({cause}).",
                    )
                )

    any_fail = any(v is None for v in installed_by_site.values())

    return Result(
        status=Status.WARNING if any_fail else Status.OK,
        data=AppsListing(
            project=project_name,
            bench_path=path,
            available=available,
            installed=installed_by_site,
            app_copies=app_copies,
            remotes=remotes,
            ok=not any_fail,
        ),
        warnings=warnings,
    )


# --------------------------------------------------------------------------- install


def _refuse_if_installed(
    frappe_container,
    path: str,
    apps: list[str],
    sites: list[str] | None,
    *,
    emit: OnEvent,
) -> None:
    """Raise CONFLICT if any of ``apps`` is already installed on any target site.

    Runs BEFORE ``bench get-app``, so a refused install fetches nothing and leaves
    the bench exactly as it found it.

    The name compared is the one ``install-app`` would be handed: the bench copy
    :func:`_bench_copy_of` matches (by remote, so a ``field-service`` repository
    holding ``field_service`` is checked as ``field_service``), else
    :func:`derive_app_name` of the target. When that derivation is wrong for an
    exotic URL the check simply does not match and the install proceeds to bench's
    own behaviour - it can miss a match, it cannot invent one, so it never refuses an
    install that was safe.
    """
    on_bench = set(_available_apps(frappe_container, path)[1])
    names = [
        _bench_copy_of(frappe_container, path, target, on_bench) or derive_app_name(target)
        for target in apps
    ]
    targets = _target_sites(frappe_container, path, sites)
    for site, (site_apps, cause) in _read_installed_apps(
        frappe_container, path, targets, emit=emit
    ).items():
        if site_apps is None:
            raise CwcliError(
                ErrorKind.PRECONDITION,
                "app.install_state_unknown",
                f"Could not read the installed apps on site '{site}' ({cause}; it may "
                "not exist on this bench), so it cannot be confirmed that this install "
                "would not touch existing app data.",
                hint=(
                    f"Check the site exists and is readable: 'cwcli axi apps list "
                    f"<project> --site {site}'."
                ),
            )
        for name in names:
            if name in site_apps:
                raise CwcliError(
                    ErrorKind.CONFLICT,
                    "app.already_installed",
                    f"App '{name}' is already installed on site '{site}'. Installing it "
                    "again would re-run its install hooks against that site's existing "
                    "data.",
                    hint=(
                        f"To move it to another ref: 'cwcli axi apps checkout <project> "
                        f"{name} <ref>'. To pull and migrate it: 'cwcli axi apps update "
                        f"<project> {name} --site {site}'. A genuine reinstall is the "
                        f"human 'cwcli apps install', which confirms first."
                    ),
                )


def _read_installed_by_site(
    frappe_container,
    path: str,
    sites: list[str],
    *,
    emit: OnEvent,
) -> dict[str, set[str]]:
    """Each target site's installed-apps set. FAILS CLOSED on an unreadable site.

    Backs the idempotent ``if_not_present`` install path. A site whose ``list-apps``
    read fails cannot be confirmed clean, so it refuses (PRECONDITION) rather than
    proceeding on an unknown - the same fail-honest rule ``_refuse_if_installed``
    applies, so "could not read the site" never degrades to "the app is not there"
    and gets silently (re)installed.
    """
    installed: dict[str, set[str]] = {}
    for site, (site_apps, cause) in _read_installed_apps(
        frappe_container, path, sites, emit=emit
    ).items():
        if site_apps is None:
            raise CwcliError(
                ErrorKind.PRECONDITION,
                "app.install_state_unknown",
                f"Could not read the installed apps on site '{site}' ({cause}; it may "
                "not exist on this bench), so it cannot be confirmed whether the app is "
                "already installed there.",
                hint=(
                    f"Check the site exists and is readable: 'cwcli axi apps list "
                    f"<project> --site {site}'."
                ),
            )
        installed[site] = set(site_apps)
    return installed


def _verify_against_plan(
    frappe_container,
    path: str,
    plan: app_deps.DependencyPlan | None,
    results: list[AppResult],
    warnings: list[Message],
) -> bool:
    """Re-read every app the plan fetched from the bench and compare. True when one
    no longer matches (a failed ``verify-dependencies`` row and a warning say which)."""
    fetched = [n for n in (plan.nodes if plan else []) if "fetch" in n.action and n.readable]
    if not fetched:
        return False
    now = app_deps.read_bench_apps(frappe_container, path) or {}
    drifted = False
    for node in fetched:
        landed = now.get(node.app)
        why = app_deps.changed_since_plan(node, landed) if landed is not None else None
        if why:
            drifted = True
            results.append(
                AppResult(app=node.app, site=None, action="verify-dependencies", ok=False)
            )
            warnings.append(
                Message(
                    "app.dependencies_changed",
                    f"{why}; nothing was installed on any site. Run the install again to "
                    "check the new declarations.",
                )
            )
    return drifted


def check_refs(refs: dict[str, str] | None, targets: list[str], *, prefix: str) -> dict[str, str]:
    """``refs`` without empty entries, each keyed by one of ``targets`` exactly as given.
    A key naming no target, a ref git would read as an option, or one with whitespace
    is a usage error (``<prefix>.ref_unknown_app`` / ``<prefix>.ref_invalid``) before
    anything runs: a ref is never dropped without a word."""
    kept = {k: v for k, v in (refs or {}).items() if k and v}
    unknown = [k for k in kept if k not in targets]
    if unknown:
        raise CwcliError(
            ErrorKind.USAGE,
            f"{prefix}.ref_unknown_app",
            f"A ref was given for {', '.join(unknown)}, which is not an app being added; "
            "name the app exactly as given.",
        )
    for wanted in kept.values():
        if wanted.startswith("-") or any(c.isspace() for c in wanted):
            raise CwcliError(
                ErrorKind.USAGE, f"{prefix}.ref_invalid", f"'{wanted}' is not a git ref."
            )
    return kept


def install_apps(
    project_name: str,
    apps: list[str],
    *,
    bench: str | None = None,
    bench_path: str | None = None,
    sites: list[str] | None = None,
    branch: str | None = None,
    refs: dict[str, str] | None = None,
    fetch_only: bool = False,
    auto_start: bool = False,
    require_absent: bool = False,
    if_not_present: bool = False,
    with_deps: bool = False,
    ignore_frappe_range: bool = False,
    dep_sources: dict[str, str] | None = None,
    prefer_ref: str | None = None,
    check_deps: bool = True,
    on_event: OnEvent | None = None,
) -> Result[AppsReport]:
    """Fetch (``bench get-app``) and install app(s) on the target site(s).

    Before anything is fetched, :mod:`core.app_deps` reads each app's declared Frappe
    range and ``required_apps`` at the ref that will land and plans the install
    (``check_deps``; a caller that already planned passes False). A range that does
    not fit the bench RAISES with nothing fetched (``ignore_frappe_range`` lets a
    human proceed past a Frappe range they know is wrong; never a sibling app's
    range). Missing required apps return ``NEEDS_CHOICE``/``confirm_required_apps``
    unless ``with_deps`` consents: then each is fetched at the ref the plan chose and
    installed on the target sites first, dependencies before dependents. An
    ambiguous source returns ``NEEDS_CHOICE``/``select_app_source``, answered through
    ``dep_sources`` (``{app: url}``). ``prefer_ref`` is the branch a plain-name app
    found in the catalog prefers (an update passes the parent app's branch). ``refs``
    maps a target in ``apps`` to its own branch, tag or commit, over ``branch``.

    The fetch is idempotent on bench-presence: an app already present under the
    bench's ``apps/`` (e.g. a bench built from a pre-warmed base that carries it)
    would make ``bench get-app`` fail on the existing directory, so it is skipped
    and the install-app phase proceeds. This is distinct from ``require_absent``
    below, which is a per-SITE guard, not a per-bench one.

    ``require_absent`` refuses, BEFORE fetching anything, if an app is already
    installed on a target site. It defaults off so the human verb is unchanged, and
    the rule lives here rather than in a frontend so ``axi`` and any future GUI share
    one implementation of it (the ``apps uninstall`` consent lesson: a safety rule a
    frontend owns alone is a rule the next frontend forgets). ``cwcli axi apps
    install`` is its only caller today - see that verb for why it is applied there.

    The check FAILS CLOSED: a site whose ``list-apps`` read fails cannot be confirmed
    clean, so it refuses rather than proceeding on an unknown (``core.where``'s
    fail-honest rule - an unreadable state must never degrade to "nothing is there").

    ``if_not_present`` is the idempotent reading of "install": an app already
    installed on a target site is SKIPPED (reported as an ``ok`` ``skip-install``
    result, never re-installed) instead of refused, so a caller that just wants the
    app present succeeds (exit 0) and can still trust the exit code for a genuine
    failure. It is the opt-in alternative to ``require_absent``'s refusal: the two
    answer the same "already installed on the site" case oppositely, so a frontend
    passes at most one. It does NOT re-run install hooks for a skipped app (that is
    exactly what the refusal guarded against), and it FAILS CLOSED on an unreadable
    site the same way - "could not read" is never treated as "not installed". An app
    absent from a given site still installs there normally, so a multi-site run
    skips only the sites that already have it.
    """
    emit: OnEvent = on_event or _noop
    refs = check_refs(refs, apps, prefix="app")

    def ref_of(target: str) -> str | None:
        return refs.get(target) or branch

    resolved = _resolve(project_name, bench, bench_path, auto_start=auto_start)
    if isinstance(resolved, Result):
        return resolved
    frappe_container, path, warnings = resolved

    if require_absent and not fetch_only:
        _refuse_if_installed(frappe_container, path, apps, sites, emit=emit)

    plan: app_deps.DependencyPlan | None = None
    if check_deps:
        planned_sites = [] if fetch_only else _target_sites(frappe_container, path, sites)
        state = app_deps.read_bench_state(frappe_container, path, sites=planned_sites)
        plan = app_deps.build_plan(
            project_name,
            state,
            [(target, ref_of(target)) for target in apps],
            fetch_only=fetch_only,
            dep_sources=dep_sources,
            ignore_frappe_range=ignore_frappe_range,
            prefer_ref=prefer_ref,
        )
        asked = app_deps.enforce(plan, with_deps=with_deps)
        if asked is not None:
            return Result(
                status=asked.status, choice=asked.choice, warnings=warnings + asked.warnings
            )
        warnings.extend(Message(p.code, p.message) for p in plan.problems if p.severity == "notice")
    # Required apps the plan fetches or installs, dependencies first. Only ever apps
    # a target site does not have: an installed app is never touched.
    deps = [n for n in (plan.nodes if plan else []) if not n.requested and n.action != "none"]

    results: list[AppResult] = []
    fetched: list[tuple[str, str]] = []
    # (target, ref, the plan node for a required app): required apps first, each at
    # the ref the plan chose for it, then the requested apps at --branch.
    # A requested app the plan resolved (a plain name found in the apps catalog) is
    # fetched from exactly where, and at exactly the ref, the plan read it: bench's own
    # name lookup could land a different repository or its default branch.
    by_request = {n.requested_as: n for n in (plan.nodes if plan else []) if n.requested_as}

    def _requested(target: str) -> tuple[str, str | None]:
        node = by_request.get(target)
        if node is None or node.on_bench or node.target == target:
            return target, ref_of(target)
        return node.target, ref_of(target) or node.ref

    steps: list[tuple[str, str | None, app_deps.PlanNode | None]] = [
        (n.target, n.ref, n) for n in deps if not n.on_bench
    ] + [(*_requested(target), None) for target in apps]
    dep_fetch_failed = False
    node_env: dict[str, str] | None = None

    # Bridge the container's git back to the host's gh/glab for private-repo
    # fetches. Inert for public repos (git only calls a credential helper on 401),
    # so every git-URL fetch is wrapped and torn down; see core.credbridge.
    with credbridge.credential_bridge(frappe_container, path):
        for target, ref, dep_node in steps:
            branch_arg = f"--branch {shlex.quote(ref)} " if ref else ""
            app_name = dep_node.app if dep_node else derive_app_name(target)
            command, before_apps = _available_apps(frappe_container, path)
            before = set(before_apps)
            present = _bench_copy_of(frappe_container, path, target, before)

            # Idempotent fetch: if the app is already on the BENCH (its apps/ dir
            # exists), `bench get-app` fails on the existing directory, which used to
            # fail the whole install of an app a pre-warmed base already carries. Skip
            # the fetch and install what is present. This is bench-presence, DISTINCT
            # from the per-site installed-apps guard (`_read_installed_apps` /
            # `_refuse_if_installed`): that gates a double SITE-install, this gates the
            # bench FETCH. The install-app phase below is unchanged either way.
            if present is not None:
                app_name = present
                emit(AppsCommand(command=command))
                # A dir under apps/ is NOT proof the app is a valid install: a leftover
                # from an earlier fetch that cloned but failed at pip-install satisfies
                # this skip, so it used to report a false `get-app ok` then traceback at
                # install-app forever. Only proceed when apps.txt confirms the app (or
                # when apps.txt is unreadable - never refuse a legit pre-warmed base on
                # an unknown). A confirmed-invalid dir gets an actionable message, not a
                # traceback, and is NOT installed.
                if _app_registered(frappe_container, path, app_name) is False:
                    emit(AppsStepEnd(phase="get-app", app=app_name, site=None, ok=False))
                    results.append(AppResult(app=app_name, site=None, action="get-app", ok=False))
                    dep_fetch_failed = dep_fetch_failed or dep_node is not None
                    warnings.append(
                        Message(
                            "app.present_not_installed",
                            f"'{app_name}' has a directory under apps/ but is not a valid, "
                            "installed app (not in sites/apps.txt) - an earlier fetch likely "
                            f"failed partway. Remove the apps/{app_name} directory in the bench "
                            "and run this command again to fetch it cleanly.",
                        )
                    )
                    continue
                results.append(AppResult(app=app_name, site=None, action="get-app", ok=True))
                if dep_node is None:
                    fetched.append((target, app_name))
                continue

            get_cmd = f"bench get-app {branch_arg}{shlex.quote(target)}"

            # Announce BEFORE the apps/ read echo, so --verbose stderr keeps its
            # historical order: "Fetching x..." then the read's echo then get-app's own.
            emit(AppsAnnounce(phase="get-app", app=target))
            emit(AppsCommand(command=command))

            if node_env is None:
                # get-app runs `yarn install` in the new app; a pnpm app needs pnpm.
                try:
                    node_env = node_deps.yarn_shim_env(frappe_container, path)
                except CwcliError as exc:
                    emit(AppsStepEnd(phase="get-app", app=target, site=None, ok=False))
                    results.append(AppResult(app=target, site=None, action="get-app", ok=False))
                    dep_fetch_failed = dep_fetch_failed or dep_node is not None
                    warnings.append(Message(exc.code, exc.message))
                    continue
            code = _run_step(
                frappe_container,
                get_cmd,
                path,
                emit=emit,
                phase="get-app",
                app=target,
                environment=node_env,
            )
            if code != 0:
                results.append(AppResult(app=target, site=None, action="get-app", ok=False))
                dep_fetch_failed = dep_fetch_failed or dep_node is not None
                # A failed get-app (e.g. clone ok but pip-install failed) leaves a
                # PARTIAL apps/<app> dir behind, which would poison every retry: the
                # next run sees the dir, skips the fetch, and fails at install-app. Undo
                # it here so a retry genuinely re-fetches - but ONLY dirs THIS fetch
                # created (absent from `before`), never a pre-existing app dir.
                _command, after_apps = _available_apps(frappe_container, path)
                for created in set(after_apps) - before:
                    _remove_app_dir(frappe_container, path, created, emit=emit)
                continue
            results.append(AppResult(app=target, site=None, action="get-app", ok=True))

            command, after_apps = _available_apps(frappe_container, path)
            emit(AppsCommand(command=command))

            new_dirs = set(after_apps) - before
            app_name = new_dirs.pop() if len(new_dirs) == 1 else app_name
            if dep_node is None:
                fetched.append((target, app_name))

    # The remote may have moved between the check and the fetch: re-read what landed
    # and stop before any site install when it no longer matches the plan.
    drifted = _verify_against_plan(frappe_container, path, plan, results, warnings)
    blocked_installs = dep_fetch_failed or drifted
    if dep_fetch_failed:
        warnings.append(
            Message(
                "app.required_app_fetch_failed",
                "A required app could not be fetched, so nothing was installed on any site.",
            )
        )

    if not fetch_only and not blocked_installs:
        target_sites = _target_sites(frappe_container, path, sites)
        if not target_sites:
            warnings.append(
                Message(
                    "sites.none",
                    "no sites on the bench to install on; app(s) fetched only.",
                )
            )
        # Idempotent path: read each target site's installed set ONCE (fail-closed),
        # so an app already installed on a site is skipped below instead of having
        # its install hooks re-run against that site's existing data.
        installed_by_site: dict[str, set[str]] = (
            _read_installed_by_site(frappe_container, path, target_sites, emit=emit)
            if if_not_present and target_sites
            else {}
        )
        # Required apps first, in plan order, only on the sites that lack them.
        for node in deps:
            for site in [s for s in target_sites if s in node.missing_sites]:
                emit(AppsAnnounce(phase="install-app", app=node.app, site=site))
                code = _run_step(
                    frappe_container,
                    f"bench --site {shlex.quote(site)} install-app {shlex.quote(node.app)}",
                    path,
                    emit=emit,
                    phase="install-app",
                    app=node.app,
                    site=site,
                )
                results.append(
                    AppResult(app=node.app, site=site, action="install-app", ok=code == 0)
                )
        for _target, app_name in fetched:
            for site in target_sites:
                if if_not_present and app_name in installed_by_site.get(site, set()):
                    # Already present on this site: report it and move on. NOT an
                    # install-app step, so it drives no resync (nothing changed) and
                    # never re-runs the app's install hooks.
                    emit(AppsAnnounce(phase="skip-install", app=app_name, site=site))
                    results.append(
                        AppResult(app=app_name, site=site, action="skip-install", ok=True)
                    )
                    continue
                install_cmd = (
                    f"bench --site {shlex.quote(site)} install-app {shlex.quote(app_name)}"
                )
                emit(AppsAnnounce(phase="install-app", app=app_name, site=site))
                code = _run_step(
                    frappe_container,
                    install_cmd,
                    path,
                    emit=emit,
                    phase="install-app",
                    app=app_name,
                    site=site,
                )
                results.append(
                    AppResult(app=app_name, site=site, action="install-app", ok=code == 0)
                )
                if if_not_present and code == 0:
                    installed_by_site.setdefault(site, set()).add(app_name)

    # Only the sites an install actually landed on: a site whose install-app failed
    # was not changed, so it has nothing to re-verify and must not fail the restart.
    changed_sites = [
        r.site for r in results if r.action == "install-app" and r.ok and r.site is not None
    ]
    _resync_after_mutation(frappe_container, path, changed_sites, results, warnings, emit=emit)

    any_fail = any(not r.ok for r in results)
    return Result(
        status=Status.WARNING if any_fail else Status.OK,
        data=AppsReport(project=project_name, bench_path=path, results=results, ok=not any_fail),
        warnings=warnings,
    )


# -------------------------------------------------------------------------- checkout


def _resolve_remote(frappe_container, app_dir: str, app: str) -> str:
    """The git remote to fetch the ref from - auto-detected, no hardcoded name.

    bench's own ``get-app`` clones with ``--origin upstream``, so a
    bench-installed app's remote is ``upstream``, NOT ``origin`` (verified on a
    real bench); a hand-cloned checkout usually has ``origin``. Detecting it lets
    the verb work on both with no flag. A dir that is not a git checkout (``git
    remote`` fails) is a clear precondition error, not a cryptic later git failure.
    """
    exit_code, output = frappe_container.exec_run("git remote", workdir=app_dir)
    if exit_code != 0:
        raise CwcliError(
            ErrorKind.NOT_FOUND,
            "app.no_checkout",
            f"No git checkout found for app '{app}' at {app_dir}.",
            hint="Target an app already installed in the bench (see 'cwcli apps list').",
        )
    remotes = _decode(output).split()
    if remotes:
        return min(remotes, key=fetch_rank)
    raise CwcliError(
        ErrorKind.PRECONDITION,
        "app.no_remote",
        f"The checkout for app '{app}' has no git remote to fetch from.",
    )


def _refuse_dirty_tree(frappe_container, app_dir: str, app: str) -> None:
    """Refuse the checkout when the app's working tree has uncommitted work.

    DIRTY means, precisely: ANY change ``git status --porcelain`` reports - staged
    changes, unstaged modifications to tracked files, AND untracked files. Files
    matched by ``.gitignore`` are not reported by git and so never count, which is
    what keeps a real bench app dir usable: its ``__pycache__``/``node_modules``/
    ``*.egg-info`` build residue is ignored, so only genuinely unaccounted-for
    files trip this.

    Untracked files count DELIBERATELY (captain's ruling, widening the first cut of
    this guard). A brand-new module a developer has written but not yet added is
    uncommitted work in the plainest sense, and it is precisely the case where the
    tool must not decide on the user's behalf that the file is worthless. Note the
    honest consequence: ``git reset --hard`` does NOT delete untracked files (that
    is ``git clean``), so ``--reset`` lets the checkout proceed and leaves them in
    place rather than destroying them.

    This is cwcli's OWN guard and it is deliberately STRONGER than git's. ``git
    checkout -B`` refuses only a checkout that would OVERWRITE a modified file, so
    a dirty file the target ref does not touch used to ride silently across a
    branch switch at exit 0 while the docs promised a dirty tree would fail. These
    checkouts live in a SHARED dev instance, so the uncommitted work carried across
    may not even belong to whoever ran the command.

    FAILS CLOSED: an unreadable ``git status`` refuses rather than proceeding on an
    unknown (``core.where``'s fail-honest rule - an unreadable state must never
    degrade to "nothing is there").
    """
    exit_code, output = frappe_container.exec_run("git status --porcelain", workdir=app_dir)
    if exit_code != 0:
        raise CwcliError(
            ErrorKind.PRECONDITION,
            "app.dirty_state_unknown",
            f"Could not read the git working-tree state for app '{app}' at {app_dir}, "
            "so it cannot be confirmed that this checkout would not discard "
            "uncommitted work.",
            hint="Check the checkout is readable, or pass --reset to discard local changes.",
        )
    dirty = [line for line in _decode(output).splitlines() if line.strip()]
    if not dirty:
        return
    # ONE line: `axi` renders this through `toon.kv`, where an embedded newline
    # would split the document into unparseable lines.
    shown = ", ".join(line.strip() for line in dirty[:10])
    more = f" (and {len(dirty) - 10} more)" if len(dirty) > 10 else ""
    raise CwcliError(
        ErrorKind.CONFLICT,
        "app.dirty_tree",
        f"App '{app}' has uncommitted changes, so checking out another ref would "
        f"carry them across: {shown}{more}.",
        hint=(
            "Commit or stash them in the instance, or pass --reset to hard-reset to "
            "the fetched ref, DISCARDING tracked changes (untracked files are left "
            "in place, not deleted). '??' marks an untracked file."
        ),
        detail={"dirty": dirty},
    )


def tree_moved(results: list[AppResult]) -> bool:
    """Did a checkout change the app's working tree (a good ``reset`` or ``checkout``)?"""
    return any(r.action in ("reset", "checkout") and r.ok for r in results)


def checkout_app(
    project_name: str,
    app: str,
    ref: str,
    *,
    bench: str | None = None,
    bench_path: str | None = None,
    reset: bool = False,
    auto_start: bool = False,
    reload: bool = True,
    on_event: OnEvent | None = None,
) -> Result[AppsReport]:
    """Fetch and check out an arbitrary ``ref`` into an app that ALREADY EXISTS.

    ``reload=False`` skips the post-checkout resync for a composed caller
    (``core.new_site``) that reloads the bench once at its own end.

    The gap ``install``/``update`` leave: ``install`` acquires an app with ``bench
    get-app`` when it is absent and installs it on sites, while ``update`` uses
    ``bench update --pull`` against the TRACKED
    upstream on every app). Neither fetches one named branch/tag/commit into an
    existing ``apps/<app>`` checkout, which is exactly what putting a feature branch
    under test in the instance the app lives in needs.

    The private-repo fetch rides the SAME credential bridge as ``install``/
    ``update`` (host ``gh``/``glab`` -> in-container git over a unix socket; the raw
    token never enters the container, and the bridge is inert for public repos).
    A DIRTY working tree is REFUSED before anything is fetched (``CONFLICT``/
    ``app.dirty_tree``); ``reset=True`` is the explicit opt-in that instead discards
    tracked changes and hard-resets to the fetched tip, the clean-tree guarantee the
    delivery workflow's build/migrate steps rely on. Dirty means anything ``git
    status --porcelain`` reports, untracked files included - see
    :func:`_refuse_dirty_tree`.

    Returns the same :class:`AppsReport` as ``install``/``uninstall`` - one
    :class:`AppResult` per git step - so the CLI renderer and exit-code logic are
    shared. It stops at the first failed step (a failed fetch makes the checkout
    meaningless).

    Once a step that moves the tree succeeds (``reset`` or ``checkout``), this runs
    the SAME :func:`_resync_after_mutation` step ``install`` and ``uninstall`` use,
    even if the checkout then fails. Swapping the code under a running bench and leaving
    it serving the old branch is this verb's own version of that defect, and the
    quietest one - nothing errors, the developer simply tests the ref they moved
    off. The sites to prove are the ones with this app installed
    (:func:`_sites_with_app_installed`), which is why "checkout names no site" was
    never a reason it could not be verified.
    """
    emit: OnEvent = on_event or _noop

    validate_checkout_app_name(app)
    resolved = _resolve(project_name, bench, bench_path, auto_start=auto_start)
    if isinstance(resolved, Result):
        return resolved
    frappe_container, path, warnings = resolved

    app_dir = f"{path}/apps/{app}"
    remote = _resolve_remote(frappe_container, app_dir, app)
    if not reset:
        # BEFORE any fetch: refuse a dirty tree outright. See _refuse_dirty_tree for
        # what counts as dirty and why this is stronger than git's own refusal.
        _refuse_dirty_tree(frappe_container, app_dir, app)
    q_ref = shlex.quote(ref)
    q_remote = shlex.quote(remote)
    # `-B <ref> FETCH_HEAD`: move the local branch <ref> to EXACTLY what we just
    # fetched. FETCH_HEAD (not <remote>/<ref>) is what `git fetch <remote> <ref>`
    # guarantees regardless of the app's fetch refspec, and `-B` makes a re-run
    # idempotent by re-pointing an existing local branch at the new remote tip.
    # ponytail: a tag/sha names its local branch after itself (odd, harmless) -
    # the workflow's target is a feature branch, where the name is exactly right.
    steps = [("fetch", f"git fetch {q_remote} -- {q_ref}")]
    if reset:
        # Discard tracked local edits BEFORE switching: `git checkout` refuses to
        # overwrite a modified file the target ref also changes, so a reset after it
        # never ran in exactly the case --reset exists for. Reset to HEAD, not
        # FETCH_HEAD, so the branch being left keeps its commit; the checkout below
        # then lands the clean tree on the fetched tip. Untracked files stay (no
        # `git clean`, no `checkout -f`), and one in the target's way still refuses.
        steps.append(("reset", "git reset --hard"))
    steps.append(("checkout", f"git checkout -B {q_ref} FETCH_HEAD"))
    # Seen on a staging server (2026-10-28): a narrow clone's fetch refspec covers only the branch it
    # was cloned with, so after this checkout `<remote>/<ref>` never exists and the
    # next reset ("unknown revision") fails. When <ref> is a branch on the remote, add
    # it to the refspec, fetch it so the remote-tracking ref exists, and track it.
    track = (
        f"if git ls-remote --exit-code --heads {q_remote} {q_ref} >/dev/null 2>&1; then "
        f"{{ git config --get-all remote.{remote}.fetch | grep -qxF {shlex.quote(f'+refs/heads/{ref}:refs/remotes/{remote}/{ref}')} "
        f"|| git remote set-branches --add {q_remote} {q_ref}; }} && git fetch {q_remote} {q_ref} "
        f"&& git branch --set-upstream-to={q_remote}/{q_ref} {q_ref}; fi"
    )
    # Through `sh -c`: the exec is an argv, not a shell, so the conditional needs one.
    steps.append(("track", f"sh -c {shlex.quote(track)}"))

    results: list[AppResult] = []
    with credbridge.credential_bridge(frappe_container, path):
        for action, cmd in steps:
            code = _run_step(frappe_container, cmd, app_dir, emit=emit, phase=action, app=app)
            results.append(AppResult(app=app, site=None, action=action, ok=code == 0))
            if code != 0:
                break

    # Gated on a step that moved the tree, not on the whole run: `git fetch` writes
    # only into `.git`, so a run that stopped there changed no code any process could
    # be serving, while a good `--reset` followed by a failed checkout did.
    app_imports: list[resolvers.AppImport] = []
    if tree_moved(results):
        if reload:
            _resync_after_mutation(
                frappe_container,
                path,
                _sites_with_app_installed(frappe_container, path, app, warnings),
                results,
                warnings,
                emit=emit,
            )
        # BUG-10: the checkout landed on whatever apps/<app> physically resolves to;
        # verify the bench actually imports THAT copy. When it imports a different
        # one, the checkout did not reach the running site - report it as a failed
        # `verify-import` step (so report.ok flips and scripts notice) plus a warning
        # naming both paths. A symlinked-but-not-diverged app carries its resolved
        # target for the renderer but is NOT a failure.
        imp = resolvers.resolve_app_imports(frappe_container, path, [app]).get(app)
        if imp is not None:
            app_imports.append(imp)
            if imp.diverged:
                results.append(AppResult(app=app, site=None, action="verify-import", ok=False))
        warnings.extend(resolvers.app_import_divergence_warnings(app_imports))

    any_fail = any(not r.ok for r in results)
    return Result(
        status=Status.WARNING if any_fail else Status.OK,
        data=AppsReport(
            project=project_name,
            bench_path=path,
            results=results,
            app_imports=app_imports,
            ok=not any_fail,
        ),
        warnings=warnings,
    )


# ------------------------------------------------------------------------- uninstall


def _requires(required_apps: list[str], app: str) -> bool:
    """Frappe's own test for "one of these ``required_apps`` entries is ``app``".

    Mirrors ``frappe.installer.parse_required_app_name``: an entry may be ``app``,
    ``org/app``, a git URL, or any of those with ``@branch``, and only the parsed
    name is compared. Older Frappe matched the raw string as a substring and so
    refuses a little more; the after-check in :func:`_verify_uninstalled` reports
    those refusals as failures.
    """
    for entry in required_apps:
        name = entry.rstrip("/").split("#")[0]
        name = name.rsplit("/", 1)[-1].rsplit(":", 1)[-1].split("@")[0]
        if name.removesuffix(".git") == app:
            return True
    return False


def _refuse_required_uninstall(
    frappe_container,
    bench_path: str,
    apps: list[str],
    sites: list[str],
    warnings: list[Message],
    *,
    emit: OnEvent,
) -> None:
    """Refuse, before anything runs, an uninstall Frappe would refuse.

    ``bench uninstall-app`` will not remove an app another installed app lists in
    its ``required_apps`` hook, but it only prints a warning and exits 0, so the
    refusal cannot be read from the exit code. Asked here in ONE exec for every
    target site, with the apps removed in the order given: an app requested
    earlier in ``apps`` is gone by the time a later one runs, so it does not count
    as a dependent. An unreadable site is skipped with a warning: the after-check
    in :func:`_verify_uninstalled` still decides whether its uninstall happened.
    """
    try:
        batch = bench_read.read_benches(
            frappe_container, [bench_path], sites=sites, installed=True, required=True
        )
    except DockerException as e:
        raise CwcliError(
            ErrorKind.DOCKER,
            "exec.start_failed",
            f"Could not start the command in the container: {e}",
        ) from e
    emit(
        AppsCommand(
            command=(
                f"read installed and required apps of {', '.join(sites)} in {bench_path} "
                f"-> exit {batch.exit_code}"
            )
        )
    )
    read = batch.benches.get(bench_path)
    by_site = {site.name: site for site in (read.sites or [])} if read is not None else {}
    blocked: list[str] = []
    for site in sites:
        found = by_site.get(site)
        # Empty is unreadable too: every real site has at least frappe.
        if found is None or not found.installed or found.required is None:
            cause = batch.errors.get(bench_path) or (found.error if found else None)
            warnings.append(
                Message(
                    "app.required_check_skipped",
                    f"Skipped the required-apps check on site '{site}' "
                    f"({cause or 'no answer'}).",
                )
            )
            continue
        removed: set[str] = set()
        for app in apps:
            dependents = [
                other
                for other in found.installed
                if other != app
                and other not in removed
                and _requires(found.required.get(other, []), app)
            ]
            if dependents and app in found.installed:
                blocked.append(f"'{app}' is required by {', '.join(dependents)} on {site}")
            removed.add(app)
    if blocked:
        raise CwcliError(
            ErrorKind.CONFLICT,
            "app.required_by_installed",
            f"Cannot uninstall: {'; '.join(blocked)}. Frappe refuses to remove an app "
            "another installed app requires.",
            hint="Uninstall the dependent app(s) first, or list them before it in the same call.",
        )


def _verify_uninstalled(
    frappe_container,
    bench_path: str,
    results: list[AppResult],
    warnings: list[Message],
    *,
    emit: OnEvent,
) -> tuple[list[AppResult], list[str]]:
    """Fail every ``uninstall-app`` row whose app is still installed on its site.

    The exit code alone is not the truth: Frappe declines some uninstalls with a
    printed warning and exit 0. A site whose installed apps cannot be read leaves
    its rows unconfirmed, which is reported as a failure too, never as success.

    Also returns the sites the uninstall may have changed: every exit-0 site that
    was not read back with the app still installed, unconfirmed ones included.
    """
    sites = list(dict.fromkeys(r.site for r in results if r.ok and r.site is not None))
    if not sites:
        return results, []
    installed = _read_installed_apps(frappe_container, bench_path, sites, emit=emit)
    verified: list[AppResult] = []
    changed: list[str] = []
    for r in results:
        if r.ok and r.site is not None:
            site_apps, cause = installed.get(r.site, (None, "no answer"))
            if site_apps is None or r.app not in site_apps:
                changed.append(r.site)
            if site_apps is None:
                warnings.append(
                    Message(
                        "app.uninstall_unverified",
                        f"Could not confirm '{r.app}' left site '{r.site}' ({cause}).",
                    )
                )
                r = replace(r, ok=False)
            elif r.app in site_apps:
                warnings.append(
                    Message(
                        "app.still_installed",
                        f"'{r.app}' is still installed on site '{r.site}': "
                        "bench uninstall-app exited 0 but did not remove it.",
                    )
                )
                r = replace(r, ok=False)
        verified.append(r)
    return verified, list(dict.fromkeys(changed))


def uninstall_apps(
    project_name: str,
    apps: list[str],
    *,
    bench: str | None = None,
    bench_path: str | None = None,
    sites: list[str] | None = None,
    auto_start: bool = False,
    consent: bool = False,
    on_event: OnEvent | None = None,
) -> Result[AppsReport]:
    """Uninstall app(s) from the target site(s). Destructive: this deletes site data.

    ``auto_start`` and ``consent`` are SEPARATE parameters on purpose. The human
    ``cwcli apps uninstall --yes`` fuses them ("skip the destructive confirmation
    and auto-start containers") and keeps that exact meaning - a migration does not
    change the CLI contract - but the fusion is a UX question, and a core that must
    serve ``axi`` and a future GUI models the two consents as what they are. Without
    ``consent`` this returns ``NEEDS_CHOICE``/``confirm_uninstall``; it never
    prompts, and it never performs a start of its own.
    """
    emit: OnEvent = on_event or _noop

    resolved = _resolve(project_name, bench, bench_path, auto_start=auto_start)
    if isinstance(resolved, Result):
        return resolved
    frappe_container, path, warnings = resolved

    target_sites = _target_sites(frappe_container, path, sites)
    if not target_sites:
        # Nothing to uninstall from is a clean no-op, not a failure - and the
        # destructive gate is never reached, so this must be decided BEFORE it.
        warnings.append(Message("sites.none", "no sites on the bench to uninstall from."))
        return Result(
            status=Status.OK,
            data=AppsReport(project=project_name, bench_path=path, results=[], ok=True),
            warnings=warnings,
        )

    # Before the consent gate: there is nothing to consent to if Frappe would refuse.
    _refuse_required_uninstall(frappe_container, path, apps, target_sites, warnings, emit=emit)

    if not consent:
        return Result(
            status=Status.NEEDS_CHOICE,
            choice=Choice(
                kind="confirm_uninstall",
                param="consent",
                prompt=(
                    f"Uninstall {', '.join(apps)} from {len(target_sites)} site(s) "
                    f"({', '.join(target_sites)})? This deletes their data."
                ),
            ),
        )

    results: list[AppResult] = []
    for app_name in apps:
        for site in target_sites:
            cmd = f"bench --site {shlex.quote(site)} uninstall-app {shlex.quote(app_name)} --yes"
            emit(AppsAnnounce(phase="uninstall-app", app=app_name, site=site))
            code = _run_step(
                frappe_container,
                cmd,
                path,
                emit=emit,
                phase="uninstall-app",
                app=app_name,
                site=site,
            )
            results.append(AppResult(app=app_name, site=site, action="uninstall-app", ok=code == 0))

    results, changed_sites = _verify_uninstalled(
        frappe_container, path, results, warnings, emit=emit
    )
    _resync_after_mutation(frappe_container, path, changed_sites, results, warnings, emit=emit)

    any_fail = any(not r.ok for r in results)
    return Result(
        status=Status.WARNING if any_fail else Status.OK,
        data=AppsReport(project=project_name, bench_path=path, results=results, ok=not any_fail),
        warnings=warnings,
    )
