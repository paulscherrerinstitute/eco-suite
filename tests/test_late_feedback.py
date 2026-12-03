"""Late beam-synchronous data (a Jungfrau ROI reaches the dispatcher ~10 s
after its pulse) in scans: the simulated dispatcher
(eco.devices_general.simulated_streams), the BsStreamCounter binning shots
by pulse id, and adaptive scans steering by late data ("pipeline": moving
on while the data are on their way). Delays here are scaled down (0.5-1 s
with 0.1 s steps is the ratio of 10 s with 1 s steps)."""

import time

import matplotlib

matplotlib.use("Agg")

import numpy as np
import pytest

pytest.importorskip("escape.stream")
pytest.importorskip("escape.adaptive_scan")
pytest.importorskip("bsread")  # eco.detector (the bs counter's package) needs PSI's bsread

from eco.acquisition import adaptive
from eco.acquisition.scan import Scans
from eco.detector.bs_counter import BsStreamCounter
from eco.devices_general.simulated_signals import SimulatedSignals
from eco.devices_general.simulated_streams import SimBsSource


@pytest.fixture
def sim(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sim = SimulatedSignals(axis="ideal", detector="ideal")
    sim.beam.fluctuation.set_target_value(0.0).wait()  # signals exactly their model
    return sim


@pytest.fixture
def sources():
    made = []
    yield made
    for src in made:
        src.stop()


def _source(sources, *args, **kwargs):
    src = SimBsSource(*args, **kwargs)
    sources.append(src)
    return src


def _counter(stream):
    return BsStreamCounter(stream, live_plot=False, store=False, peak_analysis=False, timeout=5)


def test_late_channel_arrives_late_and_with_the_prompt_values_of_its_pulse(sim, sources):
    sim.beam.fluctuation.set_target_value(0.2).wait()  # i0 differs from pulse to pulse
    for noise in (sim.beam.i0.noise, sim.beam.i0.noise_rel):
        noise.set_target_value(0.0).wait()  # i0 is then exactly the beam
    src = _source(sources, {"I0": sim.beam.i0, "JF": sim.peak.signal}, delay={"JF": 0.5})
    i0, jf = src.stream("I0"), src.stream("JF")
    ratio = jf / i0
    for s in (i0, jf, ratio):
        s.accumulate(True)
    time.sleep(1.0)
    i0_ids = list(i0._dataManager._eventIds[0])
    jf_ids = list(jf._dataManager._eventIds[0])
    assert i0_ids[-1] - jf_ids[-1] == pytest.approx(50, abs=5)  # 0.5 s at 100 Hz
    # the late events carry i0 of the same pulse: the ratio is the clean signal
    expected = sim.peak.signal.truth(np.array([0.0]))[0]
    assert np.std(list(ratio._dataManager._data[0])) < 1e-9
    assert list(ratio._dataManager._data[0])[0] == pytest.approx(expected)
    assert src.expected_delay(["I0", "JF"]) == 0.5
    assert src.groups == [(["I0"], 0.0), (["JF"], 0.5)]


def test_simulated_signals_offer_a_late_source(sim, sources):
    src = sim.bs_source(delay=0.3)
    sources.append(src)
    assert src.delay["SIM:I0"] == 0 and src.delay["SIM:PEAK"] == 0.3
    assert sim.bs_source().delay["SIM:STEP"] == 10.0  # a Jungfrau's by default


@pytest.mark.parametrize("delay", [0.0, 0.8])
def test_step_scan_gets_the_shots_of_each_steps_own_pulses(sim, sources, delay):
    """Before the shots were binned by pulse id, a late channel gave each
    step the shots of the steps before it (taken ~delay earlier)."""
    sim.peak.x.speed.set_target_value(5.0).wait()
    src = _source(sources, {"JF": sim.peak.signal}, delay={"JF": delay})
    ctr = _counter(src.stream("JF"))
    time.sleep(0.2)
    s = Scans().ascan(sim.peak.x, -2, 2, 8, exposure_def=10, counters=[ctr], return_at_end=False)
    x = np.array([v[0] for v in s._values_done])
    bins = ctr.scan_bins(s)
    y = np.array([np.mean(list(bins.bin("JF", i))) for i in range(len(x))])
    assert y == pytest.approx(sim.peak.signal.truth(x), abs=1e-9)
    for i in range(len(x)):  # exactly the step's shots, from its own window
        ids = list(bins.eventids("JF", i))
        first, last = bins.windows[i]
        assert len(ids) == 10 and min(ids) >= first and max(ids) <= last


def test_first_step_gets_a_window_when_no_shot_is_in_yet(sim, sources, monkeypatch):
    """On the real dispatcher the first step can open before any shot
    arrived: with no or a short move to the start position, and above all
    with only a late channel (first shot ~12 s after subscribing). The
    simulated source has a pulse clock of its own, so it is hidden here for
    the first 1.5 s, longer than the 1 s move. The step must wait for a shot
    and get a pulse-id window; it used to be binned by arrival and took in
    shots of the move to the start position."""
    from eco.detector import bs_counter

    sim.peak.x.speed.set_target_value(5.0).wait()
    sim.peak.x.set_target_value(3.0).wait()  # the scan starts with a move to -2
    src = _source(sources, {"JF": sim.peak.signal}, delay={"JF": 0.8})
    ctr = _counter(src.stream("JF"))
    real, t0 = bs_counter.pulse_id_now, time.time()
    monkeypatch.setattr(bs_counter, "pulse_id_now",
                        lambda ew: None if time.time() - t0 < 1.5 else real(ew))
    s = Scans().ascan(sim.peak.x, -2, 2, 4, exposure_def=10, counters=[ctr], return_at_end=False)
    bins = ctr.scan_bins(s)
    assert 0 in bins.windows and bins.windows[0][0] is not None
    x = np.array([v[0] for v in s._values_done])
    for i in range(len(x)):
        ids = list(bins.eventids("JF", i))
        first, last = bins.windows[i]
        assert len(ids) == 10 and min(ids) >= first and max(ids) <= last
    y = np.array([np.mean(list(bins.bin("JF", i))) for i in range(len(x))])
    assert y == pytest.approx(sim.peak.signal.truth(x), abs=1e-9)


def _adaptive(sim, ctr, **kwargs):
    kwargs = dict(dict(max_points=30, exposure_def=10, return_at_end=False, plot=False), **kwargs)
    return Scans().adaptive_scan([sim.peak.x, -2.0, 3.0, 0.02], feedback=ctr, **kwargs)


def _value_error(sim, s):
    st = s.adaptive.strategy
    return np.max(np.abs(st.y - sim.peak.signal.truth(st.x)))


def test_adaptive_scan_pipelines_late_feedback(sim, sources):
    delay = 1.0
    src = _source(sources, {"JF": sim.peak.signal}, delay={"JF": delay})
    ctr = _counter(src.stream("JF"))
    time.sleep(0.2)
    t0 = time.time()
    s = _adaptive(sim, ctr)
    elapsed = time.time() - t0
    assert s.adaptive.strategy.n_points == 30  # every point, with its own data
    assert _value_error(sim, s) < 1e-9
    assert s.adaptive.max_in_flight >= 5  # it moved on while data were on their way
    assert elapsed < 30 * delay / 2  # waiting for each point would take > 30 s
    x = np.array([v[0] for v in s._values_done])
    assert ((x[15:] > 0.1) & (x[15:] < 1.3)).sum() >= 6  # still steered to the peak (0.7)


def test_adaptive_scan_can_wait_for_late_feedback(sim, sources):
    src = _source(sources, {"JF": sim.peak.signal}, delay={"JF": 0.3})
    ctr = _counter(src.stream("JF"))
    time.sleep(0.2)
    t0 = time.time()
    s = _adaptive(sim, ctr, max_points=8, late_feedback="wait")
    assert time.time() - t0 > 8 * 0.3
    assert s.adaptive.strategy.n_points == 8 and s.adaptive.max_in_flight == 0
    assert _value_error(sim, s) < 1e-9


def test_prompt_feedback_is_unchanged(sim, sources):
    src = _source(sources, {"JF": sim.peak.signal})
    ctr = _counter(src.stream("JF"))
    time.sleep(0.2)
    s = _adaptive(sim, ctr, max_points=20)
    assert s.adaptive.strategy.n_points == 20 and s.adaptive.max_in_flight <= 1
    assert _value_error(sim, s) < 1e-9


def test_planning_counts_points_on_their_way():
    strategy = adaptive.build_strategy("modelfree", [np.linspace(-2, 3, 251)], 10)
    x = np.linspace(-2, 3, 15)
    strategy.add(x, np.exp(-0.5 * ((x - 0.7) / 0.17) ** 2), 0.01 * np.ones(15))
    best = strategy.plan(1).positions[0]
    again = adaptive.plan_with_pending(strategy, 1, None, [best]).positions[0]
    assert again != best  # not where data are already on their way
    assert not hasattr(strategy, "_begin_plan") or "_begin_plan" not in vars(strategy)
    assert adaptive.plan_with_pending(strategy, 1, None, []).positions[0] == best
