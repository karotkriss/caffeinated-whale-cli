"""``core.start`` - start a project's containers + bench, idempotently, on the core.

Owns what ``commands/start.py:_start_project`` used to do: start the project's
stopped containers, resolve which bench to run, and launch **supervisord** over
the bench's dev Procfile (openspec ``add-per-process-supervisor``) while writing
the supervisor marker. It prints, prompts, and exits nothing: it returns
``NEEDS_CHOICE`` for the multi-bench fork, raises :class:`~.errors.CwcliError` for
hard failures (including a failed ``pip install supervisor``), and returns
``Result(OK, StartOutcome(...))`` on success.

Idempotent (openspec ``migrate-start-status-core`` D4): an already-running bench
is detected by its DISCOVERED supervisord supervisor PID keyed to the resolved
bench path. When the bench is already running, ``core.start`` no-ops and returns
``already_running=True`` (leaving the running config, and its autorestart state,
untouched).

Port-conflict resolution stays a CLI-frontend host-side pre-step (D6); this core
assumes the host ports are already clear (a documented precondition, exactly as
the old ``_start_project`` documented). Container start is unconditional here -
``start``'s whole job is to bring things up - so there is no ``confirm_start``
fork (that stays in the OTHER commands that need an already-running container).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from docker.errors import APIError, DockerException, NotFound

from . import resolvers, supervision
from .docker import (
    align_container_user_to_host,
    get_project_containers,
    recreate_missing_project_networks,
)
from .envelope import Message, Result, Status
from .errors import DOCKER_UNREACHABLE_HINT, CwcliError, ErrorKind

# Shell metacharacters rejected in the bench path (it is interpolated into the
# launch shell command; command-injection guard, mirrors core.backup).
_INVALID_CHARS = [";", "&", "|", "$", "`", "(", ")", "<", ">", "\n", "\r", "\\"]


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcessLaunch:
    """One launched/observed Procfile process (serializable, no live object)."""

    label: str
    pid: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class StartOutcome:
    """The typed outcome of a start (or an idempotent no-op).

    ``web_ready`` is the honest web-serving signal after a genuine launch: True once
    the bench's OWN web port answers, False if it did not within the bounded wait,
    and None when not probed (an idempotent no-op, a bench whose Procfile has no web,
    or a bench whose assigned port could not be read - cwcli never waits on a guess).
    """

    project: str
    container: str
    bench_path: str
    supervisor: str
    log_path: str
    already_running: bool
    processes: list[ProcessLaunch]
    web_ready: bool | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class StartStepStart:
    """A lifecycle step began."""

    phase: str
    message: str


@dataclass(frozen=True, slots=True, kw_only=True)
class StartStepEnd:
    """A lifecycle step finished with an honest status token."""

    phase: str
    status: str = "ok"


StartEvent = StartStepStart | StartStepEnd
OnEvent = Callable[[StartEvent], None]


def _noop(_event: StartEvent) -> None:
    """The drain-and-discard consumption mode."""


def resolve_project_containers(project_name: str) -> list:
    """A project's containers; raises ``DOCKER`` when unreachable, ``NOT_FOUND`` when none."""
    containers = get_project_containers(project_name)
    if containers is None:
        raise CwcliError(
            ErrorKind.DOCKER,
            "docker.unreachable",
            "Could not connect to Docker daemon.",
            hint=DOCKER_UNREACHABLE_HINT,
        )
    if not containers:
        raise CwcliError(
            ErrorKind.NOT_FOUND, "project.not_found", f"Project '{project_name}' not found."
        )
    return containers


def start_stopped_containers(project_name: str, containers: list) -> list[Message]:
    """Start every stopped container of a project, and nothing inside them.

    A crash that removed the compose network is repaired first, or the start dies
    with Docker's raw `network <id> not found`. Returns the warnings for any
    network it recreated.
    """
    warnings: list[Message] = []
    stopped = [c for c in containers if c.status != "running"]
    try:
        recreated = recreate_missing_project_networks(project_name, stopped) if stopped else []
    except DockerException as e:
        raise CwcliError(
            ErrorKind.DOCKER,
            "docker.unreachable",
            f"Could not check the instance network: {e}",
            hint=DOCKER_UNREACHABLE_HINT,
        ) from e
    for name in recreated:
        warnings.append(
            Message(
                "start.network_recreated",
                f"The network '{name}' was missing (a Docker or WSL crash removes it); "
                "cwcli recreated it.",
            )
        )
    for container in stopped:
        container.start()
        container.reload()
    return warnings


def start(
    project_name: str,
    *,
    bench: str | None = None,
    bench_path: str | None = None,
    auto_start: bool = False,
    restart: bool = False,
    autorestart: bool = True,
    uid_override: int | None = None,
    restore_leftover: bool = True,
    on_event: OnEvent | None = None,
) -> Result[StartOutcome]:
    """Start a project's containers and its bench. See module docstring.

    ``auto_start`` is accepted for signature symmetry with the family; ``start``
    always brings the containers up regardless (bringing things up is its job).

    ``restart=True`` forces a genuine relaunch: an already-running supervisord for
    the bench is terminated (by discovered PID) and a fresh one is launched,
    instead of the idempotent no-op. The post-restore restart uses it so the app
    reconnects to the restored/migrated DB (``already_running`` is always False).

    ``autorestart`` sets the generated supervisord config's per-program self-heal
    (True -> ``autorestart=unexpected``, the ``--autorestart`` default; False ->
    ``--no-autorestart``, a crashed program stays down until an explicit restart).
    It only takes effect on a genuine (re)launch, not the idempotent no-op.

    ``uid_override`` is threaded ONLY by ``cwcli init``'s own end-of-init auto-start
    (the same invocation the ``--uid`` flag was passed to), so its uid alignment
    matches the one init built the bench under. The ``cwcli start``/``axi start``
    commands never pass it and never persist it - a start with no override falls
    back to the host uid / the root-host default / the shared service uid exactly
    as before.

    ``restore_leftover`` restores a runtimes archive a failed ``cwcli scale`` left
    beside the bench; ``core.scale`` passes False when it relaunches the benches it
    has just restored itself.
    """
    warnings: list[Message] = []
    emit = on_event or _noop

    # 1. Resolve the project's containers (raises DOCKER / NOT_FOUND).
    emit(StartStepStart(phase="resolve", message="Resolving the instance containers"))
    containers = resolve_project_containers(project_name)
    emit(StartStepEnd(phase="resolve"))

    # 2. Start every stopped container (unconditional - start's whole job).
    emit(StartStepStart(phase="containers", message="Starting stopped containers"))
    warnings.extend(start_stopped_containers(project_name, containers))
    emit(StartStepEnd(phase="containers"))

    frappe_container = next(
        (c for c in containers if c.labels.get("com.docker.compose.service") == "frappe"),
        None,
    )
    if frappe_container is None:
        raise CwcliError(
            ErrorKind.NOT_FOUND,
            "frappe.not_found",
            f"No 'frappe' service found for project '{project_name}'.",
        )

    try:
        frappe_container.exec_run(["kill", "-CONT", "1"], user="root")
    except DockerException:
        pass

    # A container that exits right after it starts (a devcontainer-style compose
    # whose PID 1 is `bench start` crashing on boot) - or dies part-way through
    # this start (a uid remap that takes its PID 1 down) - is reported as what it
    # is, never as Docker's raw `409 ... is not running` traceback out of the next
    # exec, nor as a later step's misleading failure.
    _require_running(frappe_container, project_name)
    remapped: list[bool] = []
    try:
        return _start_bench(
            project_name,
            frappe_container,
            warnings,
            remapped,
            bench=bench,
            bench_path=bench_path,
            restart=restart,
            autorestart=autorestart,
            uid_override=uid_override,
            restore_leftover=restore_leftover,
            emit=emit,
        )
    except (APIError, CwcliError):
        _require_running(frappe_container, project_name, after_remap=any(remapped))
        raise


def _require_running(frappe_container, project_name: str, *, after_remap: bool = False) -> None:
    """Raise ``NOT_RUNNING`` ``frappe.exited`` unless the frappe container is running.

    ``after_remap``: this start remapped the ``frappe`` uid, which kills a PID 1 that
    runs as ``frappe``; the remap is complete, so starting again boots it remapped.
    """
    try:
        frappe_container.reload()
        running = frappe_container.status == "running"
    except NotFound:  # removed out from under this start
        running = False
    if running:
        return
    name = frappe_container.name
    state = (getattr(frappe_container, "attrs", None) or {}).get("State") or {}
    exit_code = state.get("ExitCode", "unknown")
    raise CwcliError(
        ErrorKind.NOT_RUNNING,
        "frappe.exited",
        f"The frappe container '{name}' exited (exit code {exit_code}); see 'docker logs {name}'.",
        hint=(
            f"This start remapped the container 'frappe' user, which ends a PID 1 running "
            f"as 'frappe'; run 'cwcli start {project_name}' again to boot it remapped."
            if after_remap
            else f"Fix the cause it logged, then run 'cwcli start {project_name}' again."
        ),
    )


def _start_bench(
    project_name: str,
    frappe_container,
    warnings: list[Message],
    remapped: list[bool],
    *,
    bench: str | None,
    bench_path: str | None,
    restart: bool,
    autorestart: bool,
    uid_override: int | None,
    restore_leftover: bool,
    emit: OnEvent,
) -> Result[StartOutcome]:
    """Steps 3-6 of :func:`start`, against a frappe container that is running."""
    # 3. Resolve which bench to run (--bench/--path, else single, else default).
    emit(StartStepStart(phase="bench", message="Resolving the bench"))
    resolved = resolvers.resolve_bench(project_name, bench, bench_path)
    if resolved is None:
        resolved_path = resolvers.DEFAULT_BENCH_PATH
        warnings.append(
            Message(
                "bench.default_used",
                f"No cached bench path found. Using default: {resolvers.DEFAULT_BENCH_PATH}",
            )
        )
    elif resolved.status is Status.NEEDS_CHOICE:
        return Result(status=Status.NEEDS_CHOICE, choice=resolved.choice)
    else:
        assert resolved.data is not None
        resolved_path = resolved.data
        warnings.extend(resolved.warnings)
    emit(StartStepEnd(phase="bench"))

    if any(char in resolved_path for char in _INVALID_CHARS):
        raise CwcliError(
            ErrorKind.USAGE,
            "bench_path.invalid_chars",
            f"Invalid bench path '{resolved_path}'. Paths cannot contain special shell characters.",
        )

    # A just-recreated container reverts `frappe` to the image uid (1000), but the
    # workspace on the bind mount is owned by the host uid it was built under. Re-
    # align `frappe` to the host uid and re-own only its mutable home state so the
    # supervisor writes its per-process logs to the host-owned bench dir and later
    # login-shell execs can refresh pyenv's shims. A no-op when the ids already match.
    # In shared mode a remap also re-owns the resolved bench dir, so a migrated
    # instance's workspace stays writable by the remapped user (the path is
    # resolved and validated above, so it is safe to pass into align's shell).
    emit(StartStepStart(phase="ownership", message="Aligning workspace ownership"))
    did_remap, remap_err = align_container_user_to_host(
        frappe_container, bench_paths=[resolved_path], uid_override=uid_override
    )
    remapped.append(did_remap)
    if remap_err:
        warnings.append(Message("start.uid_align_failed", remap_err))
    emit(StartStepEnd(phase="ownership", status="warning" if remap_err else "ok"))

    if restore_leftover:
        from .scale import restore_leftover_runtimes

        narrated: list[str] = []

        def narrate(event) -> None:
            if narrated:
                emit(StartStepEnd(phase="runtimes"))
            narrated.append(event.message)
            emit(StartStepStart(phase="runtimes", message=event.message))

        restore_leftover_runtimes(
            frappe_container, [resolved_path], narrate, warnings, uid_override=uid_override
        )
        if narrated:
            emit(StartStepEnd(phase="runtimes"))

    # Persistent credential bridge (opt-in): wire this instance in on every launch
    # - the same cheap per-launch fixup slot as the uid re-align above, so a
    # container recreation self-heals. Gated on the feature being enabled and
    # fully defensive (never raises, a no-op when disabled), so a stopped/absent
    # bridge daemon can never affect the start.
    from ..utils import cred_daemon

    cred_daemon.ensure_bridge(frappe_container, resolved_path, project_name)

    log_path = supervision.logs_dir(resolved_path)

    # 4. Idempotency: an already-running supervisord for THIS bench is a clean no-op
    #    - UNLESS restart=True, which terminates it first for a genuine relaunch.
    emit(StartStepStart(phase="supervisor", message="Checking the bench supervisor"))
    snapshot = supervision.discover_stack(frappe_container, resolved_path)
    if snapshot.supervisor_up:
        if not restart:
            idle_processes = _launched_processes(frappe_container, resolved_path, snapshot)
            idle_warnings = list(warnings)
            if "web" in {p.label for p in idle_processes}:
                idle_port = resolvers.resolve_web_ports(frappe_container, [resolved_path]).get(
                    resolved_path
                )
                if idle_port is not None:
                    port_warning = _no_host_port_warning(frappe_container, project_name, idle_port)
                    if port_warning is not None:
                        idle_warnings.append(port_warning)
            emit(StartStepEnd(phase="supervisor", status="already-running"))
            return Result(
                status=Status.OK,
                data=StartOutcome(
                    project=project_name,
                    container=frappe_container.name,
                    bench_path=resolved_path,
                    supervisor=supervision.SUPERVISOR,
                    log_path=log_path,
                    already_running=True,
                    processes=idle_processes,
                ),
                warnings=idle_warnings,
            )
        supervision.stop_supervisor(frappe_container, resolved_path)

    # 5. Launch supervisord over the Procfile, write the marker, discover the set.
    supervision.launch(frappe_container, resolved_path, autorestart=autorestart)
    supervision.write_marker(frappe_container, resolved_path)
    launched = supervision.discover_stack(frappe_container, resolved_path)
    processes = _launched_processes(frappe_container, resolved_path, launched)
    emit(StartStepEnd(phase="supervisor"))

    # 6. Block until the web server actually binds THIS BENCH's port before reporting
    #    running. supervisord reports its programs up a beat before `bench serve`
    #    binds the port, so returning immediately makes the tool's "running" claim
    #    race the web (a scripted `cwcli start && cwcli status` catches a transient
    #    `degraded`). Only wait when the Procfile actually defines a web program;
    #    a timeout degrades to a warning, never a failure (the stack IS launched).
    #
    #    The port is READ from the bench's own config (or, without webserver_port, its
    #    Procfile's web line), never assumed: this wait used to poll a hardcoded :8000,
    #    so `cwcli start <p> --bench 1` sat 60 seconds watching bench 0's port and then
    #    warned that a perfectly healthy bench had not started - then pointed the user
    #    at `cwcli status`, which confirmed the phantom fault by making the same
    #    mistake. With no resolvable port the wait is SKIPPED and `web_ready` stays
    #    None (its existing "not probed" value): spending the timeout on a guess is
    #    worse than saying nothing.
    web_ready: bool | None = None
    if "web" in {p.label for p in processes}:
        emit(StartStepStart(phase="web_ready", message="Waiting for the web server"))
        web_port = resolvers.resolve_web_ports(frappe_container, [resolved_path]).get(resolved_path)
        if web_port is None:
            warnings.append(
                Message(
                    "start.web_port_unknown",
                    "Dev services launched, but the bench's web port could not be "
                    "determined from its sites/common_site_config.json (webserver_port) or "
                    "its Procfile (the web line), so cwcli did not wait for it. Run "
                    f"'cwcli inspect {project_name}' to refresh, then check 'cwcli status'.",
                )
            )
        else:
            web_ready = supervision.wait_web_ready(frappe_container, port=web_port)
            if not web_ready:
                warnings.append(
                    Message(
                        "start.web_not_ready",
                        "Dev services launched, but the web server did not begin serving "
                        f"on :{web_port} in time. Check 'cwcli status' / 'cwcli logs'.",
                    )
                )
            port_warning = _no_host_port_warning(frappe_container, project_name, web_port)
            if port_warning is not None:
                warnings.append(port_warning)
        emit(
            StartStepEnd(
                phase="web_ready",
                status="ok" if web_ready is not False else "warning",
            )
        )

    # Steering 041: after a (re)start the container may sit on a new address; a site
    # whose database user is scoped to the old one is refused with a bare 500.
    from . import db_access

    refused = db_access.postflight(
        frappe_container,
        resolved_path,
        project=project_name,
        bench_flag=resolvers.bench_cli_flag(project_name, resolved_path),
    )
    if refused is not None:
        warnings.append(refused)
        sites = ", ".join(s["site"] for s in (refused.detail or {}).get("sites", []))
        emit(StartStepStart(phase="db_access", message=f"Database login refused for {sites}"))
        emit(StartStepEnd(phase="db_access", status="warning"))

    return Result(
        status=Status.OK,
        data=StartOutcome(
            project=project_name,
            container=frappe_container.name,
            bench_path=resolved_path,
            supervisor=supervision.SUPERVISOR,
            log_path=log_path,
            already_running=False,
            processes=processes,
            web_ready=web_ready,
        ),
        warnings=warnings,
    )


def _no_host_port_warning(frappe_container, project_name: str, web_port: int) -> Message | None:
    """An unmissable warning when this bench's web server has no live HOST
    publish - "running" must stop meaning "reachable". A bench whose container
    was created (or recreated) without its port mapping otherwise reports
    fully healthy here and is only ever discovered by a caller's HTTP request
    failing. Silent when a host port IS published; ``web_port`` is the bench's
    OWN container port, already resolved by the caller.
    """
    if resolvers.published_host_port(frappe_container, web_port) is not None:
        return None
    return Message(
        "start.no_host_port",
        f"'{project_name}' is running, but no host port is published for this bench's "
        f"web server (container port {web_port}) - it is not reachable from outside the "
        "container. Recreate the instance with 'cwcli init' to publish its ports.",
    )


def _launched_processes(frappe_container, bench_path, snapshot) -> list[ProcessLaunch]:
    """The launched set: every expected Procfile label, with its PID if already up.

    The launch is detached, so the just-started children may still be coming up;
    reporting the EXPECTED set (from the live Procfile) with whatever PIDs are
    already discovered gives an honest, complete outcome without blocking.
    """
    discovered = {p.label: p.pid for p in snapshot.processes}
    labels = supervision.expected_labels(frappe_container, bench_path) or list(discovered)
    ordered: list[str] = []
    for label in labels + list(discovered):
        if label not in ordered:
            ordered.append(label)
    return [ProcessLaunch(label=label, pid=discovered.get(label)) for label in ordered]
