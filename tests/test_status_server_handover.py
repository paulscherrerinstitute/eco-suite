"""Replacing a running status server without a gap in service.

Three independent things have to hold for `--handover` to be worth
anything, and they fail in different ways, so they are tested apart:

1. two processes really can hold the same listening port (SO_REUSEPORT),
   and werkzeug really will serve on a socket we bound ourselves - the
   `fd=` path skips bind *and* listen, which is easy to get wrong and
   impossible to notice except as a hang;
2. the new instance only takes over when it is at least as complete as
   the one already serving - the whole point is not to replace a working
   server with a worse one;
3. the incumbent refuses to retire while it holds something nobody else
   can serve. A running recording lives entirely in its memory, so
   exiting under one silently loses that run's monitor data - the
   failure this must never allow.
"""

import os
import socket
import threading
import time
import urllib.request

import pytest

from eco.status_server import handover
from eco.status_server.config import NamespaceServerConfig
from eco.status_server.namespace_server import create_namespace_app

# Reused rather than re-fabricated, for the reason test_status_server_handoff
# gives: a second set of namespace fakes drifting from the first would make a
# failure here mean nothing.
from test_status_server import (  # noqa: F401 (fixtures)
    FakeMonitor,
    FakeNamespace,
    FakeStatusCollection,
    MonitorableDetector,
    fake_module,
    recording_store,
)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------
# the socket


def test_two_listeners_can_hold_one_port_with_reuse_port():
    port = _free_port()
    first = handover.bind_listening_socket("127.0.0.1", port)
    try:
        second = handover.bind_listening_socket("127.0.0.1", port)
        second.close()
    finally:
        first.close()


def test_an_incumbent_without_reuse_port_cannot_be_handed_over_to():
    """The one error people will actually hit: the running server predates
    this code, so the bind fails and the message has to say what to do
    about it rather than just 'address in use'."""
    port = _free_port()
    plain = socket.socket()
    plain.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    plain.bind(("127.0.0.1", port))
    plain.listen(5)
    try:
        with pytest.raises(handover.HandoverError, match="SO_REUSEPORT"):
            handover.bind_listening_socket("127.0.0.1", port)
    finally:
        plain.close()


def test_a_failed_bind_leaks_no_socket():
    port = _free_port()
    plain = socket.socket()
    plain.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    plain.bind(("127.0.0.1", port))
    plain.listen(5)
    try:
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            with pytest.raises(handover.HandoverError):
                handover.bind_listening_socket("127.0.0.1", port)
        assert len(os.listdir("/proc/self/fd")) <= before + 1
    finally:
        plain.close()


def test_werkzeug_serves_on_a_socket_we_bound_ourselves():
    """werkzeug's fd= path uses the socket as given - it calls neither
    server_bind nor server_activate, so an unlistened socket would hang
    here rather than fail."""
    port = _free_port()

    def app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"served"]

    sock = handover.bind_listening_socket("127.0.0.1", port)
    server = handover.serve_on_socket(app, sock, "127.0.0.1", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
            assert r.read() == b"served"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --------------------------------------------------------------------------
# the readiness comparison


READY = {
    "ready": True, "state": "ready", "namespace": "bernina",
    "instance_id": "new", "n_initialized": 120, "failed_required": [],
}
INCUMBENT = {
    "ready": True, "state": "ready", "namespace": "bernina",
    "instance_id": "old", "n_initialized": 120, "failed_required": [],
}


def test_an_unready_candidate_never_takes_over():
    ok, reasons = handover.health_verdict(
        INCUMBENT, {**READY, "ready": False, "state": "initializing"})
    assert not ok
    assert "initializing" in " ".join(reasons)


def test_with_nothing_running_any_ready_instance_takes_over():
    ok, _ = handover.health_verdict(None, READY)
    assert ok


def test_a_less_complete_candidate_is_refused():
    ok, reasons = handover.health_verdict(INCUMBENT, {**READY, "n_initialized": 119})
    assert not ok
    assert "119 < 120" in " ".join(reasons)


def test_an_equally_or_more_complete_candidate_takes_over():
    assert handover.health_verdict(INCUMBENT, READY)[0]
    assert handover.health_verdict(INCUMBENT, {**READY, "n_initialized": 121})[0]


def test_a_newly_failing_required_component_blocks_the_handover():
    ok, reasons = handover.health_verdict(
        INCUMBENT, {**READY, "failed_required": ["mono"]})
    assert not ok
    assert "mono" in " ".join(reasons)


def test_a_failure_the_incumbent_already_had_does_not_block_it():
    """Otherwise a component that is broken on the beamline would make the
    server unrestartable for as long as it stays broken."""
    ok, _ = handover.health_verdict(
        {**INCUMBENT, "failed_required": ["mono"]},
        {**READY, "failed_required": ["mono"]},
    )
    assert ok


def test_a_process_never_hands_over_to_itself():
    ok, reasons = handover.health_verdict(INCUMBENT, {**READY, "instance_id": "old"})
    assert not ok
    assert "same process" in " ".join(reasons)


def test_a_different_namespace_is_refused():
    ok, reasons = handover.health_verdict(INCUMBENT, {**READY, "namespace": "alvra"})
    assert not ok
    assert "namespace differs" in " ".join(reasons)


def test_an_unready_incumbent_is_replaced_without_comparing_numbers():
    ok, _ = handover.health_verdict(
        {**INCUMBENT, "ready": False, "state": "initializing", "n_initialized": 0},
        READY,
    )
    assert ok


# --------------------------------------------------------------------------
# retiring


@pytest.fixture
def app_client(recording_store):
    config = NamespaceServerConfig(module_name=recording_store.module_name)
    app = create_namespace_app(config, store=recording_store)
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield app, client


@pytest.fixture
def no_exit(monkeypatch):
    """os._exit would take pytest down with it - silently, and with exit
    code 0, so the run looks like it merely stopped printing.

    Every test below therefore uses grace=0.0 (the retire thread runs at
    once) and this fixture joins that thread before monkeypatch lifts the
    patch. A retire thread outliving its test would call the *real*
    os._exit a few seconds later, in the middle of some unrelated test.
    """
    calls = []
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(code))
    yield calls
    for thread in threading.enumerate():
        if thread.name == "retire":
            thread.join(timeout=10)
            assert not thread.is_alive(), "a retire thread outlived its test"


def _wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_an_idle_server_retires_and_exits(app_client, no_exit):
    app, client = app_client
    reply = client.post("/admin/retire", json={"delay": 0.0, "grace": 0.0})
    assert reply.status_code == 202
    assert reply.get_json()["retiring"] is True
    assert _wait_for(lambda: no_exit == [0]), "the process never exited"


def test_health_says_it_is_retiring(app_client, no_exit):
    app, client = app_client
    assert client.get("/health").get_json()["retiring"] is False
    client.post("/admin/retire", json={"delay": 0.0, "grace": 0.0})
    assert client.get("/health").get_json()["retiring"] is True


def test_a_running_recording_blocks_retirement(app_client, no_exit, recording_store):
    """The failure this whole gate exists for: the recording's buffers are
    in this process's memory, so exiting under it loses the run's data."""
    app, client = app_client
    recording_store.start_recording("r1", pgroup="p12345", run_number=7)

    reply = client.post("/admin/retire", json={"delay": 0.0, "grace": 0.0})
    assert reply.status_code == 409
    body = reply.get_json()
    assert any("r1" in b and "p12345" in b for b in body["blockers"])
    assert app.config["ECO_RETIRING"] is False
    time.sleep(0.2)
    assert no_exit == [], "it exited despite a running recording"


def test_a_stopped_recording_stops_blocking(app_client, no_exit, recording_store):
    app, client = app_client
    recording_store.start_recording("r1")
    assert client.post("/admin/retire", json={"delay": 0.0}).status_code == 409
    recording_store.stop_recording("r1")
    assert client.post(
        "/admin/retire", json={"delay": 0.0, "grace": 0.0}
    ).status_code == 202


def test_force_retires_over_a_running_recording(app_client, no_exit, recording_store):
    app, client = app_client
    recording_store.start_recording("r1")
    reply = client.post(
        "/admin/retire", json={"delay": 0.0, "grace": 0.0, "force": True})
    assert reply.status_code == 202
    assert reply.get_json()["forced_over"], "it must report what it ran over"
    assert _wait_for(lambda: no_exit == [0])


def test_an_uncollected_handoff_slot_blocks_retirement(app_client, no_exit):
    app, client = app_client
    app.config["ECO_HANDOFF"].create("status", "status.json")
    reply = client.post("/admin/retire", json={"delay": 0.0})
    assert reply.status_code == 409
    assert "handoff" in reply.get_json()["message"]


def test_while_retiring_new_work_is_refused_but_reads_still_work(app_client, no_exit):
    app, client = app_client
    client.post("/admin/retire", json={"delay": 0.0, "grace": 0.0})

    refused = client.post("/recording/start", json={"recording_id": "r2"})
    assert refused.status_code == 503
    body = refused.get_json()
    assert body["retiring"] is True
    assert "retry" in body["message"]

    # reads are what sessions depend on second by second; they keep working
    # until the listener actually closes.
    assert client.get("/health").status_code == 200
    assert client.get("/names").status_code == 200


def test_retiring_does_not_refuse_stopping_an_existing_recording(app_client, no_exit,
                                                                 recording_store):
    """force=True can retire over a recording; the session must still be
    able to stop it in the grace window rather than be told 503."""
    app, client = app_client
    recording_store.start_recording("r1")
    client.post(
        "/admin/retire", json={"delay": 0.0, "grace": 0.0, "force": True})
    stopped = client.post(
        "/recording/stop", json={"recording_id": "r1", "save": False})
    assert stopped.status_code in (200, 202), stopped.get_json()


# --------------------------------------------------------------------------
# the client's side of it


def test_the_client_retries_a_retiring_server_instead_of_giving_up(monkeypatch):
    """During the seconds both instances are bound, the kernel may send a
    POST to the one that is going away. Retrying lands it on the other."""
    from eco.status_server import client as client_mod

    replies = []

    class Reply:
        def __init__(self, code, body):
            self.status_code = code
            self._body = body

        def json(self):
            return self._body

        def raise_for_status(self):
            raise AssertionError("should not be reached")

    def fake_post(url, **kwargs):
        replies.append(url)
        if len(replies) == 1:
            return Reply(503, {"retiring": True, "state": "retiring"})
        return Reply(200, {"status": "ok"})

    monkeypatch.setattr(client_mod.requests, "post", fake_post)
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)

    c = client_mod.StatusServerClient("http://localhost:8091")
    assert c._post("/recording/start", {"recording_id": "r"}) == {"status": "ok"}
    assert len(replies) == 2


def test_an_ordinary_503_is_still_an_error(monkeypatch):
    """A server that is merely initializing must not be retried into a long
    stall - that is what the local fallback is for."""
    from eco.status_server import client as client_mod

    class Reply:
        status_code = 503

        def json(self):
            return {"state": "initializing", "busy_reason": "init_all"}

    monkeypatch.setattr(client_mod.requests, "post", lambda url, **kw: Reply())
    c = client_mod.StatusServerClient("http://localhost:8091")
    with pytest.raises(client_mod.StatusServerNotReady):
        c._post("/recording/start", {"recording_id": "r"})


# --------------------------------------------------------------------------
# the mechanism end to end, with two real servers on one port


def _mini_app(instance_id, on_retire):
    """A stand-in for the real server: just enough of /health and
    /admin/retire to drive a handover, so this exercises the sockets and
    the polling rather than the namespace."""
    from flask import Flask, jsonify

    app = Flask(f"mini_{instance_id}")

    @app.get("/health")
    def health():
        return jsonify({"instance_id": instance_id, "ready": True,
                        "state": "ready", "namespace": "fake",
                        "n_initialized": 10, "failed_required": []})

    @app.post("/admin/retire")
    def retire():
        threading.Thread(target=on_retire, daemon=True).start()
        return jsonify({"status": "ok", "message": "going"}), 202

    return app


def test_a_second_server_takes_the_port_from_the_first_one():
    """The whole mechanism, for real: two werkzeug servers bound to one
    port with SO_REUSEPORT, the first retiring on request, and the port
    answering from somebody at every moment in between."""
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    servers = {}

    def _retire_old():
        time.sleep(0.1)
        servers["old"].shutdown()
        servers["old"].server_close()

    old_sock = handover.bind_listening_socket("127.0.0.1", port)
    servers["old"] = handover.serve_on_socket(
        _mini_app("old", _retire_old), old_sock, "127.0.0.1", port)
    old_thread = threading.Thread(target=servers["old"].serve_forever, daemon=True)
    old_thread.start()
    try:
        assert handover.fetch_health(base)["instance_id"] == "old"

        # the new one binds alongside; both are now serving
        new_sock = handover.bind_listening_socket("127.0.0.1", port)
        servers["new"] = handover.serve_on_socket(
            _mini_app("new", lambda: None), new_sock, "127.0.0.1", port)
        new_thread = threading.Thread(target=servers["new"].serve_forever,
                                      daemon=True)
        new_thread.start()
        try:
            handover.retire_incumbent(base, drain_timeout=10, poll=0.1)
            assert handover.wait_until_sole_owner(base, "new", attempts=5,
                                                  timeout=30, poll=0.1)
        finally:
            servers["new"].shutdown()
            servers["new"].server_close()
            new_thread.join(timeout=5)
    finally:
        try:
            servers["old"].shutdown()
            servers["old"].server_close()
        except Exception:
            pass
        old_thread.join(timeout=5)


def test_a_busy_incumbent_is_waited_for_not_overridden():
    """409 means a run is being recorded. retire_incumbent must keep
    asking rather than treat it as a failure - and must not give up before
    the drain timeout."""
    from flask import Flask, jsonify

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    attempts = []

    app = Flask("mini_busy")

    @app.post("/admin/retire")
    def retire():
        attempts.append(time.time())
        if len(attempts) < 3:
            return jsonify({"status": "busy", "blockers": ["recording r1"],
                            "message": "recording r1 is running"}), 409
        return jsonify({"status": "ok", "message": "going"}), 202

    sock = handover.bind_listening_socket("127.0.0.1", port)
    server = handover.serve_on_socket(app, sock, "127.0.0.1", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    busy_seen = []
    try:
        reply = handover.retire_incumbent(
            base, drain_timeout=10, poll=0.05,
            on_busy=lambda body: busy_seen.append(body["message"]))
        assert reply["status"] == "ok"
        assert len(attempts) == 3
        assert busy_seen == ["recording r1 is running"] * 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_giving_up_on_a_permanently_busy_incumbent_is_an_error():
    """So the new instance steps back down instead of sitting on the port
    next to a server that is never going to leave."""
    from flask import Flask, jsonify

    port = _free_port()
    app = Flask("mini_stuck")

    @app.post("/admin/retire")
    def retire():
        return jsonify({"message": "recording r1 is running"}), 409

    sock = handover.bind_listening_socket("127.0.0.1", port)
    server = handover.serve_on_socket(app, sock, "127.0.0.1", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(handover.HandoverError, match="still busy"):
            handover.retire_incumbent(
                f"http://127.0.0.1:{port}", drain_timeout=0.3, poll=0.05)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_an_incumbent_without_the_retire_route_says_so():
    """A server from before this change: the message has to point at the
    one-time ordinary restart rather than look like a bug."""
    from flask import Flask

    port = _free_port()
    app = Flask("mini_old")
    sock = handover.bind_listening_socket("127.0.0.1", port)
    server = handover.serve_on_socket(app, sock, "127.0.0.1", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(handover.HandoverError, match="predates handover"):
            handover.retire_incumbent(f"http://127.0.0.1:{port}", drain_timeout=1)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
