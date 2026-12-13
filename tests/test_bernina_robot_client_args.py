"""How the eco robot client writes arguments into server statements.

The client sends text that the server evaluates. numpy 2 writes numpy
scalars as ``np.float64(20.0)``, so a move with a numpy value used to fail.
"""
import numpy as np
import pytest

robots = pytest.importorskip("eco.endstations.bernina_robots")


@pytest.mark.parametrize("value", [np.float64(20.5), np.float32(20.5),
                                   np.array(20.5), np.array([20.5]), 20.5])
def test_numbers_become_plain_python_floats(value):
    out = robots._plain_value("gamma", value)
    assert type(out) is float and out == 20.5


def test_integers_stay_integers():
    assert robots._plain_value("index", np.int64(3)) == 3
    assert type(robots._plain_value("index", np.int64(3))) is int


@pytest.mark.parametrize("value", [np.nan, np.float64("inf"), float("-inf")])
def test_non_finite_targets_are_refused(value):
    with pytest.raises(robots.RobotError, match="not a valid target"):
        robots._plain_value("gamma", value)


def test_arrays_of_several_values_are_refused():
    with pytest.raises(robots.RobotError, match="one number"):
        robots._plain_value("gamma", np.array([1.0, 2.0]))


def test_statement_text_has_no_numpy_names():
    text = robots._kwargs_literal({"gamma": np.float64(20), "delta": np.int64(3),
                                   "r": 2500.0})
    assert text == "gamma=20.0, delta=3, r=2500.0"
    assert "np." not in text


def _fake_robot(limits, values=None):
    from types import MethodType, SimpleNamespace as NS
    from eco.endstations.bernina_robots import StaeubliTx200
    values = values or {}
    sent = []
    motor = lambda k, lo, hi: NS(get_limits=lambda: (lo, hi),
                                 get_current_value=lambda: values.get(k, 0.0))
    names = set(limits) | {"rx_det", "ry_det", "rz_det"}
    rob = NS(
        info=NS(server_status="Ready", mode=lambda: "manual"),
        config=NS(powered=lambda: True),
        spherical=NS(**{k: motor(k, *limits.get(k, (0, 0))) for k in names}),
        abort_record=None,
        _set_eval_cmd=lambda cmd, **kw: sent.append(cmd),
        DET_ROTATION_WARN_DEG=StaeubliTx200.DET_ROTATION_WARN_DEG,
    )
    rob._warn_kept_det_rotations = MethodType(
        StaeubliTx200._warn_kept_det_rotations, rob)
    # power handling: manual mode by default, so nothing happens
    rob.power_for_motion = "ask"
    rob.powered = True
    rob.evals = []

    def get_eval_result(cmd, *a, **kw):
        rob.evals.append(cmd)
        if cmd == "robot.is_powered()":
            return rob.powered
        if cmd.startswith("robot.set_powered("):
            rob.powered = cmd == "robot.set_powered(True)"
        return None
    rob.get_eval_result = get_eval_result
    rob._preview_before_move = lambda target, preview=None: None
    rob._decide_motion_power = MethodType(StaeubliTx200._decide_motion_power, rob)
    rob._motion_power = MethodType(StaeubliTx200._motion_power, rob)
    return rob, sent


@pytest.mark.parametrize("kwargs", [{"rz_det": 10.0}, {"t_det": 500.0},
                                    {"gamma": 30.0, "rx_det": -2.0}])
def test_move_counts_t_det_and_det_rotations_as_spherical(kwargs):
    from eco.endstations.bernina_robots import StaeubliTx200
    rob, sent = _fake_robot({k: (-1000, 1000) for k in
                             ["gamma", "delta", "t_det", "rx_det", "ry_det", "rz_det"]})
    StaeubliTx200.move(rob, **kwargs)
    assert len(sent) == 1 and sent[0].startswith("robot.general_motion(")
    assert ("r" if "t_det" in kwargs else next(iter(kwargs))) in sent[0]


def test_move_checks_det_rotation_soft_limits():
    from eco.endstations.bernina_robots import StaeubliTx200
    rob, sent = _fake_robot({"rz_det": (0, 0)})
    with pytest.raises(robots.RobotError, match="rz_det"):
        StaeubliTx200.move(rob, rz_det=5)
    assert sent == []


def test_move_without_any_known_coordinate_is_refused():
    from eco.endstations.bernina_robots import StaeubliTx200
    rob, sent = _fake_robot({})
    with pytest.raises(robots.RobotError, match="No known coordinate"):
        StaeubliTx200.move(rob, zz=5)


def test_spherical_move_warns_about_kept_nonzero_det_rotation(capsys):
    from eco.endstations.bernina_robots import StaeubliTx200
    rob, sent = _fake_robot({"gamma": (-180, 180), "rz_det": (-10, 10)},
                            values={"rz_det": 5.0, "rx_det": 0.005})
    StaeubliTx200.move(rob, gamma=30)
    out = capsys.readouterr().out
    assert "rz_det=5.000" in out and "rx_det" not in out
    assert len(sent) == 1


def test_no_warning_when_rotation_is_given_or_small(capsys):
    from eco.endstations.bernina_robots import StaeubliTx200
    rob, _ = _fake_robot({"gamma": (-180, 180), "rz_det": (-10, 10)},
                         values={"rz_det": 5.0, "ry_det": -0.01})
    StaeubliTx200.move(rob, gamma=30, rz_det=0)
    assert "Warning" not in capsys.readouterr().out


def test_cartesian_move_does_not_warn(capsys):
    from eco.endstations.bernina_robots import StaeubliTx200
    rob, _ = _fake_robot({}, values={"rz_det": 5.0})
    rob.cartesian = rob.spherical.__class__(x=rob.spherical.rz_det)
    rob.cartesian.x.get_limits = lambda: (-1000, 1000)
    StaeubliTx200.move(rob, x=1)
    assert "Warning" not in capsys.readouterr().out


def test_single_axis_motor_move_warns(capsys):
    from types import SimpleNamespace as NS
    from eco.devices_general.motors import PshellMotor
    calls = []
    m = NS(robot=NS(info=NS(server_status="Ready"), config=NS(powered=lambda: True),
                    _warn_kept_det_rotations=lambda given: calls.append(given)),
           name_pshell="gamma", _server_has_axis=lambda: True,
           get_limits=lambda: (-180, 180),
           pc=NS(start_eval=lambda cmd: 1))
    PshellMotor.move(m, 10)
    m.name_pshell = "rz_det"
    PshellMotor.move(m, 1)
    assert calls == [{"gamma"}]


def _remote_unpowered_robot():
    rob, sent = _fake_robot({"gamma": (-180, 180)})
    rob.info.mode = lambda: "remote"
    rob.powered = False
    return rob, sent


def _move(rob, **kw):
    from eco.endstations.bernina_robots import StaeubliTx200
    StaeubliTx200.move(rob, gamma=10, **kw)


def test_remote_ask_yes_powers_on_and_off_around_the_motion(monkeypatch):
    rob, sent = _remote_unpowered_robot()
    order = []
    rob._set_eval_cmd = lambda cmd, **kw: order.append(("move", rob.powered))
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    _move(rob)
    assert order == [("move", True)]
    assert rob.evals == ["robot.is_powered()", "robot.set_powered(True)",
                         "robot.set_powered(False)"]
    assert rob.powered is False


def test_remote_ask_no_cancels_without_moving(monkeypatch):
    rob, sent = _remote_unpowered_robot()
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    with pytest.raises(robots.RobotError, match="cancelled"):
        _move(rob)
    assert sent == [] and "robot.set_powered(True)" not in rob.evals


def test_power_true_does_not_ask_and_switches_off_after_failure(monkeypatch):
    rob, sent = _remote_unpowered_robot()
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("asked"))

    def failing(cmd, **kw):
        raise robots.RobotError("refused")
    rob._set_eval_cmd = failing
    with pytest.raises(robots.RobotError, match="refused"):
        _move(rob, power_for_motion=True)
    assert rob.powered is False and "robot.set_powered(False)" in rob.evals


def test_already_powered_or_not_remote_or_false_never_asks_nor_switches(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("asked"))
    rob, sent = _remote_unpowered_robot()
    rob.powered = True                       # powered before: left on
    _move(rob)
    assert rob.powered is True and not any("set_powered" in c for c in rob.evals)
    rob, sent = _fake_robot({"gamma": (-180, 180)})   # manual mode
    rob.powered = False
    _move(rob)
    assert rob.evals == []
    rob, sent = _remote_unpowered_robot()
    _move(rob, power_for_motion=False)
    assert not any("set_powered" in c for c in rob.evals) and len(sent) == 1


def test_bad_power_for_motion_value_is_refused():
    rob, sent = _remote_unpowered_robot()
    with pytest.raises(robots.RobotError, match="power_for_motion"):
        _move(rob, power_for_motion="yes")


def test_single_motor_move_powers_around_the_motion(monkeypatch):
    from types import SimpleNamespace as NS
    from eco.devices_general.motors import PshellMotor
    rob, _ = _remote_unpowered_robot()
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    seen = []
    m = NS(robot=rob, stop=lambda: None,
           move=lambda value, check, wait: seen.append((value, rob.powered)))
    PshellMotor.set_target_value(m, 5).wait()
    assert seen == [(5, True)] and rob.powered is False


def test_adjustable_object_field_write_with_self_waiting_setter():
    """rob.config.powered(False) raised AttributeError: the robot's config
    setter waits itself and returns None instead of a Changer."""
    from eco.elements.adjustable import AdjustableGetSet
    from eco.elements.adj_obj import AdjustableObject
    store = {"powered": True, "speed": 10}
    writes = []

    def setter(d):
        writes.append(dict(d))
        store.update(d)
        return None
    base = AdjustableGetSet(lambda: dict(store), setter, set_returns_changer=True,
                            name="_config")
    obj = AdjustableObject(base, name="config")
    obj.powered(False)
    assert store["powered"] is False
    obj.speed(20)
    assert store["speed"] == 20 and len(writes) == 2


def _event_client():
    from types import MethodType, SimpleNamespace as NS
    from eco.endstations.bernina_robots import StaeubliTx200 as T
    c = NS(EVENTS_ALWAYS_SHOWN=T.EVENTS_ALWAYS_SHOWN, EVENTS_SILENT=T.EVENTS_SILENT,
           OWN_COMMAND_GRACE_S=T.OWN_COMMAND_GRACE_S, _own_lock=T._own_lock,
           _own_active=0, _own_last_end=0.0, show_all_events=False,
           _cache={}, _info_fields_server={})
    for m in ("_own_command", "_show_event", "_on_event", "_check_disconnect_event"):
        setattr(c, m, MethodType(getattr(T, m), c))
    return c


def test_robot_state_and_other_sessions_messages_are_quiet(capsys):
    c = _event_client()
    c._on_event("robot_state", {"state": "Busy", "previous": "Paused"})
    c._on_event("motion", "Finished, recording")
    c._on_event("reset_motion", "RECORDING TRAJECTORY TO LIST OF ALLOWED REMOTE MOTIONS")
    assert capsys.readouterr().out == ""


def test_warnings_and_stops_are_shown_in_every_session(capsys):
    c = _event_client()
    c._on_event("motion", "Working mode changed from local to remote, changing user.")
    c._on_event("motion", "Remote motion safety check has been OVERRIDDEN. Every ...")
    c._on_event("reset_motion", "Pendant switched to joint jog mode: the controller ...")
    c._on_event("stop", "stop requested over /api/stop")
    out = capsys.readouterr().out
    assert out.count("\n") == 4


def test_own_command_messages_are_shown_also_shortly_after(capsys):
    import time
    c = _event_client()
    with c._own_command():
        c._on_event("motion", "Point is not in range")
    c._on_event("motion", "Finished, recording")          # just after the reply
    c._own_last_end = time.time() - 10
    c._on_event("motion", "Combining 2 motions")          # long after: quiet
    out = capsys.readouterr().out
    assert "Point is not in range" in out and "Finished" in out
    assert "Combining" not in out


def test_show_all_events_restores_old_behaviour(capsys):
    c = _event_client()
    c.show_all_events = True
    c._on_event("motion", "Finished, recording")
    c._on_event("robot_state", {"state": "Busy"})
    out = capsys.readouterr().out
    assert "Finished" in out and "robot_state" in out


def _override_client(status, body):
    from types import MethodType, SimpleNamespace as NS
    from eco.endstations.bernina_robots import StaeubliTx200
    sent = {"posts": [], "evals": []}
    c = NS(pc=NS(url="http://robot:8080/"), stop=None,
           _set_eval_cmd=lambda cmd, **kw: sent["evals"].append(cmd))
    c.set_override_remote_safety = MethodType(StaeubliTx200.set_override_remote_safety, c)

    def post(url, json=None, timeout=None):
        sent["posts"].append((url, json))
        return NS(status_code=status, json=lambda: body, text=str(body),
                  raise_for_status=lambda: None)
    return c, sent, post


def test_override_on_asks_for_password_and_posts_it(monkeypatch):
    c, sent, post = _override_client(200, {"override_remote_safety": True})
    monkeypatch.setattr(robots.requests, "post", post)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret passphrase")
    assert c.set_override_remote_safety(True) is True
    assert sent["posts"] == [("http://robot:8080/api/override_remote_safety",
                              {"value": True, "password": "secret passphrase"})]
    assert sent["evals"] == []


def test_override_wrong_password_raises(monkeypatch):
    c, sent, post = _override_client(403, {"exception": "Wrong password."})
    monkeypatch.setattr(robots.requests, "post", post)
    with pytest.raises(robots.RobotError, match="Wrong password"):
        c.set_override_remote_safety(True, password="x" * 12)


def test_override_off_sends_no_password_and_old_server_falls_back(monkeypatch):
    c, sent, post = _override_client(404, {})
    monkeypatch.setattr(robots.requests, "post", post)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": pytest.fail("asked"))
    c.set_override_remote_safety(False)
    assert sent["posts"][0][1] == {"value": False}
    assert sent["evals"] == ["robot.set_override_remote_safety(False)"]


def _preview_client(path):
    from types import MethodType, SimpleNamespace as NS
    from eco.endstations.bernina_robots import StaeubliTx200 as T
    c = NS(motion_preview="ask", _PREVIEW_STATEMENTS=T._PREVIEW_STATEMENTS,
           _PREVIEW_AXES=T._PREVIEW_AXES, evals=[])

    def get_eval_result(cmd, *a, **kw):
        c.evals.append(cmd)
        return path
    c.get_eval_result = get_eval_result
    c._server_axes = T._server_axes
    for m in ("planned_joint_path", "preview_motion", "_preview_before_move",
              "_preview_axis_move"):
        setattr(c, m, MethodType(getattr(T, m), c))
    return c


FLIP = [[-78.9, 105.0, -40.0, 10.0, 6.0, 3.0], [-78.9, 105.0, -40.0, 90.0, 1.0, -80.0],
        [-78.9, 105.0, -40.0, 170.0, -6.0, -160.0]]
CLEAN = [[-78.9, 105.0, -40.0, 0.0, 30.0, 3.0], [-77.0, 104.0, -41.0, 2.0, 31.0, 5.0]]


def test_preview_asks_on_a_wrist_flip_and_no_cancels(monkeypatch, capsys):
    c = _preview_client(FLIP)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    with pytest.raises(robots.RobotError, match="cancelled after the preview"):
        c._preview_before_move({"t_det": 250.0, "gamma": -170.0})
    assert c.evals == ["robot.move_spherical(gamma=-170.0, r=250.0, simulate=True, "
                       "coordinates='joint')"]
    assert "singularity" in capsys.readouterr().out


def test_preview_clean_path_moves_without_question(monkeypatch):
    c = _preview_client(CLEAN)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("asked"))
    c._preview_before_move({"gamma": -170.0})
    c._preview_axis_move("gamma", -171.0)
    c._preview_axis_move("j1", 5.0)          # joint axes: no preview
    c._preview_axis_move("z_lin", 5.0)
    assert len(c.evals) == 2


def test_preview_warn_and_off(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("asked"))
    c = _preview_client(FLIP)
    c._preview_before_move({"gamma": -170.0}, preview="warn")
    assert "singularity" in capsys.readouterr().out
    c.motion_preview = False
    c._preview_before_move({"gamma": -170.0})
    assert len(c.evals) == 1


def test_preview_of_an_unreachable_target():
    c = _preview_client(False)
    result = c.preview_motion(print_result=False, gamma=10.0)
    assert "not reachable" in result["warnings"][0]
