"""Scans.optimize / eco.acquisition.optimize: the strategy alone on plain
functions (fast), and whole scans on the simulated THz focusing chamber
(sim.thz_focus): signal found, delay calibrated and following, every point
recorded on a mesh without a grid, the scan ending at the best point."""

import math

import matplotlib

matplotlib.use("Agg")

import numpy as np
import pytest

from eco.acquisition import optimize
from eco.acquisition.optimize import Optimizer, fit_quadratic, parse_setup
from eco.acquisition.scan import Scans
from eco.devices_general.simulated_signals import SimThzFocus, SimulatedSignals

C = SimThzFocus.C_MM_PER_PS
NAMES = ["par_x", "par_z", "par_rx", "mir_rz", "mir_rx", "delay"]
STEPS = np.array([0.03, 0.03, 0.1, 0.05, 0.05, 0.08])


@pytest.fixture(autouse=True)
def no_answer(monkeypatch):
    """The end-of-run question gets no answer: its default is taken."""
    import inputimeout

    from eco.acquisition import scan as scan_module

    asked = []

    def timeout(prompt, timeout):
        asked.append(prompt)
        raise inputimeout.TimeoutOccurred()

    monkeypatch.setattr(scan_module, "_inputimeout_nonblocking", timeout)
    return asked


@pytest.fixture
def sim(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # the monitor counter stores its data here
    return SimulatedSignals(axis="ideal")


def drive(opt, f, noise, seed=1):
    """Run `opt` to its end on `f(x) -> value` with Gaussian noise."""
    rng = np.random.default_rng(seed)
    n = 0
    while True:
        plan = opt.plan(10**6)
        if not len(plan):
            return n
        for x in plan.positions:
            opt.add([x], [f(x) + noise * rng.normal()], [noise / 2])
            n += 1


def thz_optimizer(**kwargs):
    start = np.zeros(6)
    bounds = np.column_stack([start - 10 * STEPS, start + 10 * STEPS])
    return Optimizer(start, STEPS, bounds, names=NAMES, verbose=False, **kwargs)


def test_quadratic_fit_recovers_coupling():
    rng = np.random.default_rng(0)
    U = rng.uniform(-2, 2, (60, 2))
    H = np.array([[-1.0, 0.6], [0.6, -0.5]])
    y = 3 + U @ [0.2, -0.1] + 0.5 * np.einsum("ni,ij,nj->n", U, H, U)
    m = fit_quadratic(U, y, np.full(60, 0.01), np.zeros(2), [0, 1])
    assert m["full"] and m["H"] == pytest.approx(H, abs=1e-6)
    assert m["g"] == pytest.approx([0.2, -0.1], abs=1e-6)


def test_finds_thz_focus_from_the_model(sim):
    model = sim.thz_focus.truth
    opt = thz_optimizer()
    n = drive(opt, lambda x: float(model(*x)), 0.01)
    assert 120 < n < 400
    best = opt.absolute(opt.best_u)
    assert float(model(*best)) > 0.95  # the maximum is 1.02
    assert opt.finished and opt.phase[-1] == "best"
    assert {"probe", "line", "best"} <= set(opt.phase)
    assert len(opt.directions) == 6 and "directions" in opt.parameters()


def test_calibrated_delay_follows_the_parabola(sim):
    model = sim.thz_focus.truth
    opt = thz_optimizer(calibrate=[5])
    drive(opt, lambda x: float(model(*x)), 0.01)
    k = opt.follow_coefficients["delay"]
    # path length: 1 mm of parabola x or z is 1/c = 3.34 ps; the mirror
    # tilts change no path
    assert k["par_x"] == pytest.approx(1 / C, rel=0.2)
    assert k["par_z"] == pytest.approx(1 / C, rel=0.2)
    assert abs(k["mir_rz"]) < 0.5 and abs(k["mir_rx"]) < 0.5
    assert len(opt.directions) == 5  # the delay is no longer searched
    best = opt.absolute(opt.best_u)
    assert float(model(*best)) > 0.95
    # after the calibration every point keeps the delay on the relation
    u = opt.complete(opt.best_u + np.array([1.0, 0, 0, 0, 0, 0]))
    assert (u[5] - opt.best_u[5]) * STEPS[5] == pytest.approx(k["par_x"] * STEPS[0], rel=1e-6)


def test_check_phase_restarts_at_a_better_maximum():
    # a small peak at the start, a higher one 7 steps away
    def f(x):
        a = math.exp(-((x[0]) ** 2 + x[1] ** 2) / 8)
        b = math.exp(-((x[0] - 7) ** 2 + (x[1] - 6) ** 2) / 8)
        return 0.5 * a + 1.0 * b

    opt = Optimizer([0, 0], [1, 1], [(-10, 10), (-10, 10)], verbose=False, check=30, restarts=1, seed=0)
    drive(opt, f, 0.005)
    assert f(opt.absolute(opt.best_u)) > 0.9
    assert any("better maximum found" in line for line in opt.log)


def test_check_phase_on_a_single_peak_says_so():
    opt = Optimizer([0], [1], [(-10, 10)], verbose=False, check=5)
    drive(opt, lambda x: math.exp(-((x[0] - 2) ** 2) / 8), 0.005)
    assert opt.absolute(opt.best_u)[0] == pytest.approx(2, abs=0.5)
    assert "none better" in opt.check_result


def test_fixed_follower_moves_with_the_axes():
    opt = Optimizer(
        [1.0, 2.0], [0.1, 0.1], [(0, 2), (1, 3)], followers=[(5.0, np.array([2.0, 0.0]), (-math.inf, math.inf))],
        verbose=False,
    )
    assert opt.ndim == 3
    assert opt.absolute([3.0, -1.0]) == pytest.approx([1.3, 1.9, 5.6])


def test_lost_points_and_repeats_are_handled():
    calls = []

    def f(x):
        calls.append(x)
        return -((x[0] - 0.3) ** 2)

    opt = Optimizer([0.0], [0.1], [(-1, 1)], verbose=False, check=0)
    rng = np.random.default_rng(0)
    while True:
        plan = opt.plan(10**6)
        if not len(plan):
            break
        for x in plan.positions:
            if rng.random() < 0.1:
                continue  # the driver got no feedback for this step
            opt.add([x], [f(x)], [0.001])
    assert opt.absolute(opt.best_u)[0] == pytest.approx(0.3, abs=0.05)


def test_suspicious_point_is_measured_again():
    seen = []

    def errors(x):
        seen.append(float(x[0]))
        # the first time at +1 step the value is mixed up with the move
        return (5.0, 1.0) if seen.count(float(x[0])) == 1 and x[0] == pytest.approx(0.1) else (-(x[0] ** 2), 0.001)

    opt = Optimizer([0.0], [0.1], [(-1, 1)], verbose=False, check=0)
    while True:
        plan = opt.plan(10**6)
        if not len(plan):
            break
        for x in plan.positions:
            y, e = errors(x)
            opt.add([x], [y], [e])
    assert seen.count(pytest.approx(0.1)) >= 2
    assert opt.absolute(opt.best_u)[0] == pytest.approx(0.0, abs=0.05)


def test_parse_setup(sim):
    t = sim.thz_focus
    t.par_x.set_target_value(0.5).wait()
    setup = parse_setup([[t.par_x, 0.1], [t.delay, 0.05, (-1, 1)]], follow={t.par_z: {t.par_x: 2.0}}, limits=3)
    assert setup.start == pytest.approx([0.5, 0.0])
    assert np.allclose(setup.bounds, [[0.2, 0.8], [-1, 1]])
    assert setup.adjustables[-1] is t.par_z
    assert setup.followers[0][1] == pytest.approx([2.0, 0.0])
    with pytest.raises(ValueError, match="not one of the axes"):
        parse_setup([[t.par_x, 0.1]], follow={t.delay: "calibrate"})
    with pytest.raises(ValueError, match="is an axis"):
        parse_setup([[t.par_x, 0.1], [t.delay, 0.1]], follow={t.delay: {t.par_x: 1.0}})
    with pytest.raises(ValueError, match="step"):
        parse_setup([[t.par_x, 0.0]])
    with pytest.raises(ValueError, match="outside"):
        parse_setup([[t.par_x, 0.1, (1.0, 2.0)]])


def _quiet(sim):
    t = sim.thz_focus
    t.signal.noise.set_target_value(0.005).wait()
    t.signal.noise_rel.set_target_value(0.01).wait()
    sim.beam.fluctuation.set_target_value(0.01).wait()
    return t


def test_scan_optimizes_and_records(sim):
    t = _quiet(sim)
    s = Scans().optimize(
        [t.par_x, 0.03], [t.mir_rz, 0.05], [t.delay, 0.08],
        exposure_def=0.05, feedback=t.signal, follow={t.delay: "calibrate"},
        settling_time=0.02, check=3, plot=False,
    )
    opt = s.optimizer
    values = [t.par_x.get_current_value(), 0, 0, t.mir_rz.get_current_value(), 0, t.delay.get_current_value()]
    assert float(t.truth(*values)) > 0.9  # from 0.22
    # ends at the best point, measured last
    assert s._values_done[-1] == pytest.approx(list(opt.best().values()))
    assert opt.strategy.phase[-1] == "best"
    params = s.scan_info["scan_parameters"]
    assert params["optimize"]["follow_coefficients"]["sim.thz_focus.delay"]["sim.thz_focus.par_x"] == pytest.approx(
        1 / C, rel=0.3
    )
    mesh = params["mesh_specs"]
    assert mesh["kind"] == "path" and params.get("grid_specs") is None
    assert mesh["resolution"] == pytest.approx([0.003, 0.005, 0.008])
    assert len(s.scan_info["scan_step_info"]) == len(s._values_done) == opt.strategy.n_points
    # the eigen-axes move all adjustables, the delay along
    axis = opt.virtual_axes()[0]
    assert axis.get_current_value() == pytest.approx(0.0, abs=1e-9)
    d0 = t.delay.get_current_value()
    axis.set_target_value(1.0).wait()
    assert axis.get_current_value() == pytest.approx(1.0)
    assert t.delay.get_current_value() != pytest.approx(d0)
    opt.move_to_best()
    assert t.delay.get_current_value() == pytest.approx(d0)
    fig = opt.landscape()
    assert len(fig.axes) >= 4


def test_scan_with_fixed_follower_and_point_budget(sim, capsys):
    t = _quiet(sim)
    s = Scans().optimize(
        [t.par_x, 0.03], exposure_def=0.05, feedback=t.signal,
        follow={t.delay: {t.par_x: 1 / C}}, max_points=8, plot=False,
    )
    # the budget ends it; the best point is measured once more
    assert len(s._values_done) == 9
    assert "budget used up" in capsys.readouterr().out
    for x, d in s._values_done:
        assert d == pytest.approx(x / C)
    assert s._values_done[-1] == pytest.approx(list(s.optimizer.best().values()))


def test_build_without_start_does_not_run(sim):
    t = sim.thz_focus
    s = Scans().optimize([t.par_x, 0.03], exposure_def=0.05, feedback=t.signal, start_immediately=False, plot=False)
    assert s.next_step == 0 and len(s._values_todo) == 3 + 2  # the probe
    assert t.par_x.get_current_value() == 0.0


# -- explore, stored state, prior --------------------------------------------


def _ridge(x):
    # a peak at (1, -1) steps, steep along x0 + x1, flat along x0 - x1
    a, b = x[0] - 1 + x[1] + 1, x[0] - 1 - (x[1] + 1)
    return math.exp(-(a**2) / 2 - b**2 / 50)


def test_explore_maps_the_flat_direction_further_and_stops():
    opt = Optimizer([0, 0], [1, 1], [(-12, 12), (-12, 12)], verbose=False, explore=True, seed=0)
    drive(opt, _ridge, 0.005)
    assert opt.finished and opt.phase[-1] == "best"
    assert opt.explore_result.startswith("mapped")
    U = opt._U[[p == "explore" for p in opt.phase]]
    assert len(U) >= 10
    flat = np.ptp(U @ np.array([1, -1]) / math.sqrt(2))
    steep = np.ptp(U @ np.array([1, 1]) / math.sqrt(2))
    assert flat > 1.5 * steep
    # the map: along the ridge, 5 steps out, the model knows the signal
    mu, sd = opt.predict({"axis0": 1 + 3.5, "axis1": -1 - 3.5})
    assert mu == pytest.approx(_ridge([4.5, -4.5]), abs=0.1) and sd < 0.1


def test_state_round_trip_through_json():
    import json

    opt = Optimizer([0, 0], [1, 1], [(-12, 12), (-12, 12)], names=["a.x", "a.y"], verbose=False, explore=True)
    drive(opt, _ridge, 0.005)
    loaded = Optimizer.from_state(json.loads(json.dumps(opt.state())))
    assert loaded.finished and not len(loaded.plan(10))
    assert loaded.best() == pytest.approx(opt.best())
    assert loaded.n_points == opt.n_points and loaded.phase == opt.phase
    for pos in ({"x": 2.0}, {"a.x": -1.0, "a.y": 3.0}, [0.5, 0.5]):
        assert loaded.predict(pos) == pytest.approx(opt.predict(pos), rel=1e-3, abs=1e-3)
    rows = loaded.points(above=0.9)
    assert rows and all(r["value"] > 0.9 for r in rows) and rows[0]["value"] == max(loaded.y)
    near = loaded.points(near={"x": 5.0}, n=3)
    assert abs(near[0]["a.x"] - 5.0) <= abs(near[-1]["a.x"] - 5.0)
    assert "explore" in loaded.summary()
    assert len(loaded.landscape().axes) >= 4


def test_prior_reoptimises_quickly_after_drift(sim):
    import json

    model = sim.thz_focus.truth
    full = thz_optimizer(calibrate=[5])
    n_full = drive(full, lambda x: float(model(*x)), 0.01)
    prior = json.loads(json.dumps(full.state()))
    best = full.absolute(full.best_u)
    drift = np.array([0.04, 0, 0, 0.05, 0, 0.15])  # alignment and time zero moved

    def f(x):
        return float(model(*(np.asarray(x) - drift)))

    bounds = np.column_stack([best - 10 * STEPS, best + 10 * STEPS])
    quick = Optimizer(best, STEPS, bounds, names=NAMES, calibrate=[5], prior=prior, verbose=False, check=0)
    n = drive(quick, f, 0.01)
    assert n < n_full / 2
    assert f(quick.absolute(quick.best_u)) > 0.95 > f(best)
    # the stored coefficients are used, the delay follows from the start
    assert quick.follow_coefficients["delay"]["par_x"] == pytest.approx(full.follow_coefficients["delay"]["par_x"])
    assert quick.state()["mode"] == "quick"


def test_parse_setup_takes_the_step_from_the_prior(sim):
    t = sim.thz_focus
    prior = {"axes": ["sim.thz_focus.par_x"], "steps": [0.07]}
    setup = parse_setup([[t.par_x], [t.delay, 0.1]], prior=prior)
    assert setup.steps == pytest.approx([0.07, 0.1])
    with pytest.raises(ValueError, match="no step"):
        parse_setup([[t.delay]], prior=prior)


def test_scan_explores_stores_and_reloads(sim, tmp_path):
    t = _quiet(sim)
    s = Scans().optimize(
        [t.par_x, 0.03], [t.mir_rz, 0.05],
        exposure_def=0.05, feedback=t.signal, explore=True, max_points=40,
        settling_time=0.01, plot=False, description="map test",
    )
    path = s.optimizer.state_file
    assert path is not None and path.exists() and path.name.endswith(".explore.json")
    assert s.scan_info["scan_parameters"]["optimize"]["state_file"] == str(path)
    r = Scans().load_optimization(path, adjustables=[t.par_x, t.mir_rz])
    assert r.strategy.n_points == s.optimizer.strategy.n_points
    assert "map test" in repr(r)
    # also from the run's scan_info (what a DAQ run keeps)
    r2 = optimize.load({"scan_parameters": s.scan_info["scan_parameters"]})
    assert r2.best() == pytest.approx(r.best())
    top = r.points(n=1)[0]
    r.move_to(top)
    assert t.par_x.get_current_value() == pytest.approx(top["sim.thz_focus.par_x"])
    r.move_to({"par_x": 0.01})
    assert t.par_x.get_current_value() == pytest.approx(0.01)
    assert t.mir_rz.get_current_value() == pytest.approx(r.best()["sim.thz_focus.mir_rz"])
    # a quick re-optimisation from the file, steps from it
    q = Scans().optimize(
        [t.par_x], [t.mir_rz], exposure_def=0.05, feedback=t.signal, prior=str(path),
        check=0, settling_time=0.01, plot=False, state_file=None,
    )
    assert q.optimizer.state_file is None
    assert q.optimizer.strategy.steps == pytest.approx([0.03, 0.05])
    assert q.optimizer.strategy.n_points < 40
    # prior="last": the newest stored one over the same axes; with
    # find_steps its steps replace the given ones, nothing is searched
    assert optimize.find_last(["mir_rz", "par_x"]) == path
    assert optimize.find_last(["par_x"]) is None
    q2 = Scans().optimize(
        [t.mir_rz, 1.0], [t.par_x, 1.0], exposure_def=0.05, feedback=t.signal, prior="last",
        find_steps=True, check=0, settling_time=0.01, plot=False, state_file=None,
    )
    assert q2.optimizer.strategy.steps == pytest.approx([0.05, 0.03])
    assert not q2.optimizer.strategy.find_result


def test_back_to_the_start(sim, monkeypatch):
    t = _quiet(sim)
    t.par_x.set_target_value(0.02).wait()
    s = Scans().optimize(
        [t.par_x, 0.03], exposure_def=0.05, feedback=t.signal, check=0,
        settling_time=0.01, plot=False, state_file=None, return_at_end=True,
    )
    assert t.par_x.get_current_value() == pytest.approx(0.02)
    assert s.optimizer.start_values() == pytest.approx({"sim.thz_focus.par_x": 0.02})
    s.optimizer.move_to_best()
    assert t.par_x.get_current_value() != pytest.approx(0.02)
    s.optimizer.move_to_start()
    assert t.par_x.get_current_value() == pytest.approx(0.02)


def test_unfinished_run_offers_the_way_back(sim, no_answer):
    t = _quiet(sim)
    t.par_x.set_target_value(0.02).wait()
    s = Scans().optimize(
        [t.par_x, 0.03], exposure_def=0.05, feedback=t.signal, check=0,
        settling_time=0.01, plot=False, state_file=None, start_immediately=False,
    )
    calls = []

    def stop_after_four(scan=None, **kwargs):
        calls.append(t.par_x.get_current_value())
        if len(calls) == 4:
            scan.request_stop()  # stopped before the end: not complete

    s.callbacks_end_step.append(stop_after_four)
    s.scan_all()
    assert any(x != pytest.approx(0.02) for x in calls)  # it did move
    assert s.scan_info["outcome"]["state"] == "stopped"
    # no answer: back to the start, and the question said where it was
    assert "NOT at the optimum" in no_answer[-1]
    assert t.par_x.get_current_value() == pytest.approx(0.02)


def test_complete_run_says_it_is_at_the_optimum_and_stays(sim, no_answer, capsys):
    t = _quiet(sim)
    s = Scans().optimize(
        [t.par_x, 0.03], exposure_def=0.05, feedback=t.signal, check=0,
        settling_time=0.01, plot=False, state_file=None,
    )
    assert "at the optimum" in no_answer[-1]
    assert t.par_x.get_current_value() == pytest.approx(s.optimizer.best()["sim.thz_focus.par_x"])
    r = s.optimizer.result()
    assert r["best"] > r["start"] and r["percent"] > 0
    assert "signal at the start" in capsys.readouterr().out


def test_answer_n_after_a_complete_run_goes_back(sim, monkeypatch):
    from eco.acquisition import scan as scan_module

    monkeypatch.setattr(scan_module, "_inputimeout_nonblocking", lambda prompt, timeout: "n")
    t = _quiet(sim)
    t.par_x.set_target_value(0.02).wait()
    Scans().optimize(
        [t.par_x, 0.03], exposure_def=0.05, feedback=t.signal, check=0,
        settling_time=0.01, plot=False, state_file=None,
    )
    assert t.par_x.get_current_value() == pytest.approx(0.02)


# -- find_steps, find_latency ----------------------------------------------------


def test_find_steps_goes_up_the_decades_to_the_step_and_limits():
    w = np.array([0.002, 3e-13])  # peak widths: mm and s

    def f(x):
        return math.exp(-0.5 * ((x[0] / w[0]) ** 2 + (x[1] / w[1]) ** 2))

    hints = [1e-6, 1e-15]
    bounds = [(-h * 1e4, h * 1e4) for h in hints]
    opt = Optimizer([0, 0], hints, bounds, names=["x", "delay"], find_steps=True, check=0, verbose=False)
    drive(opt, f, 0.01)
    # a 10 % drop of a Gaussian is at 0.46 widths
    assert opt.steps == pytest.approx(0.46 * w, rel=0.25)
    for i in range(2):
        low, high = opt.bounds[i]
        # the signal is below 30 % beyond 1.55 widths: limits a bit further
        assert 1.5 * w[i] < high < 6 * w[i] and -6 * w[i] < low < -1.5 * w[i]
    assert f(opt.absolute(opt.best_u)) > 0.97
    st = opt.state()
    assert st["find_steps"]["delay"]["found"]
    assert "find_steps" in opt.summary()


def test_find_steps_without_a_change_keeps_the_given_step():
    opt = Optimizer([0], [1e-3], [(-1, 1)], find_steps=True, check=0, verbose=False)
    drive(opt, lambda x: 1.0, 0.01)
    assert not opt.find_result["axis0"]["found"] and opt.steps[0] == pytest.approx(1e-3)


def test_step_response_dead_time_and_time_constant():
    rng = np.random.default_rng(0)
    t = np.arange(2000) / 100
    y = np.where(t < 3.0, 1.0, 0.4 + 0.6 * np.exp(-(t - 3.0) / 1.5)) + 0.05 * rng.normal(size=t.size)
    r = optimize.step_response(y, np.arange(2000) + 10**9, y_before=1.0)
    assert r["clear"] and r["dead_time"] == pytest.approx(3.0, abs=0.4) and r["tau"] == pytest.approx(1.5, rel=0.25)
    assert r["settling_time"] == pytest.approx(r["dead_time"] + 3 * r["tau"])
    fast = optimize.step_response(0.4 + 0.05 * rng.normal(size=2000), None, y_before=1.0)
    assert fast["clear"] and fast["settling_time"] == 0.0
    none = optimize.step_response(1.0 + 0.05 * rng.normal(size=2000), None, y_before=1.0)
    assert not none["clear"]


def test_find_latency_uses_the_shots_of_the_long_point():
    """The strategy alone, with a fake driver handing out shots: a signal that
    follows a move along x with a 2 s dead time."""
    rng = np.random.default_rng(1)

    def f(x):
        return math.exp(-0.5 * (x[0] / 0.05) ** 2)

    opt = Optimizer([0.0], [0.03], [(-0.3, 0.3)], find_latency=0, check=0, verbose=False, exposure=200)
    shots = {}

    def series_of(k):
        return shots.get(k)

    opt.series_of = series_of
    k = 0
    previous = f([0.0])
    while True:
        plan = opt.plan(10**6)
        if not len(plan):
            break
        for x, exposure in zip(plan.positions, plan.exposures):
            value = f(x)
            n = int(exposure)
            t = np.arange(n) / 100
            y = np.where(t < 2.0, previous, value) + 0.01 * rng.normal(size=n)
            shots[k] = (y, np.arange(n) + 10**9)
            opt.add([x], [float(np.mean(y[n // 2:]))], [0.01 / math.sqrt(n / 2)])
            previous = value
            k += 1
    assert opt.latency["clear"] and opt.latency["dead_time"] == pytest.approx(2.0, abs=0.3)
    assert opt.phase.count("latency") >= 1 and "latency" in opt.summary()


def test_driver_hands_out_the_shots_of_a_step():
    """OptimizeDriver._series_of reads a bs counter's bin of one step (the
    interface of BsStreamCounter.scan_bins: channels, bin, eventids)."""
    import weakref

    class Bins:
        channels = {"eos.weighted_diff": None}

        def bin(self, name, idx):
            return [float(idx), float(idx) + 1, None]

        def eventids(self, name, idx):
            return [100, 101, 102]

    class Counter:
        def scan_bins(self, scan):
            return Bins()

    def feedback(scan):
        return (0.0, 1.0, 1)

    feedback.counter, feedback.channel = Counter(), None

    class Scan:
        pass

    opt = Optimizer([0.0], [1.0], [(-5, 5)], verbose=False)
    driver = optimize.OptimizeDriver(opt, [object()], feedback, 10, plot=False, state_file=None)
    scan = Scan()
    driver._scan = weakref.ref(scan)
    samples, ids = driver._series_of(3)
    assert samples[:2] == pytest.approx([3.0, 4.0]) and np.isnan(samples[2])
    assert ids == pytest.approx([100, 101, 102])
    # an EPICS counter has no shots
    feedback.counter = object()
    assert driver._series_of(3) is None


def test_a_move_that_does_not_arrive_is_reported_not_raised_at_the_end(sim, capsys):
    """Getting back must not end in an exception: each move is waited for,
    a failed one reported with where it is."""
    t = _quiet(sim)

    class Short:
        name = "short"

        def __init__(self):
            self.value = 1.0

        def get_current_value(self):
            return self.value

        def set_target_value(self, value):
            class C:
                def wait(c):
                    self.value = value + 2e-4  # stops 0.2 um short
                    raise RuntimeError("stopped short")
            return C()

    short = Short()
    sent = []
    orig = Short.set_target_value
    Short.set_target_value = lambda self, v: (sent.append(v), orig(self, v))[1]
    report = optimize._move_all([short, t.par_x], [1.0, 0.01], ["short", "par_x"], raise_errors=False)
    assert len(sent) == 2  # sent once more before it is reported
    assert set(report) == {"short"} and report["short"][1] == pytest.approx(1.0002)
    assert t.par_x.get_current_value() == pytest.approx(0.01)  # the other one moved anyway
    assert "off by" in capsys.readouterr().out
    with pytest.raises(RuntimeError, match="did not arrive"):
        optimize._move_all([short], [1.0], ["short"])


def test_a_step_accepts_a_move_ending_within_tolerance(capsys):
    """A stage stopping a fraction of a micron outside its deadband must not
    fail the step when that is far below the step size."""
    from eco.acquisition.scan import StepScan

    class Short:
        name = "short"

        def __init__(self, miss):
            self.value, self.miss, self.sent = 0.0, miss, 0

        def get_current_value(self):
            return self.value

        def set_target_value(self, value):
            self.sent += 1
            adj = self

            class C:
                def wait(c, timeout=None):
                    adj.value = value + adj.miss
                    adj.miss /= 10  # the second try gets closer
                    raise RuntimeError("stopped short")
            return C()

    class Fake:
        timeout_adjustables = None
        _tolerance_of = StepScan._tolerance_of

    f = Fake()
    f.adjustables = [Short(2e-4)]
    f.move_tolerance = [1e-3]
    StepScan._wait_moves(f, [0.02])  # within: accepted, not sent again
    assert f.adjustables[0].sent == 1 and "within" in capsys.readouterr().out
    f.adjustables = [Short(2e-3)]
    StepScan._wait_moves(f, [0.02])  # outside: sent again, then within
    assert f.adjustables[0].sent == 2
    f.adjustables = [Short(2e-3)]
    f.move_tolerance = None  # no tolerance: fails as before
    with pytest.raises(RuntimeError):
        StepScan._wait_moves(f, [0.02])


def test_the_first_counter_as_feedback_keeps_its_counter():
    """`det.scans.optimize(...)` steers by the first counter: its shots must
    stay reachable (find_latency, late data) as with feedback=det."""
    from eco.acquisition.adaptive import resolve_feedback

    class Ctr:
        def step_feedback(self, scan, channel=None):
            return 1.0, 0.1, 3

    ctr = Ctr()
    new, fn = resolve_feedback(None, [object(), ctr])
    assert new is None and fn.counter is ctr and fn.channel is None
    assert fn(None) == (1.0, 0.1, 3)
