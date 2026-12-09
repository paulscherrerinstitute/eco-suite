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
from pathlib import Path

from eco.utilities import datafiles

__all__ = [
    "DEFAULT_ROOT",
    "ENV_ROOT",
    "log_root",
    "log_dir",
    "install_file_logging",
    "component_log",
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
