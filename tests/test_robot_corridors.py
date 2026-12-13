"""eco.robots.corridors repeats the server's corridor rule; check it agrees."""

import numpy as np
import pytest

from eco.robots import corridors as cor
from eco.robots.bernina import (ANGULAR_AXES, DEFAULT_REMOTE_ALLOWED_DELTAS,
                                DEFAULT_TRSF_TOLERANCE, SPHERICAL_AXES,
                                BerninaRobot)
from eco.robots.persistence import MemoryValue

FRAME = [20.8, 26.8, -8.8, -0.46, 0.46, 0.0]
TOOL = [0.0, -266.0, -164.0, -90.0, 0.0, 180.0]


def _path(start, end, n=101):
    return [list(np.array(start) + (np.array(end) - np.array(start)) * t)
            for t in np.linspace(0, 1, n)]


def _recorded():
    """Like the production recordings of 2026-12-12."""
    paths = [
        _path([250, -173, 85, 0, 0, 0], [250, -173, 65, 0, 0, 0]),
        _path([250, -173, 65, 0, 0, 0], [250, -173, 65, 0, 0, 15]),
        _path([250, -173, 65, 0, 0, 15], [250, -173, 65, 0, 0, -15]),
        [[r, (g + 180) % 360 - 180, d] for r, g, d, *_ in
         _path([300, 170, 10, 0, 0, 0], [300, 190, 10, 0, 0, 0])],
        _path([250, 20, 5, 0, 0, 0], [250, 40, 5, 0, 0, 0]),
    ]
    names = ["t_onCollision01"] * 4 + ["t_other"]
    return {"spherical": {"pos": paths, "frame": [FRAME] * 5, "tool": [TOOL] * 5,
                          "frame_name": ["f_4mRad"] * 5, "tool_name": names},
            "cartesian": {"pos": []}, "joint": {"pos": []}}


def test_constants_match_the_server():
    assert cor.AXES["spherical"] == SPHERICAL_AXES
    assert cor.ANGULAR == set(ANGULAR_AXES)
    assert cor.DEFAULT_DELTAS == DEFAULT_REMOTE_ALLOWED_DELTAS
    assert DEFAULT_TRSF_TOLERANCE == [cor.TRSF_TOLERANCE] * 6


@pytest.mark.parametrize("stored", [
    {}, {"spherical": {"gamma": 3.0, "delta": 2.0, "r": 50.0, "rz_det": 20.0}}])
def test_agrees_with_the_server_rule_on_random_moves(stored):
    robot = BerninaRobot.__new__(BerninaRobot)
    robot._override_remote_safety = False
    robot.remote_allowed_recorded = MemoryValue(default_value=_recorded())
    robot.remote_allowed_deltas = MemoryValue(default_value=stored)
    robot.trsf_tolerance = list(DEFAULT_TRSF_TOLERANCE)
    rng = np.random.default_rng(1)
    paths = [np.asarray(p, float) for p in _recorded()["spherical"]["pos"]]
    tol = cor.deltas_for(stored, "spherical")
    seen = {True: 0, False: 0}
    for _ in range(800):
        path = paths[rng.integers(len(paths))]

        def pose():
            row = list(path[rng.integers(len(path))]) + [0.0] * 3
            # noise around the tolerance, so both sides of it occur
            return {a: row[k] + rng.normal(0, 0.8 * tol[a])
                    for k, a in enumerate(SPHERICAL_AXES)}
        start, target = pose(), pose()
        tool_name = "t_onCollision01" if rng.random() < 0.8 else "t_other"
        server = robot.remote_allowed(start, target, FRAME, TOOL, "spherical",
                                      frame_name="f_4mRad", tool_name=tool_name)
        mine = cor.explain(_recorded(), stored, start, target, "spherical",
                           frame_trsf=FRAME, tool_trsf=TOOL,
                           frame_name="f_4mRad", tool_name=tool_name)["allowed"]
        assert mine == server, (start, target, tool_name)
        seen[server] += 1
    assert seen[True] > 30 and seen[False] > 30     # both cases exercised


def test_explains_the_gamma_step_of_2026_12_12():
    start = {"r": 250.0, "gamma": -172.998, "delta": 65.0}
    target = {"r": 250.0, "gamma": -172.0, "delta": 65.0}
    result = cor.explain(_recorded(), {}, start, target, frame_trsf=FRAME,
                         tool_trsf=TOOL, frame_name="f_4mRad",
                         tool_name="t_onCollision01")
    assert not result["allowed"]
    text = cor.describe(result)
    assert "start ok" in text
    assert "gamma off by 1.00 deg (tolerance 1 deg)" in text


def test_describes_an_allowed_move_and_a_tool_mismatch():
    start = {"r": 250.0, "gamma": -173.0, "delta": 80.0}
    target = {"r": 250.0, "gamma": -173.0, "delta": 70.0}
    ok = cor.explain(_recorded(), {}, start, target, frame_name="f_4mRad",
                     tool_name="t_onCollision01")
    assert ok["allowed"] and "#0" in cor.describe(ok)
    other = cor.explain(_recorded(), {}, start, target, frame_name="f_4mRad",
                        tool_name="t_JF01T03_ver")
    assert not other["allowed"]
    assert "recorded with tool t_onCollision01, now t_JF01T03_ver" in cor.describe(other)


@pytest.mark.parametrize("kind", ["spherical", "cartesian", "joint"])
def test_plots_render(kind, tmp_path):
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    recorded = _recorded()
    recorded["cartesian"]["pos"] = [_path([0, 0, 0, 0, 0, 0], [100, 50, 0, 0, 0, 0], 11)]
    recorded["joint"]["pos"] = [_path([0, 80, -130, 0, -70, 80], [5, 85, -130, 0, -70, 80], 11)]
    fig = cor.plot_corridors(recorded, {"spherical": {"gamma": 3.0}}, kind,
                             current={"r": 250, "gamma": -173, "delta": 65,
                                      "x": 10, "y": 0, "z": 0, "j1": 1},
                             target={"r": 250, "gamma": -170, "delta": 70},
                             frame_name="f_4mRad", tool_name="t_onCollision01")
    fig.savefig(tmp_path / f"{kind}.png")
    assert (tmp_path / f"{kind}.png").stat().st_size > 10_000
