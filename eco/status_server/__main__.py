import argparse
import faulthandler
import logging
import os
import signal
import time

logger = logging.getLogger(__name__)


def _make_server(app, host, port, attempts=15, delay=1.0, reuse_port=True):
    """Bind the WSGI server, retrying a briefly-occupied port.

    Uses werkzeug's make_server rather than Flask's app.run(): app.run() goes
    through run_simple(), which does `srv.socket.set_inheritable(True)` so the
    dev reloader can hand the socket to a child. That flag makes the listening
    socket survive os.execv() - so /admin/restart's re-exec came back to
    "Address already in use", the freshly exec'd process gave up, and the
    server was simply gone. make_server leaves the socket non-inheritable
    (and /admin/restart closes it explicitly as well). The retry loop covers
    the remaining case of a still-draining socket from a previous instance.

    The socket is made here rather than by make_server so that SO_REUSEPORT
    can be set on it (see handover.py): that costs nothing on its own and is
    what lets a *later* instance bind alongside this one and take over
    without a gap. An instance started without it can only ever be replaced
    the old way, so it is the default.
    """
    from . import handover

    last = None
    for attempt in range(attempts):
        try:
            sock = handover.bind_listening_socket(host, port, reuse_port=reuse_port)
            return handover.serve_on_socket(app, sock, host, port, threaded=True)
        except OSError as exc:
            last = exc
            logger.warning(
                "could not bind %s:%s (%s); retry %d/%d",
                host, port, exc, attempt + 1, attempts,
            )
            time.sleep(delay)
    raise last


def _contact_url(config):
    """Where to reach a server already running on this port.

    The configured host is what to *bind*; 0.0.0.0 (or an empty host) is
    not an address to connect to, so ask the loopback instead.
    """
    host = config.host or ""
    if host in ("", "0.0.0.0", "::", "*"):
        host = "127.0.0.1"
    return f"http://{host}:{config.port}"


def _candidate_health(app, config):
    """This instance's own /health body, without going through HTTP - the
    port still belongs to the incumbent at this point."""
    store = app.config["ECO_STORE"]
    return {
        **store.connection_report(),
        "namespace": config.module_name,
        "instance_id": app.config["ECO_INSTANCE_ID"],
    }


def _wait_until_ready(app, config, timeout, poll=5.0):
    store = app.config["ECO_STORE"]
    deadline = time.time() + timeout
    last_state = None
    while time.time() < deadline:
        report = store.connection_report()
        if report.get("ready"):
            return report
        state = (report.get("state"), report.get("state_detail"))
        if state != last_state:
            logger.info("initializing: %s (%s) - %s/%s components",
                        report.get("state"), report.get("state_detail"),
                        report.get("n_initialized"), report.get("n_target_names"))
            last_state = state
        time.sleep(poll)
    raise TimeoutError(
        f"not ready after {timeout:g} s (state {store.connection_report().get('state')!r})"
    )


def _start_with_handover(app, config, args):
    """Initialize fully, then take the port from the running instance.

    Returns the bound server, with the retirement of the incumbent left
    to a background thread so the caller can start serving at once - the
    incumbent's remaining requests and the readiness polling during its
    grace period have to be answered by *somebody*, and from the moment
    this instance binds, that somebody is as likely to be this process.

    See handover.py for why this is shaped the way it is.
    """
    import threading

    from . import handover

    base_url = _contact_url(config)
    incumbent = handover.fetch_health(base_url)
    if incumbent is None:
        logger.info("nothing is serving %s - starting normally", base_url)
        server = _make_server(app, config.host, config.port,
                              reuse_port=not args.no_reuse_port)
        app.config["ECO_WSGI_SERVER"] = server
        app.config["ECO_STORE"].start()
        return server

    logger.info(
        "incumbent on %s: pid %s, instance %s, state %r, %s/%s initialized, "
        "up %.0f s - initializing alongside it without binding",
        base_url, incumbent.get("pid"), incumbent.get("instance_id"),
        incumbent.get("state"), incumbent.get("n_initialized"),
        incumbent.get("n_target_names"), incumbent.get("uptime_s") or 0,
    )

    app.config["ECO_STORE"].start()
    _wait_until_ready(app, config, args.handover_timeout)

    candidate = _candidate_health(app, config)
    # Re-read the incumbent: it may have reinitialized, lost components or
    # gone away entirely during the minutes this one took to come up.
    incumbent = handover.fetch_health(base_url) or incumbent
    ok, reasons = handover.health_verdict(incumbent, candidate)
    for reason in reasons:
        logger.log(logging.INFO if ok else logging.ERROR, "handover check: %s", reason)
    if not ok:
        if not args.force_handover:
            raise SystemExit(
                "refusing to take over: this instance is not as complete as "
                "the one already running (pass --force-handover to override). "
                "The running server is untouched."
            )
        logger.warning("taking over anyway (--force-handover)")

    sock = handover.bind_listening_socket(config.host, config.port, reuse_port=True)
    server = handover.serve_on_socket(app, sock, config.host, config.port,
                                      threaded=True)
    app.config["ECO_WSGI_SERVER"] = server
    logger.info("bound %s:%s alongside the incumbent; asking it to retire",
                config.host, config.port)

    def _finish():
        try:
            reply = handover.retire_incumbent(
                base_url,
                drain_timeout=args.handover_drain_timeout,
                force=args.force_handover,
                on_busy=lambda body: logger.info(
                    "incumbent is still busy, waiting: %s", body.get("message")),
            )
            logger.info("incumbent accepted retirement: %s", reply.get("message"))
        except handover.HandoverError as exc:
            # Two instances splitting one port indefinitely is worse than
            # not having restarted: a recording started on one and stopped
            # through the other would 404. Step back down and leave the
            # incumbent exactly as it was.
            logger.error("could not retire the incumbent (%s) - stepping back "
                         "down and leaving it in place", exc)
            try:
                server.shutdown()
                server.server_close()
            finally:
                os._exit(75)  # EX_TEMPFAIL
            return
        if handover.wait_until_sole_owner(base_url, app.config["ECO_INSTANCE_ID"]):
            logger.info("handover complete: this instance now owns %s", base_url)
        else:
            logger.warning(
                "the incumbent has not disappeared from %s yet; both are "
                "bound. It exits on its own - check /health's instance_id.",
                base_url,
            )

    threading.Thread(target=_finish, name="handover", daemon=True).start()
    return server


def main():
    parser = argparse.ArgumentParser(description="eco namespace status/monitor server")
    parser.add_argument(
        "--mode",
        choices=["registry", "namespace"],
        default="registry",
        help=(
            "'registry' (default): bare alias/PV list, no eco import - "
            "see channel_registry.py/monitor_store.py/server.py. "
            "'namespace': hosts the live eco namespace (e.g. bernina) - "
            "matches namespace.get_status() 1:1 but is slower to start and "
            "imports the full eco stack - see namespace_store.py/"
            "namespace_server.py and DESIGN.md section 12 before using this."
        ),
    )
    parser.add_argument("--config", required=True, help="path to a config JSON file")
    parser.add_argument("--port", type=int, default=None, help="override config port")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument(
        "--handover",
        action="store_true",
        help=(
            "replace a server already running on this port without a gap: "
            "initialize fully *before* binding anything, check this instance "
            "is at least as complete as the running one, bind alongside it "
            "(SO_REUSEPORT) and only then ask it to retire. Namespace mode "
            "only - registry mode starts in under a second. See handover.py."
        ),
    )
    parser.add_argument(
        "--handover-timeout", type=float, default=3600.0,
        help="seconds to wait for this instance to become ready (default 3600)",
    )
    parser.add_argument(
        "--handover-drain-timeout", type=float, default=3600.0,
        help=(
            "seconds to keep asking a busy incumbent to retire - it refuses "
            "while a recording is running, which is deliberate (default 3600)"
        ),
    )
    parser.add_argument(
        "--force-handover", action="store_true",
        help=(
            "take over even if this instance is less complete than the "
            "running one, and retire it even while it is busy. Retiring a "
            "server mid-recording loses that run's monitor data."
        ),
    )
    parser.add_argument(
        "--no-reuse-port", action="store_true",
        help=(
            "do not set SO_REUSEPORT on the listening socket. Only useful to "
            "rule it out as a cause of something: an instance started this "
            "way cannot later be replaced by --handover."
        ),
    )
    args = parser.parse_args()

    if args.handover and args.mode != "namespace":
        parser.error("--handover is for --mode namespace")

    logging.basicConfig(level=args.log_level)

    # A second copy of the journal on the shared tree, so the server can be
    # diagnosed from a workstation instead of an ssh session on the console.
    # Best-effort by design: see eco.utilities.logs - the default root is on
    # Kerberized NFS, and a server whose ticket has expired is exactly the
    # one you want a log from, so a failure here must not stop it serving.
    try:
        from eco.utilities import logs as _eco_logs

        path = _eco_logs.install_file_logging(
            f"status-server-{args.mode}",
            level=getattr(logging, str(args.log_level).upper(), logging.INFO),
            components={
                # One line per HTTP request; in the journal it buries
                # everything else.
                "werkzeug": "requests",
                "eco.status_server.namespace_store": "namespace",
                "eco.epics_utils.ca_tuning": "ca",
            },
        )
        if path:
            logger.info("also logging to %s", path)
    except Exception:  # noqa: BLE001
        logger.warning("could not set up file logging", exc_info=True)

    # `kill -USR1 <pid>` dumps every thread's stack to stderr (i.e. into the
    # service log). This server spends minutes inside device __init__ code
    # that talks to hardware over CA/SSH/HTTP, and "which component is it
    # stuck in?" is otherwise unanswerable on a machine without py-spy.
    # chain=False is not a detail: SIGUSR1's default disposition is Term, so
    # chaining to the previous handler dumps the stacks and then kills the
    # server. Verified the hard way - one diagnostic dump took the process
    # down mid-initialization.
    if hasattr(signal, "SIGUSR1"):
        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)

    if args.mode == "registry":
        from .config import ServerConfig
        from .server import create_app

        config = ServerConfig.from_file(args.config)
        if args.port is not None:
            config.port = args.port
        app = create_app(config)
        server = _make_server(app, config.host, config.port,
                              reuse_port=not args.no_reuse_port)
    else:
        from .config import NamespaceServerConfig
        from .namespace_server import create_namespace_app

        config = NamespaceServerConfig.from_file(args.config)
        if args.port is not None:
            config.port = args.port
        # Build the app but do NOT start the namespace init yet: binding the
        # port first means a port clash costs a failed bind, not a wasted
        # multi-minute init_all() that nobody can talk to.
        app = create_namespace_app(config, start_store=False)
        if args.handover:
            # The opposite order: initialize first, bind last, because the
            # port must not be owned by a process that cannot serve from it
            # yet - that window is the whole problem a handover solves.
            server = _start_with_handover(app, config, args)
        else:
            server = _make_server(app, config.host, config.port,
                                  reuse_port=not args.no_reuse_port)
            app.config["ECO_WSGI_SERVER"] = server
            # Returns immediately: namespace.init_all() (minutes) runs on a
            # background thread, so /health can report state="initializing"
            # plus live progress from the first request instead of the port
            # simply refusing connections until it is done.
            app.config["ECO_STORE"].start()

    logger.info("serving on %s:%s", config.host, config.port)
    server.serve_forever()


if __name__ == "__main__":
    main()
