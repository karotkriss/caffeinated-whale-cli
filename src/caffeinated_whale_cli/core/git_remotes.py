"""Each app checkout's git remotes, shown with credentials masked, and checked.

A remote is only ever exercised by a fetch, so a wrong remote, or one whose URL
carries a credential that has since expired, stays invisible until an update fails
on it - after the backups, maintenance mode and the wait. This module makes the
remotes visible on the reads (``apps list``, ``inspect``, the web UI) and flags two
problems early:

- a URL with inline credentials (``https://user:token@host/...``): a token written
  into ``.git/config`` expires silently and bypasses the credential bridge;
- a remote that does not answer a quick, read-only ``git ls-remote`` (only on
  request: ``apps list --check-remotes``).

It is read-only: it never changes a remote. The raw URL never leaves
:func:`remote_lines`/:func:`read_remotes`; every DTO, message and error text carries
the masked form, so no credential reaches a log, a TOON document or the UI.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from . import credbridge
from .envelope import Message
from .errors import CwcliError

# Seconds one ls-remote may take before it counts as unreachable.
REMOTE_TIMEOUT = 8

# Probes run this many at a time: the credential bridge answers one request at a
# time, so an unbounded burst of private remotes would queue past the timeout.
REMOTE_CONCURRENCY = 4

# Every ``url`` line of every ``[remote ...]`` section, as "path<TAB>name<TAB>url".
# Read from each .git/config as a file, not through git, so a checkout git would
# refuse as "dubious ownership" still answers. A [submodule] url is another repo.
_REMOTES_SCRIPT = (
    'for f in apps/*/.git/config; do [ -f "$f" ] && '
    'awk -v f="$f" \'/^[ \t]*\\[/ { inr = ($0 ~ /^[ \t]*\\[remote /); name = $2 } '
    'inr && $1 == "url" && $2 == "=" { print f "\\t" name "\\t" $3 }\' "$f"; done; true'
)

# Args are (app, remote) pairs. Each ls-remote runs in the background, a batch of
# REMOTE_CONCURRENCY at a time, its own process group killed by `timeout`
# (git-remote-https included), and writes one
# "app<TAB>remote<TAB>exit<TAB>stderr" line to its own file so lines never interleave.
# The remote is named, never its URL, so no credential is on any argv.
_REACH_SCRIPT = (
    "d=$(mktemp -d) || exit 1; i=0\n"
    "while [ $# -gt 1 ]; do\n"
    "  i=$((i+1)); a=$1; n=$2; shift 2\n"
    '  ( e=$(cd "apps/$a" && GIT_TERMINAL_PROMPT=0 timeout -k 2 {timeout} '
    'git -c safe.directory="*" ls-remote "$n" HEAD </dev/null 2>&1 >/dev/null)\n'
    '    printf "%s\\t%s\\t%s\\t%s\\n" "$a" "$n" "$?" "$(printf "%s" "$e" | tr "\\t\\n" "  ")"'
    ' > "$d/$i" ) &\n'
    "  [ $((i % {concurrency})) -eq 0 ] && wait\n"
    "done\n"
    'wait; cat "$d"/* 2>/dev/null; rm -rf "$d"; true\n'
)


@dataclass(frozen=True, slots=True, kw_only=True)
class AppRemote:
    """One remote of one app checkout. ``url`` is masked; the raw URL is never kept."""

    app: str
    name: str
    url: str
    inline_credentials: bool  # the URL itself carries a user/token
    reachable: bool | None = None  # None: not checked, the check could not run, or timed out
    error: str | None = None  # why it was not reachable or not checked, credentials masked


def fetch_rank(remote: str) -> tuple[int, str]:
    """Sort key of a checkout's remote names: the one ``apps checkout`` fetches from first."""
    return {"upstream": 0, "origin": 1}.get(remote, 2), remote


def _decode(output) -> str:
    if isinstance(output, (bytes, bytearray)):
        return bytes(output).decode("utf-8", errors="replace")
    return str(output) if output is not None else ""


_TOKEN_USER_PREFIXES = (
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "glpat-",
    "gldt-",
    "glcbt-",
    "gitlab-ci-token",
    "x-access-token",
    "oauth2",
)


def _looks_like_token(user: str) -> bool:
    """A lone user part that is a token: a known token prefix, or 32+ characters of
    mixed letters and digits with no ``.``, longer than usernames run."""
    if user.lower().startswith(_TOKEN_USER_PREFIXES):
        return True
    return (
        len(user) >= 32
        and re.fullmatch(r"[A-Za-z0-9_-]+", user) is not None
        and any(c.isdigit() for c in user)
        and any(c.isalpha() for c in user)
    )


def mask_url(url: str) -> tuple[str, bool]:
    """``(url with any credential masked, whether it carried one)``.

    All user info in an http(s)/ftp URL is masked, since a token is often the user
    alone, but it counts as an inline credential only as ``user:password@`` or a
    token-shaped user: a plain username (Bitbucket's ``https://user@bitbucket.org``)
    still leaves the password to the credential helper. In an ssh URL only a
    password is masked: ``git@`` is the SSH login, not a secret, and the scp form
    (``git@host:path``) carries no password.
    """
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://)([^/]*)@(.*)$", url)
    if not m:
        return url, False
    scheme, userinfo, rest = m.groups()
    if scheme.lower().startswith(("http", "ftp")):
        return f"{scheme}***@{rest}", ":" in userinfo or _looks_like_token(userinfo)
    if ":" in userinfo:
        return f"{scheme}{userinfo.split(':', 1)[0]}:***@{rest}", True
    return url, False


def strip_credentials(url: str) -> str:
    """The URL without its credential: the form to set the remote to.

    Mirrors :func:`mask_url`: an http(s)/ftp URL loses all its user info, an ssh URL
    only its password, so the SSH login (``git@``) is kept.
    """
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://)([^/]*)@(.*)$", url)
    if not m:
        return url
    scheme, userinfo, rest = m.groups()
    if scheme.lower().startswith(("http", "ftp")):
        return f"{scheme}{rest}"
    return f"{scheme}{userinfo.split(':', 1)[0]}@{rest}"


def mask_text(text: str) -> str:
    """Free text (git's own errors) with the user info of any URL in it masked."""
    return re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@'\"]*@", r"\1***@", text)


def remote_lines(container, bench_path: str) -> list[tuple[str, str, str]] | None:
    """``(app dir, remote name, RAW url)`` for every remote url on the bench, in one
    exec; None when the read failed (never an empty list that reads as "no remotes").

    The raw URL may carry a credential: callers must mask it before it goes anywhere.
    """
    exit_code, output = container.exec_run(["sh", "-c", _REMOTES_SCRIPT], workdir=bench_path)
    if exit_code not in (0, None):
        return None
    lines = []
    for line in _decode(output).splitlines():
        path, name, url = (line.split("\t", 2) + ["", ""])[:3]
        parts = path.split("/")
        if len(parts) == 4 and url.strip():
            lines.append((parts[1], name.strip('"]'), url.strip()))
    return lines


def to_remotes(lines: list[tuple[str, str, str]]) -> list[AppRemote]:
    """Masked :class:`AppRemote` rows, per app in fetch order (upstream, origin, ...)."""
    rows = []
    for app, name, url in sorted(lines, key=lambda r: (r[0], fetch_rank(r[1]))):
        masked, inline = mask_url(url)
        rows.append(AppRemote(app=app, name=name, url=masked, inline_credentials=inline))
    return rows


def read_remotes(container, bench_path: str) -> list[AppRemote] | None:
    """Every app remote on the bench, credentials masked; None when the read failed."""
    lines = remote_lines(container, bench_path)
    return None if lines is None else to_remotes(lines)


def _git_cause(text: str) -> str:
    text = text.strip()
    at = text.find("fatal:")
    return mask_text(text[at:] if at >= 0 else text)[:200]


def check_reachable(
    container, bench_path: str, remotes: list[AppRemote], *, timeout: int = REMOTE_TIMEOUT
) -> list[AppRemote]:
    """``remotes`` with ``reachable``/``error`` filled by one bounded ls-remote each.

    Runs inside the credential bridge, so a private repo answers exactly as it does
    for ``apps update``; a URL with an expired inline token fails here as it would
    there. If the probe cannot run at all, every remote stays ``reachable=None``.
    """
    pairs = list(dict.fromkeys((r.app, r.name) for r in remotes))
    if not pairs:
        return remotes
    script = _REACH_SCRIPT.replace("{timeout}", str(int(timeout))).replace(
        "{concurrency}", str(REMOTE_CONCURRENCY)
    )
    argv = ["sh", "-c", script, "sh", *(x for pair in pairs for x in pair)]
    try:
        with credbridge.credential_bridge(container, bench_path):
            exit_code, output = container.exec_run(argv, workdir=bench_path)
    except (CwcliError, OSError):
        return remotes
    if exit_code not in (0, None):
        return remotes
    answers: dict[tuple[str, str], tuple[bool | None, str | None]] = {}
    for line in _decode(output).splitlines():
        app, name, code, err = (line.split("\t", 3) + ["", "", ""])[:4]
        if not code.strip().isdigit():
            continue
        rc = int(code)
        if rc == 0:
            answers[(app, name)] = (True, None)
        elif rc in (124, 137):
            answers[(app, name)] = (None, f"no answer within {timeout}s")
        else:
            answers[(app, name)] = (False, _git_cause(err) or f"git ls-remote exited {rc}")
    return [
        (
            replace(r, reachable=answers[(r.app, r.name)][0], error=answers[(r.app, r.name)][1])
            if (r.app, r.name) in answers
            else r
        )
        for r in remotes
    ]


def warnings_for(remotes: list[AppRemote], project: str, bench_path: str) -> list[Message]:
    """One warning per remote with inline credentials, and per unreachable remote."""
    messages = []
    for r in remotes:
        if r.inline_credentials:
            messages.append(
                Message(
                    "app.remote_inline_credentials",
                    f"App '{r.app}' remote '{r.name}' ({r.url}) in bench {bench_path} has "
                    "credentials written into its URL; they expire silently and bypass "
                    f"cwcli's credential bridge. Remove them in `cwcli open {project} "
                    f"--path {bench_path}`: git -C apps/{r.app} remote "
                    f"set-url {r.name} {strip_credentials(r.url)}",
                    detail={"app": r.app, "remote": r.name, "url": r.url, "bench": bench_path},
                )
            )
    seen = set()
    for r in remotes:
        if r.reachable is False and (r.app, r.name) not in seen:
            seen.add((r.app, r.name))
            messages.append(
                Message(
                    "app.remote_unreachable",
                    f"App '{r.app}' remote '{r.name}' ({r.url}) in bench {bench_path} could "
                    f"not be reached ({r.error}); a fetch from it will fail.",
                    detail={
                        "app": r.app,
                        "remote": r.name,
                        "url": r.url,
                        "error": r.error,
                        "bench": bench_path,
                    },
                )
            )
    return messages
