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


def _fake_robot(limits):
    from types import SimpleNamespace as NS
    sent = []
    motor = lambda lo, hi: NS(get_limits=lambda: (lo, hi))
    rob = NS(
        info=NS(server_status="Ready", mode=lambda: "manual"),
        config=NS(powered=lambda: True),
        spherical=NS(**{k: motor(*v) for k, v in limits.items()}),
        abort_record=None,
        _set_eval_cmd=lambda cmd, **kw: sent.append(cmd),
    )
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
