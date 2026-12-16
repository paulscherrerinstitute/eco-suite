"""eco.jfview: accumulation, the HTTP API, the eco client and scan counter,
the subprocess, and the page's geometry (geom.js, with node) against
eco.detector.jungfrau_live.pixel_coordinates."""

import json
import shutil
import subprocess
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from _light_eco import ensure_eco_importable

ROOT = Path(__file__).resolve().parents[1]
if ensure_eco_importable() == "light":
    for _name in ("eco.detector", "eco.jfview"):
        _pkg = types.ModuleType(_name)
        _pkg.__path__ = [str(ROOT / _name.replace(".", "/"))]
        sys.modules.setdefault(_name, _pkg)
pytest.importorskip("zmq")
pytest.importorskip("hklforge")

from eco.detector.jungfrau_live import DetectorGeometry, JungfrauLive, pixel_coordinates  # noqa: E402
from eco.jfview.client import JFView, position_message  # noqa: E402
from eco.jfview.server import Accumulator, Binner, JFViewServer  # noqa: E402
from eco.utilities import recspace_calc as rc  # noqa: E402


def get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.read(), dict(r.headers)


def post(url, obj):
    req = urllib.request.Request(url, json.dumps(obj).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def test_binner_ignores_nan():
    img = np.arange(20.0).reshape(4, 5)
    img[0, 0] = np.nan
    s, c = Binner(img.shape, 2)(img)
    assert s.shape == (2, 3) and c.shape == (2, 3)
    assert c[0, 0] == 3 and s[0, 0] == 1 + 5 + 6
    assert c[0, 2] == 2 and s[0, 2] == 4 + 9          # padded column
    s1, c1 = Binner(img.shape, 1)(img)
    assert c1.sum() == 19


def test_accumulator_splits_laser():
    a = Accumulator()
    for i in range(6):
        a.add(np.full((4, 4), float(i)), laser=bool(i % 2), b=2)
    a.add(np.full((4, 4), 100.0), laser=None, b=2)
    arr, n, _ = a.frame()
    assert n == {"all": 7, "on": 3, "off": 3}
    assert arr.shape == (4, 2, 2)
    assert arr[0, 0, 0] == 100                        # last
    assert arr[1, 0, 0] == pytest.approx((15 + 100) / 7)
    assert arr[2, 0, 0] == pytest.approx(3) and arr[3, 0, 0] == pytest.approx(2)
    a.reset()
    assert a.frame() is None


def test_accumulator_last_is_the_block_mean():
    a = Accumulator()
    for i in range(4):
        a.add(np.full((4, 4), float(i)), laser=None, b=2, block=100)
    arr, n, _ = a.frame()
    assert arr[0, 0, 0] == pytest.approx(1.5)       # mean of block 100
    a.add(np.full((4, 4), 10.0), laser=None, b=2, block=110)
    assert a.frame()[0][0, 0, 0] == 10               # a new block starts over
    a.add(np.full((4, 4), 20.0), laser=None, b=2)    # full stream: last frame
    assert a.frame()[0][0, 0, 0] == 20


def test_stream_block_setting(server):
    st = server.state()["status"]
    assert (st["block"], st["interval"]) == (10, 1.0)
    server.set_config({"block": 100, "interval": 2})
    st = server.state()["status"]
    assert (st["block"], st["interval"]) == (100, 2.0)
    with pytest.raises(ValueError):
        server.set_config({"block": 30})


def _pos(eta=10.0, **params):
    ub = rc.lattice_b(dict(a=5.431, b=5.431, c=5.431, alpha=90, beta=90, gamma=90))
    return position_message(dict(delta=20, eta=eta), 9000, ub, params)


@pytest.fixture
def server():
    s = JFViewServer(geometry=DetectorGeometry(distance=100, center=(8, 4)), rois={"r": (0, 4, 0, 4)}).start()
    yield s
    s.stop()


def feed(s, n, value=1.0, shape=(8, 16)):
    for i in range(n):
        s.process({"pulse_id": i, "laser_on": bool(i % 2)}, None, img=np.full(shape, value + i % 2, np.float32))


def test_http_api(server):
    u = server.url
    page, h = get(u)
    assert b"THREE" in page and b"JFGeom" in page and b"window.JFVIEW" in page
    assert post(u + "api/position", _pos())["new"] is True
    assert post(u + "api/position", _pos())["new"] is False            # same angles
    feed(server, 6)
    st = json.loads(get(u + "api/state")[0])
    assert st["n"] == {"all": 6, "on": 3, "off": 3}
    assert st["position"]["UB"] and st["position"]["D"] and st["full_shape"] == [8, 16]
    body, h = get(u + "api/frame")
    meta = json.loads(h["X-Meta"])
    arr = np.frombuffer(body, "<f4").reshape(meta["shape"])
    assert arr.shape[0] == 4 and np.nanmean(arr[2]) == pytest.approx(2) and np.nanmean(arr[3]) == pytest.approx(1)
    tr = json.loads(get(u + "api/trace?since=2")[0])["rows"]
    assert [r["i"] for r in tr] == [3, 4, 5, 6] and tr[0]["r"] == 16 * (1 + 0)   # frame 3: pulse 2, laser off

    # a move: the position goes to the history, accumulation restarts
    assert post(u + "api/position", _pos(eta=10.5, delay=3))["new"] is True
    feed(server, 2, value=10)
    st = json.loads(get(u + "api/state")[0])
    assert st["n"]["all"] == 2
    hist = json.loads(get(u + "api/history")[0])["rows"]
    assert len(hist) == 2 and hist[1]["current"] and hist[1]["param.delay"] == 3
    assert hist[0]["r.on"] == 32 and hist[0]["r.off"] == 16 and hist[0]["r.diff"] == 16
    assert hist[0]["angle.eta"] == 10

    # ROIs from the page
    post(u + "api/roi", {"name": "s", "x1": 0, "x2": 2, "y1": 0, "y2": 1})
    st = json.loads(get(u + "api/state")[0])
    assert st["rois"]["s"] == [0, 2, 0, 1] and st["config_version"] == 1
    post(u + "api/roi", {"name": "s", "remove": True})
    assert "s" not in json.loads(get(u + "api/state")[0])["rois"]
    post(u + "api/reset", {"what": "all"})
    assert json.loads(get(u + "api/history")[0])["rows"] == []


def test_acquire_waits_for_frames(server):
    out = {}
    t = threading.Thread(target=lambda: out.update(server.acquire(4, timeout=5)))
    t.start()
    time.sleep(0.2)
    feed(server, 5)
    t.join(5)
    assert out["complete"] and out["n"] == 4
    assert out["r.on"] == 32 and out["r.off"] == 16 and out["r.diff"] == 16 and out["r.all.n"] == 4


def test_client_feeder_counter_and_config_sync(server, tmp_path):
    live = JungfrauLive(settings_file=tmp_path / "l.json")
    live.add_roi("r", 0, 4, 0, 4)
    v = JFView(live, angles=lambda: {"delta": 20, "eta": 1}, energy=lambda: 9000, interval=0.05)
    v.watch(T=lambda: 293.0)
    # use the running server instead of starting one
    from eco.jfview.client import _Http

    v.http = _Http(server.url)
    threading.Thread(target=v._feed, daemon=True).start()
    try:
        for _ in range(100):
            if server.position["id"]:
                break
            time.sleep(0.02)
        assert server.position["params"] == {"T": 293.0} and server.position["angles"]["delta"] == 20
        c = v.counter()
        acq = c.acquire(Npulses=3)
        time.sleep(0.2)
        feed(server, 3)
        r = acq.wait()
        assert r["n"] == 3 and len(c.steps) == 1
        # an ROI drawn in the page comes back to jf.live
        post(server.url + "api/roi", {"name": "page", "x1": 1, "x2": 3, "y1": 1, "y2": 2})
        for _ in range(100):
            if "page" in live.rois:
                break
            time.sleep(0.02)
        assert live.rois["page"].as_dap() == (1, 3, 1, 2)
    finally:
        v._stop.set()


def _until(cond, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_roi_sync_status_and_buttons(server, tmp_path):
    u = server.url
    sync = lambda: json.loads(get(u + "api/state")[0])["roi_sync"]
    # no eco session yet: nothing to compare with
    assert sync()["connected"] is False and sync()["in_sync"] is False
    # frames counted per ROI since it was set
    feed(server, 3)
    assert sync()["frames"] == {"r": 3} and sync()["last"]["r"] is not None

    live = JungfrauLive(settings_file=tmp_path / "l.json")
    live.add_roi("r", 0, 4, 0, 4)
    v = JFView(live, angles=lambda: {"delta": 20}, energy=lambda: 9000, interval=0.05)
    from eco.jfview.client import _Http

    v.http = _Http(u)
    threading.Thread(target=v._feed, daemon=True).start()
    try:
        assert _until(lambda: sync()["connected"] and sync()["in_sync"])

        # auto off: a ROI drawn in the page is reported, not taken by eco
        post(u + "api/roi_sync", {"auto": False})
        post(u + "api/roi", {"name": "page", "x1": 1, "x2": 3, "y1": 1, "y2": 2})
        assert sync()["frames"]["page"] == 0 and sync()["frames"]["r"] == 3  # unchanged ROI keeps its count
        assert _until(lambda: sync()["only_viewer"] == ["page"])
        time.sleep(0.2)
        assert "page" not in live.rois
        # "-> eco"
        post(u + "api/roi_sync", {"direction": "to_eco"})
        assert _until(lambda: "page" in live.rois and sync()["in_sync"])
        assert live.rois["page"].as_dap() == (1, 3, 1, 2)

        # a ROI changed in eco shows as different; "<- eco" takes it into the viewer
        live.add_roi("r", 0, 8, 0, 4)
        assert _until(lambda: sync()["different"] == ["r"])
        st = post(u + "api/roi_sync", {"direction": "from_eco"})
        assert server.rois["r"].as_dap() == (0, 8, 0, 4) and st["frames"]["r"] == 0
        assert _until(lambda: sync()["in_sync"])
        assert live.rois["r"].as_dap() == (0, 8, 0, 4)   # eco kept its own
    finally:
        v._stop.set()


class _FakeJF:
    jf_id = "JFTEST"

    def __init__(self):
        self.dap = {"threshold": 3.0, "roi_x1": [], "roi_x2": [], "roi_y1": [], "roi_y2": []}
        self.reads = self.writes = 0

    def get_dap_settings(self, force=False):
        self.reads += 1
        return dict(self.dap)

    def set_dap_settings(self, params):
        self.writes += 1
        self.dap = dict(params)
        return {"status": "ok"}


def test_dap_rois_from_the_page(server, tmp_path):
    """The page's "ROIs -> DAP" and "show DAP ROIs": only through eco, only
    refused with allow_dap_write = False, DAP read only while a page shows its ROIs."""
    u = server.url
    dap = lambda: json.loads(get(u + "api/state")[0])["dap"]
    assert dap()["connected"] is False
    assert "no eco session" in post(u + "api/dap", {"write": True})["error"]   # nothing can write

    jf = _FakeJF()
    live = JungfrauLive(jf, settings_file=tmp_path / "l.json")
    live.add_roi("r", 0, 4, 0, 4)
    live.allow_dap_write = False
    v = JFView(live, angles=lambda: {"delta": 20}, energy=lambda: 9000, interval=0.05)
    from eco.jfview.client import _Http

    v.http = _Http(u)
    threading.Thread(target=v._feed, daemon=True).start()
    try:
        assert _until(lambda: dap()["connected"] and dap()["available"])
        assert dap()["allowed"] is False and dap()["detector"] == "JFTEST"
        time.sleep(0.3)
        assert jf.reads == 0                       # nobody shows DAP's ROIs: not read

        # shown: read once, then at most every dap_read_period
        post(u + "api/dap", {"show": True})
        assert _until(lambda: dap().get("rois") == [])
        time.sleep(0.3)
        assert jf.reads == 1

        # write refused while switched off in eco, and reported
        post(u + "api/dap", {"write": True})
        assert _until(lambda: (dap().get("write") or {}).get("ok") is False and not dap()["pending"])
        assert "allow_dap_write" in dap()["write"]["error"] and jf.writes == 0

        # allowed: the viewer's ROIs, in its order, the rest of DAP's settings kept
        live.allow_dap_write = True
        post(u + "api/roi", {"name": "page", "x1": 1, "x2": 3, "y1": 1, "y2": 2})
        assert _until(lambda: dap()["allowed"])
        post(u + "api/dap", {"write": True})
        assert _until(lambda: (dap().get("write") or {}).get("ok") is True)
        assert jf.writes == 1 and jf.dap["threshold"] == 3.0
        assert list(zip(jf.dap["roi_x1"], jf.dap["roi_x2"], jf.dap["roi_y1"], jf.dap["roi_y2"])) == [(0, 4, 0, 4), (1, 3, 1, 2)]
        assert _until(lambda: dap().get("rois") == [[0, 4, 0, 4], [1, 3, 1, 2]])   # read again after the write
        time.sleep(0.3)
        assert jf.writes == 1                      # once per click
    finally:
        v._stop.set()


def test_region_rois_from_the_angular_map(server, tmp_path):
    """A ROI drawn in a projection (2theta/azimuth, gamma/delta, |q|) is a
    region ROI: the server turns it into a pixel mask per position, sums it,
    serves the mask, eco gets it as a RegionRoi, DAP only the rectangles."""
    from eco.detector.jungfrau_live import RegionRoi

    u = server.url
    shape = (8, 16)
    pos = _pos()
    post(u + "api/position", pos)
    feed(server, 1, shape=shape)
    # the region: everything above the beam centre row in gamma/delta
    g = DetectorGeometry(**{k: tuple(v) if isinstance(v, list) else v for k, v in server.geometry.items()})
    c = pixel_coordinates(shape, g, pos["angles"], 9000)
    d0 = float(np.median(c["delta"]))
    rg = {"delta": [d0, 90], "gamma": [-180, 180]}
    assert post(u + "api/roi", {"name": "upper", "ranges": rg})["rois"]["upper"] == {"ranges": rg}
    expect = (c["delta"] >= d0) & (c["delta"] < 90)
    assert 0 < expect.sum() < expect.size

    body, h = get(u + "api/roi_mask?name=upper")
    meta = json.loads(h["X-Meta"])
    m = np.frombuffer(body, np.uint8).reshape(meta["shape"]).astype(bool)
    np.testing.assert_array_equal(m, expect)
    assert meta["n_pixels"] == expect.sum() and meta["spec"] == {"ranges": rg}

    feed(server, 2, value=1.0, shape=shape)
    tr = json.loads(get(u + "api/trace?since=0")[0])["rows"]
    assert tr[-2]["upper"] == pytest.approx(expect.sum() * 1.0) and tr[-1]["upper"] == pytest.approx(expect.sum() * 2.0)

    # another position: the same ranges select other pixels
    pos2 = _pos(eta=10.0)
    pos2 = position_message(dict(delta=22, eta=10.0), 9000, pos["UB"])
    post(u + "api/position", pos2)
    feed(server, 1, shape=shape)
    c2 = pixel_coordinates(shape, g, pos2["angles"], 9000)
    body, h = get(u + "api/roi_mask?name=upper")
    m2 = np.frombuffer(body, np.uint8).reshape(shape).astype(bool)
    np.testing.assert_array_equal(m2, (c2["delta"] >= d0) & (c2["delta"] < 90))
    assert m2.sum() > m.sum()

    # eco: synced as a RegionRoi, its mask equal to the viewer's
    live = JungfrauLive(settings_file=tmp_path / "l.json")
    live.set_geometry(**{k: v for k, v in server.geometry.items()})
    live.add_roi("r", 0, 4, 0, 4)
    v = JFView(live, angles=lambda: dict(delta=22, eta=10.0), energy=lambda: 9000, interval=0.05)
    from eco.jfview.client import _Http

    v.http = _Http(u)
    threading.Thread(target=v._feed, daemon=True).start()
    try:
        post(u + "api/roi_sync", {"direction": "to_eco"})
        assert _until(lambda: isinstance(live.rois.get("upper"), RegionRoi))
        np.testing.assert_array_equal(v.pixel_mask("upper"), m2)
        np.testing.assert_array_equal(live.pixel_mask("upper", shape=shape, angles=dict(delta=22, eta=10.0), energy=9000), m2)
        assert _until(lambda: json.loads(get(u + "api/state")[0])["roi_sync"]["in_sync"])
    finally:
        v._stop.set()

    # DAP: only rectangles go
    server.eco_time = time.time()
    st = server.dap({"write": True})
    assert server._dap_request["names"] == ["r"] and server._dap_request["skipped"] == ["upper"]

    # the enclosing rectangle: reported in the state, stored as a ROI on request, sent to DAP on request
    rows, cols = np.nonzero(m2)
    box = [int(cols.min()), int(cols.max()) + 1, int(rows.min()), int(rows.max()) + 1]
    st = json.loads(get(u + "api/state")[0])
    assert st["region_boxes"]["upper"]["rect"] == box
    assert st["region_boxes"]["upper"]["fill"] == pytest.approx(m2.sum() / ((box[1] - box[0]) * (box[3] - box[2])), abs=1e-4)
    assert post(u + "api/roi", {"name": "upper_box", "bbox_of": "upper"})["rois"]["upper_box"] == box
    post(u + "api/roi", {"name": "upper_box", "remove": True})
    server.eco_time = time.time()
    server.dap({"write": True, "regions": "bbox"})
    req = server._dap_request
    assert req["names"] == ["r", "upper"] and req["rois"][1] == box and req["boxed"] == ["upper"] and req["skipped"] == []


def test_apply_rois_to_daq_storage_from_the_page(server, tmp_path):
    """"apply ROIs…" with target DAQ: eco writes jf.config_daq.storage_rois."""
    import importlib

    tj = importlib.import_module("test_jungfrau_live")
    u = server.url
    jf = _FakeJF()
    jf.config_daq = tj._DaqConfig()
    live = JungfrauLive(jf, settings_file=tmp_path / "l.json")
    live.add_roi("r", 0, 4, 0, 4)
    v = JFView(live, angles=lambda: {"delta": 20}, energy=lambda: 9000, interval=0.05)
    from eco.jfview.client import _Http

    v.http = _Http(u)
    dap = lambda: json.loads(get(u + "api/state")[0])["dap"]
    threading.Thread(target=v._feed, daemon=True).start()
    try:
        assert _until(lambda: (dap().get("daq") or {}).get("available"))
        assert dap()["daq"]["rois"] == {} and dap()["daq"]["problems"] == []
        assert "target" in post(u + "api/dap", {"write": True, "target": "nas"})["error"]
        post(u + "api/dap", {"write": True, "target": "daq"})
        assert _until(lambda: (dap().get("write") or {}).get("ok") is True)
        assert dap()["write"]["target"] == "daq" and jf.writes == 0          # DAP untouched
        assert jf.config_daq.storage_rois.v == {"r": [0, 4, 0, 4]}
        # the viewer's image shape goes along: a ROI at the edge is clipped by one
        feed(server, 1)
        post(u + "api/roi", {"name": "edge", "x1": 10, "x2": 16, "y1": 4, "y2": 8})
        post(u + "api/dap", {"write": True, "target": "daq"})
        assert _until(lambda: "edge" in jf.config_daq.storage_rois.v)
        assert jf.config_daq.storage_rois.v["edge"] == [4, 7, 10, 15]
        post(u + "api/roi", {"name": "edge", "remove": True})
        # reported back to the page (jf.live order)
        assert _until(lambda: dap()["daq"]["rois"] == {"r": [0, 4, 0, 4], "edge": [10, 15, 4, 7]})
        # problems are reported and refuse the write unless forced
        jf.config_daq.convert_adc_to_energy.v = False
        v._daq_read_t = 0
        assert _until(lambda: any("adc_to_energy" in p for p in dap()["daq"]["problems"]))
        post(u + "api/dap", {"write": True, "target": "daq", "clear": True})
        assert _until(lambda: (dap().get("write") or {}).get("ok") is True and jf.config_daq.storage_rois.v == {})
    finally:
        v._stop.set()


def test_subprocess_lifecycle():
    v = JFView(None, angles=lambda: {"delta": 10}, energy=lambda: 9000, interval=0.1, title="t")
    v.start(open_browser=False)
    try:
        assert v.proc.poll() is None
        for _ in range(100):
            if v.state()["position"]["id"]:
                break
            time.sleep(0.05)
        st = v.state()
        assert st["title"] == "t" and st["position"]["angles"]["delta"] == 10
    finally:
        v.stop()
    assert v.proc.poll() is not None


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_geom_js_matches_python():
    ub = rc.lattice_b(dict(a=4.1, b=5.2, c=6.3, alpha=87, beta=95, gamma=101))
    ang = dict(mu=1.0, delta=32.0, gamma=4.0, eta=15.0, chi=40.0, phi=10.0)
    pos = position_message(ang, 9000, ub)
    g = DetectorGeometry(distance=300, center=(40.3, 20.7))
    H, W, b = 16, 24, 3
    rows, cols = np.meshgrid(np.arange(H) * b + (b - 1) / 2, np.arange(W) * b + (b - 1) / 2, indexing="ij")
    c = pixel_coordinates((H * b, W * b), g, ang, 9000, ub, rows=rows, cols=cols)
    js = (f"const G=require({json.dumps(str(ROOT / 'eco/jfview/geom.js'))});"
          f"const r=G.grid({json.dumps(pos)},{json.dumps(g.to_dict())},{H},{W},{b});"
          "console.log(JSON.stringify({tth:Array.from(r.tth),az:Array.from(r.az),q:Array.from(r.q),"
          "hkl:Array.from(r.hkl),gam:Array.from(r.gam),del:Array.from(r.del)}))")
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    np.testing.assert_allclose(out["tth"], c["tth"].ravel(), atol=1e-4)
    np.testing.assert_allclose(out["az"], c["azimuth"].ravel(), atol=1e-4)
    np.testing.assert_allclose(out["q"], c["q"].ravel(), atol=1e-5)
    np.testing.assert_allclose(out["hkl"], np.stack([c["h"], c["k"], c["l"]], -1).ravel(), atol=1e-5)
    np.testing.assert_allclose(out["gam"], c["gamma"].ravel(), atol=1e-4)
    np.testing.assert_allclose(out["del"], c["delta"].ravel(), atol=1e-4)
    # gamma/delta of a pixel: the detector circles that point the arm at it
    i = 7 * W + 11
    kout = rc.GEOMETRY.k_out({**{n: 0.0 for n in rc.POSITION_ORDER}, "gamma": out["gam"][i], "delta": out["del"][i]})
    k = rc.GEOMETRY.k_out({**{n: 0.0 for n in rc.POSITION_ORDER}, **ang})
    assert np.degrees(np.arccos(kout @ [0, 0, 1])) == pytest.approx(c["tth"].ravel()[i], abs=1e-4)
    assert np.isfinite(k).all()


def test_assets_find_three():
    from eco.jfview import assets

    html = assets.page_html({"title": "x"})
    assert "OrbitControls" in html and 'window.JFVIEW = {"title": "x"}' in html and "/*GEOM_JS*/" not in html


def test_simulated_beamline_frames():
    from eco.jfview.simulate import SimBeamline

    sim = SimBeamline(shape=(130, 130), distance=60, mosaic=0.01)
    a = sim.bragg((1, 1, 1))
    sim.move(**a)
    off, on = sim.model(sim._angles(), False), sim.model(sim._angles(), True)
    centre = np.nanmax(off[55:75, 55:75])
    assert centre > 50 * np.nanmedian(off)            # the Bragg peak at the arm direction
    assert not np.allclose(np.nan_to_num(on), np.nan_to_num(off))   # the pump does something
    assert np.isnan(off).any()                        # module gaps
