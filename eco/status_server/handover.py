"""Replace a running namespace status server without a gap in service.

Why this exists
---------------
``POST /admin/restart`` re-execs the process. The port is back within a
second, but ``Namespace.init_all()`` then runs for *minutes*, and
``__main__`` deliberately binds before starting it so that ``/health`` can
report progress instead of refusing connections. The result is a long
window in which the port answers but the server cannot serve status --
and a run acquired in that window loses its namespace monitor.

A handover removes the window by never letting an uninitialized process
own the port:

1. the new instance initializes fully **without binding anything**,
2. its ``connection_report()`` is compared against the incumbent's
   ``/health`` -- it takes over only if it is as complete or more
   (:func:`health_verdict`),
3. only then does it bind the same port with ``SO_REUSEPORT``, so both
   listeners coexist and the kernel hands new connections to either,
4. and it asks the incumbent to retire (``POST /admin/retire``), which
   the incumbent refuses while it still holds state nobody else can
   serve -- a running recording above all.

Bootstrap cost
--------------
``SO_REUSEPORT`` only works if *every* socket bound to the port set it,
so the incumbent has to be running this code already. Deploying it
therefore still costs one ordinary restart; every restart after that one
is seamless. :func:`bind_listening_socket` says exactly this when the
bind fails with ``EADDRINUSE``, since that is the one error people will
hit and misread as "handover is broken".

Why not the alternatives
------------------------
- *Passing the listening fd over* ``SCM_RIGHTS`` avoids the window in
  which both processes are bound, but needs the same one-time deploy
  plus a handover protocol of its own.
- *systemd socket activation* holds the port permanently, which sounds
  better but is worse here: during init, client connections queue in the
  backlog instead of being refused, so sessions block rather than
  falling back to their local namespace.
- *A reverse proxy* adds a process that can fail on its own, on a
  machine where the point of the exercise is fewer outages.
"""

import errno
import logging
import socket
import time

logger = logging.getLogger(__name__)

DEFAULT_BACKLOG = 128
#: How long to keep retrying a retire that is refused because the
#: incumbent is busy (a recording can easily outlast a long scan).
DEFAULT_DRAIN_TIMEOUT = 3600.0


class HandoverError(RuntimeError):
    """Raised for every condition that must stop a handover before the new
    instance binds anything - so the caller can fall back to an ordinary
    start (or simply exit) with the incumbent untouched."""


def bind_listening_socket(host, port, reuse_port=True, backlog=DEFAULT_BACKLOG):
    """A bound, *listening* socket for ``make_server(..., fd=...)``.

    werkzeug's ``fd=`` path uses the socket as given (it skips both
    ``server_bind`` and ``server_activate``), so this has to listen()
    itself. ``SO_REUSEADDR`` matches what werkzeug sets for its own
    sockets; ``SO_REUSEPORT`` is what lets the next instance bind
    alongside this one. Linux only allows that between processes of the
    same effective UID, which is the whole safety story here: nobody
    else's process can quietly start answering on this port.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if reuse_port:
            if not hasattr(socket, "SO_REUSEPORT"):
                raise HandoverError(
                    "this platform has no SO_REUSEPORT, so a gapless "
                    "handover is not possible here"
                )
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        try:
            sock.bind((host, port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE and reuse_port:
                raise HandoverError(
                    f"{host}:{port} is taken by a server that did not set "
                    "SO_REUSEPORT - i.e. one started before handover support "
                    "existed. Restart it once the ordinary way (POST "
                    "/admin/restart, or restart the systemd unit); every "
                    "handover after that works without a gap."
                ) from exc
            raise
        sock.listen(backlog)
    except BaseException:
        sock.close()
        raise
    return sock


def serve_on_socket(app, sock, host, port, threaded=True):
    """werkzeug server serving ``app`` on an already-listening socket.

    ``make_server(fd=...)`` calls ``socket.fromfd()``, which *dups* the
    descriptor, so the socket passed in is closed here: leaving it open
    would mean two descriptors for one listener and a ``server_close()``
    that does not actually stop accepting.
    """
    from werkzeug.serving import make_server

    server = make_server(host, port, app, threaded=threaded, fd=sock.fileno())
    sock.close()
    return server


def fetch_health(base_url, timeout=5.0):
    """The incumbent's ``/health``, or ``None`` if nothing answers.

    ``None`` is a legitimate, common answer - there may simply be no
    server running yet - so it is never an error here.
    """
    import requests

    try:
        reply = requests.get(f"{base_url.rstrip('/')}/health", timeout=timeout)
        reply.raise_for_status()
        return reply.json()
    except Exception as exc:  # noqa: BLE001 - any failure means "no incumbent"
        logger.info("no usable incumbent at %s (%s)", base_url, exc)
        return None


def health_verdict(incumbent, candidate):
    """``(ok, reasons)``: may ``candidate`` take over from ``incumbent``?

    "As healthy or more" in the only terms the server can actually
    measure: it serves the same namespace, it is ready, it initialized at
    least as many components, and it failed no *required* component that
    the incumbent managed to build. Deliberately not a comparison of
    ``n_monitored``: whether a channel is monitored or read directly is
    decided per channel by ``ca_tuning``'s learned rate list, so it
    varies between instances without saying anything about completeness.

    With no incumbent (or one that is not ready) anything ready wins -
    there is nothing to lose by replacing it.
    """
    reasons = []
    if not candidate.get("ready"):
        reasons.append(f"not ready: state={candidate.get('state')!r}")
        return False, reasons

    if not incumbent:
        return True, ["no incumbent to compare against"]

    if incumbent.get("instance_id") == candidate.get("instance_id"):
        return False, ["incumbent and candidate are the same process"]

    if incumbent.get("namespace") != candidate.get("namespace"):
        reasons.append(
            f"namespace differs: incumbent {incumbent.get('namespace')!r}, "
            f"candidate {candidate.get('namespace')!r}"
        )

    if not incumbent.get("ready"):
        # Nothing to be worse than; the numbers below would compare
        # against a half-built namespace.
        return (not reasons), (reasons or ["incumbent is not ready"])

    old_init = incumbent.get("n_initialized")
    new_init = candidate.get("n_initialized")
    if isinstance(old_init, int) and isinstance(new_init, int) and new_init < old_init:
        reasons.append(
            f"fewer components initialized: {new_init} < {old_init}"
        )

    old_failed = incumbent.get("failed_required") or []
    new_failed = candidate.get("failed_required") or []
    regressed = sorted(set(new_failed) - set(old_failed))
    if regressed:
        reasons.append(
            "required components that the incumbent has but this one "
            f"failed: {', '.join(regressed)}"
        )

    if reasons:
        return False, reasons
    return True, [
        f"ready, {new_init} initialized (incumbent {old_init}), "
        f"{len(new_failed)} required failures (incumbent {len(old_failed)})"
    ]


def retire_incumbent(base_url, drain_timeout=DEFAULT_DRAIN_TIMEOUT, poll=10.0,
                     force=False, request_timeout=30.0, on_busy=None):
    """Ask the incumbent to stop, retrying while it is busy.

    A 409 means it still holds something only it can serve (a running
    recording, an unfinished job, an uncollected handoff). That is not a
    failure: it is the incumbent protecting a run in progress, so this
    keeps asking until ``drain_timeout``. ``on_busy(body)`` is called once
    per refusal, for progress reporting.
    """
    import requests

    url = f"{base_url.rstrip('/')}/admin/retire"
    deadline = time.time() + drain_timeout
    last = None
    while True:
        try:
            reply = requests.post(
                url, json={"force": force}, timeout=request_timeout
            )
        except Exception as exc:  # noqa: BLE001
            # It may have gone away on its own, which is a fine outcome.
            raise HandoverError(f"could not reach {url}: {exc}") from exc

        if reply.status_code == 404:
            raise HandoverError(
                "the incumbent has no /admin/retire - it predates handover "
                "support and has to be restarted the ordinary way once"
            )
        body = {}
        try:
            body = reply.json()
        except Exception:  # noqa: BLE001
            pass
        if reply.status_code in (200, 202):
            return body
        if reply.status_code != 409:
            raise HandoverError(
                f"{url} answered {reply.status_code}: {body or reply.text!r}"
            )
        last = body
        if on_busy is not None:
            on_busy(body)
        else:
            logger.info("incumbent still busy: %s", body.get("message"))
        if time.time() >= deadline:
            raise HandoverError(
                f"incumbent was still busy after {drain_timeout:g} s: "
                f"{last.get('message') if last else 'no detail'}"
            )
        time.sleep(poll)


def wait_until_sole_owner(base_url, instance_id, attempts=5, timeout=120.0,
                          poll=1.0):
    """Wait until every reply on the port comes from ``instance_id``.

    While both are bound the kernel balances new connections between
    them, so one reply proves nothing - ``attempts`` consecutive replies
    from this instance is the evidence that the other listener is gone.
    """
    import requests

    url = f"{base_url.rstrip('/')}/health"
    deadline = time.time() + timeout
    streak = 0
    while time.time() < deadline:
        try:
            reply = requests.get(url, timeout=10.0)
            seen = reply.json().get("instance_id")
        except Exception:  # noqa: BLE001 - a refused connection is progress
            seen = None
        if seen == instance_id:
            streak += 1
            if streak >= attempts:
                return True
        else:
            streak = 0
        time.sleep(poll)
    return False
