"""File logs for long-running eco services, on a tree everybody can read.

Why this exists: a service started by systemd logs to the journal, which is
where it belongs - but the journal is readable only on the host that wrote
it, and only by someone who can log in there. Diagnosing the status server
has repeatedly meant an ssh session on the console purely to run
``journalctl``. A copy on the shared tree is readable from any workstation
that has /sf mounted.

The journal stays the authoritative sink. This is deliberately a *second*
copy, and everything here is best-effort: the default root lives on
``/sf/bernina``, which is NFSv4 with ``sec=krb5``, so a service whose
Kerberos ticket has expired cannot write there at all - and that is exactly
the situation you most want a log for. So a failure to open the shared log
is never fatal, never raised, and falls back to ``~/.eco/logs``, which is
reachable without a ticket. Losing the copy must not take the service with
it.

Layout::

    <root>/<host>/<app>.log              everything the service logs
    <root>/<host>/<app>.<component>.log  one component, split out

Sub-logs do not replace the general log: a component's records go to both,
so the general log stays a complete record and the sub-log is the view you
open when you already know which part you care about. Splitting matters
most for the noisy ones - werkzeug's one line per HTTP request drowns
everything else in a server log.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import socket
import sys
from pathlib import Path

# NOTE: no `from eco...` import at module scope. This file is also run as a
# *script* (`python logs.py sink ...`, see rotating_sink below), where a cold
# `import eco` costs ~50 s and pulls in EPICS, Qt and the rest - for a process
# whose whole job is to copy bytes into a file. Everything eco-internal is
# imported inside the function that needs it.

__all__ = [
    "DEFAULT_ROOT",
    "ENV_ROOT",
    "log_root",
    "log_dir",
    "install_file_logging",
    "component_log",
    "rotating_sink",
]

# Shared, group-writable, readable from any machine with /sf mounted.
DEFAULT_ROOT = "/sf/bernina/config/eco-logs"
ENV_ROOT = "ECO_LOG_DIR"

# Used when the shared root cannot be written (no Kerberos ticket, /sf not
# mounted, a read-only tree). Private, but always reachable.
FALLBACK_ROOT = "~/.eco/logs"

# A service writes continuously for weeks; bound it rather than relying on
# anybody to clean up.
MAX_BYTES = 20 * 1024 * 1024
BACKUP_COUNT = 5

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

_installed = {}       # app -> general log path, so a second call is a no-op
_warned = set()


def log_root() -> Path:
    """The configured root, with no guarantee that it is writable."""
    return Path(os.environ.get(ENV_ROOT) or DEFAULT_ROOT).expanduser()


def _usable(directory: Path) -> bool:
    try:
        from eco.utilities import datafiles

        datafiles.ensure_dir(directory, warn=False)
    except Exception:
        return False
    return os.access(directory, os.W_OK)


def log_dir(root=None) -> Path:
    """The directory this host's logs go in, creating it if it can.

    Falls back to FALLBACK_ROOT when the shared root is not writable, and
    says so once per process: a silent fallback would leave somebody looking
    for a file on /sf that is actually in their home directory.
    """
    host = socket.gethostname().split(".")[0]
    primary = Path(root).expanduser() if root else log_root()
    directory = primary / host
    if _usable(directory):
        return directory

    fallback = Path(FALLBACK_ROOT).expanduser() / host
    if str(primary) not in _warned:
        _warned.add(str(primary))
        print(
            f"\x1b[33meco: cannot write logs to {primary} "
            f"(no Kerberos ticket, or not mounted); using {fallback}\x1b[0m"
        )
    try:
        from eco.utilities import datafiles

        datafiles.ensure_dir(fallback, warn=False)
    except Exception:
        pass
    return fallback


def _handler(path: Path, level) -> logging.Handler:
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT
    )
    handler.setFormatter(logging.Formatter(FORMAT))
    handler.setLevel(level)
    # The handler creates the file with the process umask (0644); everyone
    # in the group has to be able to rotate and append to it, not only read.
    try:
        from eco.utilities import datafiles

        datafiles.ensure_group_writable(path, warn=False)
    except Exception:
        pass
    return handler


def component_log(app: str, component: str, logger_name: str,
                  level=logging.INFO, root=None):
    """Also write *logger_name*'s records to ``<app>.<component>.log``.

    Returns the path, or None if it could not be opened. The logger keeps
    propagating, so its records stay in the general log too.
    """
    path = log_dir(root) / f"{app}.{component}.log"
    try:
        logging.getLogger(logger_name).addHandler(_handler(path, level))
    except Exception as exc:  # noqa: BLE001 - a log must not break a service
        print(f"eco: could not open {path} ({exc})")
        return None
    return path


def install_file_logging(app: str, level=logging.INFO, components=None,
                         root=None):
    """Send everything this process logs to ``<root>/<host>/<app>.log``.

    *components* maps ``logger name -> short name`` for the ones that also
    get their own file, e.g. ``{"werkzeug": "requests"}``.

    Returns the general log's path, or None if nothing could be opened.
    Calling it twice for the same *app* does nothing the second time, so an
    entry point that is re-exec'd (POST /admin/restart) does not end up with
    two handlers writing every record twice.
    """
    if app in _installed:
        return _installed[app]

    path = log_dir(root) / f"{app}.log"
    try:
        logging.getLogger().addHandler(_handler(path, level))
    except Exception as exc:  # noqa: BLE001
        print(f"eco: could not open {path} ({exc})")
        return None

    _installed[app] = path
    for logger_name, short in (components or {}).items():
        component_log(app, short, logger_name, level=level, root=root)
    return path


# --------------------------------------------------------------------------
# Capping a service's raw stdout/stderr
#
# install_file_logging above only covers what a service logs through the
# `logging` module. Its *stdout* is a separate stream, and on a long-running
# service it is the dangerous one: it carries every stray print() in every
# component, plus C-level output from libraries (pyepics' CA messages are
# written to fd 2 by libca itself, which no Python-side redirection can
# catch). Nobody chose to write it and nobody prunes it.
#
# That is not hypothetical: ~/.eco/status_server_saresb-cons-05.log reached
# **16 GB** by 2026-11-16, from a robot client that printed one event - a
# whole frame/tool tree - per update, amplified by a reconnect loop that
# replayed the event history each time. Those particular printers are fixed,
# but the next one will not announce itself either, and `nohup ... >> file`
# has no cap at all. A bounded sink in front of the file turns "the home
# directory filled up" into "the oldest output was dropped".

SINK_MAX_BYTES = 20 * 1024 * 1024
SINK_BACKUPS = 4  # so the total is bounded at (SINK_BACKUPS + 1) * MAX_BYTES


def _rotate(path: Path, backups: int):
    """`path` -> `path.1`, `path.1` -> `path.2`, ... dropping the oldest."""
    oldest = path.with_name(path.name + f".{backups}")
    try:
        if oldest.exists():
            oldest.unlink()
    except OSError:
        pass
    for n in range(backups - 1, 0, -1):
        src_path = path.with_name(path.name + f".{n}")
        if src_path.exists():
            try:
                src_path.replace(path.with_name(path.name + f".{n + 1}"))
            except OSError:
                pass
    try:
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass


def rotating_sink(path, max_bytes=SINK_MAX_BYTES, backups=SINK_BACKUPS,
                  stream=None):
    """Copy *stream* (default stdin) into *path*, rotating at *max_bytes*.

    Meant to be the right-hand side of a pipe:
    ``service 2>&1 | python logs.py sink /path/to.log``. Total on disk is
    bounded by ``(backups + 1) * max_bytes``.

    Two rules, both learned from what this replaces:

    - **It never dies.** If the write fails - the disk is full, the quota is
      reached, the directory went away with an NFS mount - it keeps draining
      the pipe and throws the bytes away instead of exiting. A sink that
      exits closes the pipe, and the next print in the service raises
      BrokenPipeError somewhere that may not be expecting one. Losing log
      output is the acceptable failure here; taking the service down with it
      is not.
    - **It flushes every line**, so `tail -f` shows what just happened. The
      whole reason anyone looks at this file is that something is going
      wrong right now.
    """
    path = Path(path).expanduser()
    stream = stream if stream is not None else getattr(sys.stdin, "buffer", sys.stdin)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    handle = None
    written = 0

    def _open():
        nonlocal handle, written
        try:
            handle = open(path, "ab")
            written = handle.tell()
        except OSError:
            handle = None

    _open()
    for line in iter(stream.readline, b""):
        if handle is None:
            _open()          # the next line retries; a full disk may empty
            if handle is None:
                continue     # ... and until it does, drop rather than die
        try:
            handle.write(line)
            handle.flush()
            written += len(line)
        except OSError:
            try:
                handle.close()
            except OSError:
                pass
            handle = None
            continue
        if written >= max_bytes:
            try:
                handle.close()
            except OSError:
                pass
            _rotate(path, backups)
            _open()
    if handle is not None:
        try:
            handle.close()
        except OSError:
            pass
    return path


def _sink_main(argv):
    import argparse

    parser = argparse.ArgumentParser(
        prog="logs.py sink",
        description="copy stdin into a size-capped, rotating log file",
    )
    parser.add_argument("path")
    parser.add_argument("--max-bytes", type=int, default=SINK_MAX_BYTES)
    parser.add_argument("--backups", type=int, default=SINK_BACKUPS)
    args = parser.parse_args(argv)
    rotating_sink(args.path, max_bytes=args.max_bytes, backups=args.backups)
    return 0


if __name__ == "__main__":
    # Run as a *script* (`python .../logs.py sink ...`), never `-m`: as a
    # module it would import the eco package first, which takes ~50 s cold
    # and pulls in the whole stack. See the note at the top of the file.
    if len(sys.argv) > 1 and sys.argv[1] == "sink":
        raise SystemExit(_sink_main(sys.argv[2:]))
    print(__doc__)
