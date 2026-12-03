"""The correction options of a matrix feedback loop
(eco.feedback.controllers), each against the simulated coupled system:
what it is for must show in numbers. Cycles are driven directly (the loop's
thread is stopped), with a fixed cycle time."""

import random

import numpy as np
import pytest

from eco.feedback import FeedbackManager
from eco.feedback.controllers import algorithms, constrained_step, modal_step, svd_step
from eco.feedback.core import MatrixFeedbackLoop, ResponseMatrix
from eco.feedback.service import BadRequest
from eco.feedback.sim import SimCoupledSystem

R_TRUE = np.array([[1.0, 0.8, 0.0, 0.1],
                   [0.7, 1.0, 0.2, 0.0],
                   [0.0, 0.1, 1.0, 0.9],
                   [0.2, 0.0, 0.8, 1.0]])  # 4D, strongly coupled
DT = 0.1


def _system(noise=0.0, seed=1):
    random.seed(seed)
    return SimCoupledSystem(R_TRUE, drift=0.0, noise=noise)


def _loop(system, matrix=R_TRUE, **kw):
    rm = ResponseMatrix([a.name for a in system.adjustables],
                        [d.name for d in system.detectors], np.array(matrix, dtype=float), step={})
    loop = MatrixFeedbackLoop("m", "rm", rm, system.detectors, system.adjustables,
                              rate_hz=10.0, write_timeout=0, **kw)
    loop.stop()  # cycles are driven by the test
    loop._cycle(DT)  # the disabled cycle the thread would have made
    loop.enable()
    return loop


def _disturb(system, offsets):
    for det, off in zip(system.detectors, offsets):
        det._offset = off


def _readings(system):
    noise = [d.noise for d in system.detectors]
    for d in system.detectors:
        d.noise = 0.0
    y = np.array([d.get_current_value() for d in system.detectors])
    for d, n in zip(system.detectors, noise):
        d.noise = n
    return y


def _run(loop, n):
    for _ in range(n):
        loop._cycle(DT)


def test_options_listed_simple_to_involved():
    names = [a["name"] for a in algorithms()]
    assert names[0] == "pid" and names[1] == "svd"
    assert names.index("modal") < names.index("kalman") < names.index("constrained") \
        < names.index("adaptive")


def test_default_is_the_classic_svd_step():
    sys_ = _system()
    _disturb(sys_, [0.3, -0.2, 0.1, 0.4])
    loop = _loop(sys_, gain=0.5, rcond=1e-3)
    before = np.array([a.get_current_value() for a in sys_.adjustables])
    error = -_readings(sys_)
    loop._cycle(DT)
    after = np.array([a.get_current_value() for a in sys_.adjustables])
    assert after - before == pytest.approx(0.5 * np.linalg.pinv(R_TRUE, rcond=1e-3) @ error)


def test_modal_without_options_equals_svd_and_masks_a_mode():
    e, w = np.array([0.3, -0.2, 0.1, 0.4]), np.ones(4)
    assert modal_step(R_TRUE, e, w, 0.5, 1e-3, 0.0) == pytest.approx(svd_step(R_TRUE, e, w, 0.5, 1e-3))
    U, s, Vt = np.linalg.svd(R_TRUE)
    du = modal_step(R_TRUE, e, w, 1.0, 1e-3, 0.0, mode_gains=[1, 1, 1, 0])
    assert abs(Vt[-1] @ du) < 1e-12  # the weakest mode is left alone
    soft = modal_step(R_TRUE, e, w, 1.0, 1e-3, 0.5)  # Tikhonov: smaller steps
    assert np.linalg.norm(soft) < np.linalg.norm(svd_step(R_TRUE, e, w, 1.0, 1e-3))


def test_constrained_keeps_the_axes_decoupled_at_a_limit():
    """The disturbance needs actuator 0 beyond its limit. Clipping it after
    the inverse leaves the others where the unclipped solution wanted them,
    which is wrong once actuator 0 stops; the constrained step finds the
    best correction within the limits."""
    residual = {}
    for algorithm in ("svd", "constrained"):
        sys_ = _system()
        _disturb(sys_, -R_TRUE @ np.array([1.0, 0.3, -0.2, 0.1]))
        loop = _loop(sys_, gain=0.5, algorithm=algorithm, out_min=-0.5, out_max=0.5)
        _run(loop, 60)
        residual[algorithm] = np.linalg.norm(_readings(sys_))
        assert max(abs(a.get_current_value()) for a in sys_.adjustables) <= 0.5 + 1e-12
        assert loop._saturated_since is not None  # still reported as saturated
    assert residual["constrained"] < 0.8 * residual["svd"]
    du, at_limit = constrained_step(R_TRUE, np.ones(4), np.ones(4), 1.0, 0.0, np.zeros(4),
                                    [None] * 4, [None] * 4, [0.01] * 4)
    assert np.all(np.abs(du) <= 0.01 + 1e-12) and not any(at_limit)


def test_max_step_keeps_the_direction_for_svd():
    sys_ = _system()
    _disturb(sys_, [0.3, -0.2, 0.1, 0.4])
    loop = _loop(sys_, gain=1.0, max_step=0.01)
    full = svd_step(R_TRUE, -_readings(sys_), np.ones(4), 1.0, 1e-3)
    loop._cycle(DT)
    du = np.array([a.get_current_value() for a in sys_.adjustables])
    assert np.max(np.abs(du)) == pytest.approx(0.01)
    assert du / np.linalg.norm(du) == pytest.approx(full / np.linalg.norm(full))


@pytest.mark.parametrize("filt,kw", [("average", {"filter_alpha": 0.1}),
                                     ("kalman", {"kalman_noise": 0.05, "kalman_drift": 0.01})])
def test_filters_calm_the_actuators_on_noisy_readings(filt, kw):
    jitter, residual = {}, {}
    for f in (None, filt):
        sys_ = _system(noise=0.05, seed=3)
        _disturb(sys_, [0.3, -0.2, 0.1, 0.4])
        loop = _loop(sys_, gain=0.5, filter=f, **kw)
        _run(loop, 100)  # converged
        positions = []
        for _ in range(200):
            loop._cycle(DT)
            positions.append([a.get_current_value() for a in sys_.adjustables])
        jitter[f] = np.std(positions, axis=0).mean()
        residual[f] = np.linalg.norm(_readings(sys_))
    assert jitter[filt] < 0.5 * jitter[None]
    assert residual[filt] < 0.05  # and still holds the reference


def test_kalman_does_not_lag_behind_its_own_moves():
    """A clean step disturbance: knowing its moves, the Kalman loop corrects
    as fast as the unfiltered one (an average without prediction would not)."""
    cycles = {}
    for f in (None, "kalman"):
        sys_ = _system()
        loop = _loop(sys_, gain=0.5, filter=f, kalman_noise=0.01, kalman_drift=0.1)
        _run(loop, 5)
        _disturb(sys_, [0.3, -0.2, 0.1, 0.4])
        for n in range(1, 200):
            loop._cycle(DT)
            if np.linalg.norm(_readings(sys_)) < 0.01:
                cycles[f] = n
                break
    assert cycles["kalman"] <= cycles[None] + 3


def test_feedforward_removes_a_known_disturbance_without_lag():
    k = np.array([0.02, -0.01, 0.015, 0.0])  # actuator move per unit of "energy"
    worst = {}
    for use_ff in (False, True):
        sys_ = _system()
        energy = {"E": 0.0}
        loop = _loop(sys_, gain=0.3, feedforward=(lambda: {
            a.name: kj * energy["E"] for a, kj in zip(sys_.adjustables, k)}) if use_ff else None)
        errors = []
        for step in range(60):  # an energy scan: the beam moves with it
            energy["E"] = float(step)
            _disturb(sys_, -R_TRUE @ (k * energy["E"]))
            loop._cycle(DT)
            errors.append(np.linalg.norm(_readings(sys_)))
        worst[use_ff] = max(errors[5:])
    assert worst[True] < 0.1 * worst[False]


def test_adaptive_matrix_learns_the_true_response():
    wrong = R_TRUE * np.array([1.0, 0.6, 1.0, 1.4])  # two columns mis-measured
    sys_ = _system(noise=0.001)
    loop = _loop(sys_, matrix=wrong, gain=0.5, adapt_matrix=True, kalman_noise=0.001)
    rng = np.random.default_rng(0)
    for _ in range(40):  # disturbances in all directions make the moves
        _disturb(sys_, rng.normal(0, 0.3, 4))
        _run(loop, 5)
    assert loop.adapt_matrix  # still adapting, the watchdog had no reason
    assert np.linalg.norm(loop.matrix - R_TRUE) < 0.1 * np.linalg.norm(wrong - R_TRUE)
    assert loop.status().matrix_change > 0
    loop.reset_matrix()
    assert loop.matrix == pytest.approx(wrong)


def test_adaptation_that_destabilises_is_undone():
    sys_ = _system(noise=0.001)
    loop = _loop(sys_, gain=0.8, adapt_matrix=True, kalman_noise=0.001)
    _run(loop, 3)
    loop.matrix = -R_TRUE  # as if learning had gone badly wrong: corrections reversed
    loop._adapt_prev = None
    loop._estimator = type("Stuck", (), {"update": lambda self, R, du, dy: R, "rate": 0})()
    _disturb(sys_, [0.3, -0.2, 0.1, 0.4])
    _run(loop, 10)
    assert not loop.adapt_matrix
    assert loop.matrix == pytest.approx(R_TRUE)  # the measured one
    _run(loop, 40)
    assert np.linalg.norm(_readings(sys_)) < 0.01  # and the loop recovered


def test_adapt_rate_is_bounded():
    from eco.feedback.service import _matrix_options

    with pytest.raises(BadRequest):
        _matrix_options({"adapt_rate": 0.3})


def test_service_validates_saves_and_restores_options(tmp_path):
    pytest.importorskip("yaml")
    from eco.feedback.persistence import load_config, save_config

    sys_ = _system()
    mgr = FeedbackManager()
    for a in sys_.adjustables:
        mgr.add_actuator(a.name, a)
    for d in sys_.detectors:
        mgr.add_detector(d.name, d)
    mgr.matrices["rm"] = ResponseMatrix([a.name for a in sys_.adjustables],
                                        [d.name for d in sys_.detectors], R_TRUE.copy(), {})
    svc = mgr.service
    try:
        st = svc.create_matrix_loop("m", "rm", algorithm="modal", tikhonov=0.05,
                                    filter="kalman", kalman_noise=0.02)
        assert (st["algorithm"], st["filter"], st["kalman_noise"]) == ("modal", "kalman", 0.02)
        assert len(st["singular_values"]) == 4
        with pytest.raises(BadRequest):
            svc.set_matrix_loop("m", algorithm="lqr")
        with pytest.raises(BadRequest):
            svc.set_matrix_loop("m", filter="median")
        st = svc.set_matrix_loop("m", filter="none", max_step=0.1, mode_gains=[1, 1, 0.5, 0])
        assert st["filter"] is None and st["max_step"] == 0.1 and st["mode_gains"] == [1, 1, 0.5, 0]
        assert svc.algorithms()[0]["name"] == "pid"

        path = tmp_path / "fb.yaml"
        save_config(mgr, path)
        mgr.matrix_loops["m"].algorithm = "svd"
        mgr.matrix_loops["m"].max_step = None
        load_config(mgr, path)
        ml = mgr.matrix_loops["m"]
        assert (ml.algorithm, ml.max_step, ml.tikhonov) == ("modal", 0.1, 0.05)
    finally:
        mgr.stop_all()


def test_server_offers_the_options():
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from eco.feedback.server import make_app

    sys_ = _system()
    mgr = FeedbackManager()
    for a in sys_.adjustables:
        mgr.add_actuator(a.name, a)
    for d in sys_.detectors:
        mgr.add_detector(d.name, d)
    mgr.matrices["rm"] = ResponseMatrix([a.name for a in sys_.adjustables],
                                        [d.name for d in sys_.detectors], R_TRUE.copy(), {})
    http = TestClient(make_app(mgr))
    try:
        assert http.get("/algorithms").json()[0]["name"] == "pid"
        r = http.post("/matrix-loops/m", json={"matrix_name": "rm", "algorithm": "constrained",
                                               "max_step": 0.05})
        assert r.status_code == 200 and r.json()["algorithm"] == "constrained"
        r = http.patch("/matrix-loops/m", json={"filter": "average", "filter_alpha": 0.2})
        assert r.json()["filter"] == "average"
        assert http.patch("/matrix-loops/m", json={"algorithm": "mpc"}).status_code == 400
        assert http.post("/matrix-loops/m/reset-matrix").status_code == 200
    finally:
        mgr.stop_all()
