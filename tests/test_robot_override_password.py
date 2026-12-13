"""The remote safety override needs a password, checked by the server.

The password is stored only as a scrypt hash, travels only in the body of
POST /api/override_remote_safety, and /eval cannot reach the flag behind the
robot's methods.
"""

import json
import os
import stat
import time

import pytest

pytest.importorskip("flask")

from eco.bernina_robot_server import RobotServerApp, RobotServerConfig, create_app
from eco.bernina_robot_server import override_password as op
from eco.bernina_robot_server.commands import StatementRefused, check_statement

PASSWORD = "correct horse battery"


# ------------------------------------------------------------ hash file

def test_only_a_hash_is_stored_readable_by_owner_only(tmp_path):
    path = op.write_password(PASSWORD, tmp_path / "pw.json")
    text = path.read_text()
    assert PASSWORD not in text
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    record = json.loads(text)
    assert op.matches(record, PASSWORD)
    assert not op.matches(record, PASSWORD + "x")
    assert not op.matches(record, None)


def test_short_passwords_are_refused(tmp_path):
    with pytest.raises(ValueError):
        op.write_password("short", tmp_path / "pw.json")


def test_guard_locks_out_after_repeated_failures(tmp_path):
    op.write_password(PASSWORD, tmp_path / "pw.json")
    now = [1000.0]
    guard = op.OverrideGuard(tmp_path / "pw.json", clock=lambda: now[0],
                             sleep=lambda s: None)
    for _ in range(op.MAX_FAILURES):
        with pytest.raises(op.OverridePasswordError, match="Wrong"):
            guard.check("nope")
    with pytest.raises(op.OverridePasswordError, match="Too many"):
        guard.check(PASSWORD)          # even the right one, while locked
    now[0] += op.LOCKOUT_S + 1
    guard.check(PASSWORD)


def test_guard_without_password_file_refuses_with_instructions(tmp_path):
    guard = op.OverrideGuard(tmp_path / "missing.json", sleep=lambda s: None)
    with pytest.raises(op.OverridePasswordError, match="set-override-password"):
        guard.check(PASSWORD)


# ----------------------------------------------------- /eval statements

@pytest.mark.parametrize("statement", [
    "robot._set_override_remote_safety(True)",
    "robot.override_remote_safety = True",
    "robot.__dict__",
    "type(robot).override_remote_safety = True",
    "x = robot.remote_allowed_deltas(); x['spherical'] = {}",
    "del robot.tool",
    "__builtins__",
])
def test_statements_that_bypass_methods_are_refused(statement):
    with pytest.raises(StatementRefused):
        check_statement(statement)


@pytest.mark.parametrize("statement", [
    "robot.general_motion(**{'gamma': 20.0})",
    "gamma.moveAsync(20.0)&".rstrip("&"),
    "{k: len(v['pos']) for k, v in robot.remote_allowed_recorded().items()}",
    "robot.remote_allowed_deltas(dict(robot.remote_allowed_deltas(), "
    "spherical=dict(robot.remote_allowed_deltas().get('spherical', {}), rz_det=20.0)))",
    "robot.reset_recorded_motions(index=0, motion='spherical')",
    "robot.set_override_remote_safety(False)",
])
def test_statements_clients_send_still_pass(statement):
    check_statement(statement)


# ------------------------------------------------------------- server

@pytest.fixture(scope="module")
def app():
    config = RobotServerConfig(simulated=True, epics_enabled=False,
                               polling_interval=0.05, env_polling_interval=0.1)
    server_app = RobotServerApp(config).start()
    yield server_app
    server_app.stop()


@pytest.fixture
def client(app, tmp_path):
    op.write_password(PASSWORD, tmp_path / "pw.json")
    app.override_guard = op.OverrideGuard(tmp_path / "pw.json", sleep=lambda s: None)
    yield create_app(app).test_client()
    app.robot._set_override_remote_safety(False)


def _eval(client, statement):
    cid = int(client.get(f"/evalAsync/{statement}").data)
    while True:
        result = client.get(f"/result/{cid}").get_json()
        if result["status"] != "running":
            return result
        time.sleep(0.02)


def test_right_password_switches_on_and_off_needs_none(client, app):
    r = client.post("/api/override_remote_safety",
                    json={"value": True, "password": PASSWORD})
    assert r.status_code == 200 and r.get_json() == {"override_remote_safety": True}
    assert app.robot.override_remote_safety is True
    r = client.post("/api/override_remote_safety", json={"value": False})
    assert r.status_code == 200 and app.robot.override_remote_safety is False


def test_wrong_or_missing_password_is_refused(client, app):
    for body in ({"value": True, "password": "wrong password"}, {"value": True}):
        r = client.post("/api/override_remote_safety", json=body)
        assert r.status_code == 403
        assert app.robot.override_remote_safety is False


def test_eval_cannot_switch_it_on(client, app):
    for statement in ("robot.set_override_remote_safety(True)",
                      "robot._set_override_remote_safety(True)",
                      "robot.override_remote_safety = True"):
        assert _eval(client, statement)["status"] == "failed"
    assert app.robot.override_remote_safety is False


def test_password_never_appears_in_the_command_history(client, app):
    client.post("/api/override_remote_safety",
                json={"value": True, "password": PASSWORD})
    history = json.dumps(client.get("/api/commands").get_json())
    assert PASSWORD not in history


def test_client_corridor_statement_runs_and_feeds_explain(client, app):
    """rob.plot_corridors()/explain_remote_move() fetch with this statement."""
    pytest.importorskip("eco.endstations.bernina_robots")
    from eco.endstations.bernina_robots import CORRIDOR_STATE_STATEMENT
    from eco.robots import corridors as cor
    app.robot.link.transport.turn_keyswitch("manual")
    app.robot.update_env()
    assert _eval(client, "robot.record_motion(**{'gamma': 100.0})")["status"] == "completed"
    state = _eval(client, CORRIDOR_STATE_STATEMENT)
    assert state["status"] == "completed", state
    s = state["return"]
    start = s["spherical"]
    result = cor.explain(s["recorded"], s["deltas"], start, dict(start, gamma=99.0),
                         frame_trsf=s["frame_trsf"], tool_trsf=s["tool_trsf"],
                         frame_name=s["frame"], tool_name=s["tool"])
    assert result["allowed"], cor.describe(result)
    far = cor.explain(s["recorded"], s["deltas"], start, dict(start, gamma=120.0),
                      frame_trsf=s["frame_trsf"], tool_trsf=s["tool_trsf"],
                      frame_name=s["frame"], tool_name=s["tool"])
    assert not far["allowed"] and "gamma off by" in cor.describe(far)
