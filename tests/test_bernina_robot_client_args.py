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
