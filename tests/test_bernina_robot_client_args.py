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
