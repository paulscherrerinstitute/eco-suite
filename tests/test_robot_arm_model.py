"""eco.robots.arm_model: path analysis, TX200 kinematics, calibration."""

import numpy as np
import pytest

from eco.robots import arm_model as am

START = [-78.88, 105.0, -12.57, -0.57, 10.2, 3.12]   # the simulator's pose


def _ramp(a, b, n=21):
    a, b = np.asarray(a, float), np.asarray(b, float)
    return [list(a + (b - a) * t) for t in np.linspace(0, 1, n)]


def test_clean_path_has_no_warnings():
    r = am.analyze_joint_path(_ramp(START, [-70, 100, -10, 5, 20, 10]))
    assert r["warnings"] == [] and not r["wrist_flip"]
    assert r["joints"]["j1"]["travel"] == pytest.approx(8.88)


def test_wrist_flip_and_big_swing_are_flagged():
    path = _ramp([0, 90, 0, 10, 8, 0], [0, 90, 0, 170, -8, -160])
    r = am.analyze_joint_path(path)
    text = "\n".join(r["warnings"])
    assert r["wrist_flip"] and "singularity" in text
    assert "j4 turns 160 deg" in text and "j6 turns 160 deg" in text


def test_stretched_arm_is_flagged():
    path = _ramp([0, 90, 6, 0, 30, 0], [0, 90, -6, 0, 30, 0])
    assert any("stretched" in w for w in am.analyze_joint_path(path)["warnings"])


def test_near_singularity_jump_and_limit():
    path = _ramp([0, 90, 0, 0, 10, 0], [0, 90, 0, 0, 3, 0], 11)
    assert any("close to the singularity" in w
               for w in am.analyze_joint_path(path)["warnings"])
    jump = [[0, 90, 0, 0, 30, 0], [0, 90, 0, 40, 30, 0], [0, 90, 0, 40, 30, 0]]
    assert any("jumps 40" in w for w in am.analyze_joint_path(jump)["warnings"])
    limit = _ramp([160, 90, 0, 0, 30, 0], [168, 90, 0, 0, 30, 0])
    assert any("j1 comes within" in w for w in am.analyze_joint_path(limit)["warnings"])


def test_a_leading_linear_axis_column_is_ignored():
    path = [[555.0] + row for row in _ramp(START, [-70, 100, -10, 5, 20, 10])]
    assert am.analyze_joint_path(path)["joints"]["j1"]["start"] == pytest.approx(-78.88)


def test_trsf_round_trip():
    for t in ([1, 2, 3, 10, 20, 30], [5, -4, 2, -170, 60, 95], [0, 0, 0, 30, 89.9, -10]):
        assert np.allclose(am.matrix_to_trsf(am.trsf_to_matrix(t)), t, atol=1e-6)


def test_ik_recovers_joints_from_a_nearby_seed():
    model = am.ArmModel()
    rng = np.random.default_rng(3)
    for _ in range(30):
        # away from the elbow (j3 = 0) and wrist (j5 = 0) singularities,
        # where the solution is not unique
        q = np.array([rng.uniform(-150, 150), rng.uniform(-100, 100),
                      rng.choice([-1, 1]) * rng.uniform(15, 120), rng.uniform(-200, 200),
                      rng.choice([-1, 1]) * rng.uniform(15, 90), rng.uniform(-200, 200)])
        seed = q + rng.normal(0, 4, 6)
        q_ik, ok = model.ik(model.flange(q), seed)
        assert ok
        assert np.allclose(q_ik, q, atol=0.05)


def test_calibration_recovers_flange_and_frame():
    truth = am.ArmModel(flange_offset=212.0, flange_rz=37.0,
                        base=am.trsf_to_matrix([300, -1200, 2500, 12, -170, 40]))
    tool = [0.0, -266.0, -164.0, -90.0, 0.0, 180.0]
    rng = np.random.default_rng(5)
    pairs = []
    for _ in range(25):
        q = np.array(START) + rng.normal(0, 15, 6)
        pairs.append((q, am.matrix_to_trsf(truth.tool_pose(q, tool))))
    fitted, residual = am.calibrate(pairs, tool)
    assert residual["position_mm"] < 0.01 and residual["angle_deg"] < 0.01
    assert fitted.flange_offset == pytest.approx(212.0, abs=0.01)
    assert (fitted.flange_rz - 37.0 + 180) % 360 - 180 == pytest.approx(0, abs=0.01)


def test_wrist_map_follows_the_seed_configuration():
    seed = [-78.88, 105.0, -60.0, -0.57, 40.0, 3.12]   # well inside the reach
    model = am.ArmModel(base=am.trsf_to_matrix([300, -1200, 2500, 12, -170, 40]))
    tool = [0.0, -266.0, -164.0, -90.0, 0.0, 180.0]
    # put the "current" pose at a known spherical point: base from it
    from eco.robots.kinematics import sph2cart
    cart = sph2cart(r=250, gamma=20, delta=10, return_dict=True)
    T_point = am.trsf_to_matrix([cart[k] for k in ("x", "y", "z", "rx", "ry", "rz")])
    model.base = model.flange(seed) @ am.trsf_to_matrix(tool) @ np.linalg.inv(T_point)
    gammas = np.arange(10, 31, 2.0)
    deltas = np.arange(0, 21, 2.0)
    j5, qs = am.wrist_map(model, tool, seed, gammas, deltas, r=250,
                          start=(20, 10))
    di, gi = list(deltas).index(10), list(gammas).index(20)
    assert j5[di, gi] == pytest.approx(seed[4], abs=0.05)
    assert np.isfinite(j5).all()


def test_wrist_map_plot_renders(tmp_path):
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    g = np.linspace(-10, 10, 21)
    d = np.linspace(-5, 5, 11)
    G, D = np.meshgrid(g, d)
    j5 = G * 1.5 + 2.0
    j5[0, 0] = np.nan
    fig = am.plot_wrist_map(g, d, j5, current=(0, 0))
    fig.savefig(tmp_path / "w.png")
    assert (tmp_path / "w.png").stat().st_size > 5000
