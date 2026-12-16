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
    RegionRoi,
    Roi,
    coordinates_from_matrices,
    pixel_coordinates,
    project,
    roi_from_spec,
)
from eco.utilities import recspace_calc as rc  # noqa: E402

ENERGY = 9000.0


# --- a fake sf-daq visualisation stream ------------------------------------------------


class FakeStream:
    """What sf-stream sends streamvis: json metadata starting with
    ``{"frame":N,`` + raw bytes, on a PUB socket (an XPUB here: it filters
    the same way and also tells which subscriptions reached the sender)."""

    def __init__(self, shape=(64, 96), dummies=True, pulse_step=1, frame0=5_000_000):
        self.ctx = zmq.Context()
        self.sock = self.ctx.socket(zmq.XPUB)
        self.sock.setsockopt(zmq.XPUB_VERBOSE, 1)
        port = self.sock.bind_to_random_port("tcp://127.0.0.1")
        self.address = f"tcp://127.0.0.1:{port}"
        self.shape = shape
        self.dummies = dummies
        self.pulse_step = pulse_step
        self.frame_no = frame0
        self.pulse_id = 1000
        self.subscriptions = []  # (time, b"\x01" subscribe / b"\x00" unsubscribe + prefix)
        self.n_sent = 0
        self._stop = threading.Event()
        self._t = None

    def frame(self):
        img = np.full(self.shape, self.pulse_id % 7, dtype=np.uint16)
        img[10:20, 30:40] += 100
        return img

    def send(self, img, **md):
        self.frame_no += 1
        self.pulse_id += self.pulse_step
        meta = dict(frame=self.frame_no, is_good_frame=1, daq_rec=0, pulse_id=self.pulse_id,
                    detector_name="TEST", type=str(img.dtype), shape=list(img.shape), **md)
        self.sock.send_multipart([json.dumps(meta, separators=(",", ":")).encode(), img.tobytes()])
        self.n_sent += 1

    def _subs(self):
        while True:
            try:
                self.subscriptions.append((time.time(), self.sock.recv(zmq.NOBLOCK)))
            except zmq.Again:
                return

    def run(self, rate=200):
        def loop():
            while not self._stop.is_set():
                self._subs()
                if self.dummies:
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
    """Jungfrau's DAP settings API: get_dap_settings(force) -> dict,
    set_dap_settings(dict) -> the broker answer when ok, else None."""

    jf_id = "JFTEST"

    def __init__(self):
        self.dap = {"threshold": 3.0, "roi_x1": [1], "roi_x2": [2], "roi_y1": [3], "roi_y2": [4]}
        self.writes = 0
        self.accept = True

    def get_dap_settings(self, force=False):
        return dict(self.dap)

    def set_dap_settings(self, params):
        if not self.accept:
            return None
        self.writes += 1
        self.dap = dict(params)
        return {"status": "ok"}

    @property
    def dap_rois(self):
        d = self.dap
        return tuple(zip(d["roi_x1"], d["roi_x2"], d["roi_y1"], d["roi_y2"]))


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

        # DAP writes are allowed by default and can be switched off
        assert JungfrauLive.allow_dap_write is True
        live.allow_dap_write = False
        with pytest.raises(PermissionError, match="allow_dap_write"):
            live.rois_to_dap()
        assert jf.writes == 0
        live.allow_dap_write = True
        assert live.rois_to_dap() == {0: "peak"}
        assert jf.dap_rois == ((30, 40, 10, 20),)
        assert jf.dap["threshold"] == 3.0          # the other DAP settings are kept
        assert live.dap_rois() == [[30, 40, 10, 20]]
        assert live.rois_to_dap(rois={"a": (1, 5, 2, 6), "b": (7, 9, 8, 10)}) == {0: "a", 1: "b"}
        assert jf.dap_rois == ((1, 5, 2, 6), (7, 9, 8, 10))
        jf.accept = False
        with pytest.raises(RuntimeError, match="did not accept"):
            live.rois_to_dap()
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


def test_block_prefix():
    from eco.detector.jungfrau_live import block_prefix

    assert block_prefix(5312650, 10) == b'{"frame":531265'
    assert block_prefix(5312600, 100) == b'{"frame":53126'
    assert block_prefix(5312651, 1) == b'{"frame":5312651,'
    with pytest.raises(ValueError):
        block_prefix(5312655, 10)       # not the start of a block
    with pytest.raises(ValueError):
        block_prefix(5312650, 20)       # not a power of ten
    with pytest.raises(ValueError):
        block_prefix(50, 100)           # would match every frame


def test_block_mode_takes_only_blocks_from_the_sender():
    """10 consecutive frames every 0.5 s of a 50 Hz stream (pulse id +2):
    the frames in between never leave the sender."""
    from eco.detector.jungfrau_live import JFStreamReceiver

    st = FakeStream(shape=(8, 8), dummies=False, pulse_step=2).run(rate=50)
    r = JFStreamReceiver(st.address, buffer_size=1000, block=10, interval=0.5).start()
    try:
        t0 = time.time()
        while r.n_blocks < 4 and time.time() - t0 < 15:
            time.sleep(0.05)
        assert r.n_blocks >= 4, (r.state, r.n_received, r.n_missed)
        assert r.frame_rate == pytest.approx(50)
        frames = [md for md, _ in r.latest(1000)]
        blocks = {}
        for md in frames:
            if "block" in md:
                blocks.setdefault(md["block"], []).append(md["frame"])
        assert len(blocks) >= 4
        for start, fr in blocks.items():
            assert start % 10 == 0 and md["block_size"] == 10
            assert fr == list(range(start, start + 10))  # consecutive and complete
        starts = sorted(blocks)
        gaps = np.diff(starts)
        assert np.all(gaps >= 20) and np.all(gaps <= 40), gaps  # ~25 frames = 0.5 s apart
        # discovery took the whole stream once, the rest were block prefixes
        subs = [m for _, m in st.subscriptions if m[:1] == b"\x01"]
        assert subs.count(b"\x01") == 1
        assert all(m.startswith(b'\x01{"frame":') for m in subs if m != b"\x01")
        # far fewer frames received than sent
        assert r.n_received + r.n_stray < 0.6 * st.n_sent, (r.n_received, r.n_stray, st.n_sent)
        assert "10 frames every 0.5 s" == r.mode

        # switch to the full stream and back while running
        r.set_block(0)
        n = r.n_received
        time.sleep(1.0)
        assert r.n_received - n > 30
        r.set_block(100, 0.2)
        n_blocks = r.n_blocks
        t0 = time.time()
        while r.n_blocks < n_blocks + 1 and time.time() - t0 < 10:
            time.sleep(0.05)
        md = r.latest(1)[0][0]
        assert md["block_size"] == 100 and md["frame"] == md["block"] + 99
    finally:
        r.stop()
        st.close()


def test_block_mode_on_a_stream_without_frame_numbers():
    """A stream whose header does not start with "frame" cannot be filtered:
    block mode says so instead of quietly taking everything."""
    from eco.detector.jungfrau_live import JFStreamReceiver

    ctx = zmq.Context()
    pub = ctx.socket(zmq.PUB)
    addr = f"tcp://127.0.0.1:{pub.bind_to_random_port('tcp://127.0.0.1')}"
    try:
        # no frame number; and one that is not compact json ('"frame": 5', the prefix never matches)
        for meta in ({"type": "uint16", "shape": [2, 2], "pulse_id": 1}, {"frame": 5, "type": "uint16", "shape": [2, 2]}):
            r = JFStreamReceiver(addr, block=10).start()
            try:
                t0 = time.time()
                while "error" not in r.state and time.time() - t0 < 5:
                    pub.send_multipart([json.dumps(meta).encode(), bytes(8)])
                    time.sleep(0.02)
                assert "block mode impossible" in r.state
                assert r.n_received == 0
            finally:
                r.stop()
    finally:
        pub.close(0)
        ctx.term()


def test_set_block_validation():
    from eco.detector.jungfrau_live import JFStreamReceiver

    r = JFStreamReceiver("tcp://h:1")
    assert (r.block, r.interval) == (10, 1.0)
    with pytest.raises(ValueError):
        r.set_block(20)
    with pytest.raises(ValueError):
        r.set_block(interval=-1)
    assert r.set_block(0).mode == "full stream"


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


# --- region ROIs: ranges of coordinates -> boolean pixel maps ------------------------------


@pytest.mark.parametrize("delta,gamma", [(0, 0), (30, 0), (0, 20), (25, 15), (10, -40)])
def test_pixel_gamma_delta_are_the_arm_angles(delta, gamma):
    c = pixel_coordinates(SHAPE, GEOM, dict(delta=delta, gamma=gamma, eta=7, mu=2), ENERGY)
    assert c["gamma"][30, 50] == pytest.approx(gamma, abs=1e-9)
    assert c["delta"][30, 50] == pytest.approx(delta, abs=1e-9)


def test_coordinates_from_matrices_match():
    G = rc.GEOMETRY
    a = {n: 0.0 for n in ("mu", "delta", "gamma", "eta", "chi", "phi")}
    a.update(delta=22.0, gamma=-5.0, eta=11.0, chi=3.0)
    ub = rc.lattice_b(dict(a=4.1, b=5.2, c=6.3, alpha=87, beta=95, gamma=101))
    c = pixel_coordinates(SHAPE, GEOM, a, ENERGY, ub)
    k = 2 * np.pi / rc.en2lam(ENERGY)
    c2 = coordinates_from_matrices(SHAPE, GEOM, G.detector_matrix(a), G.sample_matrix(a), k, G.beam, ub)
    for key in c:
        np.testing.assert_allclose(c2[key], c[key], atol=1e-9, err_msg=key)


def test_region_roi_mask_is_the_pixel_selection():
    c = pixel_coordinates(SHAPE, GEOM, dict(delta=10, gamma=5), ENERGY)
    t0 = float(np.median(c["tth"]))
    r = RegionRoi({"tth": (t0 - 0.2, t0 + 0.2), "azimuth": (-60, 60)}, name="sector")
    m = r.mask(c)
    expect = (c["tth"] >= t0 - 0.2) & (c["tth"] < t0 + 0.2) & (c["azimuth"] >= -60) & (c["azimuth"] < 60)
    assert m.dtype == bool and m.shape == SHAPE
    np.testing.assert_array_equal(m, expect)
    assert 0 < m.sum() < m.size

    # gamma/delta box and a |q| ring
    gd = RegionRoi({"gamma": (4, 6), "delta": (9, 10.5)}).mask(c)
    np.testing.assert_array_equal(gd, (c["gamma"] >= 4) & (c["gamma"] < 6) & (c["delta"] >= 9) & (c["delta"] < 10.5))
    assert gd[30, 50]                                     # the arm points at gamma 5, delta 10
    q0 = float(np.median(c["q"]))
    ring = RegionRoi({"q": (q0 + 0.01, q0 - 0.01)}).mask(c)   # lo > hi: sorted (q does not wrap)
    np.testing.assert_array_equal(ring, (c["q"] >= q0 - 0.01) & (c["q"] < q0 + 0.01))

    # bound: sums like a rectangle, bbox for DAP
    img = np.arange(np.prod(SHAPE), dtype=float).reshape(SHAPE)
    r.bind(c)
    assert r.sum(img) == pytest.approx(img[expect].sum())
    assert r.mean(img) == pytest.approx(img[expect].mean())
    b = r.bbox()
    rows, cols = np.nonzero(expect)
    assert b.as_dap() == (cols.min(), cols.max() + 1, rows.min(), rows.max() + 1)
    with pytest.raises(RuntimeError, match="no pixel map"):
        RegionRoi({"tth": (1, 2)}).sum(img)
    with pytest.raises(KeyError, match="crystal"):
        RegionRoi({"h": (0.9, 1.1)}).mask(c)


def test_region_roi_azimuth_wraps_through_180():
    c = pixel_coordinates(SHAPE, GEOM, {}, ENERGY)        # beam on the detector: all azimuths
    m = RegionRoi({"azimuth": (150, -150)}).mask(c)
    np.testing.assert_array_equal(m, (c["azimuth"] >= 150) | (c["azimuth"] < -150))
    assert m[20, 50] and not m[40, 50]                    # straight down yes, up no


def test_roi_specs_round_trip():
    for r in (Roi(1, 5, 2, 7, name="a"), RegionRoi({"tth": (10, 12), "azimuth": (170, -170)}, name="b")):
        back = roi_from_spec(r.name, json.loads(json.dumps(r.spec())))
        assert type(back) is type(r) and back.spec() == r.spec()
    assert roi_from_spec("x", {"x1": 0, "x2": 2, "y1": 0, "y2": 3}).as_dap() == (0, 2, 0, 3)


def test_live_region_rois(tmp_path):
    live = JungfrauLive(settings_file=tmp_path / "s.json")
    live.set_geometry(distance=500, center=(50, 30))
    live.add_roi("box", 0, 10, 0, 5)
    r = live.add_region_roi("ring", tth=(9.9, 10.1))
    assert r.axes == ("tth",)
    with pytest.raises(ValueError, match="unknown coordinate"):
        live.add_region_roi("bad", theta=(1, 2))
    angles = dict(delta=10)
    with pytest.raises(ValueError, match="position"):
        live.pixel_mask("ring", shape=SHAPE)                # no position given, nothing computed yet
    m = live.pixel_mask("ring", shape=SHAPE, angles=angles, energy=ENERGY)
    c = pixel_coordinates(SHAPE, live.geometry, angles, ENERGY)
    np.testing.assert_array_equal(m, (c["tth"] >= 9.9) & (c["tth"] < 10.1))
    # the coordinates computed last are used without a position; union of names
    both = live.pixel_mask(["ring", "box"], shape=SHAPE)
    np.testing.assert_array_equal(both, m | Roi(0, 10, 0, 5).mask(SHAPE))
    # projections restricted to the region
    img = np.ones(SHAPE)
    p = live.project("azimuth", image=img, angles=angles, energy=ENERGY, roi="ring", bins=36)
    assert p.counts.sum() == m.sum()
    # stored and read back
    live2 = JungfrauLive(settings_file=tmp_path / "s.json")
    assert isinstance(live2.rois["ring"], RegionRoi) and live2.rois["ring"].spec() == r.spec()
    assert isinstance(live2.rois["box"], Roi)


def test_live_region_rois_not_sent_to_dap(tmp_path):
    class JF:
        jf_id = "JFTEST"
        dap = {"threshold": 1}

        def get_dap_settings(self, force=False):
            return dict(self.dap)

        def set_dap_settings(self, p):
            self.dap = dict(p)
            return True

    live = JungfrauLive(JF(), settings_file=tmp_path / "s.json")
    live.add_region_roi("ring", tth=(9.9, 10.1))
    with pytest.raises(ValueError, match="rectangles only"):
        live.rois_to_dap()
    live.add_roi("box", 0, 10, 0, 5)
    assert live.rois_to_dap() == {0: "box"}
    assert live._jf.dap["roi_x1"] == [0]


def test_region_enclosing_rectangle(tmp_path):
    class JF:
        jf_id = "JFTEST"
        dap = {"threshold": 1}

        def get_dap_settings(self, force=False):
            return dict(self.dap)

        def set_dap_settings(self, p):
            self.dap = dict(p)
            return True

    live = JungfrauLive(JF(), settings_file=tmp_path / "s.json")
    live.set_geometry(distance=500, center=(50, 30))
    live.add_region_roi("spot", gamma=(-0.2, 0.3), delta=(9.9, 10.2))
    angles = dict(delta=10)
    m = live.pixel_mask("spot", shape=SHAPE, angles=angles, energy=ENERGY)
    rows, cols = np.nonzero(m)
    expect = (cols.min(), cols.max() + 1, rows.min(), rows.max() + 1)
    # the rectangle holds every selected pixel, and is the smallest one doing so
    rect = live.region_to_rect("spot")                   # coordinates computed last
    assert rect.as_dap() == expect and live.rois["spot_box"] is rect
    assert (rect.mask(SHAPE) | m).sum() == rect.mask(SHAPE).sum()
    wide = live.region_to_rect("spot", "wide", margin=1000)
    assert wide.as_dap() == (0, SHAPE[1], 0, SHAPE[0])    # clipped to the image
    with pytest.raises(ValueError, match="rectangle already"):
        live.region_to_rect("wide")
    # DAP: regions left out by default, as enclosing rectangles on request
    del live.rois["spot_box"], live.rois["wide"]
    with pytest.raises(ValueError, match="regions='bbox'"):
        live.rois_to_dap()
    assert live.rois_to_dap(regions="bbox", angles=angles, energy=ENERGY) == {0: "spot"}
    d = live._jf.dap
    assert (d["roi_x1"][0], d["roi_x2"][0], d["roi_y1"][0], d["roi_y2"][0]) == expect
    r = live.rois["spot"]
    r.bind(pixel_coordinates(SHAPE, live.geometry, angles, ENERGY))
    assert r.fill_fraction() == pytest.approx(m.sum() / ((expect[1] - expect[0]) * (expect[3] - expect[2])))


class _Setting:
    def __init__(self, v):
        self.v = v

    def get_current_value(self):
        return self.v

    def set_target_value(self, v):
        self.v = v
        return self

    def wait(self):
        return self


class _DaqConfig:
    def __init__(self, **kw):
        d = dict(storage_rois={}, convert_adc_to_energy=True, apply_tile_geometry=True, downsample=[1, 1],
                 keep_raw_data=False)
        d.update(kw)
        for k, v in d.items():
            setattr(self, k, _Setting(v))


def test_rois_to_daq_storage(tmp_path):
    class JF:
        jf_id = "JFTEST"

    jf = JF()
    jf.config_daq = _DaqConfig()
    live = JungfrauLive(jf, settings_file=tmp_path / "s.json")
    live.set_geometry(distance=500, center=(50, 30))
    live.add_roi("peak", 10, 20, 5, 9)
    live.add_region_roi("spot", gamma=(-0.2, 0.3), delta=(9.9, 10.2))
    # rows first for sf-daq / jungfrau_utils; the region left out by default
    assert live.rois_to_daq() == {"peak": [10, 20, 5, 9]}
    assert jf.config_daq.storage_rois.v == {"peak": [5, 9, 10, 20]}
    assert live.daq_rois() == {"peak": [10, 20, 5, 9]}
    # region as its enclosing rectangle; jungfrau_utils needs y2 < rows, x2 < columns
    angles = dict(delta=10)
    m = live.pixel_mask("spot", shape=SHAPE, angles=angles, energy=ENERGY)
    rows, cols = np.nonzero(m)
    live.add_roi("edge", 90, 96, 60, 64)
    out = live.rois_to_daq(regions="bbox")
    assert out["spot"] == [cols.min(), cols.max() + 1, rows.min(), rows.max() + 1]
    assert jf.config_daq.storage_rois.v["edge"] == [60, 63, 90, 95]           # clipped at the edge
    # settings under which the stored image is not the one drawn on: refused unless forced
    jf.config_daq.apply_tile_geometry.v = False
    with pytest.raises(ValueError, match="apply_tile_geometry"):
        live.rois_to_daq(names=["peak"])
    live.rois_to_daq(names=["peak"], force=True)
    assert jf.config_daq.storage_rois.v == {"peak": [5, 9, 10, 20]}
    # full images again; switched off
    assert live.rois_to_daq(names=[], rois={}) == {} and jf.config_daq.storage_rois.v == {}
    live.allow_daq_write = False
    with pytest.raises(PermissionError):
        live.rois_to_daq()
    with pytest.raises(ValueError, match="HDF5"):
        JungfrauLive.allow_daq_write = True
        live.allow_daq_write = True
        jf.config_daq.apply_tile_geometry.v = True
        live.rois_to_daq(rois={"a b": [0, 1, 0, 1]})
