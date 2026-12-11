"""``cwcli new-site``: one more site on an EXISTING bench - the same ``bench
new-site`` that ``init`` runs for a fresh bench, then ``install-app`` per
requested app, ``bench use`` when it is to be the default, and developer mode
when asked. UI-pure; the job runner, the CLI and ``axi`` are renderers.

Secrets ride exactly as in ``core.init``: both passwords in the exec
environment, referenced as ``$CWCLI_*`` in the command string, so no event,
report or trace carries a value. The MariaDB root password resolves as init's
does (given, else the one remembered at init, else the compose default).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import app_catalog, app_deps, db_password, resolvers, site_secrets
from . import apps as core_apps
from . import docker as core_docker
from .envelope import Message, Result, Status
from .errors import CwcliError, ErrorKind
from .init import (
    InitStepEnd,
    InitStepStart,
    _build_cd_command,
    _directory_exists,
    _run_exec,
    _select_mariadb_flag,
    reload_before_reraise,
    reload_for_installed_apps,
)

OnEvent = Callable[[Any], None]
SITE_NAME_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)
APP_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True, slots=True, kw_only=True)
class NewSiteReport:
    project: str
    bench_path: str
    site: str
    apps_installed: list[str] = field(default_factory=list)
    default_set: bool = False
    developer_mode: bool = False
    # The bench processes cwcli restarted so they load the installed apps (see
    # core.init.reload_for_installed_apps); False ``ok`` = the site was created but
    # cwcli could not reload the bench, or a site whose code changed did not serve,
    # named in a warning.
    processes_restarted: list[str] = field(default_factory=list)
    ok: bool = True
    # True when cwcli kept the Administrator password sealed on this machine (a
    # generated one): the web UI's site page shows it to an Admin.
    admin_password_kept: bool = False
    # The generated Administrator password sealed to the caller's --seal-to key
    # ("v1.rsa-oaep-sha256.<key id>.<base64url ciphertext>"), or None.
    admin_password_sealed: str | None = None


def check_site_name(site: str) -> None:
    """A hostname-shaped, lowercase site name (what Frappe and the browser both want)."""
    resolvers.validate_site_name(site)
    if not SITE_NAME_RE.match(site):
        raise CwcliError(
            ErrorKind.USAGE,
            "site.name_invalid",
            f"'{site}' is not a valid site name.",
            hint="Use lowercase letters, digits, dots and dashes, like mysite.localhost or erp.example.com.",
        )


def seal_needs_generated() -> CwcliError:
    return CwcliError(
        ErrorKind.USAGE,
        "new_site.seal_needs_generated",
        "--seal-to seals a password cwcli generates; it needs --generate-admin-password.",
        hint="add --generate-admin-password and drop any given password, or drop --seal-to",
    )


def _app_missing(project: str, bench_path: str, app: str) -> CwcliError:
    return CwcliError(
        ErrorKind.NOT_FOUND,
        "new_site.app_missing",
        f"App '{app}' is not on this bench (no {bench_path}/apps/{app}).",
        hint=f"Fetch it first: cwcli apps install {project} <repo-url> --bench <bench> --fetch-only",
    )


def frappe_major(container, bench_path: str) -> int | None:
    """The bench's Frappe major, through the shared declarations reader."""
    return app_deps.bench_frappe_major(container, bench_path)


def new_site(
    project: str,
    *,
    site: str,
    admin_password: str,
    bench: str | None = None,
    bench_path: str | None = None,
    apps: list[str] | None = None,
    default: bool = False,
    developer_mode: bool = False,
    db_root_password: str | None = None,
    fetch: list[str] | None = None,
    refs: dict[str, str] | None = None,
    with_deps: bool = False,
    dep_sources: dict[str, str] | None = None,
    ignore_frappe_range: bool = False,
    reload: bool = True,
    keep_admin_password: bool = False,
    seal_to: str | None = None,
    on_event: OnEvent | None = None,
) -> Result[NewSiteReport]:
    """Create ``site`` and install ``apps`` on it (each a bench app name).

    ``keep_admin_password`` seals the Administrator password on this machine as soon
    as ``bench new-site`` succeeds (``core.site_secrets``), for a password nobody
    typed; a later step that fails still leaves it retrievable. A store that cannot be
    read or written refuses before anything is created. Without it, a password kept for
    an earlier site of this name on this bench is forgotten.

    ``seal_to`` (only with ``keep_admin_password``) also returns the password sealed to
    that RSA public key as ``admin_password_sealed`` (``site_secrets.seal_to_key``). A
    refused key or a failed sealing raises before the site is created.

    ``reload=False`` skips the end-of-operation reload of a serving bench, for a
    caller (a restore drill, a transfer) whose own next step restarts the bench.

    ``fetch`` names repositories to fetch onto the bench first. ``refs`` maps a
    repository in ``fetch`` or an app in ``apps`` to the branch, tag or commit wanted:
    a repository is fetched at it, and an app the bench already holds at another ref is
    checked out there FIRST (``core.apps.checkout_app``, with its dirty-tree refusal),
    which moves that app for every site on the bench. Every pick is planned
    by :mod:`core.app_deps` BEFORE the site exists: a Frappe range that does not fit
    the bench raises, missing required apps return ``NEEDS_CHOICE``/
    ``confirm_required_apps`` unless ``with_deps``, and the apps are installed in the
    plan's order, required apps first. A refusal leaves no site behind.
    """
    emit = on_event or (lambda _e: None)
    warnings: list[Message] = []
    check_site_name(site)
    if not admin_password:
        raise CwcliError(
            ErrorKind.USAGE,
            "new_site.admin_password_required",
            "An Administrator password is required.",
        )
    if seal_to is not None:
        if not keep_admin_password:
            raise seal_needs_generated()
        site_secrets.check_seal_key(seal_to)
    wanted = [a for a in (apps or []) if a and a != "frappe"]
    for a in wanted:
        if not APP_NAME_RE.match(a):
            raise CwcliError(ErrorKind.USAGE, "new_site.app_invalid", f"'{a}' is not an app name.")
    refs = core_apps.check_refs(refs, [*(fetch or []), *wanted], prefix="new_site")

    container = core_docker.get_frappe_container(project)
    state = resolvers.resolve_container_state(project, container, offer_choice=True)
    if state.status is Status.NEEDS_CHOICE:
        return Result(status=Status.NEEDS_CHOICE, choice=state.choice)
    bench_result = resolvers.resolve_bench(project, bench, bench_path)
    if bench_result is None:
        bench_path = resolvers.DEFAULT_BENCH_PATH
        warnings.append(
            Message(
                "bench.default_used", f"No cached bench path found. Using default: {bench_path}"
            )
        )
    elif bench_result.status is Status.NEEDS_CHOICE:
        return Result(status=Status.NEEDS_CHOICE, choice=bench_result.choice, warnings=warnings)
    else:
        bench_path = bench_result.data
        warnings.extend(bench_result.warnings)
    assert bench_path is not None
    resolvers.validate_bench_path(bench_path)
    resolvers.require_bench_dir(container, bench_path)
    sealed = (
        site_secrets.seal(project, bench_path, site, admin_password)
        if keep_admin_password
        else None
    )
    sealed_to_caller = (
        site_secrets.seal_to_key(site, admin_password, seal_to) if seal_to is not None else None
    )

    if _directory_exists(container, f"{bench_path}/sites/{site}"):
        raise CwcliError(
            ErrorKind.CONFLICT,
            "site.exists",
            f"A site named '{site}' already exists on {bench_path}.",
            hint="Pick another name, or open the existing site.",
        )
    urls = [u for u in (fetch or []) if u]
    fetch_keys = {k for k in map(app_catalog.remote_key, urls) if k}
    for a in wanted:
        if not _directory_exists(container, f"{bench_path}/apps/{a}") and not (
            {s.key for s in app_deps.find_sources(a)} & fetch_keys
        ):
            raise _app_missing(project, bench_path, a)
    picks: list[tuple[str, str | None]] = [(u, refs.get(u)) for u in urls]
    picks += [(a, refs.get(a)) for a in wanted]
    to_fetch: list[tuple[str, str | None]] = []
    to_checkout: list[tuple[str, str]] = []
    if picks:
        on_bench = app_deps.read_bench_state(container, bench_path, sites=[site], new_site=site)
        plan = app_deps.build_plan(
            project,
            on_bench,
            picks,
            dep_sources=dep_sources,
            ignore_frappe_range=ignore_frappe_range,
            checkout_held=True,
        )
        asked = app_deps.enforce(plan, with_deps=with_deps)
        if asked is not None:
            return Result(status=asked.status, choice=asked.choice, warnings=warnings)
        warnings.extend(Message(p.code, p.message) for p in plan.problems if p.severity == "notice")
        to_fetch = [
            (n.target, n.ref)
            for n in plan.nodes
            if not n.on_bench and (not n.requested or n.requested_as in urls)
        ]
        to_checkout = [(n.app, n.ref or "") for n in plan.nodes if n.checkout and n.ref]
        wanted = [
            n.app
            for n in plan.nodes
            if n.app != "frappe" and (n.readable or n.requested_as not in urls)
        ]
    # A wrong root password fails here in seconds, before anything on the bench moves.
    from . import db_access

    unverified = db_access.verify_root_password(
        container, project, db_root_password, bench_path=bench_path
    )
    if unverified is not None:
        warnings.append(unverified)
    # Each existing site whose code a checkout moved, with the (app, ref) that moved it.
    moved_under: dict[str, tuple[str, str]] = {}
    moved_scope_unknown = False
    installed: list[str] = []

    def changed_sites() -> list[str]:
        if not reload:
            return []
        return ([site] if installed else []) + list(moved_under)

    try:
        for target, ref in to_fetch:
            # Remote picks and required apps land on the bench BEFORE the site exists: a
            # failed fetch stops here with no site left behind.
            fetched = core_apps.install_apps(
                project,
                [target],
                bench_path=bench_path,
                branch=ref,
                fetch_only=True,
                check_deps=False,
                on_event=emit,
            )
            if fetched.data is None or not fetched.data.ok:
                raise CwcliError(
                    ErrorKind.PRECONDITION,
                    "new_site.fetch_failed",
                    f"Fetching {target} failed; the site was not created.",
                )
        for a in wanted:
            if not _directory_exists(container, f"{bench_path}/apps/{a}"):
                raise _app_missing(project, bench_path, a)
        for a, at in to_checkout:
            # An app the bench holds at another ref moves there BEFORE the site exists (and
            # with it every site on the bench that has it); a refused or failed checkout
            # stops here with no site left behind.
            had_app = core_apps._sites_with_app_installed(container, bench_path, a, warnings)
            checkout = core_apps.checkout_app(
                project, a, at, bench_path=bench_path, reload=False, on_event=emit
            )
            if checkout.data is not None and core_apps.tree_moved(checkout.data.results):
                moved_scope_unknown = moved_scope_unknown or had_app is None
                for existing in had_app or []:
                    moved_under.setdefault(existing, (a, at))
            if checkout.data is None or not checkout.data.ok:
                raise CwcliError(
                    ErrorKind.PRECONDITION,
                    "new_site.checkout_failed",
                    f"Checking out {at} in {a} failed; the site was not created.",
                )

        major = frappe_major(container, bench_path)
        mariadb_flag = _select_mariadb_flag(f"version-{major}" if major else "version-16")
        env = {
            "CWCLI_DB_ROOT_PASSWORD": db_password.resolve(project, db_root_password),
            "CWCLI_ADMIN_PASSWORD": admin_password,
        }
        cmd = _build_cd_command(
            bench_path,
            " ".join(
                [
                    "bench",
                    "new-site",
                    "--db-root-password",
                    '"$CWCLI_DB_ROOT_PASSWORD"',
                    "--admin-password",
                    '"$CWCLI_ADMIN_PASSWORD"',
                    mariadb_flag,
                    shlex.quote(site),
                    "--verbose",
                ]
            ),
        )
        emit(InitStepStart(phase="new_site", item=site, message=f"Creating site {site}"))
        _run_exec(container, cmd, phase="new_site", emit=emit, environment=env, collect=True)
        emit(InitStepEnd(phase="new_site"))
        if sealed is not None:
            site_secrets.remember(project, bench_path, site, sealed)
        else:
            try:
                site_secrets.forget(project, bench_path, site)
            except CwcliError as error:
                warnings.append(Message("site_secrets.not_forgotten", error.message))
        if sealed_to_caller is not None:
            key_id = sealed_to_caller.split(".")[2]
            emit(
                InitStepStart(
                    phase="new_site",
                    item=site,
                    message=f"Sealed the generated Administrator password to key {key_id}.",
                )
            )
            emit(InitStepEnd(phase="new_site"))
        # Steering 041: Frappe scopes the new database user to the container's CURRENT
        # address; widen it to '%' now, so a restart that changes the IP cannot lock
        # the site out. A failure here is a warning, never a failed creation.
        widened, widen_warning = db_access.widen_after_create(
            container, bench_path, project=project, site=site, root_password=db_root_password
        )
        if widened:
            emit(
                InitStepStart(
                    phase="db_access",
                    item=site,
                    message=f"{site}: database user now connects from any host",
                )
            )
            emit(InitStepEnd(phase="db_access"))
        if widen_warning is not None:
            warnings.append(widen_warning)

        for a in wanted:
            emit(InitStepStart(phase="install_app", item=a, message=f"Installing {a} on {site}"))
            _run_exec(
                container,
                _build_cd_command(
                    bench_path, f"bench --site {shlex.quote(site)} install-app {shlex.quote(a)}"
                ),
                phase="install_app",
                emit=emit,
                collect=True,
            )
            emit(InitStepEnd(phase="install_app"))
            installed.append(a)

        default_set = False
        if default:
            emit(InitStepStart(phase="use", item=site, message=f"Making {site} the default site"))
            _run_exec(
                container,
                _build_cd_command(bench_path, f"bench use {shlex.quote(site)}"),
                phase="use",
                emit=emit,
                collect=True,
            )
            emit(InitStepEnd(phase="use"))
            default_set = True

        dev_set = False
        if developer_mode:
            emit(
                InitStepStart(
                    phase="developer_mode", item=site, message="Turning developer mode on"
                )
            )
            _run_exec(
                container,
                _build_cd_command(
                    bench_path, f"bench --site {shlex.quote(site)} set-config developer_mode 1"
                ),
                phase="developer_mode",
                emit=emit,
                collect=True,
            )
            emit(InitStepEnd(phase="developer_mode"))
            dev_set = True
    except BaseException as error:
        reload_before_reraise(error, container, bench_path, sites=changed_sites(), emit=emit)
        raise

    # ONE reload, after every fetch, checkout and install: the fetches never reload
    # and the checkout was told not to.
    reloaded = reload_for_installed_apps(
        container, bench_path, sites=changed_sites(), warnings=warnings, emit=emit
    )
    for broken in reloaded.unserved_sites:
        if broken in moved_under:
            app, ref = moved_under[broken]
            warnings.append(
                Message(
                    "new_site.checkout_broke_site",
                    f"Checking out {ref} in {app} moved the code {broken} runs, and "
                    f"{broken} no longer answers Frappe.",
                )
            )

    return Result(
        status=Status.WARNING if warnings else Status.OK,
        data=NewSiteReport(
            project=project,
            bench_path=bench_path,
            site=site,
            apps_installed=installed,
            default_set=default_set,
            developer_mode=dev_set,
            processes_restarted=reloaded.restarted,
            ok=reloaded.ok and not moved_scope_unknown,
            admin_password_kept=keep_admin_password,
            admin_password_sealed=sealed_to_caller,
        ),
        warnings=warnings,
    )
