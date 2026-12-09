"""jf.live: the streamvis-format receiver, ROIs, pixel coordinates and projections."""

import json
import threading
import time

import numpy as np
import pytest

from _light_eco import ensure_eco_importable

if ensure_eco_importable() == "light":
    # eco.detector's __init__ imports the whole Jungfrau (tkinter, epics):
    # use the package without it, jungfrau_live needs none of that
    import sys
    import types
    from pathlib import Path

    _pkg = types.ModuleType("eco.detector")
    _pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "eco" / "detector")]
    sys.modules.setdefault("eco.detector", _pkg)
zmq = pytest.importorskip("zmq")
pytest.importorskip("hklforge")

from eco.detector.jungfrau_live import (  # noqa: E402
    DetectorGeometry,
    JungfrauLive,
    Roi,
    pixel_coordinates,
    project,
)
from eco.utilities import recspace_calc as rc  # noqa: E402

ENERGY = 9000.0


# --- a fake sf-daq visualisation stream ------------------------------------------------


class FakeStream:
    """PUB socket sending what sf-daq sends streamvis: json metadata + raw bytes."""

    def __init__(self, shape=(64, 96)):
        self.ctx = zmq.Context()
        self.sock = self.ctx.socket(zmq.PUB)
        port = self.sock.bind_to_random_port("tcp://127.0.0.1")
        self.address = f"tcp://127.0.0.1:{port}"
        self.shape = shape
        self.pulse_id = 1000
        self._stop = threading.Event()
        self._t = None

    def frame(self):
        self.pulse_id += 1
        img = np.full(self.shape, self.pulse_id % 7, dtype=np.uint16)
        img[10:20, 30:40] += 100
        return img

    def send(self, img, **md):
        meta = dict(type=str(img.dtype), shape=list(img.shape), pulse_id=self.pulse_id,
                    detector_name="TEST", **md)
        self.sock.send_multipart([json.dumps(meta).encode(), img.tobytes()])

    def run(self, rate=200):
        def loop():
            while not self._stop.is_set():
                self.send(np.zeros((2, 2), np.uint16))  # dummy frame, to be skipped
                self.send(self.frame())
                time.sleep(1 / rate)

        self._t = threading.Thread(target=loop, daemon=True)
        self._t.start()
        return self

    def close(self):
        self._stop.set()
        if self._t:
            self._t.join(2)
        self.sock.close(0)
        self.ctx.term()


@pytest.fixture
def stream():
    s = FakeStream().run()
    yield s
    s.close()


class FakeJF:
    jf_id = "JFTEST"

    def __init__(self):
        self.dap_rois = None

    def set_dap_rois(self, *rois):
        self.dap_rois = rois


def test_receive_frames_and_rois(stream, tmp_path):
    jf = FakeJF()
    live = JungfrauLive(jf, settings_file=tmp_path / "live.json")
    live.connect(stream.address)
    try:
        frames = live.frames(5, timeout=10)
        assert len(frames) == 5
        assert all(f.shape == stream.shape and f.dtype == np.float32 for f in frames)
        assert live.receiver.n_received >= 5
        assert "receiving" in live.status

        live.add_roi("peak", 40, 30, 20, 10)  # corners in any order
        assert live.rois["peak"].as_dap() == (30, 40, 10, 20)
        img = live.image(3)
        bg = np.nanmean(img[:5, :5])
        assert live.rois["peak"].mean(img) == pytest.approx(bg + 100)
        per = live.roi_values(4, what="mean", per_frame=True)["peak"]
        assert per.shape == (4,) and np.all(per >= 100)

        # DAP is never written unless explicitly enabled
        with pytest.raises(PermissionError, match="allow_dap_write"):
            live.rois_to_dap()
        assert jf.dap_rois is None
        live.allow_dap_write = True
        assert live.rois_to_dap() == {0: "peak"}
        assert jf.dap_rois == ((30, 40, 10, 20),)
    finally:
        live.disconnect()

    # settings come back
    again = JungfrauLive(jf, settings_file=tmp_path / "live.json")
    assert again.stream_address == stream.address
    assert again.rois["peak"].as_dap() == (30, 40, 10, 20)


def test_no_address_is_explained():
    with pytest.raises(ValueError, match="not attached"):
        JungfrauLive().connect()


def test_single_stream_address_from_the_buffer_config(tmp_path, monkeypatch):
    import eco.detector.jungfrau_live as jl

    monkeypatch.setattr(jl, "SF_BUFFER_CONFIG", str(tmp_path / "{jf_id}.json"))
    (tmp_path / "JF07T32V02.json").write_text(json.dumps({"streamvis_stream": "tcp://*:9007"}))
    (tmp_path / "JF03T01V02.json").write_text(json.dumps({"streamvis_stream": "tcp://129.129.1.2:9003"}))
    assert jl.streamvis_stream_address("JF07T32V02", "sf-daq-12") == "tcp://sf-daq-12:9007"
    assert jl.streamvis_stream_address("JF03T01V02") == "tcp://129.129.1.2:9003"
    assert jl.detector_number("JF07T32V02") == 7

    class JF:
        jf_id = "JF07T32V02"

        def get_vis_url(self):
            return "sf-daq-12:5007"

    live = JungfrauLive(JF())
    assert live.resolve() == "tcp://sf-daq-12:9007"
    live.add_source("dap", "tcp://dap-host:9999")
    assert live.resolve("dap") == "tcp://dap-host:9999"
    live.stream_address = "tcp://elsewhere:1"
    assert live.resolve() == "tcp://elsewhere:1" and live.resolve("single") == "tcp://sf-daq-12:9007"
    # no buffer config readable: sf-daq's 9000 + JF number on the streamvis host
    JF.jf_id = "JF99T01V01"
    assert JungfrauLive(JF()).resolve("single") == "tcp://sf-daq-12:9099"
    # ... and without a streamvis host the error explains what to do
    JF.get_vis_url = lambda self: (_ for _ in ()).throw(OSError("broker unreachable"))
    with pytest.raises(ValueError, match="streamvis_stream"):
        JungfrauLive(JF()).resolve("single")


def test_receiver_socks_proxy_from_environment(monkeypatch):
    from eco.detector.jungfrau_live import JFStreamReceiver

    monkeypatch.delenv("ECO_JF_SOCKS_PROXY", raising=False)
    assert JFStreamReceiver("tcp://h:1").socks_proxy is None
    monkeypatch.setenv("ECO_JF_SOCKS_PROXY", "127.0.0.1:8787")
    assert JFStreamReceiver("tcp://h:1").socks_proxy == "127.0.0.1:8787"
    assert JFStreamReceiver("tcp://h:1", socks_proxy="").socks_proxy == ""


def test_roi_projections():
    img = np.arange(20.0).reshape(4, 5)
    r = Roi(1, 3, 0, 2)
    assert r.shape == (2, 2)
    np.testing.assert_allclose(r.projection_x(img), [1 + 6, 2 + 7])
    np.testing.assert_allclose(r.projection_y(img), [1 + 2, 6 + 7])
    assert r.sum(img) == 16
    assert r.mask(img.shape).sum() == 4


# --- geometry ----------------------------------------------------------------------------


GEOM = DetectorGeometry(distance=500.0, center=(50.0, 30.0))
SHAPE = (64, 96)


@pytest.mark.parametrize("delta,gamma", [(0, 0), (30, 0), (0, 20), (25, 15)])
def test_centre_pixel_follows_the_detector_arm(delta, gamma):
    a = dict(delta=delta, gamma=gamma)
    c = pixel_coordinates(SHAPE, GEOM, a, ENERGY)
    k_arm = rc.GEOMETRY.k_out({**dict(mu=0, eta=0, chi=0, phi=0), **a})
    tth = np.degrees(np.arccos(k_arm[2]))
    assert c["tth"][30, 50] == pytest.approx(tth, abs=1e-9)
    k = 2 * np.pi / rc.en2lam(ENERGY)
    assert c["q"][30, 50] == pytest.approx(2 * k * np.sin(np.radians(tth / 2)), rel=1e-9)


def test_pixel_offsets_and_axes():
    c = pixel_coordinates(SHAPE, GEOM, {}, ENERGY)
    # one pixel further in column goes to lab x- (fast_axis default), rows go up
    assert c["qx_lab"][30, 51] < 0 and abs(c["qy_lab"][30, 51]) < 1e-12
    assert c["qy_lab"][31, 50] > 0
    assert c["tth"][30, 60] == pytest.approx(np.degrees(np.arctan(10 * 0.075 / 500)), rel=1e-9)
    # azimuth around the beam: 0 up, +90 towards x+ (lower columns, fast axis x-)
    assert c["azimuth"][40, 50] == pytest.approx(0, abs=1e-9)
    assert c["azimuth"][30, 40] == pytest.approx(90, abs=1e-9)
    assert c["azimuth"][20, 50] == pytest.approx(180, abs=1e-9)


def test_hkl_matches_recspace_calc_hkl():
    rng = np.random.default_rng(1)
    U = np.linalg.qr(rng.normal(size=(3, 3)))[0]
    B = rc.lattice_b(dict(a=4.1, b=5.2, c=6.3, alpha=87, beta=95, gamma=101))
    ub = U @ B
    angles = dict(mu=1.0, delta=32.0, gamma=4.0, eta=15.0, chi=40.0, phi=10.0)
    c = pixel_coordinates(SHAPE, GEOM, angles, ENERGY, ub=ub)
    hkl = rc.calc_hkl(ub, ENERGY, angles)
    np.testing.assert_allclose([c["h"][30, 50], c["k"][30, 50], c["l"][30, 50]], hkl, atol=1e-9)
    # and another pixel: rotate the arm so that pixel becomes the centre
    g2 = DetectorGeometry(distance=500.0, center=(50.0, 30.0))
    c2 = pixel_coordinates(SHAPE, g2, angles, ENERGY, ub=ub)
    assert np.isfinite(c2["h"]).all()


def test_projection_conserves_intensity_and_finds_a_ring():
    c = pixel_coordinates(SHAPE, GEOM, dict(delta=10), ENERGY)
    q0 = np.nanmedian(c["q"])
    img = np.exp(-((c["q"] - q0) / 0.002) ** 2) * 1000
    img[0, 0] = np.nan
    p = project(img, c, "q", bins=100)
    assert p.sum.sum() == pytest.approx(np.nansum(img))
    assert p.counts.sum() == img.size - 1
    peak = p.centers[0][np.nanargmax(p.mean)]
    assert peak == pytest.approx(q0, abs=2 * (p.edges[0][1] - p.edges[0][0]))
    p2 = project(img, c, ("tth", "azimuth"), bins=(20, 30), mask=Roi(0, 50, 0, 30).mask(img.shape))
    assert p2.sum.shape == (20, 30)
    assert p2.counts.sum() == 50 * 30 - 1


def test_hkl_needs_ub():
    c = pixel_coordinates(SHAPE, GEOM, {}, ENERGY)
    with pytest.raises(KeyError, match="crystal"):
        project(np.ones(SHAPE), c, ("h", "k"))


def test_live_project_with_explicit_angles(tmp_path):
    live = JungfrauLive(settings_file=tmp_path / "s.json")
    live.set_geometry(distance=300, center=(48, 32))
    img = np.ones(SHAPE)
    p = live.project("tth", image=img, angles=dict(delta=20), energy=ENERGY, bins=50)
    lo, hi = p.edges[0][0], p.edges[0][-1]
    assert lo < 20 < hi
    assert JungfrauLive(settings_file=tmp_path / "s.json").geometry.distance == 300
