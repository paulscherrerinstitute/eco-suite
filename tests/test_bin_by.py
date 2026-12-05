"""Binning a scan's shots by a second per-shot channel (eco.detector.bin_by):
a rocking curve binned by the beam pointing. A real step scan of a simulated
motor with simulated bs channels -- I0, XPOS (both prompt) and a ROI that
arrives late, whose peak shifts with xpos -- must give back that shift per
xpos bin, live after each step and at the end."""
import time

import matplotlib

matplotlib.use("Agg")

import numpy as np
import pytest

pytest.importorskip("escape.stream")
pytest.importorskip("bsread")  # eco.detector (the bs counter's package) needs PSI's bsread

from eco.acquisition.scan import Scans
from eco.detector import bin_by
from eco.detector.bs_counter import BsStreamCounter
from eco.devices_general.simulated_signals import SimulatedSignals
from eco.devices_general.simulated_streams import SimBsSource

RATE = 100.0
K = 0.5  # the rocking curve moves by K * xpos
SIGMA = 0.15


def _shot(t):
    """The same random numbers for every channel of one pulse."""
    rng = np.random.default_rng(int(round(t * RATE)))
    return rng.normal(0.0, 0.2), 1.0 + 0.5 * rng.random()  # xpos, i0


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sim = SimulatedSignals(axis="ideal", detector="ideal")
    angle = sim.peak.x
    angle.speed.set_target_value(5.0).wait()

    def roi(t):
        xpos, i0 = _shot(t)
        return i0 * np.exp(-((angle.get_current_value() + K * xpos) ** 2) / (2 * SIGMA**2))

    src = SimBsSource({"XPOS": lambda t: _shot(t)[0], "I0": lambda t: _shot(t)[1], "ROI": roi},
                      delay={"ROI": 0.3}, rate=RATE)
    yield angle, src
    src.stop()


def test_bin_step_ratio_of_sums_and_pairing_by_pulse_id():
    edges = np.array([-1.0, 0.0, 1.0])
    by = {1: -0.5, 2: 0.5, 3: 0.5, 4: 1.0, 5: 3.0}
    value = {1: 2.0, 2: 1.0, 3: 3.0, 4: 1.0, 5: 9.0, 6: 7.0}  # 6 has no xpos
    norm = {1: 1.0, 2: 1.0, 3: 3.0, 4: 1.0}  # 5 has no i0
    v, w, c = bin_by.bin_step(by, value, norm, edges)
    assert list(c) == [1, 3]  # 4: the last edge is in the last bin; 5, 6 dropped
    assert list(v / w) == [2.0, 5.0 / 5.0]  # ratio of sums, not mean of ratios


def test_a_rocking_curve_binned_by_xpos(setup):
    angle, src = setup
    xpos, i0, roi = src.stream("XPOS"), src.stream("I0"), src.stream("ROI")
    edges = np.linspace(-0.3, 0.3, 4)
    ctr = BsStreamCounter([roi, i0, xpos], name="rock", store=False, peak_analysis=False, timeout=5,
                          bin_by=dict(by=xpos, edges=edges, value=roi, norm=i0, min_shots=3))
    time.sleep(0.2)
    seen = []
    ctr.callbacks_end_step.append(lambda scan=None, **kw: seen.append(ctr.scan_bins(scan).binned))
    s = Scans().ascan(angle, -0.4, 0.4, 16, exposure_def=60, counters=[ctr], return_at_end=False)

    m = ctr.binned_by("XPOS", edges, value="ROI", norm=i0, min_shots=3)
    assert m.values.shape == (17, 3) and m.counts.sum() > 0.6 * 17 * 60
    assert list(m.steps) == pytest.approx([v[0] for v in s._values_done])
    # every cell is the ratio of sums of its shots: the clean curve at that xpos
    for j, c in enumerate(m.centers):
        good = m.counts[:, j] >= 10
        peak = m.steps[good][np.argmax(m.values[good, j])]
        assert peak == pytest.approx(-K * c, abs=0.06)
    # the live map grew step by step, and the end-of-scan one is the same map
    assert [len(b.steps) for b in seen] == list(range(1, 18))
    final = ctr.scan_bins(s).binned
    assert np.allclose(np.nan_to_num(final.values), np.nan_to_num(m.values))
    assert final.figure is not None and final.names["scan"] == angle.alias.get_full_name()
    assert np.isfinite(m.total()).all()


def test_channels_must_be_the_counters(setup):
    angle, src = setup
    roi, i0 = src.stream("ROI"), src.stream("I0")
    ctr = BsStreamCounter([roi, i0], store=False, live_plot=False, peak_analysis=False, timeout=5)
    with pytest.raises(ValueError, match="no scan data"):
        ctr.binned_by(i0, [0, 1], value=roi)
    Scans().ascan(angle, 0, 0.1, 1, exposure_def=5, counters=[ctr], return_at_end=False)
    with pytest.raises(KeyError, match="not a channel"):
        ctr.binned_by("XPOS", [0, 1], value=roi)
    with pytest.raises(ValueError, match="increasing"):
        ctr.binned_by(i0, [1, 0], value=roi)
    with pytest.raises(ValueError, match="by=, edges= and value="):
        BsStreamCounter([roi], bin_by=dict(by=i0))
