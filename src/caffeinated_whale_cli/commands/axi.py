"""``cwcli axi`` - the agent-facing (AXI) surface over the shared logic core.

Each verb parses its flags, calls the SAME core function the human CLI calls,
serializes the returned DTO to TOON on stdout, and maps the result status (or a
raised :class:`CwcliError`) to an exit code (0 success, 1 error, 2 usage). It
adds no business logic and never prompts: a decision the core cannot resolve
from flags becomes a structured usage error on stdout, not an interactive
prompt.

``axi`` stdout is ALWAYS TOON, never JSON (JSON lives only on the human commands'
``--json`` flag). The shared emitters (:func:`emit_result`, :func:`emit_axi_error`,
:func:`emit_axi_choice_as_usage_error`, and the empty-state line) all emit valid
TOON - key:value ``error:``/``help:`` lines and proper ``name[N]:`` blocks, never
bare hardcoded lines - so success, error, needs-choice, and empty-state output
are uniformly TOON, and every later migrated verb inherits that. The spec pins
the error format as ``error: <message>`` (plus ``help: <hint>``); those two
diagnostics go through ``toon.kv``, which renders a plain message unquoted
(``error: <message>``, matching the spec) and only quotes it when it holds a
TOON-special character (``:`` ``"`` ``'`` ``,``, edge whitespace, a bare number)
- exactly what keeps a stray-colon message parseable. Progress/diagnostics go to
stderr; stdout carries only TOON.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

import click
import typer
from typer import core as _typer_core
from typer import rich_utils as _rich_utils

from ..core import app_deps as core_app_deps
from ..core import apps as core_apps
from ..core import backup as core_backup
from ..core import bench_ops as core_bench_ops
from ..core import config as core_config
from ..core import doctor as core_doctor
from ..core import init as core_init
from ..core import inspect as core_inspect
from ..core import label as core_label
from ..core import list as core_list
from ..core import logs as core_logs
from ..core import new_bench as core_new_bench
from ..core import new_site as core_new_site
from ..core import restart as core_restart
from ..core import rm as core_rm
from ..core import rm_bench as core_rm_bench
from ..core import rm_site as core_rm_site
from ..core import scale as core_scale
from ..core import site_secrets as core_site_secrets
from ..core import start as core_start
from ..core import status as core_status
from ..core import stop as core_stop
from ..core import unlock as core_unlock
from ..core import update as core_update
from ..core import url as core_url
from ..core import version as core_version
from ..core import where as core_where
from ..core.envelope import Choice, Message
from ..core.envelope import Status as CoreStatus
from ..core.errors import CwcliError, ErrorKind
from ..utils import agent_hooks, cache, toon

# --------------------------------------------------------------- parse-error -> TOON layer
#
# Typer/click reject an unknown flag / missing argument / missing required option
# BEFORE any verb body runs, so the TOON emitters below never see them: the default
# is a rich panel on STDERR with empty STDOUT, exit 2, and no list of the command's
# valid flags. On an agent surface that is an AXI section-6 violation (structured
# errors belong on stdout; unrecognized input must fail loud, list the valid flags,
# and let the agent self-correct in one turn). This group class closes that gap by
# rendering axi-surface parse failures as the same `error:`+`help:` TOON the core
# errors already use, while leaving the human CLI's rich rendering untouched.
#
# Typer >= ~0.17 VENDORS Click, so a TyperGroup then raises vendored
# ClickException/UsageError/Abort - a DIFFERENT class hierarchy from the
# separately-installed `click` package this module imports. `except click.X` then
# silently misses them, and a bare `cwcli` (Missing command) escapes uncaught to
# the top-level rich TRACEBACK instead of the intended usage error (exit 2). So we
# catch and type-test against BOTH flavors.
#
# Get the vendored bases from PUBLIC typer exports, never the private `typer._click`
# module: its layout is not API and shifts across releases (typer 0.27 dropped
# `Abort` from `typer._click.exceptions`, which crashed this import at module load).
# `typer.Abort` is the vendored Abort; `typer.BadParameter` subclasses the vendored
# `UsageError` -> `ClickException`, so its MRO yields those two bases by name. On
# Typer <= 0.16 (standalone click) these resolve to the same classes as `click.*`,
# and the sets below dedup - one code path, no version branch. Deliberately paired
# with the protocol-based `_is_argument`/`_is_option` param checks below, which
# vendored params also fail.
_typer_exc_bases: dict[str, type[BaseException]] = {
    cls.__name__: cls for cls in typer.BadParameter.__mro__ if issubclass(cls, BaseException)
}
_CLICK_EXCEPTIONS: tuple[type[click.ClickException], ...] = tuple(
    {click.ClickException, cast("type[click.ClickException]", _typer_exc_bases["ClickException"])}
)
_USAGE_ERRORS: tuple[type[click.UsageError], ...] = tuple(
    {click.UsageError, cast("type[click.UsageError]", _typer_exc_bases["UsageError"])}
)
_ABORTS: tuple[type[click.exceptions.Abort], ...] = tuple(
    {click.exceptions.Abort, cast("type[click.exceptions.Abort]", typer.Abort)}
)


def _usage_error_message(error: click.UsageError) -> str:
    """The click message, minus typer's noisy empty-envvar suffix."""
    return error.format_message().replace(" (env var: 'None')", "")


def _param_metavar(param, ctx) -> str:
    try:
        return str(param.make_metavar(ctx))
    except TypeError:  # click < 8.2 signature
        return str(param.make_metavar())
    except Exception:  # pragma: no cover - defensive
        return str(param.name).upper()


def _is_group(command) -> bool:
    """Recognize groups across Click and Typer's newer vendored Click."""
    return callable(getattr(command, "list_commands", None))


def _is_argument(param) -> bool:
    return getattr(param, "param_type_name", None) == "argument"


def _is_option(param) -> bool:
    return getattr(param, "param_type_name", None) == "option"


_CODE_SPAN_RE = re.compile(r"(`+)(.+?)\1")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")


def _strip_prose_markup(text: str) -> str:
    """Strip markdown/RST code-span (single `` `code` `` or double ``` ``code`` ```
    backticks - both appear across these docstrings) and markdown bold
    delimiters Rich rendered as plain styled text, so a TOON reader sees the
    words without literal backtick/asterisk punctuation Rich never showed."""
    return _BOLD_RE.sub(r"\1", _CODE_SPAN_RE.sub(r"\2", text))


def _split_bullet_items(block: str) -> list[str]:
    """Split a `- ` bullet-list block into one entry per item, folding each
    continuation line into the item it wraps rather than joining the whole list
    into a single run-on paragraph."""
    items: list[list[str]] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("- "):
            items.append([line[2:]])
        else:
            items[-1].append(line)
    return [" ".join(item) for item in items]


def _help_paragraphs(text: str | None) -> list[str]:
    """Collapse Click help prose into TOON-safe, unpadded paragraph values.

    A block whose FIRST line is a `- ` bullet is a list, split into one entry
    per item instead of joined into a run-on paragraph (matching the separate
    bullets Rich used to render) - checking only the first line, not any line,
    keeps a prose paragraph that merely word-wraps onto a "- ..." continuation
    (e.g. "... has no rollback\\n    - a patch that fails partway...") from being
    misread as a list.
    """
    if not text:
        return []
    paragraphs: list[str] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        if not block.strip():
            continue
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if lines and lines[0].startswith("- "):
            paragraphs.extend(_split_bullet_items(block))
        else:
            paragraphs.append(" ".join(block.split()))
    return [_strip_prose_markup(paragraph) for paragraph in paragraphs]


def _param_required(param: Any) -> bool:
    """Return Click's requirement plus the few runtime-enforced REQUIRED flags."""
    help_text = getattr(param, "help", "") or ""
    return bool(param.required or "REQUIRED" in help_text)


def _value_shape(param: Any, ctx: click.Context) -> str:
    """Describe the value shape without Rich's angle-bracket decoration."""
    if _is_option(param) and param.is_flag:
        return "boolean"
    type_name = getattr(param.type, "name", None)
    shape = str(type_name or _param_metavar(param, ctx)).strip().lower().replace("_", "-")
    if param.nargs == -1 or (_is_option(param) and param.multiple):
        shape = shape.removesuffix("...") + "..."
    return shape


def _option_name(option: Any) -> str:
    return "/".join([*option.opts, *option.secondary_opts])


def _option_default(option: Any, ctx: click.Context):
    """Expose meaningful defaults without evaluating dynamic callbacks."""
    if option.name == "help" or option.show_default is False:
        return None
    default = option.get_default(ctx, call=False)
    if callable(default):
        return "dynamic"
    if isinstance(default, tuple):
        return list(default)
    return default


def _argument_name(argument: Any) -> str:
    """Resolve an explicit metavar over the raw param name, so the usage line,
    the examples, and the arguments table all name one parameter the same way."""
    explicit = getattr(argument, "metavar", None)
    return str(explicit) if explicit else (argument.name or "arg").replace("_", "-")


def _argument_placeholder(argument: Any) -> str:
    suffix = "..." if argument.nargs == -1 else ""
    value = f"<{_argument_name(argument)}>{suffix}"
    return value if argument.required else f"[{value}]"


def _option_placeholder(option: Any, ctx: click.Context) -> str:
    value = str(option.opts[0])
    if not option.is_flag:
        value += f" <{_value_shape(option, ctx).removesuffix('...')}>"
        if option.multiple:
            value += "..."
    return value


def _help_usage(command: click.Command, ctx: click.Context) -> str:
    parts = [ctx.command_path]
    if _is_group(command):
        parts.extend(["[command]", "[args]", "[flags]"])
    else:
        arguments = [cast(Any, param) for param in command.params if _is_argument(param)]
        options = [cast(Any, param) for param in command.params if _is_option(param)]
        parts.extend(_argument_placeholder(argument) for argument in arguments)
        parts.extend(
            _option_placeholder(option, ctx)
            for option in options
            if option.name != "help" and _param_required(option)
        )
        if any(option.name == "help" or not _param_required(option) for option in options):
            parts.append("[flags]")
    return " ".join(parts)


def _help_examples(command: click.Command, ctx: click.Context) -> list[str]:
    """Generate concise examples from the same parameters used by the parser."""
    if _is_group(command):
        return [ctx.command_path, f"{ctx.command_path} <command> --help"]

    arguments = [cast(Any, param) for param in command.params if _is_argument(param)]
    options = [cast(Any, param) for param in command.params if _is_option(param)]
    base_parts = [ctx.command_path]
    base_parts.extend(_argument_placeholder(argument) for argument in arguments)
    base_parts.extend(
        _option_placeholder(option, ctx)
        for option in options
        if option.name != "help" and _param_required(option)
    )
    base = " ".join(base_parts)
    if command.name == "label":
        by_flag = {flag: option for option in options for flag in option.opts}
        return [
            f"{base} {_option_placeholder(by_flag['--set'], ctx)}",
            f"{base} {_option_placeholder(by_flag['--clear'], ctx)}",
        ]
    if command.name == "init":
        prefix = 'CWCLI_ADMIN_PASSWORD="<password>"'
        return [f"{prefix} {base}", f"{prefix} {base} --no-start"]
    if command.name == "scale":
        # `--yes` is enforced at RUNTIME only when expansion is actually needed
        # (core/scale.py's `confirm_scale`), so it cannot carry the literal
        # REQUIRED token in its help text without lying about the idempotent
        # no-op case, which genuinely needs no consent - unlike `label`/`init`
        # above, `_param_required` never puts it in `base`. Both examples show
        # it anyway because both demonstrate the operation `scale` exists to
        # perform (actually widening the range), which always needs consent.
        by_flag = {flag: option for option in options for flag in option.opts}
        yes = _option_placeholder(by_flag["--yes"], ctx)
        to = _option_placeholder(by_flag["--to"], ctx)
        return [f"{base} {yes}", f"{base} {to} {yes}"]
    if command.name == "rm":
        # `--volumes` is the default (`default: true`), so the first-declared
        # non-required option is the MORE destructive half of the pair; the flag
        # worth showing on the repo's most destructive verb is the one that
        # preserves data, not the one that spells out what deletion already does.
        by_flag = {flag: option for option in options for flag in option.opts}
        no_volumes = by_flag["--volumes"].secondary_opts[0]
        return [base, f"{base} {no_volumes}"]
    examples = [base]
    optional = next(
        (option for option in options if option.name != "help" and not _param_required(option)),
        None,
    )
    if optional is not None:
        # No optional flag beyond --help: a second example would just spell out
        # `--help`, which an agent already knows exists and teaches nothing.
        examples.append(f"{base} {_option_placeholder(optional, ctx)}")
    return examples


def _render_help_as_toon(command: click.Command, ctx: click.Context) -> str:
    """Render one command's complete reference as compact TOON."""
    lines = [toon.kv("usage", _help_usage(command, ctx), force_quote=True)]

    paragraphs = _help_paragraphs(command.help)
    description = paragraphs[0] if paragraphs else ""
    lines.append(toon.kv("description", description, force_quote=True))

    if _is_group(command):
        names = cast(Any, command).list_commands(ctx)
        rows = []
        for name in names:
            child = cast(Any, command).get_command(ctx, name)
            # Click's default limit=45 cut every one of these mid-clause, dropping
            # load-bearing words like READ-ONLY and ONE named site (+705 bytes at
            # limit=100 removes all truncation on the root listing; still far
            # below the old boxed help's size).
            description = child.get_short_help_str(limit=100) if child is not None else ""
            rows.append(
                {"name": name, "description": _strip_prose_markup(" ".join(description.split()))}
            )
        lines.append(
            toon.table(
                "commands",
                rows,
                ["name", "description"],
                force_quote_fields={"description"},
            )
        )

    arguments = [cast(Any, param) for param in command.params if _is_argument(param)]
    if arguments:
        lines.append(
            toon.table(
                "arguments",
                [
                    {
                        "name": _argument_name(argument),
                        "value": _value_shape(argument, ctx),
                        "required": _param_required(argument),
                        "description": " ".join((getattr(argument, "help", "") or "").split()),
                    }
                    for argument in arguments
                ],
                ["name", "value", "required", "description"],
                force_quote_fields={"description"},
            )
        )

    options = [
        cast(Any, param)
        for param in command.get_params(ctx)
        if _is_option(param) and not getattr(param, "hidden", False)
    ]
    lines.append(
        toon.table(
            "flags",
            [
                {
                    "name": _option_name(option),
                    "value": _value_shape(option, ctx),
                    "required": _param_required(option),
                    "default": _option_default(option, ctx),
                    "description": " ".join((option.help or "").split()),
                }
                for option in options
            ],
            ["name", "value", "required", "default", "description"],
            force_quote_fields={"name", "description"},
        )
    )

    lines.append(toon.encode({"examples": _help_examples(command, ctx)}))

    notes = [*paragraphs[1:], *_help_paragraphs(command.epilog)]
    if notes:
        lines.append(
            toon.table(
                "notes",
                [{"text": note} for note in notes],
                ["text"],
                force_quote_fields={"text"},
            )
        )

    return "\n".join(lines)


def _usage_help_lines(error: click.UsageError) -> list[str]:
    """A one-line ``usage:`` string naming the command's arguments and valid flags,
    so an agent can self-correct in a single turn. An unknown-subcommand error
    (click's ``No such command 'x'.``, raised with the PARENT group's ctx) also
    gets a second line naming every valid subcommand - without it, the agent's
    only recourse was a separate `--help` round trip to discover the typo."""
    ctx = getattr(error, "ctx", None)
    if ctx is None:  # pragma: no cover - axi usage errors always carry a ctx
        return []
    args: list[str] = []
    opts: list[str] = []
    for param in ctx.command.get_params(ctx):
        if _is_argument(param):
            args.append(_param_metavar(param, ctx))
        elif _is_option(param):
            opts.append("[" + "/".join(param.opts + param.secondary_opts) + "]")
    lines = ["usage: " + " ".join([ctx.command_path, *args, *opts])]
    if _is_group(ctx.command) and _usage_error_message(error).startswith("No such command"):
        names = cast(Any, ctx.command).list_commands(ctx)
        lines.append("valid subcommands: " + ", ".join(names))
    return lines


def emit_usage_error_as_toon(error: click.UsageError) -> None:
    """Render a click parse failure as TOON on STDOUT: an ``error:`` line plus a
    ``help:`` usage line naming the command's valid flags.

    Mirrors :func:`emit_axi_error`'s stdout purity, so the axi surface stays
    uniformly TOON even when Typer's own parser rejects the input.
    """
    typer.echo(toon.kv("error", _usage_error_message(error)))
    lines = _usage_help_lines(error)
    if lines:
        typer.echo(toon.block("help", lines))


def _ctx_under_axi(ctx) -> bool:
    """True when the failing command lives on the axi surface - mounted under the
    human CLI (``cwcli axi ...``) or invoked as the axi app directly (tests)."""
    while ctx is not None:
        if isinstance(ctx.command, AxiToonGroup):
            return True
        ctx = ctx.parent
    return False


class ToonGroup(_typer_core.TyperGroup):
    """A Typer group that renders axi-surface parse failures as TOON on stdout.

    It reproduces Typer's own standalone exit handling (calling ``super().main``
    with ``standalone_mode=False`` and re-driving the exits) but intercepts the
    ``ClickException`` branch: an axi-surface :class:`click.UsageError` becomes an
    ``error:``+``help:`` TOON document on stdout (exit 2 preserved), while every
    non-axi error keeps Typer's default rich rendering on stderr.
    """

    def main(
        self,
        args=None,
        prog_name=None,
        complete_var=None,
        standalone_mode: bool = True,
        windows_expand_args: bool = True,
        **extra,
    ):
        try:
            rv = super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=False,
                windows_expand_args=windows_expand_args,
                **extra,
            )
        except _CLICK_EXCEPTIONS as error:
            if not standalone_mode:
                raise
            if isinstance(error, _USAGE_ERRORS) and _ctx_under_axi(getattr(error, "ctx", None)):
                emit_usage_error_as_toon(error)
            elif self.rich_markup_mode is not None:
                _rich_utils.rich_format_error(error)
            else:
                error.show()
            sys.exit(error.exit_code)
        except _ABORTS:
            if not standalone_mode:
                raise
            if self.rich_markup_mode is not None:
                _rich_utils.rich_abort_error()
            else:
                typer.echo("Aborted!", err=True)
            sys.exit(1)
        if not standalone_mode:
            return rv
        # A subcommand that raised typer.Exit(n) surfaces here as rv=n; a plain
        # return surfaces as None (a clean exit 0), matching standalone Typer.
        sys.exit(rv if isinstance(rv, int) else 0)


class AxiToonCommand(_typer_core.TyperCommand):
    """A leaf command whose ``--help`` is the same TOON as the axi data surface."""

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        formatter.write(_render_help_as_toon(self, ctx))


class AxiToonGroup(ToonGroup):
    """An axi group marker that also replaces Rich help with TOON."""

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        formatter.write(_render_help_as_toon(self, ctx))


class AxiTyper(typer.Typer):
    """Typer registry whose current and future leaf commands inherit TOON help."""

    def __init__(self, *args, **kwargs):
        if kwargs.get("cls") is None:
            kwargs["cls"] = AxiToonGroup
        super().__init__(*args, **kwargs)

    def command(self, *args, **kwargs):
        if kwargs.get("cls") is None:
            kwargs["cls"] = AxiToonCommand
        return super().command(*args, **kwargs)


app = AxiTyper(
    cls=AxiToonGroup,
    help="Agent-facing surface: structured TOON output on stdout, no interactive prompts.",
)

_DESCRIPTION = "Manage Frappe and ERPNext Docker instances - structured and non-interactive."


# --------------------------------------------------------------------------- shared helpers


def exit_for(kind: ErrorKind) -> int:
    """Map an error kind to a process exit code (USAGE -> 2, everything else -> 1)."""
    return 2 if kind is ErrorKind.USAGE else 1


def emit_result(data, *, warnings=None) -> None:
    """Emit a single DTO as TOON, folding in any warnings. A plain dict (a verb whose
    answer is assembled from several core calls) is encoded as it is."""
    body = data if isinstance(data, dict) else asdict(data)
    typer.echo(toon.encode(body, warnings=warnings or []))


def emit_axi_error(error: CwcliError) -> None:
    """Render a typed error as TOON: an ``error:`` line plus an optional ``help:`` line.

    Both go through ``toon.kv`` so a plain message stays ``error: <message>`` (the
    spec format) while a message carrying a TOON-special character is quoted, so
    the line stays parseable rather than being mis-split by a strict TOON reader.
    """
    typer.echo(toon.kv("error", error.message))
    if error.hint:
        typer.echo(toon.kv("help", error.hint))
    # Surface any captured command output (e.g. supervisor.install_failed's pip
    # output) as its own TOON block so the agent sees the real cause, not just the
    # message. A no-op when the error carried none.
    output = (error.detail or {}).get("output")
    if output:
        tail = str(output).strip().splitlines()[-15:]
        if tail:
            typer.echo(toon.block("output", tail))


def _choice_error_message(choice: Choice) -> str:
    if choice.kind == "confirm_required_apps":
        return "app.required_apps_missing: " + choice.prompt.split(" Fetch and install")[0]
    if choice.kind == "select_app_source":
        return "app.required_app_source_ambiguous: " + choice.prompt
    if choice.kind == "select_bench":
        return "multiple benches; pass --bench <index|label>"
    if choice.kind == "select_process":
        return "unknown or ambiguous process; pass --process <label>"
    if choice.kind == "confirm_start":
        # A statement, never the raw prompt: the prompt is phrased as an
        # interactive question ("... Start it?"), but this surface never prompts,
        # so a trailing "?" reads as a question nobody will answer. The actionable
        # remedy rides the `help:` line below.
        return "the project's Frappe container is not running"
    if choice.kind == "confirm_reuse_bench":
        # `axi init` only. The bench directory already exists and neither
        # --reuse-bench nor --no-reuse-bench was passed, so the agent must say
        # what to do; the flag names ride the `help:` line below.
        path = (choice.options or [{}])[0].get("label") or "the target bench"
        return f"bench '{path}' already exists; pass --reuse-bench or --no-reuse-bench"
    if choice.kind == "confirm_scale":
        # `axi scale` only. Expanding the port range recreates the frappe
        # container, restarting every serving bench; the agent must consent. The
        # --yes flag rides the `help:` line below.
        return "expanding the port range restarts every serving bench in the instance"
    if choice.kind == "confirm_drop_site":
        # `axi rm-site` only. Dropping a site deletes its database and files;
        # the agent must consent. The --yes flag rides the `help:` line below.
        return "dropping this site permanently deletes its database and files"
    if choice.kind == "confirm_remove_bench":
        # `axi rm-bench` only. Removing a bench drops every site on it (their
        # databases and files) and deletes the bench directory; the agent must
        # consent. The --yes flag rides the `help:` line below.
        return "removing this bench drops every site on it and deletes its directory"
    if choice.kind in ("confirm_truncate_logs", "confirm_prune_logs", "confirm_vacuum_journal"):
        # `axi storage` only. The prompt names what is deleted; --yes rides `help:`.
        return choice.prompt
    return f"a decision is required: {choice.prompt}"


_AXI_WITH_DEPS_HELP = (
    "Also fetch and install the apps this one requires (required_apps), dependencies "
    "first. Without it a missing required app is exit 2 naming this flag. There is no "
    "Frappe-range override here; the human verb has it."
)
_AXI_DEP_SOURCE_HELP = (
    "APP=URL: which of the apps catalog's repositories named APP to fetch a required app "
    "from, when it holds several; a repository not in the catalog is refused. Repeatable."
)


def _axi_dep_sources(values: list[str] | None) -> dict[str, str] | None:
    """``--dep-source app=url`` values; a malformed one is a TOON usage error, exit 2."""
    found: dict[str, str] = {}
    # A direct call leaves Typer's default object here: "not given".
    for value in values if isinstance(values, list) else []:
        app_name, sep, url = str(value).partition("=")
        if not sep or not app_name.strip() or not url.strip():
            typer.echo(toon.kv("error", f"--dep-source takes APP=URL, got '{value}'"))
            raise typer.Exit(2)
        found[app_name.strip()] = url.strip()
    return found or None


def emit_axi_choice_as_usage_error(choice: Choice) -> None:
    """Render a needs-choice as a TOON usage error naming the flag the agent must pass.

    The available benches are emitted as a proper ``options[N]:`` TOON block (not
    bare indented lines), so the whole document stays uniformly TOON-parseable.
    """
    typer.echo(toon.kv("error", _choice_error_message(choice)))
    if choice.kind == "select_bench":
        options = [f"[{o['value']}] {o['label']}" for o in choice.options or []]
        typer.echo(toon.block("options", options))
        typer.echo(toon.kv("help", "re-run with --bench <index|label>"))
    elif choice.kind == "select_process":
        options = [o["label"] for o in choice.options or []]
        typer.echo(toon.block("options", options))
        typer.echo(toon.kv("help", "re-run with --process <label>"))
    elif choice.kind == "confirm_start":
        typer.echo(toon.kv("help", "start it first with 'cwcli start <project>'"))
    elif choice.kind == "confirm_scale":
        typer.echo(toon.kv("help", "re-run with --yes to accept the whole-instance restart"))
    elif choice.kind == "confirm_drop_site":
        typer.echo(toon.kv("help", "re-run with --yes to consent to permanently dropping it"))
    elif choice.kind == "confirm_remove_bench":
        typer.echo(toon.kv("help", "re-run with --yes to consent to permanently removing it"))
    elif choice.kind in ("confirm_truncate_logs", "confirm_prune_logs", "confirm_vacuum_journal"):
        typer.echo(toon.kv("help", "re-run with --yes to consent"))
    elif choice.kind == "confirm_reuse_bench":
        typer.echo(
            toon.kv(
                "help",
                "re-run with --reuse-bench to reuse it, or --no-reuse-bench and a "
                "different --bench name to create a fresh bench",
            )
        )
    elif choice.kind == "confirm_required_apps":
        rows = [
            {k: o.get(k, "") for k in ("order", "app", "action", "required_by", "source", "ref")}
            for o in choice.options or []
        ]
        typer.echo(toon.encode({"plan": rows}))
        typer.echo(toon.kv("help", "re-run with --with-deps to fetch and install them first"))
    elif choice.kind == "select_app_source":
        options = [f"{o['value']} ({o['label']})" for o in choice.options or []]
        typer.echo(toon.block("options", options))
        app_name = (choice.options or [{}])[0].get("app", "<app>")
        typer.echo(toon.kv("help", f"re-run with --dep-source {app_name}=<url>"))


def _collapse_home(path: str) -> str:
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~" + path[len(home) :]
    return path


def _bin_path() -> str:
    """Absolute path of the current executable, with the home dir collapsed to ``~``."""
    raw = sys.argv[0] or "cwcli"
    try:
        resolved = str(Path(raw).resolve())
    except OSError:  # pragma: no cover - resolve is robust in practice
        resolved = raw
    return _collapse_home(resolved)


def _instance_rows(instances) -> list[dict]:
    """DTO -> flat TOON-table rows (ports space-joined into a single scalar cell)."""
    return [
        {
            "projectName": i.project_name,
            "status": i.status,
            "ports": " ".join(i.ports) if i.ports else "N/A",
        }
        for i in instances
    ]


def _instances_toon(instances) -> str:
    """The ``instances`` TOON block, or a definitive empty-state line."""
    if instances:
        return toon.table(
            "instances", _instance_rows(instances), ["projectName", "status", "ports"]
        )
    return toon.kv("instances", "0 Frappe instances found")


# ------------------------------------------------------------------------------------ home


@app.callback(invoke_without_command=True)
def home(ctx: typer.Context) -> None:
    """Content-first home: identify the tool, show live instances, suggest next steps."""
    if ctx.invoked_subcommand is not None:
        return

    try:
        instances = core_list.list_instances().data
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    assert instances is not None

    lines = [
        toon.kv("bin", _bin_path()),
        toon.kv("description", _DESCRIPTION),
        _instances_toon(instances),
        toon.block(
            "help",
            [
                "Run `cwcli axi backup <project> --site <site>` to back up a site's database",
                "Run `cwcli axi ls` to list instances",
                "Run `cwcli axi where <term>` to search cached apps and sites",
                # The verb that answers every other verb's `--bench`. A discovery
                # verb an agent cannot discover would be half a fix.
                "Run `cwcli axi benches <project>` to list a project's benches for `--bench`",
                # This block is a curated FEW next steps, not the surface: the
                # home is the per-session hook payload, so it stays small. That
                # leaves the other verbs (start/status/restart/stop/label/apps/
                # self-update) unreachable without a route to them - this is it.
                "Run `cwcli axi --help` to see every verb",
            ],
        ),
    ]
    typer.echo("\n".join(lines))
    raise typer.Exit(0)


# -------------------------------------------------------------------------------------- ls


@app.command("ls")
def axi_ls() -> None:
    """List all Frappe/ERPNext instances; emit them as TOON."""
    try:
        instances = core_list.list_instances().data
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    assert instances is not None

    typer.echo(_instances_toon(instances))
    raise typer.Exit(0)


# ----------------------------------------------------------------------------------- where


@app.command("where")
def axi_where(
    search: str = typer.Argument(..., help="Match against cached app or site names."),
    apps_only: bool = typer.Option(False, "--apps", "-a", help="Search only for apps."),
    sites_only: bool = typer.Option(False, "--sites", "-s", help="Search only for sites."),
    installed_only: bool = typer.Option(
        False, "--installed", "-i", help="Show only installed apps (app search only)."
    ),
    no_verify: bool = typer.Option(
        False, "--no-verify", help="Skip the live check that each match's instance still exists."
    ),
) -> None:
    """Search cached instances for apps/sites matching a string; emit matches as TOON.

    Results come from the cache, which outlives the instances it describes. Every
    row carries ``project_state``: ``present`` (the instance was confirmed live
    just now), ``absent`` (it is cached but gone), or ``unverified`` (the check
    did not run). ``verified`` on the document says whether the live check
    answered at all - an unreachable Docker daemon degrades to ``unverified``
    rather than vouching. Do not act on an ``absent`` or ``unverified`` row
    without confirming with ``cwcli axi ls``.
    """
    try:
        result = core_where.where(
            search,
            apps_only=apps_only,
            sites_only=sites_only,
            installed_only=installed_only,
            verify=not no_verify,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    assert result.data is not None
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0)


# ---------------------------------------------------------------------------------- backup


@app.command("backup")
def axi_backup(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Option(
        None, "--site", "-s", help="Site to back up (default: the default site)."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    with_files: bool = typer.Option(
        False, "--with-files", help="Include public and private files."
    ),
) -> None:
    """Back up a site's database (and optionally files); emit the outcome as TOON."""
    try:
        result = core_backup.backup(project, site=site, bench=bench, with_files=with_files)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a BackupOutcome
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.status in (CoreStatus.OK, CoreStatus.WARNING) else 1)


# ---------------------------------------------------------------------------------- unlock


@app.command("unlock")
def axi_unlock(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Option(
        None, "--site", "-s", help="Site to unlock (default: the default site)."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Remove a site's locks folder; emit the outcome as TOON.

    The removed paths are emitted as a structured ``removed`` list. A site that was
    not locked is a clean success (``already_unlocked: true``), not an error. A
    stopped container and a multi-bench project with no ``--bench`` are usage
    errors, exactly as ``axi backup`` reports them.
    """
    try:
        result = core_unlock.unlock(project, site=site, bench=bench)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries an UnlockOutcome
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.status in (CoreStatus.OK, CoreStatus.WARNING) else 1)


# ------------------------------------------------------------------------------ new-site


_DETACH_HELP = (
    "Start it as a durable job and return its id at once instead of blocking; follow "
    "it with `cwcli axi jobs show <id>`. It also shows on the web UI's Jobs page."
)
_REQUEST_ID_HELP = (
    "With --detach: a caller's id for this operation. Repeating the call with the same "
    "id returns the job it already started (reused: true) instead of starting another."
)


def _start_job(
    verb: str,
    target: dict,
    args: dict,
    *,
    request_id: str | None,
    consent: bool = False,
    secret_values: dict | None = None,
):
    """Hand the operation to cwcli's durable job system and report the job; never returns."""
    from .. import jobs as job_store

    try:
        record, reused = job_store.start_detached(
            verb,
            {k: v for k, v in target.items() if v is not None},
            args,
            request_id=request_id,
            consent=consent,
            secret_values={k: v for k, v in (secret_values or {}).items() if v},
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    typer.echo(
        toon.encode(
            {
                "job": record["id"],
                "verb": record.get("verb"),
                "state": record.get("state"),
                "reused": reused,
                "request_id": request_id,
            }
        )
    )
    typer.echo(toon.block("help", [f"Run `cwcli axi jobs show {record['id']}` to follow it"]))
    raise typer.Exit(0)


def _refuse_request_id_without_detach(request_id: str | None, detach: bool) -> None:
    if isinstance(request_id, str) and detach is not True:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "job.request_id_needs_detach",
                "--request-id names a detached job; it needs --detach.",
                hint="add --detach, or drop --request-id",
            )
        )
        raise typer.Exit(2)


@app.command("new-site")
def axi_new_site(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Argument(..., help="The new site's name, e.g. shop.localhost."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    apps: list[str] = typer.Option(
        None, "--app", help="An app already on the bench to install (repeatable)."
    ),
    with_deps: bool = typer.Option(False, "--with-deps", help=_AXI_WITH_DEPS_HELP),
    dep_source: list[str] = typer.Option(None, "--dep-source", help=_AXI_DEP_SOURCE_HELP),
    default: bool = typer.Option(False, "--default", help="Make it the bench's default site."),
    dev_mode: bool = typer.Option(False, "--dev-mode", help="Turn developer mode on for it."),
    admin_password: str = typer.Option(
        None,
        "--admin-password",
        help="Administrator password; prefer the CWCLI_ADMIN_PASSWORD env var.",
    ),
    db_root_password: str = typer.Option(
        None,
        "--db-root-password",
        help="The instance's EXISTING MariaDB root password (checked before any work; it does not set a new one); default: the one saved at init, else 123.",
    ),
    generate_admin_password: bool = typer.Option(
        False,
        "--generate-admin-password",
        help="cwcli makes the Administrator password and keeps it sealed on this machine "
        "(never printed); an Admin reads it on the web UI's site page.",
    ),
    seal_to: str = typer.Option(
        None,
        "--seal-to",
        help="Also return the generated Administrator password sealed to this RSA public key "
        "(base64url DER SubjectPublicKeyInfo, 3072 or 4096 bits) as admin_password_sealed; "
        "needs --generate-admin-password. The password itself is still never printed.",
    ),
    detach: bool = typer.Option(False, "--detach", help=_DETACH_HELP),
    request_id: str = typer.Option(None, "--request-id", help=_REQUEST_ID_HELP),
) -> None:
    """Create a site on an existing bench; emit the report as TOON.

    The Administrator password comes from CWCLI_ADMIN_PASSWORD or --admin-password
    (the flag wins); omitting both is a usage error. A stopped instance and an
    ambiguous multi-bench project are usage errors, as for `axi backup`.

    `--generate-admin-password` is for a caller that must never hold the password
    (one whose command lines are logged): cwcli makes a strong one, gives it to
    `bench new-site` through the environment, and keeps it sealed on this machine
    instead of printing it (`admin_password_kept: true`); an Admin reads it on the
    web UI's site page. It cannot be combined with a given password.

    `--seal-to <key>` also returns that password as `admin_password_sealed`, sealed
    with RSA-OAEP-SHA256 to the caller's public key (base64url DER
    SubjectPublicKeyInfo, RSA-3072 or RSA-4096), so only the key's holder can read it;
    the key is checked before any job or site exists.

    `--detach` starts the creation as a durable job and returns its id at once
    (`job`, `state`, `reused`); `cwcli axi jobs show <id>` follows it. With
    `--request-id`, repeating the call returns the job it already started.
    """
    import os as _os
    import secrets as _secrets

    _refuse_request_id_without_detach(request_id, detach)
    given = admin_password or _os.environ.get("CWCLI_ADMIN_PASSWORD")
    if not isinstance(seal_to, str):  # a direct call (tests) leaves Typer's default object
        seal_to = None
    if seal_to is not None:
        try:
            if not generate_admin_password or given:
                raise core_new_site.seal_needs_generated()
            core_site_secrets.check_seal_key(seal_to)
        except CwcliError as error:
            emit_axi_error(error)
            raise typer.Exit(exit_for(error.kind)) from None
    if generate_admin_password and given:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "new_site.admin_password_conflict",
                "--generate-admin-password cannot be combined with a given password.",
                hint="drop --admin-password and unset CWCLI_ADMIN_PASSWORD, or drop "
                "--generate-admin-password",
            )
        )
        raise typer.Exit(2)
    password = _secrets.token_urlsafe(18) if generate_admin_password else given
    if not password:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "new_site.admin_password_required",
                "An Administrator password is required.",
                hint="Set CWCLI_ADMIN_PASSWORD (recommended), pass --admin-password, or "
                "pass --generate-admin-password.",
            )
        )
        raise typer.Exit(2)
    db_root = db_root_password or _os.environ.get("CWCLI_DB_ROOT_PASSWORD")
    if detach is True:  # a direct call (tests) leaves Typer's default object here
        _start_job(
            "new-site",
            {"project": project, "site": site, "bench": bench},
            {
                "apps": list(apps or []),
                "default": default,
                "developer_mode": dev_mode,
                "with_deps": with_deps is True,
                "dep_sources": _axi_dep_sources(dep_source),
                "remember_generated_admin": generate_admin_password,
                # The arg name avoids the words the secret-free spec refuses; the key is public.
                **({"seal_generated_admin_to": seal_to} if seal_to is not None else {}),
            },
            request_id=request_id,
            secret_values={"admin_password": password, "db_root_password": db_root},
        )
    try:
        result = core_new_site.new_site(
            project,
            site=site,
            admin_password=password,
            bench=bench,
            apps=list(apps or []),
            with_deps=with_deps is True,
            dep_sources=_axi_dep_sources(dep_source),
            default=default,
            developer_mode=dev_mode,
            db_root_password=db_root,
            keep_admin_password=generate_admin_password,
            seal_to=seal_to,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)
    assert result.data is not None
    from ..utils import cache as _cache

    _cache.recache_project(project, bench_path=result.data.bench_path, warnings=[])
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.data.ok else 1)


# ----------------------------------------------------------------------------- new-bench


@app.command("new-bench")
def axi_new_bench(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    name: str = typer.Argument(..., help="The new bench's folder name."),
    site: str = typer.Option(
        None, "--site", help="The bench's first site (default: <name>.localhost)."
    ),
    version: str = typer.Option(
        "16", "--version", help="Frappe version: a major (16) or a tag (16.3.0)."
    ),
    frappe_branch: str = typer.Option(
        None, "--frappe-branch", help="A raw Frappe git ref instead of --version."
    ),
    frappe_url: str = typer.Option(None, "--frappe-url", help="A Frappe fork to build from."),
    erpnext: bool = typer.Option(False, "--erpnext", help="Install ERPNext on the first site."),
    apps: list[str] = typer.Option(
        None, "--app", help="An extra app (git URL or name) to fetch and install (repeatable)."
    ),
    with_deps: bool = typer.Option(False, "--with-deps", help=_AXI_WITH_DEPS_HELP),
    dep_source: list[str] = typer.Option(None, "--dep-source", help=_AXI_DEP_SOURCE_HELP),
    admin_password: str = typer.Option(
        None, "--admin-password", help="Administrator password; prefer CWCLI_ADMIN_PASSWORD."
    ),
    db_root_password: str = typer.Option(
        None,
        "--db-root-password",
        help="The instance's EXISTING MariaDB root password (checked before any work; it does not set a new one); default: the one saved at init, else 123.",
    ),
) -> None:
    """Add a bench to a running instance; emit the report as TOON.

    The same provisioning as init's bench 0 (bench init for the version or fork,
    configs, first site, optional ERPNext), then the bench's supervisor and any
    extra apps. Blocks for the whole run.
    """
    import os as _os

    from ..utils import cache as _cache

    password = admin_password or _os.environ.get("CWCLI_ADMIN_PASSWORD")
    if not password:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "new_bench.admin_password_required",
                "An Administrator password is required.",
                hint="Set CWCLI_ADMIN_PASSWORD (recommended) or pass --admin-password.",
            )
        )
        raise typer.Exit(2)
    try:
        result = core_new_bench.new_bench(
            project,
            bench_name=name,
            site_name=site or f"{name}.localhost",
            admin_password=password,
            frappe_ref=frappe_branch,
            version=version,
            frappe_url=frappe_url,
            install_erpnext=erpnext,
            apps=list(apps or []),
            db_root_password=db_root_password or _os.environ.get("CWCLI_DB_ROOT_PASSWORD"),
            with_deps=with_deps is True,
            dep_sources=_axi_dep_sources(dep_source),
            after_init=lambda path: _cache.recache_project(project, bench_path=path, warnings=[]),
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)
    assert result.data is not None
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.data.started and not result.data.apps_failed else 1)


# ---------------------------------------------------------------------------------- stop


@app.command("stop")
def axi_stop(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    bench: str = typer.Option(
        None,
        "--bench",
        help="Stop only THIS bench's dev processes (numeric index or label), leaving "
        "sibling benches and every container running.",
    ),
) -> None:
    """Stop a project's containers, or one bench's dev processes; emit TOON.

    Idempotent: an already-stopped project is a definitive success
    (``already_stopped: true``), not an error, so an agent can stop twice safely.

    ``--bench`` stops just that bench's supervisord - the inverse of
    ``cwcli axi start --bench`` - and leaves the containers and every sibling bench
    running, so one bench can be taken down without reaching into the container. A
    multi-bench project with no ``--bench`` still stops the whole instance's
    containers (the unambiguous project-wide meaning), and a stopped container is a
    usage error: there is nothing bench-scoped left to stop.
    """
    if bench is not None:
        _axi_stop_bench(project, bench)
        return

    try:
        result = core_stop.stop(project)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    assert result.data is not None  # OK always carries a StopOutcome
    emit_result(result.data, warnings=result.warnings)
    # A database killed mid-shutdown is a failed stop, not a successful one.
    raise typer.Exit(1 if result.data.db_clean_shutdown is False else 0)


def _axi_stop_bench(project: str, bench: str) -> None:
    """``axi stop --bench``: the per-bench half, rendered as one TOON document."""
    try:
        result = core_stop.stop_bench(project, bench=bench)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK always carries a BenchStopOutcome
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0)


# ----------------------------------------------------------------------------- start


@app.command("start")
def axi_start(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Auto-resolve port conflicts by stopping conflicting Frappe projects.",
    ),
    autorestart: bool = typer.Option(
        True,
        "--autorestart/--no-autorestart",
        help="Self-heal crashed processes: supervisord restarts a program that "
        "crashes (not one that exits cleanly). Set at launch.",
    ),
) -> None:
    """Start a project's containers + bench; emit the outcome as TOON (never prompts).

    An already-running bench is a clean no-op (``already_running: true``). Port
    conflicts are surfaced as a ``CONFLICT`` error naming ``--yes`` (which
    auto-resolves conflicting Frappe projects); a multi-bench project with no
    ``--bench`` is a usage error naming ``--bench``.
    """
    stop_warnings = _axi_resolve_port_conflicts(project, yes)

    try:
        result = core_start.start(project, bench=bench, autorestart=autorestart)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a StartOutcome
    emit_result(result.data, warnings=[*stop_warnings, *result.warnings])
    raise typer.Exit(0 if result.status in (CoreStatus.OK, CoreStatus.WARNING) else 1)


def _axi_resolve_port_conflicts(project: str, yes: bool) -> list[Message]:
    """Never-prompt host-side port pre-step for ``axi start`` (D6).

    Only meaningful when the container is not already up (a running instance owns
    its ports). A non-Frappe holder cannot be auto-resolved -> ``CONFLICT``; a
    Frappe holder is a ``CONFLICT`` naming ``--yes`` unless ``--yes`` was passed,
    in which case the conflicting Frappe projects are stopped (stdout stays TOON)
    and their stop warnings are returned for the start document.
    """
    from .start import _frappe_running, detect_port_conflicts

    if _frappe_running(project):
        return []
    conflicting, non_frappe = detect_port_conflicts(project)
    if non_frappe:
        emit_axi_error(
            CwcliError(
                ErrorKind.CONFLICT,
                "port.conflict_external",
                f"Ports {', '.join(str(p) for p in non_frappe)} are held by non-Frappe "
                "processes; stop them before starting this project.",
            )
        )
        raise typer.Exit(exit_for(ErrorKind.CONFLICT))
    if conflicting:
        if not yes:
            emit_axi_error(
                CwcliError(
                    ErrorKind.CONFLICT,
                    "port.conflict_frappe",
                    f"Ports needed by '{project}' are in use by other Frappe "
                    f"projects: {', '.join(conflicting)}.",
                    hint="pass --yes to stop the conflicting Frappe project(s)",
                )
            )
            raise typer.Exit(exit_for(ErrorKind.CONFLICT))
        # --yes: stop the conflicting Frappe projects. Via `core.stop`, which cannot
        # print: the old `_stop_project` emitted rich markup to STDOUT on its
        # not-found / already-stopped branches, so a teardown race between the
        # detection above and this call could corrupt the one-TOON-document
        # contract. A project that vanished or stopped in that window is fine here
        # (its ports are free either way) - the recheck below is what decides.

        stop_warnings: list[Message] = []
        for proj in conflicting:
            try:
                stop_warnings.extend(core_stop.stop(proj).warnings)
            except CwcliError as e:
                if e.kind is not ErrorKind.NOT_FOUND:
                    raise

        # Re-check ALL ports after stopping (mirrors _check_port_conflicts' post-
        # stop recheck): a teardown race or a non-Frappe process could still hold
        # them, and core.start's container.start() has no CwcliError of its own
        # for a port already in use - so a residual conflict must be caught here,
        # not left to surface as a raw docker.errors.APIError.
        remaining_conflicting, remaining_non_frappe = detect_port_conflicts(project)
        if remaining_conflicting or remaining_non_frappe:
            emit_axi_error(
                CwcliError(
                    ErrorKind.CONFLICT,
                    "port.conflict_after_stop",
                    f"Ports needed by '{project}' are still in use after stopping "
                    "conflicting Frappe projects.",
                )
            )
            raise typer.Exit(exit_for(ErrorKind.CONFLICT))
        return stop_warnings
    return []


# ---------------------------------------------------------------------------- status


@app.command("status")
def axi_status(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Report every bench's per-process health; emit the report as TOON (``overall`` first).

    With no ``--bench`` this reports EVERY bench in one document, each named, exit 0 -
    it used to refuse a multi-bench project with exit 2 and send the agent away to
    enumerate `cwcli axi benches` and poll once per bench, reassembling the instance
    view from documents that never said which bench they described. There is no
    ``NEEDS_CHOICE`` branch here because the core no longer has one; a retained-but-
    unreachable refusal is how the refusal comes back.
    """
    try:
        result = core_status.status(project, bench=bench)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    assert result.data is not None  # OK/WARNING always carries a StatusReport
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0)


# ------------------------------------------------------------------------------- logs


@app.command("logs")
def axi_logs(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    lines: int = typer.Option(
        100, "--lines", "-n", help="Number of lines to read from the end of each log."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    process: str = typer.Option(
        None,
        "--process",
        "-p",
        help="Read ONE process's log (e.g. web, worker). Omit for every process.",
    ),
) -> None:
    """Read a bounded tail of a bench's per-process logs; emit them as ONE TOON document.

    A bounded ``tail -n N``, NOT a follow: this verb reads and returns, it never streams
    (a follow cannot terminate into one document). Output is a metadata head (``project``,
    ``bench_path``, ``container``, ``not_cwcli_supervised``, ``lines_requested``) then one
    raw-line block per process, so log lines carrying colons/commas cannot corrupt the
    document. With ``--process`` only that one process's block appears.

    A running-but-quiet bench (up, but nothing written yet) is a SUCCESSFUL empty read
    (exit 0) - the ``axi self-update --check``/``axi status`` precedent, diverging from the
    human ``cwcli logs`` which errors. A stopped project is a usage error (exit 2) naming
    ``cwcli start``, matching every bench-scoped verb; a multi-bench project with no
    ``--bench`` and an unknown ``--process`` are usage errors naming the flag. A running
    container whose bench has no live manager is an operational error (exit 1). There is
    deliberately no ``--follow`` (use ``cwcli logs`` for an interactive tail) and no ``--yes``.
    """
    try:
        result = core_logs.read_logs(project, bench=bench, lines=lines, process=process)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK always carries a LogsRead
    _emit_logs_read(result.data, warnings=result.warnings)
    raise typer.Exit(0)


def _emit_logs_read(read, *, warnings=None) -> None:
    """Render a ``LogsRead`` as one TOON document: metadata head + one raw-line block per
    process. Not ``emit_result``: ``toon.encode`` would fold each process's lines into an
    inline comma-joined scalar list, mangling multi-line logs. ``toon.block`` emits one raw
    line per indented row (the ``help``/``notes`` shape), which log lines never re-parse as.
    """
    head = [
        toon.kv("project", read.project),
        toon.kv("bench_path", read.bench_path),
        toon.kv("container", read.container_name),
        toon.kv("not_cwcli_supervised", read.not_cwcli_supervised),
        toon.kv("lines_requested", read.lines_requested),
    ]
    if read.logs:
        head.extend(toon.block(group.process, group.lines) for group in read.logs)
    else:
        head.append(toon.kv("logs", "0 log lines"))
    if warnings:
        head.append(toon.block("warnings", [w.text for w in warnings]))
    typer.echo("\n".join(head))


# ---------------------------------------------------------------------------------- url


@app.command("url")
def axi_url(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    site: str = typer.Option(
        None,
        "--site",
        help="Send this Host header. Omit to use the bench's representative site.",
    ),
) -> None:
    """Resolve a site's address and probe its bench fresh; emit both as TOON.

    Answers what no other ``axi`` verb does: the address a browser opens the site at
    (``cwcli axi status``'s ``web_http_code`` is measured against the
    container-internal port and never states it), and whether the bench answers HTTP
    for that site right now. This verb and ``cwcli axi status`` both perform a fresh
    one-shot probe. Only the human ``cwcli status --watch`` path suppresses HTTP
    probing.

    The address is built the way Frappe's ``get_url`` builds it: the site's
    ``host_name``, else the site name, with ``webserver_port`` appended while it is set
    (a ``*.localhost`` address is opened on its published host port). ``source`` says
    which. When Frappe appends ``webserver_port`` to a name that is not a localhost
    one, ``internal_port`` is true and a warning plus ``fix`` name the commands that
    remove the key.

    A stopped project is a usage error naming ``cwcli start`` (exit 2, no ``--yes``
    on this verb); a multi-bench project with no ``--bench`` is a usage error naming
    it. A bench port cwcli cannot determine is reported as ``url: null`` /
    ``reachable: false`` with a warning rather than guessed - never falls back to
    ``:8000``. ``http_code`` is whatever code curl saw, verbatim (a 404/500 counts as
    reachable, exactly as ``cwcli axi status`` already treats "any code is serving").
    """
    try:
        result = core_url.probe_url(project, bench=bench, site=site)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK always carries a UrlProbe
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0)


# --------------------------------------------------------------------------- restart


@app.command("restart")
def axi_restart(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    process: str = typer.Option(
        ..., "--process", "-p", help="Which Procfile process to restart (e.g. web, worker)."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Restart ONE supervised process; emit the outcome as TOON (never prompts, no --watch).

    A one-shot single-program mutation (siblings keep running). ``--process`` is
    required; an unknown/ambiguous process is a usage error listing the valid
    labels, and a multi-bench project with no ``--bench`` is a usage error naming
    ``--bench``. Whole-stack restart is not an axi verb (use ``cwcli axi start``).
    """
    try:
        result = core_restart.restart_process(project, process, bench=bench)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a ProcessRestartOutcome
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.status in (CoreStatus.OK, CoreStatus.WARNING) else 1)


# ------------------------------------------------------------------------------- scale


@app.command("scale")
def axi_scale(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    to: int = typer.Option(
        None,
        "--to",
        help="Ensure at least this many benches are host-reachable (publish at "
        "least this many ports). Omit to auto-fit every bench.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Consent to the whole-instance restart that expanding the port range causes.",
    ),
) -> None:
    """Widen the instance's published port range; emit the new port map as TOON.

    Reconciles the published range to cover every bench's assigned port so a bench
    past the 6-port ceiling becomes host-reachable, database-safe (only the frappe
    service is recreated, with ``--no-deps``). Expanding restarts every serving
    bench in the instance, so it needs ``--yes``: without it, an expansion that
    would restart is a usage error naming ``--yes``. An instance whose range
    already covers every bench is a clean no-op (``expanded: false``), no ``--yes``
    needed.
    """
    try:
        result = core_scale.scale(project, to=to, consent=yes)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a ScaleReport
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.status in (CoreStatus.OK, CoreStatus.WARNING) else 1)


# ---------------------------------------------------------------------------- inspect


@app.command("inspect")
def axi_inspect(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    update: bool = typer.Option(
        False, "--update", help="Force a full re-inspect and refresh the cache."
    ),
    no_refresh: bool = typer.Option(
        False,
        "--no-refresh",
        help="Serve the cached data verbatim; zero container calls (may be stale).",
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Inspect a project's benches, sites, and apps; emit the report as TOON.

    ONE tiered read, not a read/refresh verb pair: by default it serves the cache
    when fresh, runs the cheap read-only drift check when the containers are up,
    and escalates to a full re-inspect (persisted to the cache) only on real
    drift or a cache miss - orchestrating those tiers by hand is exactly the
    complexity the tiers exist to hide. ``--update`` forces the full re-inspect;
    ``--no-refresh`` serves the cache verbatim.

    ``served_from`` names the tier that answered (cache/partial/full); a drift
    escalation that can no longer discover the bench serves the cached data with
    ``degraded: true`` and a warning, exit 0 (WARNING is a completed read).

    Each site carries ``installed_apps_verified``: True only when a full inspect
    re-observed the site's apps (and their git refs) live. The cache and partial
    tiers carry the app list forward without re-reading it, so a ``git checkout``
    inside an app is invisible to them - the token lets a caller tell a verified
    ref from a remembered one rather than trusting a stale ``partial`` read. Do
    NOT act on an unverified ``installed_apps`` ref; re-run with ``--update`` to
    observe it live.

    Deliberately NO ``--yes``: an axi verb must never open a start-from-axi path.
    A stopped project on the refresh path is a usage error (exit 2) naming
    ``cwcli start``, matching every other stopped-project fork on this surface.

    ``--bench <index|label>`` narrows the report to one bench (the same selector
    ``axi status``/``axi logs``/``axi apps`` take); an unknown selector is a
    ``bench.not_found`` error (exit 1). Every tier still refreshes/caches every
    bench regardless of the selector - only the emitted report is narrowed.

    A live (non-cache) read also reports each bench's ``git_remotes``: every app
    remote's name and URL with credentials masked, and a warning for any URL that
    carries inline credentials. Reachability is checked by ``axi apps list``.
    """
    refresh = "full" if update else ("cache_only" if no_refresh else "auto")
    try:
        result = core_inspect.inspect(project, refresh=refresh, bench=bench, with_git_remotes=True)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries an InspectReport
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0)


# ---------------------------------------------------------------------------- benches


@app.command("benches")
def axi_benches(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    no_verify: bool = typer.Option(
        False, "--no-verify", help="Skip the live check that each cached bench still exists."
    ),
) -> None:
    """List a project's benches with their indices, labels, and existence state; TOON.

    The discovery verb behind every other verb's ``--bench``: when a bench-scoped
    verb reports "multiple benches; pass --bench <index|label>", this is what
    answers it. Nothing else on the agent surface can - ``axi ls`` carries no bench
    data, and ``axi where`` only yields a bench path from a search you must already
    know an app or site name to run.

    Read-only, and it does touch the container: each row's ``state`` is
    ``present``/``absent``/``unverified``, cross-checked in one exec, because
    serving the cache unqualified is how this verb kept reporting a bench whose
    directory had been removed. A stopped project cannot be asked, so every row
    comes back ``unverified`` with a warning - never ``present``, and never an
    error, since answering ``--bench`` for ``cwcli start`` is the job. ``--no-verify``
    is the bare cache read and reports ``unverified`` accordingly.

    A project that has never been inspected is a structured error naming
    ``cwcli axi inspect``, NOT an empty list: "not inspected yet" and "has zero
    benches" are different facts, and only one has a remedy - and since this batch
    the remedy is agent-native, not the human command.
    """
    try:
        result = core_label.list_benches(project, verify=not no_verify)
    except CwcliError as error:
        if error.code == "benches.none_cached":
            # The core's hint names the human `cwcli inspect`; on the agent
            # surface the remedy is the axi verb (the dead end this batch closed).
            error = CwcliError(
                error.kind,
                error.code,
                error.message,
                hint=f"Run 'cwcli axi inspect {project}' first.",
            )
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    assert result.data is not None  # OK always carries a BenchList
    # A hand-made bench (bench init run directly in a container shell) is not in
    # the cache and so never appears here until a full refresh; the verified rows
    # cannot reveal one that was never discovered. Always name the refresh so an
    # agent that expected a bench and does not see it knows the next move (#237).
    warnings = list(result.warnings)
    warnings.append(
        Message(
            code="benches.maybe_incomplete",
            text=(
                f"A bench not listed here may be missing from the cache; run "
                f"'cwcli axi inspect {project} --update' to rediscover hand-made benches."
            ),
        )
    )
    emit_result(result.data, warnings=warnings)
    raise typer.Exit(0)


# ------------------------------------------------------------------------------ label


@app.command("label")
def axi_label(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    set_label: str = typer.Option(None, "--set", help="The user label to assign."),
    clear: bool = typer.Option(False, "--clear", help="Remove the bench's user label."),
) -> None:
    """Set or clear a bench's durable user label; emit the outcome as TOON.

    Exactly one of ``--set`` or ``--clear`` is required. Listing is NOT a mode of
    this verb: use ``cwcli axi benches``. Never prompts, and never starts a stopped
    project - the marker lives inside the bench, so a stopped container is a
    structured error pointing at ``cwcli start``.
    """
    if set_label is not None and clear:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "label.selector_conflict",
                "Use either --set or --clear, not both.",
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))
    if set_label is None and not clear:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "label.no_operation",
                "Pass --set <label> to assign a label, or --clear to remove one.",
                hint="run `cwcli axi benches <project>` to list benches and their labels",
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))

    try:
        if clear:
            result = core_label.clear_label(project, bench=bench)
        else:
            assert set_label is not None  # narrowed by the guards above
            result = core_label.set_label(project, bench=bench, label=set_label)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a LabelOutcome
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.status in (CoreStatus.OK, CoreStatus.WARNING) else 1)


# --------------------------------------------------------------------------- apps list

apps_app = AxiTyper(help="Manage Frappe apps: structured, non-interactive.")
app.add_typer(apps_app, name="apps")

backups_app = AxiTyper(help="The backup store outside the instances: list, capture, verify.")
app.add_typer(backups_app, name="backups")


@backups_app.command("list")
def axi_backups_list(
    project: str = typer.Argument(None, help="Narrow to one instance."),
    site: str = typer.Option(None, "--site", help="Narrow to one site."),
) -> None:
    """Every backup set in the store, newest first, with its verdict; TOON.

    A set is ``project/site/id``; ``verified`` is the stored verdict of the checks run at
    creation (dump complete, archives list, config parses). The disk budget rides along.
    """
    from ..core import backup_store as core_backup_store

    sets = core_backup_store.list_sets(project, site)
    emit_result(
        {
            "sets": [s.to_dict() for s in sets],
            "count": len(sets),
            "budget": core_backup_store.disk_budget(),
        }
    )


jobs_app = AxiTyper(help="Durable jobs (the web UI's detached work): read their state and events.")
app.add_typer(jobs_app, name="jobs")

_JOB_LIST_FIELDS = [
    "id",
    "verb",
    "project",
    "site",
    "state",
    "created_at",
    "finished_at",
    "exit_code",
]
_JOB_EVENT_FIELDS = ["seq", "at", "type", "phase", "ok", "stream", "message"]


@jobs_app.command("list")
def axi_jobs_list(
    project: str = typer.Option(None, "--project", help="Only this instance's jobs."),
) -> None:
    """Every recorded job, newest first, with what it does and its state; TOON.

    Jobs are the durable detached work the web UI starts, kept under the cwcli home:
    every active job and the 100 most recent finished ones. A job's ``state`` is
    queued, running, interrupting, succeeded, failed, interrupted, needs_choice or
    unknown. Read one in full with ``cwcli axi jobs show <id>``.
    """
    from .. import jobs as job_store

    rows = []
    for record in job_store.list_jobs():
        target = record.get("target") or {}
        if project and target.get("project") != project:
            continue
        rows.append(
            {
                "id": record.get("id"),
                "verb": record.get("verb"),
                "project": target.get("project"),
                "site": target.get("site"),
                "state": record.get("state"),
                "created_at": record.get("created_at"),
                "finished_at": record.get("finished_at"),
                "exit_code": record.get("exit_code"),
            }
        )
    typer.echo(toon.table("jobs", rows, _JOB_LIST_FIELDS))


@jobs_app.command("show")
def axi_jobs_show(
    job: str = typer.Argument(..., help="The job's id, from cwcli axi jobs list."),
    after: int = typer.Option(
        0, "--after", min=0, help="Only events after this sequence number (an earlier next_after)."
    ),
    limit: int = typer.Option(
        100, "--limit", min=1, max=1000, help="At most this many events, oldest first."
    ),
) -> None:
    """One job's record and a page of its events; TOON.

    The record carries the job's verb, target, arguments, state, timestamps, exit
    code, result, warnings and, when it failed, the error and cwcli's plain cause.
    Events are returned oldest first after ``--after``, at most ``--limit`` of them;
    ``next_after`` is the ``--after`` of the next read and ``events_remaining`` says
    how many are still waiting, so a poller pages forward without reading the whole
    log again (a long init writes thousands of events).
    A job in state ``unknown`` lost its process or an output stream: its work may
    still be running inside the instance, so it must never be retried blindly.
    """
    from .. import jobs as job_store

    try:
        record = job_store.read_job(job, include_events=True, after=after)
    except CwcliError as exc:
        shown = exc
        if exc.code == "job.not_found" and not exc.hint:
            shown = CwcliError(
                exc.kind,
                exc.code,
                exc.message,
                hint="list the recorded jobs with 'cwcli axi jobs list'; finished jobs past "
                "the newest 100 are removed",
            )
        emit_axi_error(shown)
        raise typer.Exit(exit_for(exc.kind)) from None

    events = record.get("events") or []
    page = events[:limit]
    failure = record.get("error")
    view: dict[str, Any] = {
        "id": record.get("id"),
        "verb": record.get("verb"),
        "state": record.get("state"),
        "target": record.get("target") or {},
        "args": record.get("args") or {},
        "origin": record.get("origin"),
        "created_at": record.get("created_at"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "exit_code": record.get("exit_code"),
        "retryable": record.get("retryable"),
        # The error without its detail: a command's full output already rides the events.
        "error": (
            {key: failure.get(key) for key in ("type", "code", "message", "hint")}
            if isinstance(failure, dict)
            else None
        ),
        "cause": record.get("cause"),
        "choice": record.get("choice"),
        "result": record.get("result"),
        "event_count": record.get("event_count"),
        "next_after": page[-1].get("seq", after) if page else after,
        "events_remaining": len(events) - len(page),
        "events": [_job_event_row(event) for event in page],
    }
    emit_result(view, warnings=record.get("warnings") or [])


@jobs_app.command("interrupt")
def axi_jobs_interrupt(
    job: str = typer.Argument(..., help="The job's id, from cwcli axi jobs list."),
) -> None:
    """Ask a running job to stop through its command's cleanup path; emit its state as TOON.

    The job's process is signalled the way the web UI's Interrupt does it, so the
    command's own cleanup runs (a migrate leaves maintenance mode, a credential
    bridge is torn down). A job that already finished is reported as it is,
    unchanged, so repeating the call is safe. Follow it with `cwcli axi jobs show`.
    """
    from .. import jobs as job_store

    try:
        record = job_store.interrupt_job(job)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    emit_result(
        {
            "job": record.get("id"),
            "verb": record.get("verb"),
            "state": record.get("state"),
            "interrupt_requested": record.get("state") == "interrupting",
        }
    )


def _job_event_row(event: dict) -> dict:
    """One event as a flat table row: the recorder's own summary fields.

    A lifecycle event (job_started, job_finished) keeps its phase and ok inside
    ``data``, so a field missing at the top falls back to it."""
    raw = event.get("data")
    data: dict = raw if isinstance(raw, dict) else {}
    row = {field: event.get(field, data.get(field)) for field in _JOB_EVENT_FIELDS}
    message = row["message"]
    if message is not None and not isinstance(message, str):
        row["message"] = str(message)
    return row


db_access_app = AxiTyper(help="Site database users vs the frappe container's address.")
app.add_typer(db_access_app, name="db-access")

schedule_app = AxiTyper(help="Scheduled jobs: list, add, run now, remove.")
app.add_typer(schedule_app, name="schedule")


@schedule_app.command("list")
def axi_schedule_list() -> None:
    """Every schedule with its next run, last result and the upcoming runs (7 days)."""
    from ..core import schedules as core_schedules

    emit_result(core_schedules.list_schedules())


@schedule_app.command("add")
def axi_schedule_add(
    name: str = typer.Argument(..., help="A name for the schedule."),
    verb: str = typer.Option(..., "--verb", help="The job to run."),
    project: str = typer.Option(..., "--project", help="The instance."),
    bench: str = typer.Option(None, "--bench", help="Bench index or label."),
    site: str = typer.Option(None, "--site", help="The site (site verbs)."),
    process: str = typer.Option(None, "--process", help="Process label (restart-process)."),
    cron: str = typer.Option(None, "--cron", help="Five-field cron expression."),
    at: str = typer.Option(None, "--at", help="Once, at an ISO time."),
    unattended: bool = typer.Option(
        False, "--allow-unattended", help="Updates and migrate may run unattended."
    ),
    missed: str = typer.Option("run", "--missed", help="run or skip."),
    start_if_stopped: bool = typer.Option(
        False, "--start-if-stopped", help="Start a stopped instance first."
    ),
    in_window: bool = typer.Option(
        False, "--in-window", help="Only inside the maintenance window."
    ),
) -> None:
    """Add a schedule (cron or once). Removals can never be scheduled."""
    from ..core import schedules as core_schedules

    sched: dict = {
        "name": name,
        "verb": verb,
        "target": {
            k: v
            for k, v in {
                "project": project,
                "bench": bench,
                "site": site,
                "process": process,
            }.items()
            if v
        },
        "unattended": unattended,
        "missed": missed,
        "start_if_stopped": start_if_stopped,
        "respect_window": in_window,
    }
    if at:
        sched.update(kind="once", at=at)
    else:
        sched["cron"] = cron or ""
    try:
        emit_result(core_schedules.save(sched, by="axi"))
    except CwcliError as e:
        emit_axi_error(e)
        raise typer.Exit(exit_for(e.kind)) from e


@schedule_app.command("run-now")
def axi_schedule_run(schedule: str = typer.Argument(..., help="The schedule id.")) -> None:
    """Start the schedule's job now; the job record is the answer."""
    from .. import jobs as core_jobs
    from ..core import schedules as core_schedules

    try:
        rec = core_schedules.run_now(
            schedule,
            lambda verb, target, args, **kw: core_jobs.create_job(
                verb,
                target,
                args,
                consent=bool(kw.get("consent")),
                origin={**(kw.get("origin") or {}), "via": "axi", "account": "axi"},
            ),
        )
    except CwcliError as e:
        emit_axi_error(e)
        raise typer.Exit(exit_for(e.kind)) from e
    emit_result({"job_id": rec["id"], "verb": rec["verb"], "state": rec.get("state")})


@schedule_app.command("remove")
def axi_schedule_rm(schedule: str = typer.Argument(..., help="The schedule id.")) -> None:
    """Remove a schedule."""
    from ..core import schedules as core_schedules

    try:
        core_schedules.delete(schedule)
    except CwcliError as e:
        emit_axi_error(e)
        raise typer.Exit(exit_for(e.kind)) from e
    emit_result({"removed": schedule})


@db_access_app.command("check")
def axi_db_access_check(
    project: str = typer.Argument(..., help="The instance to check."),
    bench: str = typer.Option(
        None, "--bench", help="Bench index or label on a multi-bench instance."
    ),
) -> None:
    """Which sites' database users would be refused from the container's current address.

    A site user Frappe created is scoped to the container's address at the time; a restart
    that changes the address refuses every login (``Access denied for user '_<hash>'@'<ip>'``).
    ``ok: false`` rows name the allowed hosts and the container's current address; the
    repair is ``cwcli db-access repair <project> --yes``.
    """
    from ..core import db_access as core_db_access
    from ..core import resolvers as core_resolvers

    try:
        resolved = core_resolvers.resolve_container_and_bench(project, bench, None)
        if not isinstance(resolved, tuple):
            assert resolved.choice is not None
            emit_axi_choice_as_usage_error(resolved.choice)
            raise typer.Exit(2)
        container, path, _ = resolved
        rows = core_db_access.check(container, path, project=project)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    emit_result(
        {"project": project, "sites": [a.to_dict() for a in rows], "ok": all(a.ok for a in rows)}
    )
    raise typer.Exit(0 if all(a.ok for a in rows) else 1)


@backups_app.command("prune")
def axi_backups_prune(
    project: str = typer.Argument(..., help="The instance whose retention policy to apply."),
    dry_run: bool = typer.Option(
        True, "--dry-run/--apply", help="List what the policy would remove (default), or remove it."
    ),
) -> None:
    """What the instance's retention policy keeps and removes; ``--apply`` removes it.

    Pruning deletes backups, so the default only lists. A site's last good backup is
    never removed. Each decision carries ``why``.
    """
    from ..core import backup_store as core_backup_store

    try:
        result = core_backup_store.prune(project, consent=not dry_run, dry_run=dry_run)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    emit_result(result.data or {})


@backups_app.command("settings")
def axi_backups_settings(
    project: str = typer.Argument(..., help="The instance whose settings to read."),
) -> None:
    """The instance's backup settings: retention, safety, disk floor, schedule; TOON."""
    from ..core import backup_store as core_backup_store

    emit_result({"project": project, "settings": core_backup_store.settings(project)})


@backups_app.command("capture")
def axi_backups_capture(
    project: str = typer.Argument(..., help="The instance."),
    site: str = typer.Option(None, "--site", help="The site; defaults like `axi backup`."),
    bench: str = typer.Option(None, "--bench", help="Bench index or label (multi-bench)."),
    no_files: bool = typer.Option(False, "--no-files", help="Database and config only."),
    reason: str = typer.Option("manual", "--reason", help="manual | scheduled | drill | ..."),
    note: str = typer.Option(None, "--note", help="A note kept with the set."),
) -> None:
    """Back a site up INTO the store: verified copy-out, in-bench copies removed once
    verified; TOON. Exit 1 when the set did not verify (it is kept, marked unverified).
    Never starts a stopped instance (``confirm_start`` is an exit-2 usage error)."""
    from ..core import backup_store as core_backup_store

    try:
        result = core_backup_store.capture(
            project, site=site, bench=bench, with_files=not no_files, reason=reason, note=note
        )
    except CwcliError as e:
        emit_axi_error(e)
        raise typer.Exit(exit_for(e.kind)) from None
    if result.status is CoreStatus.NEEDS_CHOICE and result.choice is not None:
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(code=2)
    assert result.data is not None
    emit_result(result.data.to_dict(), warnings=result.warnings)
    raise typer.Exit(code=0 if result.data.verified else 1)


@backups_app.command("verify")
def axi_backups_verify(
    key: str = typer.Argument(..., help="The set key, project/site/id.")
) -> None:
    """Re-run every check on a stored set; TOON. Exit 1 when a check fails."""
    from ..core import backup_store as core_backup_store

    bset = core_backup_store.find_set(key)
    if bset is None:
        emit_axi_error(
            CwcliError(ErrorKind.NOT_FOUND, "backups.set_not_found", f"No backup set {key}")
        )
        raise typer.Exit(code=1)
    verified = core_backup_store.verify_set(bset)
    emit_result(verified.to_dict())
    raise typer.Exit(code=0 if verified.verified else 1)


@apps_app.command("list")
def axi_apps_list(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    sites: list[str] = typer.Option(
        None, "--site", help="List installed apps for the named site(s). Repeatable."
    ),
    installed: bool = typer.Option(
        False, "--installed", help="Also report apps installed per site (all sites by default)."
    ),
    check_remotes: bool = typer.Option(
        False,
        "--check-remotes",
        help="Also check each app remote answers (read-only git ls-remote, 8s each).",
    ),
) -> None:
    """List a bench's available apps, and (with --installed/--site) installed per site.

    The read an agent could not do before: which apps exist on a bench, and which
    are installed on which site. `axi benches` answers `--bench`; this answers what
    is on the bench it names.

    A site whose read FAILED is reported as null and exits 1, never as an empty
    list: "no apps" and "could not tell" are different facts, and only one of them
    is honest to act on. The exit code reads `ok`, NOT the envelope status - a
    partial read failure is a WARNING-shaped envelope, and WARNING maps to 0
    everywhere else.

    A stopped project is a usage error (exit 2) naming `cwcli start`, matching
    `axi backup`/`axi unlock`/`axi apps update`. There is deliberately no --yes:
    starting a container is UI-coupled, so an agent composes `cwcli axi start`
    then this verb.

    `remotes` lists every app's git remotes (URL credentials masked); a URL with
    inline credentials is a warning. `--check-remotes` also checks each remote with a
    bounded read-only `git ls-remote` through the credential bridge, filling
    `reachable`/`error` (null without the flag); an unreachable or unchecked remote
    is a warning, never a failed exit.

    `axi apps uninstall` deliberately does NOT exist (captain-locked,
    2026-07-15): letting an agent destroy site data is a product decision on
    its own evidence, not a side effect of a refactor. `axi apps install` was
    held under that same rationale and has since shipped, scoped to the half
    of it the rationale never covered - see that verb's own docstring.
    """
    try:
        result = core_apps.list_apps(
            project,
            bench=bench,
            sites=list(sites) if sites else None,
            installed=installed,
            check_remotes=check_remotes,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries an AppsListing
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.data.ok else 1)


# ------------------------------------------------------------------------- apps update


@apps_app.command("update")
def axi_apps_update(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    apps: list[str] = typer.Argument(
        ..., help="App name(s) to update. Use 'frappe' to update the framework."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    sites: list[str] = typer.Option(
        None, "--site", help="Narrow migration to the named site(s). Repeatable."
    ),
    clear_cache: bool = typer.Option(
        False, "--clear-cache", help="Clear cache for affected sites after migration."
    ),
    clear_website_cache: bool = typer.Option(
        False, "--clear-website-cache", help="Clear website cache for affected sites."
    ),
    build: bool = typer.Option(False, "--build", help="Build assets after updating apps."),
    skip_maintenance: bool = typer.Option(
        False, "--skip-maintenance", help="Skip maintenance mode during update."
    ),
    skip_requirements: bool = typer.Option(
        False,
        "--skip-requirements",
        help=(
            "Do not run `bench setup requirements` before migrating; the report then "
            "says `requirements: skipped`."
        ),
    ),
    no_recache: bool = typer.Option(
        False, "--no-recache", help="Skip re-caching after app updates."
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "DESTRUCTIVE. frappe: run the core reset although it discards the core "
            "app's uncommitted or unpushed work (refused without --force). Other apps: on "
            "a git conflict, hard-reset to the remote tracking branch instead of "
            "failing. Also re-owns app repos git refuses for dubious ownership."
        ),
    ),
    no_preflight: bool = typer.Option(
        False,
        "--no-preflight",
        help=(
            "Updating frappe only: skip the checks before the core reset (for a "
            "false positive); the run then fails wherever it fails. The required-apps "
            "and Frappe-range checks and the local-work check still run; only --force "
            "passes the local-work check."
        ),
    ),
    fix_branches: bool = typer.Option(
        False,
        "--fix-branches",
        help=(
            "Switch an app whose declared frappe-dependencies do not fit "
            "this bench to the matching version-N branch first (otherwise that mismatch "
            "refuses the update, naming the switch)."
        ),
    ),
    with_deps: bool = typer.Option(
        False,
        "--with-deps",
        help=(
            "When the new code requires an app (required_apps) the bench or a site lacks, "
            "fetch and install it on the sites that have the app first (otherwise the "
            "preflight refuses with nothing pulled)."
        ),
    ),
    dep_source: list[str] = typer.Option(None, "--dep-source", help=_AXI_DEP_SOURCE_HELP),
    no_backup: bool = typer.Option(
        False,
        "--no-backup",
        help=(
            "Updating frappe or erpnext: do not back up the sites before the update "
            "(bench update's own --no-backup). By default every site of the bench is "
            "backed up to the backup store after the preflight passes."
        ),
    ),
    detach: bool = typer.Option(False, "--detach", help=_DETACH_HELP),
    request_id: str = typer.Option(None, "--request-id", help=_REQUEST_ID_HELP),
) -> None:
    """Update app(s) and migrate affected sites; emit the report as TOON.

    `--detach` runs the same update as a durable job and returns its id at once;
    `--request-id` makes repeating the call return that job.

    Blocks until the update finishes and emits ONE terminal document, exactly as
    `axi backup` does for a minutes-long `bench backup`. Progress is deliberately
    not streamed: N documents on stdout would break the one-TOON-document contract,
    and an agent needs a verdict it can branch on rather than a progress bar.

    ``failed_*`` and ``unknown_*`` are NOT the same thing and must not be collapsed:
    a failure can be retried, while an ``unknown_*`` item's stream was lost, so it
    MAY STILL BE RUNNING and retrying it can do real harm.

    A stopped project is a usage error (exit 2) naming `cwcli start`, exactly as
    `axi backup`/`axi unlock` already document. There is deliberately no --yes:
    starting a container is UI-coupled and the core stays UI-pure about it, so
    an agent composes `cwcli axi start` then this verb.

    Before any site migrates, the bench's Python requirements are reinstalled for
    every app (`bench setup requirements --python`), so a package the new code needs is
    installed even when another app than the updated one declares it. `requirements`
    reports `ok`/`failed`/`unknown`, or `skipped` under `--skip-requirements`; a
    failed or unknown step migrates no site and exits 1.

    There is no `axi update`: the deprecated `cwcli update` spelling is not worth an
    agent-facing verb.

    `--force` is opt-in and DESTRUCTIVE: an app whose git update hits a conflict is
    hard-reset to its remote tracking branch (discarding local changes) so the update
    completes, reported in `force_reset_apps`. For apps other than `frappe` it fires
    ONLY on a conflict - a clean update is untouched - and never on a non-conflict
    failure (network/auth).

    Updating `frappe` (the core update: frappe alone is reset to its remote branch,
    every site's stale locks are cleared and listed, requirements reinstalled, then the
    per-site migrate) runs a preflight before the reset: every finding
    rides `preflight` (a `severity,code,app,site,message,remedy` table; branch on
    `code`), and a blocker sets `preflight_blocked: true` and exits 1 with NOTHING
    run. `--no-preflight` skips the checks for a false positive; it is not a safety
    gate, so it is offered here too.

    The reset discards uncommitted and unpushed work in the core app, so any such work
    (or work that could not be checked) sets `data_loss_refused: true`, names the
    apps in `data_loss_apps` and exits 1 with NOTHING run - under `--no-preflight`
    too. `--force` accepts the loss: the reset runs and `data_loss_apps` names the
    apps it was allowed to discard work in. It never passes a blocker.

    Once the preflight passes, a core update backs up every site of the bench to the
    backup store before anything changes (a blocker refuses before any backup), and a
    backup that does not verify stops it with nothing changed. `--no-backup` skips it.
    """
    _refuse_request_id_without_detach(request_id, detach)
    if detach is True:  # a direct call (tests) leaves Typer's default object here
        _start_job(
            "apps-update",
            {"project": project, "bench": bench},
            {
                "apps": list(apps),
                "sites": list(sites) if sites else [],
                "clear_cache": clear_cache,
                "clear_website_cache": clear_website_cache,
                "build": build,
                "skip_maintenance": skip_maintenance,
                "skip_requirements": skip_requirements,
                "force": force,
                "no_preflight": no_preflight,
                "dependency_checks": True,
                "no_recache": no_recache,
                "fix_branches": fix_branches,
                "with_deps": with_deps is True,
                "dep_sources": _axi_dep_sources(dep_source),
                "no_backup": no_backup,
            },
            request_id=request_id,
        )
    try:
        result = core_update.update(
            project,
            list(apps),
            bench=bench,
            sites=list(sites) if sites else None,
            clear_cache=clear_cache,
            clear_website_cache=clear_website_cache,
            build=build,
            skip_maintenance=skip_maintenance,
            skip_requirements=skip_requirements,
            no_recache=no_recache,
            force=force,
            preflight=not no_preflight,
            fix_branches=fix_branches,
            with_deps=with_deps is True,
            dep_sources=_axi_dep_sources(dep_source),
            backup=no_backup is not True,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries an UpdateReport
    emit_result(result.data, warnings=result.warnings)
    # The exit code reads report.ok, NOT result.status: a partial update failure is
    # a WARNING-shaped envelope, and the shipped `0 if status in (OK, WARNING)`
    # pattern would report success for an update that half failed.
    raise typer.Exit(0 if result.data.ok else 1)


# ----------------------------------------------------------------------- apps checkout


def _checkout_narrate(event) -> None:
    """The git steps, to STDERR.

    Deliberately narrates ``AppsOutput`` (git's OWN bytes), where
    :func:`_init_narrate` deliberately does NOT. The asymmetry is real: init's
    raw output is thousands of lines of bench build noise an agent will not
    parse, and ``cwcli logs`` exists to serve it afterwards. A checkout runs two
    or three short git commands, nothing is logged anywhere afterwards (a git
    step is not a supervised process), and the ENTIRE reason a step failed lives
    in those bytes - "Your local changes to the following files would be
    overwritten by checkout" is what tells an agent to pass --reset or to stop.
    Dropping it would leave a failure reported as a bare ``ok: false``.

    Everything here goes to stderr, including git's stdout, so the one-TOON-
    document contract on stdout holds.

    It narrates ``AppsAnnounce`` too, which is why ``install`` shares it rather
    than keeping its own copy: the post-mutation resynchronisation announces each
    program as it is cycled, and it is the one step here that can sit silent for
    up to a minute waiting on the site probe. Checkout used to emit no announces
    at all; it does now, and dropping them would leave an agent watching nothing.
    """
    if isinstance(event, core_apps.AppsAnnounce):
        # `.rstrip()`: the resync names a program and no site, and the fetch names
        # an app and no site, so the line would otherwise carry a trailing space.
        target = " ".join(p for p in (event.app, event.site) if p)
        print(f"[{event.phase}] {target}".rstrip(), file=sys.stderr, flush=True)
    elif isinstance(event, core_apps.AppsCommand):
        print(f"$ {event.command}", file=sys.stderr, flush=True)
    elif isinstance(event, core_apps.AppsOutput):
        print(event.text, end="", file=sys.stderr, flush=True)


@apps_app.command("checkout")
def axi_apps_checkout(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    # Named `app_name` because `app` is this module's Typer instance; the metavar
    # keeps the agent-visible usage line matching the human `cwcli apps checkout`.
    app_name: str = typer.Argument(
        ..., metavar="APP", help="The app whose in-instance checkout to update."
    ),
    ref: str = typer.Argument(..., help="Branch, tag, or commit to fetch and check out."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    reset: bool = typer.Option(
        False,
        "--reset",
        help="Discard tracked local changes and hard-reset the working tree to the fetched ref (required to check out a dirty app; does not delete untracked files).",
    ),
) -> None:
    """Fetch and check out a ref into an app already in the bench; emit the report as TOON.

    The gap `apps install` (bench acquisition and site installation) and `apps update` (the tracked
    upstream on every app) leave: putting ONE named branch, tag, or commit under
    test in the EXISTING apps/<app> checkout. There is no `axi run`, so this is
    the only agent-surface route to that step.

    It exists on the agent surface even though `axi apps uninstall` does not,
    and that is not an inconsistency. The shared deferral (captain-locked
    2026-07-15) names ONE threat: an agent DESTROYING SITE DATA, because
    `bench uninstall-app` drops the app's tables. A checkout runs `git fetch`
    then `git checkout -B` inside apps/<app> - no bench command, no site, no SQL,
    no table. Decided on its own evidence 2026-07-20; see
    `openspec/changes/add-axi-apps-checkout-verb/`. (`axi apps install` was held
    under that same deferral and has since shipped too, scoped to the half the
    rationale never covered - see its own docstring below.)

    Safety posture, each guard against a named threat:

    - NO --yes and no auto-start (an agent silently starting containers a user
      deliberately stopped): a stopped project is a usage error naming
      `cwcli start`, as every bench-scoped axi verb already does.
    - The app must ALREADY be a git checkout (a typo'd app name reading as a
      silent no-op or as an implicit install): absent -> NOT_FOUND/app.no_checkout.
    - A DIRTY working tree is refused unless --reset (uncommitted work silently
      carried across a branch switch, in a SHARED dev instance where it may not
      even belong to whoever ran the command): CONFLICT/app.dirty_tree, before
      anything is fetched. This is cwcli's OWN pre-check in `core.checkout_app`
      and it is deliberately STRONGER than git's, which refuses only a checkout
      that would OVERWRITE a modified file and let a non-conflicting edit ride
      through at exit 0 while the docs promised otherwise. Dirty means anything
      `git status --porcelain` reports: staged changes, unstaged tracked
      modifications, AND untracked files (a new module not yet added is
      uncommitted work too). .gitignore'd build residue is not reported by git,
      so it never blocks. --reset discards tracked changes but does NOT delete
      untracked files, since cwcli never runs `git clean`.
    - --reset is the one destructive element and stays an explicit opt-in
      (irrecoverable loss of uncommitted work in apps/<app>), reported as its own
      `reset` row. It is kept rather than withheld because without it an agent
      can reach a dirty tree it has no agent-surface way out of.

    The private-repo fetch rides the SAME credential bridge as apps install and
    apps update, which means this verb borrows the host's `gh`/`glab` auth for an
    in-container fetch. That is inherited, not new: `axi apps update` already
    wraps its whole dispatch in that bridge. The raw token still never enters the
    container, and the bridge is inert for public repos.

    KNOWN GAP: the report does not carry the commit the checkout landed on, so an
    agent cannot confirm the resulting git state from the agent surface. That is
    deliberately deferred to a READ (per-app git state on `axi apps list`), which
    serves every app rather than only the one just checked out, instead of adding
    a field to the AppsReport shared with install/uninstall/update.
    """
    try:
        result = core_apps.checkout_app(
            project,
            app_name,
            ref,
            bench=bench,
            reset=reset,
            auto_start=False,
            on_event=_checkout_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries an AppsReport
    report = result.data

    # A checkout changes the app's git state (and its reported version), so refresh
    # the cache whenever any git step ran, matching the human verb. Post-mutation
    # epilogue gated on a condition already in the returned report. A failed recache
    # is a stderr warning, NOT a non-zero exit: the checkout itself landed, and
    # failing here would make an agent retry a mutation that already succeeded.
    warnings = list(result.warnings)
    if any(r.ok for r in report.results) and not cache.recache_project(
        project, bench_path=report.bench_path, warnings=warnings
    ):
        print(
            f"Warning: checkout completed, but re-caching '{project}' failed; "
            "run 'cwcli inspect --update' to refresh.",
            file=sys.stderr,
            flush=True,
        )

    emit_result(report, warnings=warnings)
    # The exit code reads report.ok, NOT result.status: a failed step is a
    # WARNING-shaped envelope, and WARNING maps to exit 0 everywhere else, so a
    # status-driven code would report success for a checkout git refused.
    raise typer.Exit(0 if report.ok else 1)


# ------------------------------------------------------------------ apps install


@apps_app.command("plan")
def axi_apps_plan(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    app_name: str = typer.Argument(
        ..., metavar="APP", help="App name or git URL whose install to plan."
    ),
    site: list[str] = typer.Option(
        None, "--site", help="Plan for the named site(s). Repeatable. Omit for every site."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    branch: str = typer.Option(None, "--branch", help="The branch or tag that would be fetched."),
    dep_source: list[str] = typer.Option(None, "--dep-source", help=_AXI_DEP_SOURCE_HELP),
) -> None:
    """Plan installing an app, changing nothing; emit the plan as TOON.

    Reads the app's `[tool.bench.frappe-dependencies]` range and `required_apps` at the
    ref that would land, compares each range with the bench, finds each missing
    required app in the apps catalog (same branch name, else version-N, else its
    default branch, checked against its own range), and orders the install
    dependencies-first. `plan` is the order; `problems` says what would refuse
    (`blocker`), ask (`consent`: `--with-deps`) or need a pick (`choice`:
    `--dep-source`). Exit 0 when nothing blocks, 1 when something does; a read that
    could not be made is a `notice`, never a pass.

    A repository is identified by its package name, read as bench reads it
    (pyproject.toml, then setup.cfg, then setup.py), because bench renames a fresh
    clone to that name. A repository whose package the bench already holds from
    another repository is `app.package_clash`, two repositories in one plan with one
    package name are `app.package_duplicate`, and a `requires-python` or
    `engines.node` the bench's Python or node does not meet is
    `app.python_range_mismatch` or `app.node_range_mismatch`: each is a blocker,
    because bench get-app would clone the repository and then fail.
    """
    try:
        result = core_app_deps.plan(
            project,
            [(app_name, branch)],
            bench=bench,
            sites=list(site) if site else None,
            dep_sources=_axi_dep_sources(dep_source),
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)
    plan = result.data
    assert plan is not None
    doc: dict = {
        "bench": plan.bench_path,
        "frappe": plan.frappe_version or "unknown",
        "sites": plan.sites,
        "ok": plan.ok,
        "needs_consent": plan.needs_consent,
        "needs_choice": plan.needs_choice,
        "plan": core_app_deps.plan_rows(plan),
        "problems": [
            {
                "severity": p.severity,
                "code": p.code,
                "app": p.app or "",
                "message": p.message,
                "remedy": p.remedy or "",
            }
            for p in plan.problems
        ],
    }
    typer.echo(toon.encode(doc, warnings=result.warnings))
    if plan.ok and not plan.needs_choice:
        q = shlex.quote
        flags = (
            (f" --bench {q(bench)}" if bench else "")
            + (f" --branch {q(branch)}" if branch else "")
            + "".join(f" --dep-source {q(d)}" for d in dep_source or [])
            + (" --with-deps" if plan.needs_consent else "")
        )
        applies = [
            f"cwcli axi apps install {q(project)} {q(app_name)} --site {q(s)}{flags}"
            for s in plan.sites
        ] or [f"cwcli axi apps install {q(project)} {q(app_name)} --site <site>{flags}"]
        typer.echo(toon.block("help", [f"Run `{a}` to apply this plan" for a in applies]))
    raise typer.Exit(0 if plan.ok else 1)


@apps_app.command("install")
def axi_apps_install(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    # Named `app_name` because `app` is this module's Typer instance; the metavar
    # keeps this independent agent-tier positional argument labelled `APP`.
    app_name: str = typer.Argument(
        ..., metavar="APP", help="App name or git URL to ensure on the bench and install."
    ),
    site: str = typer.Option(
        ..., "--site", help="The single site to install on. Required: there is no fan-out here."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    branch: str = typer.Option(None, "--branch", help="Git branch to fetch (passed to get-app)."),
    if_not_present: bool = typer.Option(
        False,
        "--if-not-present",
        help=(
            "Idempotent: if the app is already installed on the site, skip it and "
            "exit 0 instead of refusing. Does NOT re-install or re-run install "
            "hooks - it only reports the app as already present."
        ),
    ),
    with_deps: bool = typer.Option(False, "--with-deps", help=_AXI_WITH_DEPS_HELP),
    dep_source: list[str] = typer.Option(None, "--dep-source", help=_AXI_DEP_SOURCE_HELP),
    detach: bool = typer.Option(False, "--detach", help=_DETACH_HELP),
    request_id: str = typer.Option(None, "--request-id", help=_REQUEST_ID_HELP),
) -> None:
    """Ensure and install ONE app on ONE named site; emit the report as TOON.

    `--detach` runs the same install as a durable job and returns its id at once;
    `--request-id` makes repeating the call return that job.

    Before anything is fetched, the app's declared Frappe range and required apps are
    read at the ref that will land (`cwcli axi apps plan` shows the same plan without
    acting). A range that does not fit the bench refuses, exit 1, with nothing
    fetched, as does a repository whose package name the bench already holds from
    another repository or whose `requires-python`/`engines.node` the bench cannot
    meet; there is deliberately no override flag here (no named beneficiary, the
    M1 rule), the human verb's `--ignore-frappe-range` is the escape hatch. Missing
    required apps are exit 2 naming `--with-deps`, which consents to fetch and install
    them on the site first. That stays inside this verb's safe half: each required app
    is one the site does not have, and an app already installed is never touched.

    An app absent from apps/ is fetched with bench get-app; an app already present
    skips that fetch and proceeds to the site installation.

    Installing an app is the first step of essentially any Frappe app work, and
    without this verb it was the one routine operation with no agent-surface form,
    forcing a drop to the raw human command.

    It exists even though `axi apps uninstall` does not, and the difference is the
    threat each faces. The 2026-07-15 deferral of install/uninstall named ONE
    danger: an agent DESTROYING SITE DATA, because `bench uninstall-app` drops the
    app's tables. That reason is real, but it covers uninstall unconditionally and
    install only in one case - installing over an app a site already has, where the
    app's own install hooks re-run against existing rows. Installing an app a site
    does NOT have creates that app's own tables and touches no other app's data.
    So the verb is scoped to exactly the safe half and refuses the other, rather
    than being withheld whole or opened wide.

    Two guards, each against a named threat:

    - **`--site` is REQUIRED** (the human verb defaults to every site on the bench).
      An unqualified fan-out is how an agent reaches a site it did not provision and
      never named. This follows `axi run-tests`' captain ruling S1 - when the effect
      is unbounded, defaulting the target is the wrong default - and it holds for
      the same reason: `install-app` runs the app's `after_install`, which is
      arbitrary Python from the repository being installed, against a live database.
    - **The app must not already be installed on that site** (`require_absent`,
      enforced in the core BEFORE anything is fetched). Refused as
      CONFLICT/`app.already_installed`, exit 1, naming `axi apps checkout` to move
      the ref, `axi apps update` to pull and migrate, and the human verb for a
      genuine reinstall. A site whose app list cannot be READ is refused too
      (PRECONDITION/`app.install_state_unknown`) - an unreadable state must never
      degrade to "nothing is installed there".

    There is deliberately NO flag to bypass the second guard. A `--force` here has
    no named beneficiary in the workflow this serves (install, checkout a ref,
    migrate, test) and its mere existence invites its use - captain ruling M1 on
    `axi migrate`'s absent `--skip-maintenance`. The escape hatch is the human verb,
    which is where a human confirms a reinstall.

    The already-installed case is, BY DEFAULT, deliberately NOT reported as an
    idempotent exit-0 no-op, against the general AXI rule that an already-satisfied
    desired state is a success. The desired state here is "installed FROM this
    branch", and cwcli cannot confirm the copy already on the site matches the
    requested `--branch`, so a silent exit 0 would assert something it has not
    verified.

    `--if-not-present` opts INTO the idempotent reading for a caller that just wants
    the app present: an app already installed on the site is then SKIPPED (reported
    as an `ok` `skip-install` row, its install hooks NOT re-run) and the verb exits
    0. It is not a bypass of the safety the refusal guards - it never re-installs
    over existing data - it is the honest "ensure installed" answer, so a CI step can
    trust the exit code (a genuine install failure still exits 1) instead of
    swallowing every failure with `|| true`. It is NOT a `--force`: there is still
    no way to make the verb re-run install hooks over an app the site already has.

    NO --yes and no auto-start: a stopped project is a usage error naming
    `cwcli start`, as every bench-scoped axi verb already does. The private-repo
    fetch rides the SAME credential bridge as `apps update`/`apps checkout`, so this
    borrows the host's `gh`/`glab` auth for an in-container fetch without the raw
    token ever entering the container; it is inert for public repos.
    """
    _refuse_request_id_without_detach(request_id, detach)
    if detach is True:  # a direct call (tests) leaves Typer's default object here
        _start_job(
            "apps-install",
            {"project": project, "bench": bench},
            {
                "apps": [app_name],
                "sites": [site],
                "branch": branch,
                "if_not_present": if_not_present,
                "require_absent": not if_not_present,
                "with_deps": with_deps is True,
                "dep_sources": _axi_dep_sources(dep_source),
            },
            request_id=request_id,
        )
    try:
        result = core_apps.install_apps(
            project,
            [app_name],
            bench=bench,
            sites=[site],
            branch=branch,
            auto_start=False,
            # --if-not-present is the opt-in idempotent path; without it the
            # already-installed refusal (require_absent) stays the default.
            require_absent=not if_not_present,
            if_not_present=if_not_present,
            with_deps=with_deps is True,
            dep_sources=_axi_dep_sources(dep_source),
            on_event=_checkout_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries an AppsReport
    report = result.data

    # An install changes the bench's apps and the site's installed set, so refresh
    # the cache whenever any step landed, matching the human verb. A failed recache
    # is a stderr warning, NOT a non-zero exit: the install itself landed, and
    # failing here would make an agent retry a mutation that already succeeded.
    warnings = list(result.warnings)
    if any(r.ok for r in report.results) and not cache.recache_project(
        project, bench_path=report.bench_path, warnings=warnings
    ):
        print(
            f"Warning: install completed, but re-caching '{project}' failed; "
            "run 'cwcli inspect --update' to refresh.",
            file=sys.stderr,
            flush=True,
        )

    emit_result(report, warnings=warnings)
    # The exit code reads report.ok, NOT result.status: a failed step is a
    # WARNING-shaped envelope, and WARNING maps to exit 0 everywhere else, so a
    # status-driven code would report success for an install that failed.
    raise typer.Exit(0 if report.ok else 1)


# ------------------------------------------------------------------- migrate / tests


def _bench_op_narrate(event) -> None:
    """The bench command's own bytes, to STDERR.

    Forwards :class:`BenchOpOutput` verbatim and UNPARSED, on the same reasoning
    ``_checkout_narrate`` forwards git's bytes and ``_init_narrate`` deliberately
    does not: neither a migrate nor a test run is a supervised process, so neither
    writes to a log ``cwcli logs`` can serve afterwards. The name of the patch that
    blew up, and the assertion that failed, exist ONLY here. Dropping them leaves a
    failure reported as a bare ``ok: false`` and an agent with no next move.

    Deliberately NOT summarized into pass/fail counts: cwcli does not own the test
    runner's output format, and the guess would be wrong the first time a suite used
    a different runner.

    Everything goes to stderr, so the one-TOON-document contract on stdout holds.
    """
    if isinstance(event, core_bench_ops.BenchOpCommand):
        print(f"$ {event.command}", file=sys.stderr, flush=True)
    elif isinstance(event, core_bench_ops.BenchOpOutput):
        print(event.text, end="", file=sys.stderr, flush=True)
    elif isinstance(event, core_bench_ops.BenchOpNotice):
        # Interrupt cleanup could not confirm the orphaned migrate stopped: say so
        # plainly on stderr (an interrupt returns no TOON report to carry it).
        print(event.message, file=sys.stderr, flush=True)


@app.command("migrate")
def axi_migrate(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Option(
        None, "--site", "-s", help="Site to migrate (default: the bench's default site)."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Run 'bench migrate' against ONE site under maintenance mode; emit the report as TOON.

    The gap `axi apps update` leaves. That verb migrates too, but only as the tail
    of a `git pull` across every named app - so an agent that has just pinned a
    feature branch with `axi apps checkout` cannot migrate without a pull that moves
    the ref it pinned. This is the migrate on its own.

    BLAST RADIUS, stated plainly: this applies every pending schema patch from every
    installed app to the site's LIVE database. It ALTERs tables and runs patch code
    the apps ship, it is not transactional across patches, and cwcli has no rollback
    - a patch that fails partway leaves the database partially migrated. Recovery is
    from a backup. Compose `cwcli axi backup <project> --site <site>` first if the
    data matters; this verb deliberately does not take one for you, because
    `axi apps update` does not either and a silent backup is not a guard.

    Safety posture, each guard against a named threat:

    - EXACTLY ONE site per invocation, never a fan-out (an agent that ran this
      discovering it migrated four sites, which is what `apps update` does because
      there the APP is the subject). The RESOLVED site is in the report, so what was
      acted on can always be read back.
    - Maintenance mode is enabled first and a failed enable REFUSES the migrate
      (migrating a site still serving live traffic). It is disabled in a `finally`,
      and a site left in maintenance is reported as `maintenance_left_on` and fails
      the verb, because that site is DOWN and the agent must know. There is NO
      --skip-maintenance: a flag that removes the gate has no named beneficiary.
    - A site whose migrate lock is genuinely held is REFUSED before maintenance mode
      is touched, naming `cwcli unlock` as the remedy. An unheld leftover lock file
      does not block migration.
    - NO --yes and no auto-start (an agent starting containers a user deliberately
      stopped): a stopped project is a usage error naming `cwcli start`.

    bench's own output goes to stderr in full and unparsed - the failing patch names
    itself there and nowhere else.
    """
    try:
        result = core_bench_ops.migrate_site(
            project, site=site, bench=bench, auto_start=False, on_event=_bench_op_narrate
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a BenchOpReport
    report = result.data
    emit_result(report, warnings=result.warnings)
    if not report.ok:
        # Contextual disclosure (AXI section 9) on failure only: a successful migrate
        # fully answers the query, and a help line there would be noise. A preflight
        # refusal already names its cause and remedy, so logs only help when
        # `bench migrate` itself ran and failed.
        migrate_ran_and_failed = any(r.action == "migrate" and not r.ok for r in report.results)
        if migrate_ran_and_failed:
            typer.echo(toon.kv("help", f"read the failure with 'cwcli axi logs {project}'"))
    # The exit code reads report.ok, NOT result.status: a failed step is a
    # WARNING-shaped envelope, and WARNING maps to exit 0 everywhere else.
    raise typer.Exit(0 if report.ok else 1)


@app.command("run-tests")
def axi_run_tests(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Option(
        None, "--site", "-s", help="Site to run the tests against. REQUIRED: no default."
    ),
    app_name: str = typer.Option(
        None, "--app", help="App whose test suite to run. REQUIRED: no default."
    ),
    module: str = typer.Option(
        None,
        "--module",
        help="Narrow the run to ONE dotted test module (e.g. myapp.tests.test_thing).",
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Run 'bench run-tests' for ONE app against ONE named site; emit the report as TOON.

    BLAST RADIUS, stated plainly: this imports and executes the app's OWN test
    modules inside the container, against the named site's live database. cwcli
    cannot bound what that code does, because it IS the repository's code - a Frappe
    test suite creates, modifies and deletes records. Honestly: arbitrary Python from
    the repository under test, executed against a live site. Point it at a dedicated
    test site; cwcli cannot tell one from a site holding real data, so that is a
    practice it states and cannot enforce.

    This is NOT the `axi run`/`axi exec` passthrough that stays deferred, and the
    distinction is who AUTHORS the command: there, the agent supplies an unbounded
    command string; here it SELECTS an app whose tests already exist in the bench,
    put there by a human's `apps install` or `apps checkout`. No parameter on this
    verb can express a second command.

    Safety posture, each guard against a named threat:

    - --site is REQUIRED with NO default-site fallback (an agent running a
      destructive suite against whatever site happened to be the bench default,
      having never named it). This deliberately diverges from `axi backup`,
      `axi unlock` and `axi migrate`, which all default: for those, cwcli can state
      exactly what the operation does to the site, and here it cannot. When the
      effect is unbounded, defaulting the target is the wrong default.
    - --app is REQUIRED (a bare `bench run-tests` running every installed app's
      suite, including frappe's own, against that site).
    - NO --yes and no auto-start: a stopped project is a usage error naming
      `cwcli start`.

    --module narrows the run to one dotted test module. It only ever REDUCES what
    executes, so unlike --site and --app it needs no guard; it exists because the
    single-module iteration every fix loop runs had no form here and dropped to a
    raw `cwcli run`, which is exactly the escape hatch this verb closes.

    The runner's output goes to stderr in FULL and UNPARSED - cwcli does not own
    that format, so it reports only the honest pass/fail and forwards the rest.
    """
    missing = [flag for flag, value in (("--site", site), ("--app", app_name)) if not value]
    if missing:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "run_tests.target_required",
                f"Missing required flag(s): {', '.join(missing)}.",
                hint=(
                    "run-tests executes the app's own test code against a live site, so "
                    "both the site and the app must be named explicitly; there is no default"
                ),
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))

    try:
        result = core_bench_ops.run_tests(
            project,
            site=site,
            app=app_name,
            module=module,
            bench=bench,
            auto_start=False,
            on_event=_bench_op_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a BenchOpReport
    report = result.data
    emit_result(report, warnings=result.warnings)
    if not report.ok:
        typer.echo(toon.kv("help", "the failing test's own output is on stderr"))
    raise typer.Exit(0 if report.ok else 1)


@app.command("build")
def axi_build(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    app_name: str = typer.Option(
        None, "--app", help="Build only this app's assets (default: the whole bench)."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Run 'bench build' to compile the bench's assets; emit the report as TOON.

    The third member of the proof loop `migrate` and `run-tests` already cover. An
    app whose JS or CSS changed is not visibly changed until its assets are
    rebuilt, so `apps checkout` of a front-end-bearing branch had no callable way
    to finish the job and dropped to a raw `cwcli run` - the escape hatch these
    verbs exist to close.

    It carries no guards because it has nothing to guard: a build compiles asset
    sources and writes under `sites/assets`, touching no database, running no
    patch, and needing no site. That is also why the report's `site` is null here -
    naming one would state that a site was acted on when none was. `--app` only
    narrows the work.

    NO --yes and no auto-start: a stopped project is a usage error naming
    `cwcli start`. Build output goes to stderr in full and unparsed.
    """
    try:
        result = core_bench_ops.build_assets(
            project, app=app_name, bench=bench, auto_start=False, on_event=_bench_op_narrate
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a BenchOpReport
    report = result.data
    emit_result(report, warnings=result.warnings)
    if not report.ok:
        typer.echo(toon.kv("help", "the build's own output is on stderr"))
    raise typer.Exit(0 if report.ok else 1)


@app.command("setup-wizard")
def axi_setup_wizard(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Argument(..., help="The site whose setup wizard to complete."),
    country: str = typer.Option(
        None, "--country", help="Setup wizard country (default: United States)."
    ),
    currency: str = typer.Option(None, "--currency", help="Setup wizard currency (default: USD)."),
    timezone: str = typer.Option(None, "--timezone", help="Setup wizard timezone (default: UTC)."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
) -> None:
    """Headlessly complete an EXISTING site's Frappe setup wizard; emit the report as TOON.

    The standalone twin of `axi init --complete-setup`, sharing its exact
    implementation (`core.bench_ops.complete_setup_wizard`) - for a site that was
    created before this existed, or by anything other than cwcli (a bare `bench
    new-site`), and is stuck in the setup-wizard state: `desktop:home_page` stays
    `setup-wizard` and a non-System-Manager desk renders with no navbar.

    Runs the SAME whitelisted Frappe RPC a human finishing the wizard in a
    browser triggers - `frappe.desk.page.setup_wizard.setup_wizard.setup_complete`
    - via `bench execute ... --kwargs`, with the args dict the wizard UI would
    have submitted (System Settings' country/currency/timezone/language).

    IDEMPOTENT: Frappe's own `setup_complete` checks `frappe.is_setup_complete()`
    first and no-ops (under an advisory lock) when the site is already set up, so
    re-running this against an already-completed site is always safe. The report's
    `already_complete` field says whether this call found it already done.

    No user is created: `email`/`full_name`/`password` are deliberately left out
    of the args dict, so the Administrator account cwcli's own `init` already
    provisioned is left untouched.

    NO --yes and no auto-start: a stopped project is a usage error naming
    `cwcli start`.
    """
    try:
        result = core_bench_ops.complete_setup_wizard(
            project,
            site=site,
            bench=bench,
            country=country,
            currency=currency,
            timezone=timezone,
            auto_start=False,
            on_event=_bench_op_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a SetupWizardReport
    report = result.data
    emit_result(report, warnings=result.warnings)
    raise typer.Exit(0 if report.ok else 1)


# ---------------------------------------------------------------------------- config


@app.command("config")
def axi_config() -> None:
    """Report the effective cwcli configuration; emit it as one TOON document; READ-ONLY.

    The aggregate the AXI standard asks a read verb to be: search paths,
    auto-inspect state (config, live daemon, boot hook - three stores,
    reported separately), credential-bridge state, tips, and the
    config-file/cache-DB locations in ONE call, because the follow-up call is
    the expensive token cost.

    Deliberately carries NO mutating flags, and no config-mutating axi verb
    exists (paths add/remove, cache clear, auto-inspect enable/disable): an
    agent rewriting the user's search paths or wiping the cache is a product
    decision on its own evidence, not a consequence of the config migration -
    the `axi apps uninstall` deferral discipline. A test asserts the
    registry absence so "deliberately not built" cannot be misread as
    "forgotten".
    """
    try:
        result = core_config.show_config()
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    assert result.data is not None  # show_config always returns a ConfigReport
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0)


# ------------------------------------------------------------------------------ doctor


@app.command("doctor")
def axi_doctor() -> None:
    """Run the system-wide, read-only environment preflight; emit it as one TOON document.

    Answers "can cwcli operate on this machine at all" - Docker, cwcli's own
    on-disk footprint, storage, sendme, and the gh/glab credential-bridge
    dependencies - as a single fast, non-interactive read, so a fleet can gate a
    run on it before driving any instance. Every check's ``status`` token
    (``pass``/``warn``/``fail``) is machine-readable; an agent gates on the
    token, never on parsing ``detail`` prose (the ``where``/``inspect``
    precedent).

    Strictly read-only: no check starts a container, installs anything, writes a
    config file, or triggers an interactive login flow. Always runs every check
    (no ``--fast``/selection flags - the surviving check set is already
    fast-band).

    Exit codes mirror the human ``cwcli doctor`` (the maintainer's ruled
    contract, identical on both surfaces): 0 when every check is pass/warn, 1
    when any check fails. A WARN never blocks - doctor is a chainable preflight
    gate and cosmetic findings must not stop a script.
    """
    result = core_doctor.run_all()
    report = result.data
    assert report is not None  # run_all always returns a DoctorReport

    emit_result(report)
    raise typer.Exit(0 if report.ok else 1)


# ------------------------------------------------------------------------------- init


_INIT_PHASE_LABELS = {
    "bench_init": "Initializing bench",
    "new_site": "Creating site",
}


def _init_narrate(event) -> None:
    """Coarse phase-level progress to STDERR (design question 1).

    Writes only a label derived from ``InitStepStart`` and ``InitNotice.text``
    - never ``InitOutput`` (raw bench exec bytes, noise an agent does not
    parse; that is what ``cwcli logs`` is for) and never ``InitTrace``
    (verbose diagnostics). The core guarantees no event field carries a secret
    value, and neither of the fields used here is ever a secret.

    Some of the longest-running phases (``bench_init``, ``new_site``) carry
    only ``item`` and no ``message``; those must still narrate so an agent
    watching stderr for liveness doesn't see a silent gap during the bulk of
    init's wall-clock time.
    """
    if isinstance(event, core_init.InitStepStart):
        if event.message:
            print(event.message, file=sys.stderr, flush=True)
        elif event.item:
            label = _INIT_PHASE_LABELS.get(event.phase, event.phase)
            print(f"{label}: {event.item}", file=sys.stderr, flush=True)
    elif isinstance(event, core_init.InitNotice):
        print(event.text, file=sys.stderr, flush=True)


@app.command("init")
def axi_init(
    project: str = typer.Argument(..., help="The Docker Compose project name to create."),
    port: int = typer.Option(
        8000, "--port", help="Starting port; creates {port}-{port+5} (web) and +1000 (socketio)."
    ),
    bench: str = typer.Option(
        "frappe-bench",
        "--bench",
        help="NAME of the new bench to create (NOT the --bench <index|label> selector other "
        "verbs use; init creates a bench, it does not select one).",
    ),
    site: str = typer.Option(
        "development.localhost",
        "--site",
        help="Primary site to create: any hostname/FQDN or IPv4 address; .localhost names "
        "are recommended for local development (they resolve without DNS).",
    ),
    bench_parent: str = typer.Option(
        "/workspace",
        "--bench-parent",
        help="Directory inside the container to create the bench in.",
    ),
    frappe_branch: str = typer.Option(
        None,
        "--frappe-branch",
        help="Frappe branch/tag for bench init (e.g. version-16 or v16.26.3). "
        "Mutually exclusive with --version.",
    ),
    version: str = typer.Option(
        None,
        "--version",
        help="Frappe version resolved by shape: a bare major (16 -> version-16) or a full "
        "semantic version (16.26.3 -> v16.26.3). Mutually exclusive with --frappe-branch.",
    ),
    frappe_url: str = typer.Option(
        None,
        "--frappe-url",
        help="Custom Frappe repository URL to build from (a fork), passed to 'bench init "
        "--frappe-path'. Omit for the default frappe/frappe repo. Pair with --frappe-branch "
        "to check out the fork's branch.",
    ),
    db_root_password: str = typer.Option(
        None,
        "--db-root-password",
        help="MariaDB root password; on a new instance it becomes MariaDB's root password and "
        "is remembered for later commands. Falls back to the CWCLI_DB_ROOT_PASSWORD env var, "
        "then the instance's remembered password, then '123'.",
    ),
    admin_password: str = typer.Option(
        None,
        "--admin-password",
        help="Site administrator password (used verbatim). RECOMMENDED: set the "
        "CWCLI_ADMIN_PASSWORD env var instead (the flag lands on the argv, visible in "
        "process listings and shell history). Required: this surface never generates one.",
    ),
    reuse_bench: bool = typer.Option(
        None,
        "--reuse-bench/--no-reuse-bench",
        help="When the bench directory already exists: --reuse-bench reuses it, --no-reuse-bench "
        "requires a fresh --bench name. Omit both and an existing bench is a usage error.",
    ),
    install_erpnext: bool = typer.Option(
        False, "--install-erpnext", help="Install ERPNext onto the created site."
    ),
    erpnext_branch: str = typer.Option(
        "version-16", "--erpnext-branch", help="ERPNext branch (used with --install-erpnext)."
    ),
    start_services: bool = typer.Option(
        True,
        "--start/--no-start",
        help="After creating the bench+site, start its dev services (supervisord over "
        "'bench start') so init leaves a running bench. --no-start creates without "
        "starting, for automation/CI. Distinct from container startup, which stage 1 "
        "always brings up regardless of this flag.",
    ),
    skip_assets: bool = typer.Option(
        False,
        "--skip-assets",
        help="Pass --skip-assets to 'bench init' (and the ERPNext get-app) to skip the "
        "memory-hungry JS/CSS build, for test benches that never serve a UI. The web UI will "
        "not render until assets are built; the init.assets_skipped warning names the command. "
        "A new bench's Procfile also leaves out 'watch', so starting it does not build them.",
    ),
    uid: int = typer.Option(
        None,
        "--uid",
        help="Override the uid/gid the container 'frappe' user is aligned to, instead of the "
        "host's own uid/gid. Mainly for a root-uid host (e.g. a CI runner running as uid 0): "
        "aligning to 0 would collide with the container's own root user and break bench's PATH, "
        "so that case already falls back to a safe default automatically (reported in `warnings`); "
        "as root, pass --uid to choose a specific uid instead. Must be a positive, non-root "
        "integer; a non-root user may pass only their own uid.",
    ),
    complete_setup: bool = typer.Option(
        False,
        "--complete-setup",
        help="After the site is created, headlessly complete its Frappe setup wizard (same "
        "effect as finishing it in a browser) so 'desktop:home_page' leaves 'setup-wizard' and "
        "a non-System-Manager desk renders with its navbar. Without this flag a fresh site is "
        "left exactly as before: in the unfinished setup-wizard state.",
    ),
    setup_country: str = typer.Option(
        None,
        "--country",
        help="Setup wizard country (default: United States). Requires --complete-setup.",
    ),
    setup_currency: str = typer.Option(
        None, "--currency", help="Setup wizard currency (default: USD). Requires --complete-setup."
    ),
    setup_timezone: str = typer.Option(
        None, "--timezone", help="Setup wizard timezone (default: UTC). Requires --complete-setup."
    ),
) -> None:
    """Provision a new instance, bench, and site; emit the report as TOON (never prompts).

    BLOCKS for the full 10-20 minute provisioning run and emits ONE terminal
    `InitReport` TOON document on stdout when it finishes, exactly as `axi apps
    update` blocks on a long update - streaming N documents would break the
    one-TOON-document contract. Coarse phase progress goes to STDERR; for live or
    deeper progress, run `cwcli logs <project>` / `cwcli status <project>` from a
    second shell. Running several `axi init` calls in parallel can OOM-kill the
    host on a memory-constrained machine - serialize them. Adding a bench to an
    already-running instance never disturbs it or its other benches: the frappe
    container is never pulled, recreated, or restarted, so every already-serving
    bench keeps running throughout. Re-running against a stopped instance starts
    its existing containers as they are, without pulling images or recreating
    them, so its benches keep their Python environments. If the re-run would
    change that instance's compose settings, such as a different `--port` on an
    instance still on the default port range (8000-8005), it refuses with exit 1
    (`instance.settings_changed`) and names each change; remove the instance
    with `cwcli rm` (which backs it up) and run init again, or rerun without the
    changed options. For an instance created on another `--port` or widened by
    `cwcli scale`, it does not compare `--port`. An instance whose frappe
    container has never started, such as one left by a first init that failed
    at `docker compose up`, has no bench to protect, so it neither refuses nor
    skips recreation there: it pulls images and recreates the containers with
    the new options.

    After the bench+site is created, dev services start by default (reusing the
    same `core.start` behind `cwcli start`/`axi start`), so this leaves a running
    bench; `--no-start` skips it. A start failure degrades to a stderr warning and
    does NOT fail the verb or change its exit code - the bench was already created.

    The site admin password comes from the CWCLI_ADMIN_PASSWORD env var
    (recommended) or --admin-password (the flag lands on the argv - see its help);
    the flag wins if both are set. With NEITHER set the verb refuses (exit 2)
    naming both - it never generates a password and never prompts. The MariaDB
    root password takes the same shape via CWCLI_DB_ROOT_PASSWORD / --db-root-password
    (default: the instance's remembered password, else '123'); on a new instance it
    becomes MariaDB's own root password and is remembered for rm-site/rm-bench/restore.

    The interactive decisions the human `cwcli init` prompts for become
    non-prompting errors: an existing bench with neither --reuse-bench nor
    --no-reuse-bench is a usage error (exit 2) naming both; a port conflict names
    --port (exit 1); containers that do not come up point at `cwcli status` /
    `cwcli logs` (exit 1). There is no --auto-start (compose `cwcli axi start`
    then re-run) and no --verbose (stdout is always TOON).

    --complete-setup runs the site's Frappe setup wizard headlessly right after
    creation (--country/--currency/--timezone tune it; omitted ones get sensible
    defaults), and its outcome rides as a `setup_wizard` block inside this SAME
    document - see `cwcli axi setup-wizard --help` for the standalone verb that
    completes an EXISTING site's wizard, which shares this exact implementation.
    """
    if (setup_country or setup_currency or setup_timezone) and not complete_setup:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "init.setup_flags_without_complete_setup",
                "--country/--currency/--timezone require --complete-setup.",
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))

    resolved_admin = admin_password or os.environ.get("CWCLI_ADMIN_PASSWORD")
    if not resolved_admin:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "init.admin_password_required",
                "No administrator password supplied. Set the CWCLI_ADMIN_PASSWORD environment "
                "variable or pass --admin-password.",
                hint="the agent surface never generates or prompts for a password",
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))
    db_root = db_root_password or os.environ.get("CWCLI_DB_ROOT_PASSWORD") or None

    # Fail-fast on a bad project/site name or --uid BEFORE stage 1 (the human
    # init's ordering): the core re-validates in init_bench, but that runs only
    # after compose has brought real containers up, which a usage error must never
    # leave behind. Normalizing the project name here (Docker Compose lowercases it,
    # and validate_project_slug does the same) is load-bearing, not cosmetic: the
    # post-creation steps below (dev-services start, recache, setup wizard) look the
    # container up by this name, so a mixed-case argument would resolve nothing and
    # they would fail "project not found" - exactly what the human init avoids by
    # threading the normalized name everywhere.
    try:
        project = core_init.validate_project_slug(project)
        site = core_init.validate_new_site_name(site)
        core_init.check_uid_override(uid)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    # Resolve the Frappe ref (flag fusion is frontend UX, the human-init precedent).
    if frappe_branch is not None and version is not None:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "init.flag_conflict",
                "--frappe-branch and --version are mutually exclusive; pass only one.",
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))
    try:
        if version is not None:
            frappe_ref = core_init.resolve_frappe_ref(version)
        elif frappe_branch is not None:
            frappe_ref = frappe_branch
        else:
            frappe_ref = core_init.DEFAULT_FRAPPE_BRANCH
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    # Stage 1: the instance. A NEEDS_CHOICE here is the readiness-poll timeout;
    # the containers are init's OWN, so it is an operational error (exit 1)
    # pointing at status/logs, not the generic "start it first" usage error.
    try:
        instance_result = core_init.init_instance(
            project,
            port=port,
            bench_parent=bench_parent,
            db_root_password=db_root,
            on_event=_init_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    if instance_result.status is CoreStatus.NEEDS_CHOICE:
        emit_axi_error(
            CwcliError(
                ErrorKind.NOT_RUNNING,
                "init.not_ready",
                f"Containers for '{project}' did not become ready.",
                hint=f"check 'cwcli status {project}' and 'cwcli logs {project}'",
            )
        )
        raise typer.Exit(1)

    # Stage 2: the bench + site. No re-invoke loop - an unresolved choice is an
    # error and the process exits; an agent re-runs with the missing flag.
    try:
        bench_result = core_init.init_bench(
            project,
            bench_name=bench,
            site_name=site,
            bench_parent=bench_parent,
            frappe_ref=frappe_ref,
            frappe_url=frappe_url,
            db_root_password=db_root,
            admin_password=resolved_admin,
            reuse_bench=reuse_bench,
            install_erpnext=install_erpnext,
            erpnext_branch=erpnext_branch,
            uid=uid,
            skip_assets=skip_assets is True,
            on_event=_init_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if bench_result.status is CoreStatus.NEEDS_CHOICE:
        choice = bench_result.choice
        assert choice is not None  # NEEDS_CHOICE always carries a Choice
        if choice.kind == "confirm_start":
            # A stage-2 race: the container stopped between the two stages.
            emit_axi_error(
                CwcliError(
                    ErrorKind.NOT_RUNNING,
                    "init.container_stopped",
                    f"The Frappe container for '{project}' is not running.",
                    hint=f"check 'cwcli status {project}' and 'cwcli logs {project}'",
                )
            )
            raise typer.Exit(1)
        # confirm_reuse_bench: a usage error naming --reuse-bench / --no-reuse-bench.
        emit_axi_choice_as_usage_error(choice)
        raise typer.Exit(2)

    assert bench_result.data is not None  # OK/WARNING always carries an InitReport
    report = bench_result.data

    recache_warnings: list = []
    if not cache.recache_project(project, bench_path=report.bench_path, warnings=recache_warnings):
        print(
            "Warning: bench created, but caching its bench path failed; "
            "run 'cwcli inspect --update' to refresh.",
            file=sys.stderr,
            flush=True,
        )

    if start_services:
        print("Starting dev services...", file=sys.stderr, flush=True)
        try:
            start_result = core_start.start(project, bench_path=report.bench_path, uid_override=uid)
        except Exception as e:
            print(
                f"Warning: bench created, but its dev services could not be started: "
                f"{getattr(e, 'message', str(e))}",
                file=sys.stderr,
                flush=True,
            )
        else:
            for warning in start_result.warnings:
                if warning.code in ("start.web_not_ready", "start.no_host_port"):
                    print(f"Warning: {warning.text}", file=sys.stderr, flush=True)

    setup_wizard_payload: dict | None = None
    setup_wizard_ok = True
    if complete_setup:
        print("Completing the setup wizard...", file=sys.stderr, flush=True)
        try:
            setup_result = core_bench_ops.complete_setup_wizard(
                project,
                site=report.site_name,
                bench_path=report.bench_path,
                country=setup_country,
                currency=setup_currency,
                timezone=setup_timezone,
                auto_start=False,
                on_event=_bench_op_narrate,
            )
        except CwcliError as error:
            setup_wizard_ok = False
            setup_wizard_payload = {"ok": False, "error": error.message}
        else:
            if setup_result.status is CoreStatus.NEEDS_CHOICE:
                # The container stopped in the window between bench creation and
                # here; the bench+site above are already real, so this degrades to
                # a reported failure rather than aborting before the InitReport
                # an agent needs is ever printed.
                setup_wizard_ok = False
                setup_wizard_payload = {
                    "ok": False,
                    "error": f"the frappe container for '{project}' is not running",
                }
            else:
                assert setup_result.data is not None  # OK/WARNING always carries a report
                setup_wizard_payload = asdict(setup_result.data)
                setup_wizard_ok = setup_result.data.ok

    # ONE document: the setup_wizard outcome, when requested, is a block inside
    # the SAME encode() call rather than a second emitted document.
    payload = asdict(bench_result.data)
    if setup_wizard_payload is not None:
        payload["setup_wizard"] = setup_wizard_payload
    typer.echo(toon.encode(payload, warnings=[*bench_result.warnings, *recache_warnings]))

    # Never exit 0 for a failed explicit request: --complete-setup was asked for,
    # so its own failure must be visible in the exit code, not just the payload.
    overall_ok = (
        bench_result.status in (CoreStatus.OK, CoreStatus.WARNING) and report.ok and setup_wizard_ok
    )
    raise typer.Exit(0 if overall_ok else 1)


# -------------------------------------------------------------------------------- rm


def _rm_narrate(event) -> None:
    """Removal progress to STDERR (never stdout, which carries only the TOON report).

    ``RmStep`` is the human spinner label and ``RmNotice`` its dim progress line;
    both are the only running account of which bench is being backed up and which
    volume is being destroyed, so they narrate here for liveness during a removal
    that can take minutes. ``RmTrace`` is dropped: it is the human verb's
    ``--verbose``-only diagnostic and this surface has no --verbose.
    """
    if isinstance(event, core_rm.RmStep):
        print(event.label, file=sys.stderr, flush=True)
    elif isinstance(event, core_rm.RmNotice):
        print(event.text, file=sys.stderr, flush=True)
    elif isinstance(event, core_rm.RmWarning):
        print(f"Warning: {event.text}", file=sys.stderr, flush=True)
        if event.hint:
            print(event.hint, file=sys.stderr, flush=True)
    elif isinstance(event, core_rm.RmError):
        print(f"Error: {event.text}", file=sys.stderr, flush=True)


@app.command("rm")
def axi_rm(
    project: str = typer.Argument(..., help="The Docker Compose project name to remove."),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="REQUIRED consent to permanently delete this instance. Grants ONLY consent; "
        "it never starts containers.",
    ),
    volumes: bool = typer.Option(
        True,
        "--volumes/--no-volumes",
        help="--no-volumes keeps the named volumes (databases, sites, files); containers, "
        "the project network, project directory, and cache entry are still removed.",
    ),
) -> None:
    """Permanently remove an instance; emit the outcome as TOON (never prompts).

    The agent surface for cwcli's only destructive verb. It was deferred on the
    reasoning that an agent DELIBERATELY deleting an instance is a different risk
    from a human accident, and that the fail-closed backup gate defends against
    accidents rather than intent - so the deferral was never about the gate being
    weak, it was about whether an agent should hold the capability at all. The
    captain answered that question on 2026-07-21; every safety property the human
    verb has is preserved here, and the two that are frontend-owned are re-decided
    below rather than inherited.

    `--yes` is REQUIRED and means ONLY consent. The human `cwcli rm --yes` fuses
    two meanings - skip the confirmation AND auto-start a stopped project for its
    backup - which is exactly the fusion `core.remove` was migrated to keep out of
    the core, and it must not be re-created here: an agent asking to delete an
    instance has not thereby asked to START one. So consent is the flag's whole
    meaning and there is NO auto-start on this surface (the `axi apps checkout`
    guard, against an agent starting containers a user deliberately stopped).

    A STOPPED project on the volume-deleting path is refused (NOT_RUNNING, exit 1)
      BEFORE anything is touched. A live `bench backup` needs a running project, so
      without the transient start there is no way to satisfy the gate. The refusal
      names `cwcli start <project>` (then re-run), `--no-volumes` (which preserves
      named-volume data while still removing the network), and the human verb for a
      deliberate backup-less delete.

    An orphan reaches `core.remove` for live resource discovery. Present named
      volumes or an unverified volume state are refused by the backup gate. A
      confirmed volume-free orphan needs no backup, so its network and project
      directory are cleaned under the defaults.

    There is deliberately NO `--no-backup`. That flag disables the C1 gate, the
      single guard between this verb and unrecoverable data loss, and on this
      surface it has no named beneficiary - the same reasoning that keeps
      `axi apps install` without a `--force` and `axi migrate` without a
      `--skip-maintenance` (captain ruling M1): a bypass flag's mere existence
      invites its use. The escape hatch is the human `cwcli rm --no-backup`, where
      a human confirms the loss.

    Everything else is the human verb's behaviour unchanged, because it lives in
    `core.remove`: the verified per-bench copy-out, the EARLY fail-closed gate that
    aborts before any container is removed (so a retry still has a live database to
    back up), the archive of conf/ and the project directory, the project's own
    compose network removal (`network_removed` in the TOON outcome; a network
    that could not be removed - typically something outside this project still
    attached to it - is a `failures` entry, never forced through), and a cache
    entry kept when any step failed. One project per invocation, never the human
    verb's variadic list or stdin pipe: a fan-out is how an agent reaches an
    instance it never named, and here that costs an instance.

    The exit code reads `outcome.failures`, NOT the envelope status - a partial
    removal is a WARNING-shaped envelope, which maps to exit 0 everywhere else and
    would report success for an instance that is still half there.
    """
    from .rm import _project_run_state

    if not yes:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "rm.consent_required",
                f"Refusing to remove '{project}' without explicit consent.",
                hint=(
                    "re-run with --yes to permanently delete this instance's containers, "
                    "named volumes (databases, sites, files), project network, and "
                    "project directory"
                ),
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))

    # The verified live backup is impossible without a running frappe container, and
    # this surface will not start one. Refuse here, before core.remove creates an
    # archive directory it cannot fill - the core's own not-running branch is the
    # fail-closed backstop behind this, not a substitute for it. Scoped to the
    # STOPPED case only: an orphan (no containers at all) is left to the core, which
    # distinguishes leftover volumes worth protecting from a project that is
    # genuinely gone - reporting the latter as "not running" would be a lie.
    if volumes and _project_run_state(project) == "stopped":
        emit_axi_error(
            CwcliError(
                ErrorKind.NOT_RUNNING,
                "rm.not_running",
                f"Refusing to remove '{project}': it is not running, so the verified "
                "database backup that gates volume deletion cannot be taken.",
                hint=(
                    f"start it with 'cwcli start {project}' and re-run, or pass --no-volumes "
                    f"to keep the data, or use 'cwcli rm {project} --no-backup' to delete "
                    "without a backup"
                ),
            )
        )
        raise typer.Exit(exit_for(ErrorKind.NOT_RUNNING))

    try:
        result = core_rm.remove(
            project, remove_volumes=volumes, no_backup=False, on_event=_rm_narrate
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    assert result.data is not None  # remove always returns an outcome
    outcome = result.data

    warnings = list(result.warnings)
    if not outcome.found:
        warnings.append(
            Message(code="rm.not_found", text=f"No instance named '{project}' was found.")
        )
    if outcome.failures and not outcome.backup_ok:
        # The core's gate hint names --no-backup, which does not exist here. Say
        # where that escape hatch actually lives so the refusal is actionable.
        warnings.append(
            Message(
                code="rm.backup_gate",
                text=(
                    "Nothing was deleted. Fix the backup failure and re-run, or use "
                    f"'cwcli rm {project} --no-backup' to delete without a backup."
                ),
            )
        )

    emit_result(outcome, warnings=warnings)
    # failures, NOT result.status: a partial removal is a WARNING-shaped envelope.
    raise typer.Exit(1 if outcome.failures else 0)


# --------------------------------------------------------------------------- rm-site


def _drop_site_narrate(event) -> None:
    """``bench drop-site``'s own bytes, to STDERR - the ``axi_migrate`` reasoning:
    a drop is not a supervised process, so its own bytes are the only place a
    mid-drop failure's reason exists. Everything goes to stderr so the
    one-TOON-document contract on stdout holds.
    """
    if isinstance(event, core_rm_site.DropSiteCommand):
        print(f"$ {event.command}", file=sys.stderr, flush=True)
    elif isinstance(event, core_rm_site.DropSiteOutput):
        print(event.text, end="", file=sys.stderr, flush=True)
    elif isinstance(event, core_rm_site.DropSiteNotice):
        print(event.text, file=sys.stderr, flush=True)


def _publish_narrate(event) -> None:
    """Each publish step as it starts and ends, to STDERR, so stdout stays one TOON document."""
    from ..core import publish as core_publish

    if isinstance(event, core_publish.PublishStepStart):
        print(event.message, file=sys.stderr, flush=True)
    elif isinstance(event, core_publish.PublishStepEnd):
        print(
            f"  {event.phase}: {event.status} {event.message}".rstrip(), file=sys.stderr, flush=True
        )
    elif isinstance(event, core_publish.PublishNotice):
        print(event.text, file=sys.stderr, flush=True)


@app.command("publish")
def axi_publish(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Argument(
        ..., help="The site; its name is the public domain, e.g. erp.example.com."
    ),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    detach: bool = typer.Option(False, "--detach", help=_DETACH_HELP),
    request_id: str = typer.Option(None, "--request-id", help=_REQUEST_ID_HELP),
) -> None:
    """Publish ONE site at its own name through this machine's DNS and proxy integrations; TOON.

    The same steps as the web UI's Publish site, run through the integrations that
    are on here (Cloudflare DNS for the record, Nginx Proxy Manager for the proxy
    host and its Let's Encrypt certificate), then a check that
    `https://<site>/api/method/ping` answers. The site's name is its public domain,
    so a `.localhost` site cannot be published.

    Each step reads what exists before it writes, so running it again repeats only
    what is missing, and a site that is already published is reported as done.
    The site itself is never touched: a failed publish leaves it as it was.

    `ok` is false, exit 1, when any step failed; `parts` names each step's state and
    its reason. With neither integration on it refuses, exit 1, naming them.
    A name already published for another instance or bench is refused; moving a
    publication, pointing a name at another address, or taking over one whose
    site is gone stay in the web UI, where an Admin does them.

    Step progress goes to stderr. A stopped project is a usage error naming
    `cwcli start`, as for every bench-scoped verb.
    """
    from ..core import publish as core_publish

    _refuse_request_id_without_detach(request_id, detach)
    if detach is True:  # a direct call (tests) leaves Typer's default object here
        try:
            core_publish.check_domain(site)  # a name that can never be published fails now
        except CwcliError as error:
            emit_axi_error(error)
            raise typer.Exit(exit_for(error.kind)) from None
        _start_job(
            "publish-site",
            {"project": project, "site": site, "bench": bench},
            {},
            request_id=request_id,
        )
    try:
        result = core_publish.publish_site(project, site, bench=bench, on_event=_publish_narrate)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)
    assert result.data is not None
    emit_result(result.data, warnings=result.warnings)
    # ok, NOT result.status: a failed step is reported, not raised.
    raise typer.Exit(0 if result.data.ok else 1)


@app.command("unpublish")
def axi_unpublish(
    site: str = typer.Argument(..., help="The published site's name (its domain)."),
) -> None:
    """Remove what cwcli created to publish a site: proxy host, certificate, DNS records; TOON.

    Each part is removed only while it still matches what cwcli wrote; anything
    changed by hand is left and reported in `left`, and a part that cannot be
    removed now (its integration off, its service unreachable) is in `failed` and
    stays recorded, so running it again finishes it. A name cwcli never published
    is a success with nothing removed. The site itself is never touched.
    """
    from ..core import publish as core_publish

    try:
        result = core_publish.unpublish_site(site, on_event=_publish_narrate)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    assert result.data is not None
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0 if result.data.ok else 1)


@app.command("rm-site")
def axi_rm_site(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    site: str = typer.Argument(..., help="The site to permanently drop."),
    bench: str = typer.Option(None, "--bench", help="Which bench: numeric index or label."),
    db_root_password: str | None = typer.Option(
        None,
        "--db-root-password",
        help="MariaDB root password used by 'bench drop-site' "
        "(default: the instance's remembered password, else '123').",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="REQUIRED consent to permanently drop this site's database and files.",
    ),
    if_present: bool = typer.Option(
        False,
        "--if-present",
        help="Idempotent: a site that is already gone is a success (already_absent: true, "
        "exit 0) instead of site.not_found (exit 1). A missing bench still fails.",
    ),
    detach: bool = typer.Option(False, "--detach", help=_DETACH_HELP),
    request_id: str = typer.Option(None, "--request-id", help=_REQUEST_ID_HELP),
) -> None:
    """Permanently drop ONE site; emit the outcome as TOON (never prompts).

    The per-site inverse of `axi init`: the warm-bench delivery model creates a
    new site per task on a shared, already-running bench and must drop it at
    teardown, and until this verb existed that had no agent-surface form. It
    never touches containers, volumes, or the project directory - only the one
    named site - so it carries none of `axi rm`'s whole-instance blast radius
    or that verb's deferral history; the instance and every other site on it
    keep running.

    `--yes` is REQUIRED: without it this is a usage error naming the flag,
    never a prompt. There is no `--force`-style bypass beyond it. NO auto-start:
    a stopped project is a usage error naming `cwcli start`, exactly as every
    other bench-scoped axi verb (`axi backup`, `axi unlock`, `axi migrate`)
    already refuses it.

    The site is backed up BEFORE it is dropped, with the same verified gate
    `axi rm` uses: `bench backup --with-files`, this run's database dump and file
    archives copied out to the managed host archive, and the dump checked
    non-empty there. If that fails, nothing is dropped and the error (exit 1)
    carries bench's own output. Only then does it run `bench drop-site
    --no-backup`.

    `bench drop-site` archives the dropped site's full directory - including
    site_config.json (its database credentials and, if set, its encryption
    key) - inside the container's own `archived/sites/` folder.
    Left there it would grow, unpruned, forever, so this copies that archive out
    beside the verified backup (`archived_host_path` in the report holds both)
    and, only once that copy is verified on disk, deletes the in-container copy (`archive_pruned_in_container: true`).
    Anything that could not be verified is left in place rather than deleted
    unbacked, and `ok: false` plus a warning names exactly what remains - a
    caller that only checks the exit code still learns it.

    bench's own output goes to stderr in full and unparsed.

    `--if-present` is for a caller that retries a drop whose answer it lost: a site
    the live check finds absent is reported as `already_absent: true` with exit 0,
    and nothing is backed up or dropped. Without it an absent site is
    `site.not_found` (exit 1), so a typo is never silently accepted.
    """
    if not yes:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "rm_site.consent_required",
                f"Refusing to drop site '{site}' without explicit consent.",
                hint="re-run with --yes to permanently drop this site's database and files",
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))

    _refuse_request_id_without_detach(request_id, detach)
    if detach is True:  # a direct call (tests) leaves Typer's default object here
        _start_job(
            "rm-site",
            {"project": project, "site": site, "bench": bench},
            {"if_present": if_present},
            request_id=request_id,
            consent=yes,
            secret_values={"db_root_password": db_root_password},
        )
    try:
        result = core_rm_site.drop_site(
            project,
            site,
            bench=bench,
            consent=yes,
            if_present=if_present,
            db_root_password=db_root_password,
            on_event=_drop_site_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a DropSiteOutcome
    outcome = result.data

    # Dropping a site changes the bench's site set, so refresh the cache
    # whenever this landed (a CwcliError above would have already returned
    # before this point, so reaching here always means the site was dropped).
    # A failed recache is a stderr warning, NOT a non-zero exit: the drop
    # already happened, and failing here would make an agent retry a mutation
    # that already succeeded.
    warnings = list(result.warnings)
    if not outcome.already_absent and not cache.recache_project(
        project, bench_path=outcome.bench_path, warnings=warnings
    ):
        print(
            f"Warning: site dropped, but re-caching '{project}' failed; "
            "run 'cwcli inspect --update' to refresh.",
            file=sys.stderr,
            flush=True,
        )

    emit_result(outcome, warnings=warnings)
    # ok, NOT result.status: a drop with an unsafe archive is a WARNING-shaped
    # envelope, which maps to exit 0 everywhere else and would hide leftover
    # in-container credentials behind a green exit code.
    raise typer.Exit(0 if outcome.ok else 1)


# --------------------------------------------------------------------------- rm-bench


def _rm_bench_narrate(event) -> None:
    """Every rm-bench event to STDERR (the `_drop_site_narrate` reasoning): the
    per-site `bench drop-site` output and progress notes are not supervised-process
    logs, and they must not touch stdout, which carries the one TOON document.
    """
    if isinstance(event, core_rm_bench.BenchRmCommand):
        print(f"$ {event.command}", file=sys.stderr, flush=True)
    elif isinstance(event, core_rm_bench.BenchRmOutput):
        print(event.text, end="", file=sys.stderr, flush=True)
    elif isinstance(event, (core_rm_bench.BenchRmNotice, core_rm_bench.BenchRmStep)):
        text = getattr(event, "text", None) or getattr(event, "label", "")
        print(text, file=sys.stderr, flush=True)
    elif isinstance(event, core_rm_bench.BenchRmWarning):
        print(f"Warning: {event.text}", file=sys.stderr, flush=True)
        if event.hint:
            print(event.hint, file=sys.stderr, flush=True)


@app.command("rm-bench")
def axi_rm_bench(
    project: str = typer.Argument(..., help="The Docker Compose project name."),
    bench: str = typer.Option(
        None, "--bench", help="Which bench to remove: numeric index or label (see 'axi benches')."
    ),
    db_root_password: str | None = typer.Option(
        None,
        "--db-root-password",
        help="MariaDB root password used by 'bench drop-site' "
        "(default: the instance's remembered password, else '123').",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="REQUIRED consent to permanently remove this bench and drop its sites.",
    ),
) -> None:
    """Permanently remove ONE bench; emit the outcome as TOON (never prompts).

    The bench-scoped sibling of `axi rm` (whole instance) and `axi rm-site` (one
    site). A bench has no dedicated container or named volume - it is a directory
    on the instance's shared workspace bind mount whose sites live in the shared
    database - so this backs up and drops every site on the bench (deleting each
    site's database and files) and then deletes the bench directory. Every OTHER
    bench and every container keep running; it never touches the instance's
    containers, named volumes, or project directory.

    `--yes` is REQUIRED: without it this is a usage error naming the flag, never
    a prompt. NO auto-start: a stopped project is a usage error naming
    `cwcli start`, exactly as every other bench-scoped axi verb refuses it.

    A bench that is still running is refused (exit 1) naming
    `cwcli stop <project> --bench <selector>`: a live bench is never deleted out
    from under its own running code.

    Every site is backed up BEFORE any site is dropped, with the same verified
    gate `axi rm-site` uses (`bench backup --with-files`, the dump and file
    archives copied out to the managed host archive, the dump checked non-empty
    there); if any backup fails, nothing is dropped or deleted and the error
    (exit 1) carries bench's own output. Each site is then dropped with `bench
    drop-site --no-backup` and its archived site directory copied out beside its
    backup (`archived_host_paths` in the report) before the bench directory is
    deleted. If any site's archive could not be copied out, the directory is kept
    (to preserve that trapped archive), the site is reported in `sites_failed`,
    and `ok: false` with a non-zero exit.

    Each `bench drop-site`'s own output goes to stderr in full and unparsed.
    """
    if not yes:
        emit_axi_error(
            CwcliError(
                ErrorKind.USAGE,
                "rm_bench.consent_required",
                f"Refusing to remove a bench from '{project}' without explicit consent.",
                hint=(
                    "re-run with --yes to permanently remove this bench and drop its "
                    "sites' databases and files"
                ),
            )
        )
        raise typer.Exit(exit_for(ErrorKind.USAGE))

    try:
        result = core_rm_bench.remove_bench(
            project,
            bench=bench,
            consent=yes,
            db_root_password=db_root_password,
            on_event=_rm_bench_narrate,
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)

    assert result.data is not None  # OK/WARNING always carries a BenchRemovalOutcome
    outcome = result.data

    # Removing a bench changes the instance's bench set, so refresh the cache.
    # A failed recache is a stderr warning, NOT a non-zero exit: the removal
    # already happened, and failing here would make an agent retry a bench that
    # is already gone.
    warnings = list(result.warnings)
    if not cache.recache_project(project, bench_path=outcome.bench_path, warnings=warnings):
        print(
            f"Warning: bench removed, but re-caching '{project}' failed; "
            "run 'cwcli inspect --update' to refresh.",
            file=sys.stderr,
            flush=True,
        )

    emit_result(outcome, warnings=warnings)
    # ok, NOT result.status: a partial removal (a site's backup trapped in the
    # container) is a WARNING-shaped envelope, which maps to exit 0 everywhere
    # else and would report a green exit for an incomplete removal.
    raise typer.Exit(0 if outcome.ok else 1)


# ------------------------------------------------------------------------ self-update


@app.command("self-update")
def axi_self_update(
    check: bool = typer.Option(
        ..., "--check", help="Required. Report current vs latest; never upgrades."
    ),
    no_cache: bool = typer.Option(
        False, "--no-cache", help="Force a fresh PyPI lookup, ignoring the shared version cache."
    ),
) -> None:
    """Report whether a newer cwcli is available; emit the check as TOON; READ-ONLY.

    ``--check`` is REQUIRED: the mutating form is deliberately deferred, so this
    verb never upgrades anything. An agent upgrading the tool it is currently
    executing from, mid-session, is a question nobody has answered, and the
    original deferral's rationale was never recorded.

    Exits 0 on ANY successful read, including when an update IS available, and
    carries that fact in ``is_outdated``. This deliberately DIVERGES from the human
    `cwcli self-update --check`, which exits 1 so shell scripts can gate on it: on
    the agent surface a non-zero exit means an error, and a read verb that
    successfully answers "you are outdated" has not failed. The precedent is `axi
    status`, which exits 0 while reporting a fully offline project. A fail-open
    PyPI lookup is also a success (`latest: null` + a `pypi.unreachable` warning),
    because a read-only check must not punish a flaky network.
    """
    try:
        result = core_version.check(use_cache=not no_cache)
    except CwcliError as error:  # pragma: no cover - check is fail-open by contract
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None

    assert result.data is not None  # check always returns data
    emit_result(result.data, warnings=result.warnings)
    raise typer.Exit(0)


# ----------------------------------------------------------------------------------- setup


@app.command("setup")
def axi_setup() -> None:
    """Install the SessionStart hook into every detected agent harness; emit TOON.

    The ambient-context half of the AXI surface: without it, an agent only finds
    `cwcli axi` if a human names it. The hook runs the home view once per session,
    so the verb list and the live instances are already in the agent's opening
    context.

    Explicit opt-in by design - nothing installs a hook off an ordinary command,
    so this is the ONLY thing here that writes to the user's agent config. It is
    idempotent (an already-correct hook reports `unchanged` and is not rewritten)
    and repairs a stale executable path in place, so re-running it after a
    reinstall or a move is the fix rather than a duplicate entry.
    """
    outcomes = agent_hooks.install()
    rows = [
        {"agent": o.agent, "status": o.status, "path": _collapse_home(o.path)} for o in outcomes
    ]
    lines = [toon.table("agents", rows, ["agent", "status", "path"])]

    notes = [f"{o.agent}: {o.detail}" for o in outcomes if o.detail]
    if notes:
        lines.append(toon.block("notes", notes))

    lines.append(
        toon.block(
            "help",
            [
                "Restart the agent session to pick up the hook",
                "Run `cwcli axi` to see the same context the hook injects",
            ],
        )
    )
    typer.echo("\n".join(lines))
    raise typer.Exit(0)


# --------------------------------------------------------------------------------- storage

storage_app = AxiTyper(
    help="Log storage around the instances: Docker container logs, bench logs, the host journal."
)
app.add_typer(storage_app, name="storage")


def _emit_storage_result(result) -> None:
    """One TOON document for a storage verb; a choice fork is a usage error naming its flag."""
    if result.status is CoreStatus.NEEDS_CHOICE:
        assert result.choice is not None  # NEEDS_CHOICE always carries a Choice
        emit_axi_choice_as_usage_error(result.choice)
        raise typer.Exit(2)
    emit_result(result.data or {}, warnings=result.warnings)
    raise typer.Exit(0)


@storage_app.command("logs")
def axi_storage_logs(
    project: str = typer.Argument(None, help="One instance; omit for every instance."),
) -> None:
    """What the logs weigh, as TOON: each instance's Docker container logs (driver,
    rotation, size), its bench log files (current vs rotated), and the host journal.

    A read: the only container it may start is a short-lived read-only helper that
    measures the Docker log files when the daemon's data root is not readable from
    here. A stopped instance's bench logs are not measured (its container is down),
    and the report says so.
    """
    from ..core import log_storage as core_log_storage

    try:
        result = core_log_storage.report(project)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    assert result.data is not None
    emit_result(core_log_storage.to_dict(result.data), warnings=result.warnings)
    raise typer.Exit(0)


@storage_app.command("truncate-docker-logs")
def axi_storage_truncate_docker_logs(
    project: str = typer.Argument(..., help="The instance whose container logs to empty."),
    yes: bool = typer.Option(
        False, "--yes", help="REQUIRED consent: the containers' `docker logs` history is lost."
    ),
) -> None:
    """Empty every json-file container log of the instance and remove its rotated files.

    The daemon writes the log file in append mode, so emptying it is safe while the
    containers run; nothing inside a container is touched. Without ``--yes`` this is a
    usage error naming the flag (exit 2), never a prompt.
    """
    from ..core import log_storage as core_log_storage

    try:
        result = core_log_storage.truncate_docker_logs(project, consent=yes)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    _emit_storage_result(result)


@storage_app.command("set-docker-log-rotation")
def axi_storage_set_docker_log_rotation(
    project: str = typer.Argument(..., help="The instance whose compose file to update."),
    max_size: str = typer.Option("10m", "--max-size", help="Rotate each log at this size."),
    max_file: int = typer.Option(3, "--max-file", help="How many rotated files to keep."),
) -> None:
    """Write json-file log rotation (max-size, max-file) into every service of the
    instance's compose file.

    Running containers keep the log settings they were created with; the rotation
    binds when each container is next recreated. The report's ``rotation`` column
    shows which containers already have it live.
    """
    from ..core import log_storage as core_log_storage

    try:
        result = core_log_storage.set_docker_log_rotation(
            project, max_size=max_size, max_file=max_file
        )
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    _emit_storage_result(result)


@storage_app.command("prune-bench-logs")
def axi_storage_prune_bench_logs(
    project: str = typer.Argument(..., help="The instance whose bench logs to prune."),
    bench: str = typer.Option(
        None, "--bench", help="Which bench: numeric index or label. Omit for every bench."
    ),
    yes: bool = typer.Option(False, "--yes", help="REQUIRED consent to remove the rotated files."),
) -> None:
    """Remove the rotated log files (``*.log.1``, ``*.log.2.gz``, ...) under a bench's
    ``logs/`` and each of its ``sites/<site>/logs/``; every current log file is kept, so a running bench loses nothing it holds
    open. A stopped instance is refused (exit 1) naming ``cwcli start``, never started.
    Without ``--yes`` this is a usage error naming the flag (exit 2).
    """
    from ..core import log_storage as core_log_storage

    try:
        result = core_log_storage.prune_bench_logs(project, bench=bench, consent=yes)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    _emit_storage_result(result)


@storage_app.command("vacuum-journal")
def axi_storage_vacuum_journal(
    max_size: str = typer.Option(
        "500M", "--max-size", help="Keep at most this much journal (500M, 2G, ...)."
    ),
    max_time: str = typer.Option(
        "2weeks", "--max-time", help="Keep at most this much history (2weeks, 14d, ...)."
    ),
    yes: bool = typer.Option(
        False, "--yes", help="REQUIRED consent: older archived journal entries are deleted."
    ),
) -> None:
    """Trim the host's systemd journal (``journalctl --vacuum-size --vacuum-time``).

    Root only: when cwcli does not run as root this is refused (exit 1) and the hint
    names the ``sudo journalctl`` command to run instead. Without ``--yes`` this is a
    usage error naming the flag (exit 2), never a prompt.
    """
    from ..core import log_storage as core_log_storage

    try:
        result = core_log_storage.vacuum_journal(max_size=max_size, max_time=max_time, consent=yes)
    except CwcliError as error:
        emit_axi_error(error)
        raise typer.Exit(exit_for(error.kind)) from None
    _emit_storage_result(result)
